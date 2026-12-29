"""Verificação de evidência do review (issue #15, fatia 1).

O validador (``orchestrator.review``) confere forma; este módulo
confere existência contra uma fonte externa injetável:

- ``FIXED_IN_PR``: o commit existe, é ancestral do head real e os
  checks exigidos estão verdes nele (CI depois da correção). Em
  push multi-commit o Actions roda no head, então ``commit_sha``
  deve apontar um commit com check-runs próprios (normalmente o
  head ou o commit da correção empurrado sozinho); commit
  intermediário sem checks bloqueia, fail-closed. Só check-runs
  contam — legacy commit statuses não são consultados;
- ``DEFERRED_TO_ISSUE``: a issue existe (e é issue, não PR);
- ``docs_sync=SYNCED``: conferido contra o diff — diff com código/
  configuração sem nenhum arquivo de documentação bloqueia;
- CI verde: checks exigidos (configuráveis, vindos do perfil) com
  conclusão ``success`` no SHA exato, não um booleano declarado.

**Isto não é proveniência.** Quem tem push ainda pode forjar o
veredito/famílias no ``review.json`` e o avaliador ainda roda do
head do PR; attestation assinada e verificador independente do PR
são as fatias seguintes da #15 e exigem o GitHub App (#5) — ver
ADR 0002. Aqui só se elimina a mentira barata (SHA/issue
inexistentes, docs stale declarados sincronizados, CI de outro
SHA/check), sempre fail-closed: verificador indisponível ou erro de
consulta bloqueia, nunca libera.
"""

from __future__ import annotations

import json
import posixpath
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Protocol

# Diff com estes caminhos exige documentação no mesmo diff para
# docs_sync=SYNCED ser verdade. Só testes/docs não disparam.
_CODE_PREFIXES = ("orchestrator/", "scripts/", ".github/workflows/")
_CODE_FILES = frozenset({"orchestrator.yml"})
_DOC_FILES = frozenset({"README.md", "AGENTS.md"})
_DOC_PREFIXES = ("docs/",)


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


class EvidenceError(RuntimeError):
    """Consulta de evidência falhou; o gate bloqueia (fail-closed)."""


class EvidenceVerifier(Protocol):
    """Fonte externa de verdade, injetável (fake em teste)."""

    def resolve_commit(self, sha: str) -> str | None:
        """SHA completo se o commit existe; None se não existe."""
        ...

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        ...

    def issue_exists(self, number: int) -> bool:
        ...

    def check_conclusions(self, sha: str) -> dict[str, str | None]:
        """Nome do check -> conclusão mais recente (None = rodando)."""
        ...


def normalize_repo_path(path: str) -> str | None:
    """Normaliza caminho relativo do repo; None se escapa/inválido.

    ``custom/../custom/r.json`` vira ``custom/r.json`` (a borda
    fail-closed registrada na rodada 3 do PR #12); absoluto, vazio ou
    com ``..`` escapando da raiz retorna None.
    """
    if not isinstance(path, str) or not path.strip():
        return None
    # Sem strip: espaço literal na ponta é parte do nome do arquivo
    # (path NUL); " .orchestrator/review.json" não é o review.
    normalized = posixpath.normpath(path.replace("\\", "/"))
    if (
        normalized in (".", "..")
        or normalized.startswith("../")
        or normalized.startswith("/")
    ):
        return None
    return normalized


def parse_nul_paths(data: bytes) -> list[str]:
    """Paths separados por NUL (``git diff --name-only -z``).

    Vírgula/espaço em nome de arquivo não quebra o parsing; entrada
    inválida (não-UTF8, caminho escapando) vira marcador que nunca
    casa com o esperado — fail-closed sem exceção.
    """
    paths: list[str] = []
    for raw in data.split(b"\x00"):
        if not raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            paths.append("__path_invalido__")
            continue
        paths.append(normalize_repo_path(text) or "__path_invalido__")
    return paths


