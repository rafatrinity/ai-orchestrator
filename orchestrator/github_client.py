"""Cliente GitHub real supervisionado (issues #16/#4).

REST via cofre/surrogate (``custom.github-api``): o token real nunca
entra em código, log, env ou exceção — o transporte padrão aplica o
surrogate ``hsurr:`` e o authd troca pelo valor real só no egress
https para ``api.github.com``; redirect é recusado. Push da branch da
missão é git nativo (SSH do checkout local), sem token na URL.

Idempotência externa (contrato da espinha, issue #16):

- ``ensure_branch``: só branch ``mission/<task>``; se o remoto já
  está no ``head_sha`` exato, nada faz; se está em outro SHA,
  atualiza com ``--force-with-lease`` ancorado no SHA observado
  (branch da missão é descartável; correção de rodada nasce da base,
  não fast-forward da rodada anterior). Nunca toca branch fora do
  padrão — ``main``/``master`` são recusadas por construção.
- ``ensure_pr``: consulta PR aberto head+base antes de criar; em
  422/corrida/erro transitório reconsulta antes de repetir — retry
  nunca duplica PR.
- ``comment_once``: marker HTML embutido; check+POST serializados
  por lock (thread + arquivo, mesmo host) e duplicatas de corrida
  externa reconciliadas mantendo o comentário mais antigo (extras
  apagados); erro transitório/ambíguo no POST reconsulta o marker
  antes de repetir. ``delete_comment`` apaga todo comentário do
  marker sob o mesmo lock (comentário obsoleto de base movida não
  fica no PR), reconsultando até o marker sumir ou fail-closed.
- ``checks``: check-runs paginados no SHA exato, conclusão mais
  recente por nome (rerun manda); rodando vira o status
  (``queued``/``in_progress``), nunca verde presumido. Legacy commit
  statuses fora, como em ``evidence.py``.

Retry: GET e efeitos idempotentes repetem em 429/5xx/transporte com
backoff (``Retry-After`` respeitado com teto), sempre reconsultando
o efeito antes de repetir POST — inclusive quando o POST levanta
exceção de transporte (efeito ambíguo: pode ter pousado). 4xx não
transitório falha fechado. Exceções nunca encadeiam a causa original
(``from None``) nem carregam mensagem do transporte: a causa pode
conter header/credencial e vazaria em traceback/log.

Sem merge: este cliente não expõe merge/aprovação — o fim da missão
segue ``READY_TO_MERGE`` com autorização humana até o App (#5).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .evidence import EvidenceError, normalize_issue_comment

API_HOST = "api.github.com"
API_BASE = f"https://{API_HOST}"
CONNECTOR = "custom.github-api"

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_MISSION_BRANCH = re.compile(r"mission/[A-Za-z0-9][A-Za-z0-9._-]*")
_MARKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]*")
_RETRYABLE = frozenset({408, 429, 500, 502, 503, 504})
# Redação genérica de credencial em mensagem/stderr ecoados: não
# basta conhecer o formato do token do GitHub. Authorization de
# qualquer esquema, header-like (nome hifenizado ou sensível),
# userinfo de URL e parâmetro sensível de query/fragmento/form
# são redigidos por construção — valor desconhecido não atravessa
# só porque não casa um prefixo conhecido.
_SENSITIVE_NAME = (
    r"(?:[A-Za-z0-9]+[-_])*(?:authorization|auth|cookie|"
    r"credentials?|passwd|password|pwd|response|secret|session|"
    r"signature|token|api[-_]?key|access[-_]?key|private[-_]?key)"
    r"(?:[-_][A-Za-z0-9]+)*"
    r"|[A-Za-z0-9]*(?:Token|Secret|Password|Cookie|Credential|"
    r"ApiKey|APIKey|Auth)(?:[A-Z][A-Za-z0-9]*)?")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?"
    r"(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    re.IGNORECASE | re.DOTALL)
_URL_USERINFO = re.compile(
    r"(?P<prefix>(?:[A-Za-z][A-Za-z0-9+.-]*:)?//"
    r"|%3A%2F%2F|%2F%2F)"
    r"[^\s/'\"<>]+(?:@|%40)",
    re.IGNORECASE)
_BARE_USERINFO = re.compile(
    r"(?<![A-Za-z0-9_.-])[^\s/@:]+:[^\s/@]+@"
    r"(?=[A-Za-z0-9.-]+(?:[/:]|\s|$))")
_QUERY_SECRET = re.compile(
    r"(?P<prefix>(?:[?&#;]|%3F|%26|%23|%3B)"
    r"(?:[A-Za-z0-9_.-]*[-_.])?"
    r"(?:" + _SENSITIVE_NAME + r"|key|sig|code)"
    r"(?:[-_.][A-Za-z0-9_.-]*)?(?:=|%3D))"
    r"(?:(?!(?:%26|%3B|%23))[^\s&;#'\"<>\\\]}])+",
    re.IGNORECASE)
# Authorization/Cookie: valor pode ter espaços (Digest, AWS SigV4,
# cookie com vários pares) — sem aspas, redige até o fim da linha.
_AUTH_HEADER = re.compile(
    r"(?P<prefix>(?<![A-Za-z0-9_-])[\"']?"
    r"(?:proxy[-_])?(?:authorization|cookie|set[-_]cookie)"
    r"[\"']?\s*[:=]\s*)"
    r"(?:(?P<quote>[\"'])(?:\\.|(?!(?P=quote)).)*?(?:(?P=quote)|$)"
    r"|[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*)",
    re.IGNORECASE)
# Header-like: nome hifenizado ou sensível com ':' — valor sem
# aspas vai até o fim da linha (esquema + credencial não vaza a
# segunda metade); com aspas (JSON/dict), só dentro das aspas.
_HEADER_LIKE = re.compile(
    r"(?P<prefix>(?<![A-Za-z0-9_-])[\"']?"
    r"(?:[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z][A-Za-z0-9]*)+|"
    + _SENSITIVE_NAME + r")"
    r"[\"']?\s*:\s*)"
    r"(?:(?P<quote>[\"'])(?:\\.|(?!(?P=quote)).)*?(?:(?P=quote)|$)"
    r"|[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*)",
    re.IGNORECASE)
# Atribuição sensível (form/env/JSON sem aspas): valor é um token
# até o delimitador — parâmetro vizinho não sensível sobrevive.
_SENSITIVE_ASSIGN = re.compile(
    r"(?P<prefix>(?<![A-Za-z0-9_-])[\"']?(?:"
    + _SENSITIVE_NAME + r")[\"']?\s*=\s*)"
    r"(?:(?P<quote>[\"'])(?:\\.|(?!(?P=quote)).)*?(?:(?P=quote)|$)"
    r"|[^\s&;#,\"'<>\\\]}]+)",
    re.IGNORECASE)
_SECRET = re.compile(
    r"(?:hsurr:\S+|gh[pousr]_[A-Za-z0-9_]+|"
    r"github_pat_[A-Za-z0-9_]+|"
    r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
_AUTH_SCHEME = re.compile(
    r"\b(?P<scheme>Basic|Bearer|Token|NTLM|Negotiate|HOBA|Mutual|"
    r"VAPID)\s+(?:[\"'][^\"'\s]+[\"']|\S+)"
    r"|\b(?P<multi>Digest|AWS4-HMAC-SHA256)\s+[^\r\n]*",
    re.IGNORECASE)


_REDACTED = "\x00redacted\x00"


def _redact(text: str) -> str:
    text = text.replace("\x00", "\ufffd")
    text = _PRIVATE_KEY.sub(_REDACTED, text)
    text = _URL_USERINFO.sub(r"\g<prefix>" + _REDACTED + "@", text)
    text = _BARE_USERINFO.sub(_REDACTED + "@", text)
    text = _QUERY_SECRET.sub(r"\g<prefix>" + _REDACTED, text)
    text = _AUTH_HEADER.sub(
        lambda m: m.group("prefix")
        + (f"{m.group('quote')}{_REDACTED}{m.group('quote')}"
           if m.group("quote") else _REDACTED), text)
    text = _HEADER_LIKE.sub(
        lambda m: m.group("prefix")
        + (f"{m.group('quote')}{_REDACTED}{m.group('quote')}"
           if m.group("quote") else _REDACTED), text)
    text = _SENSITIVE_ASSIGN.sub(
        lambda m: m.group("prefix")
        + (f"{m.group('quote')}{_REDACTED}{m.group('quote')}"
           if m.group("quote") else _REDACTED), text)
    text = _AUTH_SCHEME.sub(
        lambda m: f"{m.group('scheme') or m.group('multi')} "
                  + _REDACTED, text)
    return _SECRET.sub(_REDACTED, text).replace(
        _REDACTED, "[redacted]")

# transport(method, path, body) -> (status, payload, headers)
Transport = Callable[[str, str, dict[str, Any] | None],
                     tuple[int, Any, dict[str, str]]]
# pusher(repo, branch, head_sha, expected_remote_sha|None) -> None
Pusher = Callable[[str, str, str, str | None], None]


def _run_is_newer(stamp: str, rid: int, cur_stamp: str,
                  cur_rid: int) -> bool:
    """Rerun queued (sem timestamps, id maior) é o mais novo.

    Ambos com timestamp: timestamp manda, id desempata. Um lado
    sem timestamp (queued/requested): id maior é a execução nova,
    sucesso antigo não a esconde nem ela apaga sucesso mais novo.
    """
    if stamp and cur_stamp:
        return (stamp, rid) > (cur_stamp, cur_rid)
    return rid > cur_rid


class GitHubError(RuntimeError):
    """GitHub fora do contrato; mensagem sem credencial/header."""


def _surrogate_transport(method: str, path: str,
                         body: dict[str, Any] | None):
    """Transporte real via cofre (surrogate; token nunca exposto)."""
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    try:
        from dynamic_credentials import (add_surrogate_to_request,
                                         read_json_response)
    except ImportError:
        raise GitHubError(
            "cofre dynamic_credentials indisponível") from None

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):  # noqa: ANN002
            raise GitHubError("redirect recusado no cliente GitHub")

    url = API_BASE + path
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    request.add_header("User-Agent", "ai-orchestrator")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        add_surrogate_to_request(request, CONNECTOR,
                                 allowed_hosts=[API_HOST])
    except Exception as exc:  # cofre fora: sem detalhe de credencial
        raise GitHubError(
            f"surrogate do cofre indisponível: {type(exc).__name__}"
        ) from None
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=60) as response:
            payload = (read_json_response(response)
                       if response.length != 0 else None)
            return (response.status, payload,
                    dict(response.headers.items()))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode(errors="replace"))
        except Exception:
            payload = None
        return exc.code, payload, dict(exc.headers.items())
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Só o tipo, sem encadear: mensagem/causa podem carregar
        # URL/header/credencial e vazariam no traceback.
        raise GitHubError(
            f"transporte GitHub falhou: {type(exc).__name__}") from None


def _remote_repo(url: str) -> str | None:
    """``owner/repo`` de uma URL git do GitHub; None se não casa."""
    match = re.fullmatch(
        r"(?:git@github\.com:|ssh://git@github\.com(?::443)?/|"
        r"https://github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?",
        url.strip())
    return match.group(1) if match else None


class GitHubRealClient:
    """``GitHubClient`` da espinha sobre a API real, sem merge."""

    def __init__(self, repo_path: Path | str = ".", *,
                 transport: Transport = _surrogate_transport,
                 pusher: Pusher | None = None,
                 sleeper: Callable[[float], None] = time.sleep,
                 max_attempts: int = 3) -> None:
        if isinstance(max_attempts, bool) or not 1 <= max_attempts <= 5:
            raise GitHubError("max_attempts fora de 1..5")
        self.repo_path = Path(repo_path)
        self._transport = transport
        self._pusher = pusher or self._git_push
        self._sleeper = sleeper
        self.max_attempts = max_attempts

    # -- transporte com retry ----------------------------------------

    @staticmethod
    def _check_repo(repo: str) -> str:
        if not isinstance(repo, str) or not _REPO.fullmatch(repo):
            raise GitHubError(f"repo inválido: {repo!r}")
        return repo

    @staticmethod
    def _message(payload: Any) -> str:
        if isinstance(payload, dict) and isinstance(
                payload.get("message"), str):
            return _redact(payload["message"])[:200]
        return "sem mensagem"

    def _delay(self, attempt: int, headers: dict[str, str]) -> float:
        for key, value in (headers or {}).items():
            if key.lower() == "retry-after":
                try:
                    return max(0.0, min(float(value), 60.0))
                except (TypeError, ValueError):
                    break
        return min(2.0 ** attempt, 30.0)

    def _request(self, method: str, path: str,
                 body: dict[str, Any] | None = None,
                 *, retry: bool = True) -> tuple[int, Any]:
        """Uma chamada; retry só onde repetir é seguro (GET).

        POST idempotente é repetido pelo chamador, que reconsulta o
        efeito antes — repetir POST às cegas duplicaria PR/comentário
        se o primeiro tivesse pousado e a resposta se perdido.
        """
        attempts = self.max_attempts if retry else 1
        for attempt in range(attempts):
            try:
                status, payload, headers = self._transport(
                    method, path, body)
            except GitHubError as exc:
                # Nunca re-levantar a exceção do transporte nem
                # encadeá-la: mensagem/causa podem carregar
                # header/credencial. Só o tipo atravessa.
                if attempt + 1 < attempts:
                    self._sleeper(self._delay(attempt, {}))
                    continue
                raise GitHubError(
                    "transporte GitHub falhou: "
                    f"{type(exc).__name__}") from None
            if status in _RETRYABLE and attempt + 1 < attempts:
                self._sleeper(self._delay(attempt, headers))
                continue
            return status, payload
        raise GitHubError("GitHub inacessível")  # pragma: no cover

    def _get(self, path: str) -> tuple[int, Any]:
        return self._request("GET", path)

    def _expect(self, status: int, payload: Any, wanted: int,
                what: str) -> Any:
        if status != wanted:
            raise GitHubError(
                f"{what}: GitHub HTTP {status} ({self._message(payload)})")
        return payload

    # -- issue ---------------------------------------------------------

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        self._check_repo(repo)
        if isinstance(number, bool) or not isinstance(number, int) \
                or number < 1:
            raise GitHubError(f"número de issue inválido: {number!r}")
        status, payload = self._get(f"/repos/{repo}/issues/{number}")
        self._expect(status, payload, 200, f"issue {repo}#{number}")
        if not isinstance(payload, dict) or "pull_request" in payload:
            raise GitHubError(f"{repo}#{number} não é issue (é PR?)")
        return {"number": payload.get("number", number),
                "state": payload.get("state"),
                "title": payload.get("title", ""),
                "body": payload.get("body") or "",
                "html_url": payload.get("html_url")}

    # -- branch/push ---------------------------------------------------

    def _remote_branch_sha(self, repo: str, branch: str) -> str | None:
        quoted = urllib.parse.quote(branch, safe="")
        status, payload = self._get(
            f"/repos/{repo}/git/ref/heads/{quoted}")
        if status == 404:
            return None
        self._expect(status, payload, 200, f"branch {branch}")
        sha = ((payload or {}).get("object") or {}).get("sha")
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise GitHubError(f"branch {branch}: SHA remoto inválido")
        return sha

    def branch_sha(self, repo: str, branch: str) -> str:
        """SHA remoto atual da branch (#33: base fixada da missão)."""
        self._check_repo(repo)
        if not isinstance(branch, str) or not branch.strip() \
                or branch.startswith("-") or ".." in branch:
            raise GitHubError(f"branch inválida: {branch!r}")
        sha = self._remote_branch_sha(repo, branch)
        if sha is None:
            raise GitHubError(f"branch {branch} inexistente no remoto")
        return sha

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                ["git", "-C", str(self.repo_path), *args],
                capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            # TimeoutExpired carrega cmd/stdout/stderr parciais, que
            # podem citar URL/credencial: nunca atravessa nem encadeia.
            # Só a operação (primeiro arg, vocabulário nosso) e o teto.
            raise GitHubError(
                f"git {args[0] if args else '?'} timeout após 120s"
            ) from None
        except OSError as exc:
            raise GitHubError(
                f"git {args[0] if args else '?'} falhou: "
                f"{type(exc).__name__}") from None

    def _git_push(self, repo: str, branch: str, head_sha: str,
                  expected: str | None) -> None:
        """Push SSH do commit local; recusa repo/commit divergentes."""
        remote = self._git("remote", "get-url", "origin")
        if remote.returncode != 0 or \
                _remote_repo(remote.stdout) != repo:
            raise GitHubError(
                f"origin de {self.repo_path} não é {repo}; push recusado")
        exists = self._git("cat-file", "-e", f"{head_sha}^{{commit}}")
        if exists.returncode != 0:
            raise GitHubError(
                f"commit {head_sha} não existe no checkout local; "
                "push impossível (fail-closed, sem PR de SHA fantasma)")
        args = ["push", "origin", f"{head_sha}:refs/heads/{branch}"]
        if expected is not None:
            args.insert(1, f"--force-with-lease=refs/heads/{branch}:{expected}")
        proc = self._git(*args)
        if proc.returncode != 0:
            # stderr do git pode citar URL; só a última linha, truncada.
            tail = (proc.stderr or proc.stdout).strip().splitlines()
            raise GitHubError(
                "push {} falhou: {}".format(
                    branch,
                    _redact(tail[-1] if tail else "")[:200]))

    def ensure_branch(self, repo: str, branch: str,
                      head_sha: str | None = None) -> str:
        self._check_repo(repo)
        if not isinstance(branch, str) or \
                not _MISSION_BRANCH.fullmatch(branch):
            raise GitHubError(
                f"branch fora do padrão mission/<task>: {branch!r}")
        if not isinstance(head_sha, str) or not _SHA.fullmatch(head_sha):
            raise GitHubError(
                "ensure_branch real exige head_sha completo do autor")
        for attempt in range(self.max_attempts):
            remote = self._remote_branch_sha(repo, branch)
            if remote == head_sha:
                return branch
            try:
                self._pusher(repo, branch, head_sha, remote)
            except Exception as exc:  # noqa: BLE001 - ver comentário
                # Efeito pode ter pousado e a resposta se perdido:
                # reconsulta antes de repetir ou desistir. A exceção
                # do pusher não atravessa (pode citar URL/credencial).
                if self._remote_branch_sha(repo, branch) == head_sha:
                    return branch
                if attempt + 1 >= self.max_attempts:
                    raise GitHubError(
                        f"push {branch} falhou: "
                        f"{type(exc).__name__}") from None
                self._sleeper(self._delay(attempt, {}))
                continue
            if self._remote_branch_sha(repo, branch) == head_sha:
                return branch
            if attempt + 1 >= self.max_attempts:
                raise GitHubError(
                    f"branch {branch} não confirmou head {head_sha}")
            self._sleeper(self._delay(attempt, {}))
        raise GitHubError(f"branch {branch} não confirmou")  # pragma: no cover

    # -- PR --------------------------------------------------------------

    def _find_pr(self, repo: str, branch: str,
                 base: str) -> dict[str, Any] | None:
        owner = repo.split("/", 1)[0]
        query = urllib.parse.urlencode(
            {"head": f"{owner}:{branch}", "base": base, "state": "open",
             "per_page": 10})
        status, payload = self._get(f"/repos/{repo}/pulls?{query}")
        self._expect(status, payload, 200, "consultar PRs")
        if not isinstance(payload, list):
            raise GitHubError("resposta inesperada ao consultar PRs")
        for pr in payload:
            if isinstance(pr, dict) and \
                    (pr.get("head") or {}).get("ref") == branch and \
                    (pr.get("base") or {}).get("ref") == base:
                return self._pr_dict(pr, branch, base)
        return None

    @staticmethod
    def _pr_dict(pr: dict[str, Any], branch: str,
                 base: str) -> dict[str, Any]:
        number = pr.get("number")
        if isinstance(number, bool) or not isinstance(number, int):
            raise GitHubError("PR sem número válido na resposta")
        return {"number": number, "branch": branch, "base": base,
                "state": pr.get("state", "open"),
                "html_url": pr.get("html_url"),
                "head_sha": (pr.get("head") or {}).get("sha"),
                # REV-003: SHA da base capturado pelo GitHub no PR;
                # missão confere contra a base fixada (TOCTOU entre
                # conferir a branch e abrir o PR não fecha gate).
                "base_sha": (pr.get("base") or {}).get("sha")}

    def ensure_pr(self, repo: str, branch: str, base: str,
                  title: str, body: str) -> dict[str, Any]:
        self._check_repo(repo)
        if not _MISSION_BRANCH.fullmatch(branch or ""):
            raise GitHubError(
                f"PR só de branch mission/<task>: {branch!r}")
        if not base or "/" in base or branch == base:
            raise GitHubError(f"base inválida: {base!r}")
        last_status, last_payload = 0, None
        last_transport: str | None = None
        for attempt in range(self.max_attempts):
            existing = self._find_pr(repo, branch, base)
            if existing is not None:
                return existing
            try:
                status, payload = self._request(
                    "POST", f"/repos/{repo}/pulls",
                    {"title": title, "body": body, "head": branch,
                     "base": base}, retry=False)
            except GitHubError as exc:
                # POST ambíguo: exceção de transporte não diz se o
                # PR pousou. Reconsulta antes de repetir/desistir —
                # repetir às cegas duplicaria, desistir perderia.
                last_transport = type(exc).__name__
                existing = self._find_pr(repo, branch, base)
                if existing is not None:
                    return existing
                if attempt + 1 < self.max_attempts:
                    self._sleeper(self._delay(attempt, {}))
                    continue
                break
            if status == 201 and isinstance(payload, dict):
                return self._pr_dict(payload, branch, base)
            last_status, last_payload = status, payload
            # 422 = corrida (PR já existe) ou sem commits; transitório
            # pode ter criado. Nos dois casos reconsulta no próximo
            # giro antes de repetir o POST.
            if status not in _RETRYABLE and status != 422:
                break
            if attempt + 1 < self.max_attempts:
                self._sleeper(self._delay(attempt, {}))
        existing = self._find_pr(repo, branch, base)
        if existing is not None:
            return existing
        if last_status == 0 and last_transport is not None:
            raise GitHubError(
                f"abrir PR {branch}->{base}: transporte falhou "
                f"({last_transport}) sem efeito confirmado") from None
        raise GitHubError(
            f"abrir PR {branch}->{base}: GitHub HTTP {last_status} "
            f"({self._message(last_payload)})")

    # -- comentários -----------------------------------------------------

    @staticmethod
    def _marker_text(marker: str) -> str:
        if not isinstance(marker, str) or not _MARKER.fullmatch(marker):
            raise GitHubError(f"marker inválido: {marker!r}")
        return f"<!-- ai-orchestrator:{marker} -->"

    # Lock por (repo, número, marker): thread + arquivo (mesmo
    # host). Sem ele, dois chamadores concorrentes veem "sem
    # marker" e postam duplicado — check-then-post não é atômico
    # na API. Corrida de outro host não tem CAS no GitHub: a
    # reconciliação pós-POST apaga duplicatas mantendo a mais
    # antiga.
    _comment_locks: dict[str, threading.Lock] = {}
    _comment_locks_guard = threading.Lock()

    @classmethod
    @contextlib.contextmanager
    def _comment_lock(cls, repo: str, number: int, marker: str):
        key = hashlib.sha256(
            f"{repo}#{number}:{marker}".encode()).hexdigest()
        with cls._comment_locks_guard:
            lock = cls._comment_locks.setdefault(key, threading.Lock())
        with lock:
            handle = None
            try:
                try:
                    import fcntl
                except ImportError:  # pragma: no cover - não-POSIX
                    fcntl = None
                if fcntl is not None:
                    directory = Path(tempfile.gettempdir()) / \
                        "ai-orchestrator-comment-locks"
                    directory.mkdir(parents=True, exist_ok=True)
                    handle = open(directory / f"{key}.lock", "a+")
                    fcntl.flock(handle, fcntl.LOCK_EX)
                yield
            except OSError as exc:
                raise GitHubError(
                    "lock de comentário indisponível: "
                    f"{type(exc).__name__}") from None
            finally:
                if handle is not None:
                    handle.close()  # fechar libera o flock

    def _find_marker_ids(self, repo: str, number: int,
                         marker: str) -> list[int]:
        needle = self._marker_text(marker)
        found: list[int] = []
        for page in range(1, 101):
            status, payload = self._get(
                f"/repos/{repo}/issues/{number}/comments"
                f"?per_page=100&page={page}")
            self._expect(status, payload, 200, "consultar comentários")
            if not isinstance(payload, list):
                raise GitHubError("resposta inesperada nos comentários")
            for comment in payload:
                if isinstance(comment, dict) and \
                        needle in (comment.get("body") or ""):
                    cid = comment.get("id")
                    if isinstance(cid, bool) or \
                            not isinstance(cid, int) or cid < 1:
                        raise GitHubError(
                            "comentário com marker sem id válido; "
                            "fail-closed")
                    found.append(cid)
            if len(payload) < 100:
                return sorted(found)
        raise GitHubError("comentários excedem 100 páginas; fail-closed")

    def _reconcile_marker(self, repo: str, number: int,
                          marker: str) -> list[int]:
        """Mantém o comentário mais antigo do marker; apaga extras."""
        ids = self._find_marker_ids(repo, number, marker)
        for extra in ids[1:]:
            status, payload = self._request(
                "DELETE", f"/repos/{repo}/issues/comments/{extra}")
            if status not in (204, 404):
                raise GitHubError(
                    f"apagar comentário duplicado {extra}: GitHub "
                    f"HTTP {status} ({self._message(payload)})")
        return ids[:1]

    def comment_once(self, repo: str, number: int, marker: str,
                     body: str) -> bool:
        self._check_repo(repo)
        needle = self._marker_text(marker)
        with self._comment_lock(repo, number, marker):
            last_status, last_payload = 0, None
            last_transport: str | None = None
            for attempt in range(self.max_attempts):
                if self._reconcile_marker(repo, number, marker):
                    return False
                try:
                    status, payload = self._request(
                        "POST",
                        f"/repos/{repo}/issues/{number}/comments",
                        {"body": f"{needle}\n{body}"}, retry=False)
                except GitHubError as exc:
                    # POST ambíguo: pode ter pousado. Reconsulta o
                    # marker antes de repetir ou desistir.
                    last_transport = type(exc).__name__
                    if self._reconcile_marker(repo, number, marker):
                        return False
                    if attempt + 1 < self.max_attempts:
                        self._sleeper(self._delay(attempt, {}))
                        continue
                    break
                if status == 201:
                    own = payload.get("id") \
                        if isinstance(payload, dict) else None
                    kept = self._reconcile_marker(repo, number, marker)
                    # Se corrida externa postou antes, o nosso é o
                    # duplicado apagado: não fomos nós.
                    return not kept or not isinstance(own, int) \
                        or own == kept[0]
                last_status, last_payload = status, payload
                if status not in _RETRYABLE:
                    break
                if attempt + 1 < self.max_attempts:
                    self._sleeper(self._delay(attempt, {}))
            if self._reconcile_marker(repo, number, marker):
                return False
            if last_status == 0 and last_transport is not None:
                raise GitHubError(
                    f"comentar {repo}#{number}: transporte falhou "
                    f"({last_transport}) sem efeito confirmado"
                ) from None
            raise GitHubError(
                f"comentar {repo}#{number}: GitHub HTTP {last_status} "
                f"({self._message(last_payload)})")

    def delete_comment(self, repo: str, number: int,
                       marker: str) -> bool:
        """Apaga todo comentário do marker (obsoleto); True se havia.

        Mesmo lock do comment_once: apagar não corre com postar o
        mesmo marker neste host. Reconsulta após apagar — duplicata
        de corrida externa que pousa no meio também sai; se o
        marker insiste além das tentativas, fail-closed.
        """
        self._check_repo(repo)
        self._marker_text(marker)  # valida o marker
        deleted = False
        with self._comment_lock(repo, number, marker):
            for _ in range(self.max_attempts):
                ids = self._find_marker_ids(repo, number, marker)
                if not ids:
                    return deleted
                for cid in ids:
                    status, payload = self._request(
                        "DELETE",
                        f"/repos/{repo}/issues/comments/{cid}")
                    if status not in (204, 404):
                        raise GitHubError(
                            f"apagar comentário {cid}: GitHub HTTP "
                            f"{status} ({self._message(payload)})")
                    deleted = True
            if self._find_marker_ids(repo, number, marker):
                raise GitHubError(
                    f"comentário {marker} persiste após apagar; "
                    "fail-closed")
            return deleted

    # -- checks ------------------------------------------------------------

    def checks(self, repo: str, head_sha: str) -> dict[str, str]:
        self._check_repo(repo)
        if not isinstance(head_sha, str) or not _SHA.fullmatch(head_sha):
            raise GitHubError(f"head_sha inválido p/ checks: {head_sha!r}")
        latest: dict[str, tuple[tuple[str, int], str]] = {}
        seen = 0
        for page in range(1, 101):
            status, payload = self._get(
                f"/repos/{repo}/commits/{head_sha}/check-runs"
                f"?per_page=100&page={page}")
            self._expect(status, payload, 200, "consultar check-runs")
            runs = (payload or {}).get("check_runs") \
                if isinstance(payload, dict) else None
            if not isinstance(runs, list):
                raise GitHubError("resposta inesperada nos check-runs")
            for run in runs:
                if not isinstance(run, dict) or not run.get("name"):
                    continue
                # Conclusão manda; sem conclusão é o status de
                # execução — nunca "success" presumido.
                value = run.get("conclusion") or run.get("status") \
                    or "pending"
                stamp = run.get("completed_at") or run.get("started_at") \
                    or ""
                stamp = stamp if isinstance(stamp, str) else ""
                rid = run.get("id") if isinstance(run.get("id"), int) \
                    and not isinstance(run.get("id"), bool) else 0
                # REV-003: rerun novo queued não tem started/completed
                # (stamp vazio) mas tem id maior — sucesso antigo não
                # pode escondê-lo. Sem stamp + id maior = mais novo;
                # com stamp, timestamp manda (id desempata).
                cur = latest.get(run["name"])
                if cur is None or _run_is_newer(
                        stamp, rid, cur[0][0], cur[0][1]):
                    latest[run["name"]] = ((stamp, rid), str(value))
            seen += len(runs)
            total = payload.get("total_count")
            if len(runs) < 100 or (isinstance(total, int)
                                   and seen >= total):
                break
        else:
            raise GitHubError(
                f"check-runs de {head_sha} excedem 100 páginas")
        return {name: value for name, (_, value) in latest.items()}

    # -- evidência (#30: mesmo contrato do evidence.py, via surrogate)

    def resolve_commit(self, repo: str, sha: str) -> str | None:
        self._check_repo(repo)
        if not isinstance(sha, str) or not re.fullmatch(
                r"[0-9a-f]{7,40}", sha):
            return None
        status, payload = self._get(f"/repos/{repo}/commits/{sha}")
        if status == 404:
            return None
        self._expect(status, payload, 200, f"commit {sha}")
        resolved = (payload or {}).get("sha") \
            if isinstance(payload, dict) else None
        if not isinstance(resolved, str) or not _SHA.fullmatch(resolved):
            raise GitHubError(f"commit {sha}: SHA resolvido inválido")
        return resolved

    def is_ancestor(self, repo: str, ancestor: str,
                    descendant: str) -> bool:
        self._check_repo(repo)
        for sha in (ancestor, descendant):
            if not isinstance(sha, str) or not _SHA.fullmatch(sha):
                raise GitHubError(f"SHA inválido p/ compare: {sha!r}")
        if ancestor == descendant:
            return True
        status, payload = self._get(
            f"/repos/{repo}/compare/{ancestor}...{descendant}")
        if status == 404:
            return False
        self._expect(status, payload, 200, "compare de ancestralidade")
        return isinstance(payload, dict) and payload.get("status") in (
            "ahead", "identical")

    def issue_exists(self, repo: str, number: int) -> bool:
        self._check_repo(repo)
        if isinstance(number, bool) or not isinstance(number, int) \
                or number < 1:
            return False
        status, payload = self._get(f"/repos/{repo}/issues/{number}")
        if status == 404:
            return False
        self._expect(status, payload, 200, f"issue {repo}#{number}")
        return isinstance(payload, dict) and "pull_request" not in payload

    def round_cap_exception_comment(
            self, repo: str,
            comment_id: int) -> dict[str, Any] | None:
        """Comentário de evidência da exceção de teto (REV-008),
        normalizado como em ``evidence.py``; None se inexistente."""
        self._check_repo(repo)
        if not isinstance(comment_id, int) \
                or isinstance(comment_id, bool) or comment_id <= 0:
            return None
        status, payload = self._get(
            f"/repos/{repo}/issues/comments/{comment_id}")
        if status == 404:
            return None
        self._expect(status, payload, 200,
                     f"comentário {comment_id}")
        try:
            return normalize_issue_comment(payload, repo)
        except EvidenceError as exc:
            raise GitHubError(str(exc)) from None

    def changed_paths(self, repo: str, pr_number: int) -> list[str]:
        self._check_repo(repo)
        if isinstance(pr_number, bool) or not isinstance(pr_number, int) \
                or pr_number < 1:
            raise GitHubError(f"pr_number inválido: {pr_number!r}")
        paths: list[str] = []
        for page in range(1, 101):
            status, payload = self._get(
                f"/repos/{repo}/pulls/{pr_number}/files"
                f"?per_page=100&page={page}")
            self._expect(status, payload, 200,
                         f"arquivos do PR {repo}#{pr_number}")
            if not isinstance(payload, list):
                raise GitHubError("resposta inesperada nos arquivos do PR")
            for entry in payload:
                name = entry.get("filename") \
                    if isinstance(entry, dict) else None
                paths.append(name if isinstance(name, str)
                             else "__path_invalido__")
            if len(payload) < 100:
                return paths
        raise GitHubError(
            f"arquivos do PR {repo}#{pr_number} excedem 100 páginas")
