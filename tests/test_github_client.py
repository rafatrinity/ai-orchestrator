"""Cliente GitHub real com transporte mock (issues #16/#4).

Nenhum teste toca rede/cofre: transporte e pusher são injetados e o
estado "remoto" vive no mock, incluindo corrida (efeito pousa e a
resposta se perde) — retry tem de reconsultar, nunca duplicar.
"""

import subprocess
import tempfile
import threading
import traceback
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from orchestrator.github_client import (GitHubError, GitHubRealClient,
                                        _redact)
from orchestrator.mission import main

ROOT = Path(__file__).resolve().parent.parent
REPO = "rafatrinity/ai-orchestrator"
HEAD = "a" * 40
OLD = "b" * 40


class MockGitHub:
    """API GitHub em memória com falhas roteirizadas por (método, trecho)."""

    def __init__(self):
        self.branches = {}          # branch -> sha
        self.prs = []               # dicts estilo API
        self.comments = {}          # number -> [body]
        self.comment_ids = {}       # number -> [id] (paralelo)
        self.next_comment_id = 1000
        self._lock = threading.Lock()
        self.check_runs = []
        self.calls = []
        self.failures = []          # (method, trecho, status, pousa_efeito)
        self.next_pr = 100

    def fail_next(self, method, trecho, status, *, pousa=False):
        self.failures.append([method, trecho, status, pousa])

    def _ids(self, number):
        bodies = self.comments.setdefault(number, [])
        ids = self.comment_ids.setdefault(number, [])
        while len(ids) < len(bodies):
            self.next_comment_id += 1
            ids.append(self.next_comment_id)
        return ids

    def __call__(self, method, path, body):
        with self._lock:
            return self._call_locked(method, path, body)

    def _call_locked(self, method, path, body):
        self.calls.append((method, path, body))
        for failure in list(self.failures):
            if failure[0] == method and failure[1] in path:
                self.failures.remove(failure)
                if failure[3]:
                    self._apply(method, path, body)
                return failure[2], {"message": "falha roteirizada"}, {}
        return self._apply(method, path, body)

    def _apply(self, method, path, body):
        parsed = urllib.parse.urlparse(path)
        route, query = parsed.path, urllib.parse.parse_qs(parsed.query)
        if method == "GET" and route.endswith("/issues/16"):
            return 200, {"number": 16, "state": "open", "title": "x",
                         "body": "corpo"}, {}
        if method == "GET" and route.endswith("/issues/27"):
            return 200, {"number": 27, "state": "open",
                         "pull_request": {"url": "x"}}, {}
        if method == "GET" and "/git/ref/heads/" in route:
            branch = urllib.parse.unquote(route.split("/heads/", 1)[1])
            if branch not in self.branches:
                return 404, {"message": "Not Found"}, {}
            return 200, {"object": {"sha": self.branches[branch]}}, {}
        if method == "GET" and route.endswith("/pulls"):
            head = query["head"][0].split(":", 1)[1]
            base = query["base"][0]
            found = [pr for pr in self.prs
                     if pr["head"]["ref"] == head
                     and pr["base"]["ref"] == base
                     and pr["state"] == "open"]
            return 200, found, {}
        if method == "POST" and route.endswith("/pulls"):
            if any(pr["head"]["ref"] == body["head"]
                   and pr["state"] == "open" for pr in self.prs):
                return 422, {"message": "A pull request already exists"}, {}
            self.next_pr += 1
            pr = {"number": self.next_pr, "state": "open",
                  "html_url": f"https://github.com/{REPO}/pull/{self.next_pr}",
                  "head": {"ref": body["head"],
                           "sha": self.branches.get(body["head"])},
                  "base": {"ref": body["base"]}}
            self.prs.append(pr)
            return 201, pr, {}
        if method == "DELETE" and "/issues/comments/" in route:
            cid = int(route.rsplit("/", 1)[1])
            for number, ids in list(self.comment_ids.items()):
                self._ids(number)
                if cid in ids:
                    index = ids.index(cid)
                    del ids[index]
                    del self.comments[number][index]
                    return 204, None, {}
            return 404, {"message": "Not Found"}, {}
        if "/comments" in route:
            number = int(route.split("/issues/", 1)[1].split("/", 1)[0])
            if method == "GET":
                page = int(query.get("page", ["1"])[0])
                bodies = self.comments.get(number, [])
                ids = self._ids(number)
                chunk = list(zip(ids, bodies))[(page - 1) * 100:page * 100]
                return 200, [{"id": i, "body": b} for i, b in chunk], {}
            if method == "POST":
                self.comments.setdefault(number, []).append(body["body"])
                return 201, {"id": self._ids(number)[-1]}, {}
        if method == "GET" and route.endswith("/check-runs"):
            page = int(query.get("page", ["1"])[0])
            chunk = self.check_runs[(page - 1) * 100:page * 100]
            return 200, {"total_count": len(self.check_runs),
                         "check_runs": chunk}, {}
        return 404, {"message": f"rota mock desconhecida {method} {route}"}, {}