def docs_sync_reasons(review: Any, changed_paths: list[str] | None) -> list[str]:
    """Confere docs_sync contra o diff real, não a autodeclaração."""
    if not isinstance(review, dict) or review.get("docs_sync") != "SYNCED":
        return []  # STALE/ausente já bloqueia no gate de forma
    if changed_paths is None:
        return [
            "docs_sync=SYNCED sem diff informado para conferir "
            "(--changed-paths-file); autodeclaração não basta"
        ]
    changed = [normalize_repo_path(p) or "__path_invalido__"
               for p in changed_paths]
    code = [
        p for p in changed
        if p in _CODE_FILES or p.startswith(_CODE_PREFIXES)
    ]
    if not code:
        return []
    docs = [p for p in changed if p in _DOC_FILES or p.startswith(_DOC_PREFIXES)]
    if docs:
        return []
    return [
        "docs_sync declarado SYNCED, mas o diff altera código/config "
        f"({', '.join(sorted(code))}) sem nenhum arquivo de "
        "documentação (README.md, AGENTS.md, docs/)"
    ]


def checks_reasons(
    verifier: EvidenceVerifier, sha: str, required_checks: list[str],
    *, label: str,
) -> list[str]:
    """Checks exigidos verdes no SHA exato; ausência/erro bloqueia."""
    if not required_checks:
        return [f"{label}: nenhum check exigido configurado; CI não confirmado"]
    try:
        conclusions = verifier.check_conclusions(sha)
    except EvidenceError as exc:
        return [f"{label}: consulta de checks falhou ({exc}); fail-closed"]
    reasons: list[str] = []
    for name in required_checks:
        if name not in conclusions:
            reasons.append(f"{label}: check exigido {name!r} ausente no SHA {sha}")
        elif conclusions[name] != "success":
            reasons.append(
                f"{label}: check {name!r} não verde no SHA {sha} "
                f"(conclusão: {conclusions[name]!r})"
            )
    return reasons


def evidence_reasons(
    review: Any,
    verifier: EvidenceVerifier,
    *,
    head_sha: str,
    required_checks: list[str],
) -> list[str]:
    """Existência real das dispositions FIXED_IN_PR/DEFERRED_TO_ISSUE."""
    if not isinstance(review, dict) or not isinstance(review.get("items"), list):
        return []  # schema inválido já bloqueia no gate de forma
    reasons: list[str] = []
    for item in review["items"]:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id", "?")
        disposition = item.get("disposition")
        try:
            if disposition == "FIXED_IN_PR":
                sha = item.get("commit_sha")
                resolved = verifier.resolve_commit(sha) if isinstance(sha, str) else None
                if resolved is None:
                    reasons.append(
                        f"{item_id}: FIXED_IN_PR com commit inexistente ({sha!r})"
                    )
                    continue
                if not verifier.is_ancestor(resolved, head_sha):
                    reasons.append(
                        f"{item_id}: commit {resolved} não é ancestral do "
                        f"head {head_sha}; correção não está neste PR"
                    )
                    continue
                reasons.extend(checks_reasons(
                    verifier, resolved, required_checks,
                    label=f"{item_id} (CI após a correção)",
                ))
            elif disposition == "DEFERRED_TO_ISSUE":
                number = item.get("issue_number")
                if not isinstance(number, int) or isinstance(number, bool):
                    continue  # schema já bloqueia
                if not verifier.issue_exists(number):
                    reasons.append(
                        f"{item_id}: DEFERRED_TO_ISSUE para issue "
                        f"inexistente (#{number})"
                    )
        except EvidenceError as exc:
            reasons.append(
                f"{item_id}: verificação de evidência falhou ({exc}); "
                "fail-closed"
            )
    return reasons


