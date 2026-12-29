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
- ``comment_once``: marker HTML embutido; pagina comentários e só
  posta se o marker não existe; erro transitório no POST reconsulta
  o marker antes de repetir.
- ``checks``: check-runs paginados no SHA exato, conclusão mais
  recente por nome (rerun manda); rodando vira o status
  (``queued``/``in_progress``), nunca verde presumido. Legacy commit
  statuses fora, como em ``evidence.py``.

Retry: GET e efeitos idempotentes repetem em 429/5xx/transporte com
backoff (``Retry-After`` respeitado com teto), sempre reconsultando
o efeito antes de repetir POST. 4xx não transitório falha fechado.

Sem merge: este cliente não expõe merge/aprovação — o fim da missão
segue ``READY_TO_MERGE`` com autorização humana até o App (#5).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

API_HOST = "api.github.com"
API_BASE = f"https://{API_HOST}"
CONNECTOR = "custom.github-api"

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_MISSION_BRANCH = re.compile(r"mission/[A-Za-z0-9][A-Za-z0-9._-]*")
_MARKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]*")
_RETRYABLE = frozenset({408, 429, 500, 502, 503, 504})

# transport(method, path, body) -> (status, payload, headers)
Transport = Callable[[str, str, dict[str, Any] | None],
                     tuple[int, Any, dict[str, str]]]
# pusher(repo, branch, head_sha, expected_remote_sha|None) -> None
Pusher = Callable[[str, str, str, str | None], None]


class GitHubError(RuntimeError):
    """GitHub fora do contrato; mensagem sem credencial/header."""


def _surrogate_transport(method: str, path: str,
                         body: dict[str, Any] | None):
    """Transporte real via cofre (surrogate; token nunca exposto)."""
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    try:
        from dynamic_credentials import (add_surrogate_to_request,
                                         read_json_response)
    except ImportError as exc:
        raise GitHubError(
            "cofre dynamic_credentials indisponível") from exc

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
        ) from exc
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
        # Só o tipo: a mensagem pode carregar URL/header.
        raise GitHubError(
            f"transporte GitHub falhou: {type(exc).__name__}") from exc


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
            return payload["message"][:200]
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
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                status, payload, headers = self._transport(
                    method, path, body)
            except GitHubError as exc:
                last = exc
                if attempt + 1 < attempts:
                    self._sleeper(self._delay(attempt, {}))
                    continue
                raise
            if status in _RETRYABLE and attempt + 1 < attempts:
                self._sleeper(self._delay(attempt, headers))
                continue
            return status, payload
        raise GitHubError(f"GitHub inacessível: {last}")  # pragma: no cover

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

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.repo_path), *args],
            capture_output=True, text=True, timeout=120)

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
                f"push {branch} falhou: {(tail[-1] if tail else '')[:200]}")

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
            except GitHubError:
                # Efeito pode ter pousado e a resposta se perdido:
                # reconsulta antes de repetir ou desistir.
                if self._remote_branch_sha(repo, branch) == head_sha:
                    return branch
                if attempt + 1 >= self.max_attempts:
                    raise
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
                "head_sha": (pr.get("head") or {}).get("sha")}

    def ensure_pr(self, repo: str, branch: str, base: str,
                  title: str, body: str) -> dict[str, Any]:
        self._check_repo(repo)
        if not _MISSION_BRANCH.fullmatch(branch or ""):
            raise GitHubError(
                f"PR só de branch mission/<task>: {branch!r}")
        if not base or "/" in base or branch == base:
            raise GitHubError(f"base inválida: {base!r}")
        last_status, last_payload = 0, None
        for attempt in range(self.max_attempts):
            existing = self._find_pr(repo, branch, base)
            if existing is not None:
                return existing
            status, payload = self._request(
                "POST", f"/repos/{repo}/pulls",
                {"title": title, "body": body, "head": branch,
                 "base": base}, retry=False)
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
        raise GitHubError(
            f"abrir PR {branch}->{base}: GitHub HTTP {last_status} "
            f"({self._message(last_payload)})")

    # -- comentários -----------------------------------------------------

    @staticmethod
    def _marker_text(marker: str) -> str:
        if not isinstance(marker, str) or not _MARKER.fullmatch(marker):
            raise GitHubError(f"marker inválido: {marker!r}")
        return f"<!-- ai-orchestrator:{marker} -->"

    def _has_marker(self, repo: str, number: int, marker: str) -> bool:
        needle = self._marker_text(marker)
        for page in range(1, 101):
            status, payload = self._get(
                f"/repos/{repo}/issues/{number}/comments"
                f"?per_page=100&page={page}")
            self._expect(status, payload, 200, "consultar comentários")
            if not isinstance(payload, list):
                raise GitHubError("resposta inesperada nos comentários")
            if any(isinstance(c, dict) and needle in (c.get("body") or "")
                   for c in payload):
                return True
            if len(payload) < 100:
                return False
        raise GitHubError("comentários excedem 100 páginas; fail-closed")

    def comment_once(self, repo: str, number: int, marker: str,
                     body: str) -> bool:
        self._check_repo(repo)
        needle = self._marker_text(marker)
        last_status, last_payload = 0, None
        for attempt in range(self.max_attempts):
            if self._has_marker(repo, number, marker):
                return False
            status, payload = self._request(
                "POST", f"/repos/{repo}/issues/{number}/comments",
                {"body": f"{needle}\n{body}"}, retry=False)
            if status == 201:
                return True
            last_status, last_payload = status, payload
            if status not in _RETRYABLE:
                break
            if attempt + 1 < self.max_attempts:
                self._sleeper(self._delay(attempt, {}))
        if self._has_marker(repo, number, marker):
            return False
        raise GitHubError(
            f"comentar {repo}#{number}: GitHub HTTP {last_status} "
            f"({self._message(last_payload)})")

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
                key = (stamp if isinstance(stamp, str) else "",
                       run.get("id") or 0)
                if run["name"] not in latest or \
                        key > latest[run["name"]][0]:
                    latest[run["name"]] = (key, str(value))
            seen += len(runs)
            total = payload.get("total_count")
            if len(runs) < 100 or (isinstance(total, int)
                                   and seen >= total):
                break
        else:
            raise GitHubError(
                f"check-runs de {head_sha} excedem 100 páginas")
        return {name: value for name, (_, value) in latest.items()}