class GitHubClientTest(unittest.TestCase):
    def setUp(self):
        self.api = MockGitHub()
        self.pushes = []
        self.sleeps = []

        def pusher(repo, branch, head_sha, expected):
            self.pushes.append((repo, branch, head_sha, expected))
            self.api.branches[branch] = head_sha

        self.client = GitHubRealClient(
            transport=self.api, pusher=pusher,
            sleeper=self.sleeps.append)

    def test_get_issue_and_pr_is_not_issue(self):
        issue = self.client.get_issue(REPO, 16)
        self.assertEqual(issue["state"], "open")
        with self.assertRaises(GitHubError):
            self.client.get_issue(REPO, 27)
        with self.assertRaises(GitHubError):
            self.client.get_issue("repo-sem-barra", 16)

    def test_ensure_branch_push_lease_and_idempotent(self):
        self.client.ensure_branch(REPO, "mission/m1", HEAD)
        self.assertEqual(self.pushes, [(REPO, "mission/m1", HEAD, None)])
        # Retomar no mesmo head: nenhum push novo.
        self.client.ensure_branch(REPO, "mission/m1", HEAD)
        self.assertEqual(len(self.pushes), 1)
        # Correção de rodada: lease ancorado no SHA observado.
        novo = "c" * 40
        self.client.ensure_branch(REPO, "mission/m1", novo)
        self.assertEqual(self.pushes[-1], (REPO, "mission/m1", novo, HEAD))

    def test_ensure_branch_refuses_non_mission_and_bad_sha(self):
        for branch in ("main", "master", "feat/x", "mission/../main",
                        "mission/", "mission/a/b"):
            with self.assertRaises(GitHubError, msg=branch):
                self.client.ensure_branch(REPO, branch, HEAD)
        with self.assertRaises(GitHubError):
            self.client.ensure_branch(REPO, "mission/m1", "abc123")
        self.assertEqual(self.pushes, [])

    def test_push_failure_with_effect_landed_is_success(self):
        def pusher(repo, branch, head_sha, expected):
            self.api.branches[branch] = head_sha  # pousou...
            raise GitHubError("resposta perdida")  # ...resposta não

        client = GitHubRealClient(transport=self.api, pusher=pusher,
                                  sleeper=lambda _: None)
        self.assertEqual(client.ensure_branch(REPO, "mission/m2", HEAD),
                         "mission/m2")

    def test_push_failure_retries_then_raises(self):
        attempts = {"n": 0}

        def pusher(repo, branch, head_sha, expected):
            attempts["n"] += 1
            raise GitHubError("ssh fora")

        client = GitHubRealClient(transport=self.api, pusher=pusher,
                                  sleeper=lambda _: None)
        with self.assertRaises(GitHubError):
            client.ensure_branch(REPO, "mission/m3", HEAD)
        self.assertEqual(attempts["n"], 3)

    def test_ensure_pr_idempotent_and_race_422(self):
        self.api.branches["mission/m1"] = HEAD
        pr = self.client.ensure_pr(REPO, "mission/m1", "main", "t", "b")
        again = self.client.ensure_pr(REPO, "mission/m1", "main", "t", "b")
        self.assertEqual(pr["number"], again["number"])
        self.assertEqual(len(self.api.prs), 1)
        posts = [c for c in self.api.calls if c[0] == "POST"]
        self.assertEqual(len(posts), 1)  # 2ª vez nem tenta criar

    def test_ensure_pr_retry_after_lost_response_no_duplicate(self):
        self.api.branches["mission/m1"] = HEAD
        # POST cria no servidor mas devolve 502: reconsulta acha o PR.
        self.api.fail_next("POST", "/pulls", 502, pousa=True)
        pr = self.client.ensure_pr(REPO, "mission/m1", "main", "t", "b")
        self.assertEqual(len(self.api.prs), 1)
        self.assertEqual(pr["number"], self.api.prs[0]["number"])

    def test_ensure_pr_422_without_pr_raises(self):
        # Sem branch/commits o GitHub devolve 422 e não há PR: erro
        # fechado com a mensagem, sem loop infinito.
        self.api.fail_next("POST", "/pulls", 422)
        self.api.fail_next("POST", "/pulls", 422)
        self.api.fail_next("POST", "/pulls", 422)
        with self.assertRaises(GitHubError) as ctx:
            self.client.ensure_pr(REPO, "mission/m9", "main", "t", "b")
        self.assertIn("422", str(ctx.exception))

    def test_comment_once_marker_pagination_and_retry(self):
        self.api.comments[101] = [f"comentário {i}" for i in range(150)]
        self.assertTrue(self.client.comment_once(
            REPO, 101, "mission:m1:author:1", "autor rodada 1"))
        self.assertFalse(self.client.comment_once(
            REPO, 101, "mission:m1:author:1", "autor rodada 1"))
        marcadas = [b for b in self.api.comments[101]
                    if "ai-orchestrator:mission:m1:author:1" in b]
        self.assertEqual(len(marcadas), 1)
        # POST pousa e devolve 500: retry reconsulta o marker.
        self.api.fail_next("POST", "/comments", 500, pousa=True)
        self.assertFalse(self.client.comment_once(
            REPO, 101, "mission:m1:review:1", "review rodada 1"))
        marcadas = [b for b in self.api.comments[101]
                    if "ai-orchestrator:mission:m1:review:1" in b]
        self.assertEqual(len(marcadas), 1)
        with self.assertRaises(GitHubError):
            self.client.comment_once(REPO, 101, "marker com espaço", "x")

    def test_comment_once_concurrent_threads_single_post(self):
        # Barreira: o 1º POST fica em voo enquanto o 2º chamador
        # entra; sem lock ele veria "sem marker" e duplicaria.
        entered_post = threading.Event()
        second_started = threading.Event()
        release = threading.Event()

        def transport(method, path, body):
            if method == "POST" and "/comments" in path:
                entered_post.set()
                release.wait(timeout=10)
            return self.api(method, path, body)

        clients = [GitHubRealClient(transport=transport,
                                    pusher=lambda *a: None,
                                    sleeper=lambda _: None)
                   for _ in range(2)]
        results, errors = [], []

        def call(client, started=None):
            if started is not None:
                started.set()
            try:
                results.append(client.comment_once(
                    REPO, 101, "mission:m1:author:1", "autor"))
            except Exception as exc:  # noqa: BLE001 - registrado
                errors.append(exc)

        first = threading.Thread(target=call, args=(clients[0],))
        second = threading.Thread(
            target=call, args=(clients[1], second_started))
        first.start()
        self.assertTrue(entered_post.wait(timeout=10))
        second.start()
        self.assertTrue(second_started.wait(timeout=10))
        release.set()
        first.join(timeout=10)
        second.join(timeout=10)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [False, True])
        marcadas = [b for b in self.api.comments[101]
                    if "ai-orchestrator:mission:m1:author:1" in b]
        self.assertEqual(len(marcadas), 1)

    def test_comment_once_reconciles_external_duplicates(self):
        # Corrida de outro host já duplicou: mantém o mais antigo.
        marker = "<!-- ai-orchestrator:mission:m1:review:1 -->"
        self.api.comments[101] = [f"{marker}\nprimeiro",
                                  f"{marker}\nduplicado"]
        self.assertFalse(self.client.comment_once(
            REPO, 101, "mission:m1:review:1", "review"))
        self.assertEqual(self.api.comments[101],
                         [f"{marker}\nprimeiro"])

    def test_delete_comment_removes_all_marker_duplicates(self):
        marker = "<!-- ai-orchestrator:mission:m1:review:1 -->"
        self.api.comments[101] = [f"{marker}\nprimeiro", "outro",
                                  f"{marker}\nduplicado"]
        self.assertTrue(self.client.delete_comment(
            REPO, 101, "mission:m1:review:1"))
        self.assertEqual(self.api.comments[101], ["outro"])
        self.assertFalse(self.client.delete_comment(
            REPO, 101, "mission:m1:review:1"))
        # Falha persistente no DELETE (retry idempotente esgota)
        # é erro fechado, comentário fica.
        self.api.comments[101] = [f"{marker}\nobsoleto"]
        for _ in range(self.client.max_attempts):
            self.api.fail_next("DELETE", "/issues/comments/", 500)
        with self.assertRaises(GitHubError):
            self.client.delete_comment(REPO, 101,
                                       "mission:m1:review:1")
        self.assertEqual(self.api.comments[101],
                         [f"{marker}\nobsoleto"])

    def test_post_ambiguous_exception_reconciles_pr_and_comment(self):
        # POST pousa e o transporte levanta: reconsulta, não duplica
        # nem desiste.
        self.api.branches["mission/m1"] = HEAD
        state = {"pr": False, "comment": False}

        def transport(method, path, body):
            result = self.api(method, path, body)
            if method == "POST" and path.endswith("/pulls") \
                    and not state["pr"]:
                state["pr"] = True
                raise GitHubError("resposta perdida")
            if method == "POST" and "/comments" in path \
                    and not state["comment"]:
                state["comment"] = True
                raise GitHubError("resposta perdida")
            return result

        client = GitHubRealClient(transport=transport,
                                  pusher=lambda *a: None,
                                  sleeper=lambda _: None)
        pr = client.ensure_pr(REPO, "mission/m1", "main", "t", "b")
        self.assertEqual(len(self.api.prs), 1)
        self.assertEqual(pr["number"], self.api.prs[0]["number"])
        self.assertFalse(client.comment_once(
            REPO, 101, "mission:m1:author:1", "autor"))
        marcadas = [b for b in self.api.comments[101]
                    if "ai-orchestrator:mission:m1:author:1" in b]
        self.assertEqual(len(marcadas), 1)

    def test_post_ambiguous_exception_without_effect_retries(self):
        attempts = {"pr": 0, "comment": 0}

        def transport(method, path, body):
            if method == "POST" and path.endswith("/pulls"):
                attempts["pr"] += 1
                if attempts["pr"] == 1:
                    raise GitHubError("caiu antes de pousar")
            if method == "POST" and "/comments" in path:
                attempts["comment"] += 1
                if attempts["comment"] == 1:
                    raise GitHubError("caiu antes de pousar")
            return self.api(method, path, body)

        self.api.branches["mission/m1"] = HEAD
        client = GitHubRealClient(transport=transport,
                                  pusher=lambda *a: None,
                                  sleeper=lambda _: None)
        self.assertEqual(
            client.ensure_pr(REPO, "mission/m1", "main", "t", "b")
            ["number"], self.api.prs[0]["number"])
        self.assertTrue(client.comment_once(
            REPO, 101, "mission:m1:author:1", "autor"))
        self.assertEqual(attempts, {"pr": 2, "comment": 2})
        self.assertEqual(len(self.api.prs), 1)

    def test_transport_exception_never_chains_or_leaks_token(self):
        secret = "hsurr:custom.github-api:SEGREDO"

        def transport(method, path, body):
            raise GitHubError(f"Authorization: Bearer {secret}") \
                from RuntimeError(secret)

        client = GitHubRealClient(transport=transport,
                                  pusher=lambda *a: None,
                                  sleeper=lambda _: None)
        with self.assertRaises(GitHubError) as ctx:
            client.get_issue(REPO, 16)
        exc = ctx.exception
        self.assertIsNone(exc.__cause__)
        # from None suprime o contexto no traceback renderizado.
        self.assertTrue(exc.__suppress_context__)
        rendered = "".join(traceback.format_exception(exc))
        self.assertNotIn(secret, rendered)
        self.assertNotIn("SEGREDO", str(exc))

    def test_redact_generic_credential_shapes(self):
        # REV-004: redação não pode depender do formato do token
        # GitHub — Authorization de qualquer esquema, header-like,
        # userinfo e query/fragmento/form sensíveis somem por
        # construção; contexto não sensível sobrevive.
        secret = "SEGREDO123"
        cases = [
            f"Authorization: Basic {secret}",
            f"Authorization: Token {secret}",
            f"Authorization: CustomScheme {secret} outra-parte",
            f"Authorization=Basic {secret}",
            f"Proxy-Authorization: Digest username=u, "
            f"response={secret}",
            f"{{'Authorization': 'Bearer {secret}', "
            f"'Accept': 'application/json'}}",
            f'{{"authorization": "Token {secret}", "ok": 1}}',
            f"Authorization: Digest username=u,\n response={secret}",
            f"fatal: Authentication failed for "
            f"'https://user:{secret}@github.com/o/r.git/'",
            f"https://{secret}@github.com/o/r.git",
            f"ssh://user:{secret}@github.com/o/r.git",
            f"//user:{secret}@github.com/o/r.git",
            f"user:{secret}@github.com/o/r.git",
            f"https://api.github.com/x?access_token={secret}&ok=1",
            f"https://api.github.com/x?ok=1&api_key={secret}",
            f"https://x/callback#access_token={secret}&state=ok",
            f"https://x/?client_secret={secret};ok=1",
            f"https://x/?x-amz-signature={secret}&ok=1",
            f"X-Api-Key: {secret}",
            f"X-Custom-Credential: CustomScheme {secret}",
            f"X-Custom: {secret}",
            f"Cookie: session={secret}; other=par",
            f"Set-Cookie: session={secret}; HttpOnly",
            f"{{'X-Api-Key': '{secret}', 'Accept': 'x'}}",
            f'{{"token": "{secret}", "ok": 1}}',
            f'{{"password": "{secret}", "ok": 1}}',
            f"client_secret={secret}&grant_type=client_credentials",
            f"GITHUB_TOKEN={secret}",
            f"accessToken: {secret}",
            f"Basic {secret}",
            f"Digest username=u, response={secret}",
        ]
        for case in cases:
            with self.subTest(case=case):
                redacted = _redact(case)
                self.assertNotIn(secret, redacted)
                self.assertIn("[redacted]", redacted)
        # Vizinho não sensível e texto comum não são apagados.
        self.assertIn("&ok=1", _redact(
            f"https://x/?access_token={secret}&ok=1"))
        self.assertIn("grant_type", _redact(
            f"client_secret={secret}&grant_type=client_credentials"))
        self.assertEqual(_redact("Bad credentials"), "Bad credentials")
        self.assertEqual(_redact("remote: Repository not found."),
                         "remote: Repository not found.")
        self.assertEqual(_redact("https://github.com/o/r.git"),
                         "https://github.com/o/r.git")
        self.assertEqual(_redact("git@github.com:o/r.git"),
                         "git@github.com:o/r.git")

    def test_api_message_and_push_stderr_redact_generic_secret(self):
        secret = "SEGREDO123"

        def transport(method, path, body):
            return 401, {"message":
                         f"Authorization: CustomScheme {secret}"}, {}

        client = GitHubRealClient(transport=transport,
                                  pusher=lambda *a: None,
                                  sleeper=lambda _: None)
        with self.assertRaises(GitHubError) as ctx:
            client.get_issue(REPO, 16)
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))

    def test_checks_latest_rerun_and_running_status(self):
        self.api.check_runs = [
            {"name": "verify", "conclusion": "failure",
             "status": "completed", "completed_at": "2026-12-29T10:00:00Z",
             "id": 1},
            {"name": "verify", "conclusion": None, "status": "in_progress",
             "started_at": "2026-12-29T11:00:00Z", "id": 2},
            {"name": "review-gate", "conclusion": "success",
             "status": "completed", "completed_at": "2026-12-29T10:05:00Z",
             "id": 3},
        ]
        checks = self.client.checks(REPO, HEAD)
        self.assertEqual(checks, {"verify": "in_progress",
                                  "review-gate": "success"})
        with self.assertRaises(GitHubError):
            self.client.checks(REPO, "curto")

    def test_checks_queued_rerun_hides_old_success(self):
        # REV-003: rerun novo queued (sem timestamps, id maior)
        # não pode perder p/ sucesso antigo, em nenhuma ordem.
        success = {"name": "verify", "conclusion": "success",
                   "status": "completed",
                   "completed_at": "2026-12-29T10:00:00Z", "id": 1}
        queued = {"name": "verify", "conclusion": None,
                  "status": "queued", "started_at": None,
                  "completed_at": None, "id": 2}
        for runs in ([success, queued], [queued, success]):
            self.api.check_runs = runs
            self.assertEqual(self.client.checks(REPO, HEAD),
                             {"verify": "queued"})

    def test_get_retry_429_retry_after_then_success(self):
        calls = {"n": 0}

        def transport(method, path, body):
            calls["n"] += 1
            if calls["n"] == 1:
                return 429, {"message": "rate"}, {"Retry-After": "7"}
            return self.api(method, path, body)

        client = GitHubRealClient(transport=transport,
                                  pusher=lambda *a: None,
                                  sleeper=self.sleeps.append)
        self.assertEqual(client.get_issue(REPO, 16)["number"], 16)
        self.assertEqual(self.sleeps, [7.0])

    def test_get_retry_exhausted_raises_without_credential(self):
        def transport(method, path, body):
            return 503, {"message": "fora"}, {}

        client = GitHubRealClient(transport=transport,
                                  pusher=lambda *a: None,
                                  sleeper=lambda _: None)
        with self.assertRaises(GitHubError) as ctx:
            client.get_issue(REPO, 16)
        self.assertIn("503", str(ctx.exception))
        self.assertNotIn("hsurr", str(ctx.exception))
        self.assertNotIn("Bearer", str(ctx.exception))

    def test_no_merge_surface(self):
        # Sem merge/aprovação no cliente: autonomia é do App (#5).
        for name in ("merge", "merge_pr", "approve", "close_pr"):
            self.assertFalse(hasattr(self.client, name), name)