class GitHubEvidenceVerifier:
    """Verificador via API REST do GitHub (somente leitura).

    ``opener`` injetável para teste: recebe (url, headers) e devolve
    (status, corpo JSON). Sem token/repo o chamador não deve nem
    construir — e o CLI bloqueia antes (fail-closed).
    """

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        opener: Callable[[str, dict[str, str]], tuple[int, Any]] | None = None,
        api_base: str = "https://api.github.com",
    ) -> None:
        if not repo or "/" not in repo:
            raise EvidenceError(f"repo inválido para verificação: {repo!r}")
        if not token:
            raise EvidenceError("token ausente para verificação de evidência")
        self._repo = repo
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._opener = opener or self._urllib_opener

    def _urllib_opener(self, url: str, headers: dict[str, str]) -> tuple[int, Any]:
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return 404, None
            raise EvidenceError(f"GitHub API HTTP {exc.code} em {url}") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise EvidenceError(f"GitHub API inacessível: {exc}") from exc

    def _get(self, path: str) -> tuple[int, Any]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        return self._opener(f"{self._api_base}/repos/{self._repo}{path}", headers)

    def resolve_commit(self, sha: str) -> str | None:
        # Defense-in-depth: não interpolar entrada não-hex na URL,
        # mesmo que o schema do review já valide o formato.
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{7,40}", sha):
            return None
        status, body = self._get(f"/commits/{sha}")
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict) or not body.get("sha"):
            raise EvidenceError(f"resposta inesperada ao resolver commit {sha!r}")
        return body["sha"]

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        if ancestor == descendant:
            return True
        status, body = self._get(f"/compare/{ancestor}...{descendant}")
        if status == 404:
            return False
        if status != 200 or not isinstance(body, dict):
            raise EvidenceError("resposta inesperada no compare de ancestralidade")
        # ahead: descendant contém ancestor; identical: mesmo commit.
        return body.get("status") in ("ahead", "identical")

    def issue_exists(self, number: int) -> bool:
        status, body = self._get(f"/issues/{number}")
        if status == 404:
            return False
        if status != 200 or not isinstance(body, dict):
            raise EvidenceError(f"resposta inesperada ao consultar issue #{number}")
        # A API de issues também devolve PRs; deferir para um PR não
        # é deferir para uma issue.
        return "pull_request" not in body

    def check_conclusions(self, sha: str) -> dict[str, str | None]:
        # Paginação completa: >100 check-runs não pode truncar o
        # check exigido nem um rerun mais novo. "Mais recente" por
        # timestamp (completed/started), id como desempate. Legacy
        # commit statuses ficam fora (documentado no módulo).
        latest: dict[str, tuple[tuple[str, int], str | None]] = {}
        seen = 0
        for page in range(1, 101):
            status, body = self._get(
                f"/commits/{sha}/check-runs?per_page=100&page={page}")
            if status != 200 or not isinstance(body, dict):
                raise EvidenceError(
                    f"resposta inesperada nos check-runs de {sha}")
            runs = body.get("check_runs", [])
            if not isinstance(runs, list):
                raise EvidenceError(
                    f"resposta inesperada nos check-runs de {sha}")
            for run in runs:
                if not isinstance(run, dict) or not run.get("name"):
                    continue
                stamp = run.get("completed_at") or run.get("started_at") or ""
                stamp = stamp if isinstance(stamp, str) else ""
                rid = run.get("id") if isinstance(run.get("id"), int) \
                    and not isinstance(run.get("id"), bool) else 0
                # REV-003: rerun queued sem timestamps mas id maior
                # é o mais novo; conclusão antiga não o esconde.
                cur = latest.get(run["name"])
                if cur is None or _run_is_newer(
                        stamp, rid, cur[0][0], cur[0][1]):
                    latest[run["name"]] = (
                        (stamp, rid), run.get("conclusion"))
            seen += len(runs)
            total = body.get("total_count")
            if len(runs) < 100 or (isinstance(total, int) and seen >= total):
                break
        else:
            raise EvidenceError(
                f"check-runs de {sha} excedem 100 páginas; fail-closed")
        return {name: conclusion for name, (_, conclusion) in latest.items()}