class GitPushTest(unittest.TestCase):
    """Pusher padrão contra checkout local (sem rede)."""

    def _repo(self, tmp, remote):
        repo = Path(tmp) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)],
                       check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add",
                        "origin", remote], check=True)
        return repo

    def test_push_refuses_wrong_remote_and_missing_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(tmp, "git@github.com:outro/repo.git")
            client = GitHubRealClient(repo_path=repo)
            with self.assertRaises(GitHubError) as ctx:
                client._git_push(REPO, "mission/m1", HEAD, None)
            self.assertIn("não é", str(ctx.exception))
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(tmp, f"git@github.com:{REPO}.git")
            client = GitHubRealClient(repo_path=repo)
            with self.assertRaises(GitHubError) as ctx:
                client._git_push(REPO, "mission/m1", HEAD, None)
            self.assertIn("não existe no checkout", str(ctx.exception))

    def test_push_stderr_secret_redacted_in_traceback(self):
        secret = "SEGREDO123"
        client = GitHubRealClient()
        procs = [
            subprocess.CompletedProcess(
                [], 0, stdout=f"git@github.com:{REPO}.git\n", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(
                [], 1, stdout="",
                stderr=f"fatal: Authorization: CustomScheme {secret}\n"),
        ]
        with mock.patch.object(client, "_git", side_effect=procs):
            with self.assertRaises(GitHubError) as ctx:
                client._git_push(REPO, "mission/m1", HEAD, None)
        rendered = "".join(traceback.format_exception(ctx.exception))
        self.assertNotIn(secret, rendered)
        self.assertIn("[redacted]", rendered)

    def test_git_timeout_output_never_leaks_in_traceback(self):
        # TimeoutExpired carrega cmd/stdout/stderr parciais: a
        # conversão sanitizada (from None) não pode ecoar nenhum.
        secret = "SEGREDO123"
        client = GitHubRealClient()
        expired = subprocess.TimeoutExpired(
            cmd=["git", "push", f"https://user:{secret}@github.com/x"],
            timeout=120,
            output=f"Authorization: CustomScheme {secret}",
            stderr=f"fatal: token={secret}")
        with mock.patch("orchestrator.github_client.subprocess.run",
                        side_effect=expired):
            with self.assertRaises(GitHubError) as ctx:
                client._git("push", "origin", "x")
        rendered = "".join(traceback.format_exception(ctx.exception))
        self.assertNotIn(secret, rendered)
        self.assertNotIn("TimeoutExpired", rendered)
        self.assertIn("timeout", str(ctx.exception))
        self.assertTrue(ctx.exception.__suppress_context__)

    def test_pusher_timeout_expired_converted_by_ensure_branch(self):
        # Mesmo um pusher injetado levantando TimeoutExpired cru não
        # atravessa ensure_branch com stdout/stderr na bagagem.
        secret = "SEGREDO123"
        api = MockGitHub()

        def pusher(repo, branch, head_sha, expected):
            raise subprocess.TimeoutExpired(
                cmd=["git", "push"], timeout=120,
                output=secret, stderr=f"Authorization: Bearer {secret}")

        client = GitHubRealClient(transport=api, pusher=pusher,
                                  sleeper=lambda _: None, max_attempts=1)
        with self.assertRaises(GitHubError) as ctx:
            client.ensure_branch(REPO, "mission/m1", HEAD)
        rendered = "".join(traceback.format_exception(ctx.exception))
        self.assertNotIn(secret, rendered)
        self.assertIn("TimeoutExpired", rendered)  # só o tipo


class CliGithubTest(unittest.TestCase):
    def test_fake_and_github_conflict_and_mode_required(self):
        with self.assertRaises(SystemExit):
            main(["inspect", "m1", "--fake", "--github"])
        with self.assertRaises(SystemExit):
            main(["inspect", "m1"])

    def test_github_inspect_constructs_without_network(self):
        # Missão criada no fake; inspect --github só constrói o
        # cliente real (sem chamada) e lê o store local.
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "state.sqlite3")
            profile = str(ROOT / "orchestrator.yml")
            self.assertEqual(main(
                ["create", "cli-gh", "--fake", "--db", db,
                 "--profile", profile]), 0)
            self.assertEqual(main(
                ["inspect", "cli-gh", "--github", "--db", db,
                 "--profile", profile, "--repo-path", str(ROOT)]), 0)


if __name__ == "__main__":
    unittest.main()
