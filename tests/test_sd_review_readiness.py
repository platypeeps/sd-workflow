"""Explanation and early refusal perform no review, meter, gate, or writes.

One local process is allowed and named here: `codex debug prompt-input`, the
skill-suppression probe (sd:1248). It renders a prompt offline, asks no API,
and bills nothing -- measured on codex-cli 0.155.1, which answers it with
`CODEX_HOME` pointed at an empty directory and no login at all. Every
assertion below names that call rather than relaxing to "some calls".
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import threading
import unittest
import urllib.error
from contextlib import chdir, contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from tests.test_sd_review import (
    FakeClient,
    FakeRunner,
    ReviewFixture,
    namespace,
    sd_review,
)
from tests.test_sd_review_ledger import LedgerFixture


@contextmanager
def read_only_connections():
    connection = sd_review.Ledger.connection

    def connect(ledger, *, write):
        if write:
            raise AssertionError("no writes")
        return connection(ledger, write=False)

    with mock.patch.object(sd_review.Ledger, "connection", connect):
        yield


class ReadinessTests(ReviewFixture):
    def call(self, **options):
        root = self.make_repo()
        (root / "src.py").write_text("x = 1")
        runner, client = FakeRunner(), FakeClient()
        with read_only_connections():
            result = sd_review.review(root, namespace(explain=True, **options), runner,
                                      self.environment(), self.chatgpt_home(), client=client,
                                      meter=lambda *args: self.fail("no quota calls"))
        self.assert_no_session_started(runner)
        self.assertEqual(client.sent, [])
        self.assertEqual(result["status"], "explained")
        self.assertEqual(result["readiness"]["runtime_approval"], "not_observable")
        return result

    def test_ready_explanation_is_zero_call_and_read_only(self):
        result = self.call()
        self.assertEqual(result["readiness"]["status"], "ready")
        self.assertEqual(result["readiness"]["blockers"], [])

    def test_missing_executable_blocks_before_the_gate(self):
        root = self.make_repo()
        (root / "src.py").write_text("x = 1")
        runner = FakeRunner()
        result = sd_review.review(root, namespace(), runner, self.environment(PATH="/nonexistent"), self.chatgpt_home())
        self.assertEqual(result["readiness"]["status"], "blocked")
        self.assertEqual({row["code"] for row in result["readiness"]["blockers"]}, {"executable_missing"})
        # Blocked readiness dispatches nothing, so not even the skill probe
        # runs: it is taken under `--explain` and before a codex dispatch.
        self.assertEqual(runner.calls, [])
        self.assertIsNone(result["check"])

    def test_executable_lookup_matches_dispatch_cwd(self):
        root = self.make_repo()
        (root / "tools").mkdir()
        nested = root / "nested"
        nested.mkdir()
        for component, relative in (("tools", "tools/fixture-reviewer"), ("", "fixture-reviewer")):
            with self.subTest(component=component):
                target = root / relative
                target.write_text("#!/bin/sh\nexit 0\n")
                target.chmod(0o700)
                env = self.environment(PATH=component + os.pathsep + os.defpath)
                provider = sd_review.sd_registry.Provider(name="fixture", vendor="fixture", bill="fixture",
                                                          start="fixture-reviewer", reader="claude-json")
                with chdir(nested):
                    issues = sd_review.sd_review_readiness.provider_issues(provider, {}, env, str(root), {})
                    actual = subprocess.run(["fixture-reviewer"], cwd=root, env=env, capture_output=True)
                self.assertEqual(actual.returncode, 0)
                self.assertEqual(issues, [])

    def test_unrelated_codex_authentication_is_never_read(self):
        path = self.registry_home / ".local/share/sd/providers.yaml"
        path.write_text(path.read_text().replace("reader: codex-json", "reader: claude-json"))
        with mock.patch.object(sd_review, "codex_preflight_state", side_effect=AssertionError("unrelated auth")):
            result = self.call(provider="second")
        self.assertEqual(result["codex_preflight"]["reason"], "not selected")
        self.assertEqual(result["readiness"]["status"], "ready")

    def test_codex_auth_failure_is_actionable_before_gate(self):
        root = self.make_repo()
        (root / "src.py").write_text("x = 1")
        runner = FakeRunner()
        result = sd_review.review(root, namespace(), runner, self.environment(), self.chatgpt_home(mode="apikey"))
        self.assertEqual(result["readiness"]["status"], "blocked")
        self.assertIn("authentication_refused", [row["code"] for row in result["readiness"]["blockers"]])
        self.assertEqual(runner.calls, [])

    def test_consent_failure_has_no_provider_or_gate_call(self):
        root = self.make_repo()
        (root / "src.py").write_text("x = 1")
        (root / "CLAUDE.local.md").write_text("")
        runner = FakeRunner()
        result = sd_review.review(root, namespace(explain=True), runner, self.environment(), self.chatgpt_home())
        self.assertEqual(result["readiness"]["status"], "blocked")
        self.assertEqual(runner.calls, [])
        self.assertTrue(all(set(row) == {"code", "boundary", "provider", "next_action"} for row in result["readiness"]["blockers"]))

    def test_explicit_unavailable_selection_is_machine_readable(self):
        result = self.call(provider="not-configured")
        self.assertEqual(result["readiness"]["status"], "blocked")
        self.assertIn("reviewer_unavailable", [row["code"] for row in result["readiness"]["blockers"]])

    def test_transport_limits_preserve_required_reviewer_count_and_other_refusals(self):
        root = self.make_repo()
        providers = [sd_review.sd_registry.Provider(name=name, vendor=name, bill=name,
                     start=name, reader="codex-json") for name in ("codex", "second")]
        result = {"repo": str(root), "codex_preflight": {"ok": True}, "requested_reviews": 1,
                  "input_manifest": {"status": "oversized", "limit_bytes": 100,
                                     "transport_bytes": {"codex": 50, "second": 101}}}
        readiness = sd_review.sd_review_readiness.review_readiness
        self.assertEqual(readiness(result, providers, self.environment())["status"], "ready")
        for failure in ("count", "auth", "all_oversized"):
            candidate = {**result, "input_manifest": dict(result["input_manifest"])}
            if failure == "count":
                candidate["requested_reviews"] = 2
            elif failure == "auth":
                candidate["codex_preflight"] = {"ok": False, "reason": "fixture refusal"}
            else:
                candidate["input_manifest"]["transport_bytes"] = {"codex": 101, "second": 101}
            with self.subTest(failure=failure):
                outcome = readiness(candidate, providers, self.environment())
                self.assertEqual(outcome["status"], "blocked")
                self.assertIn("input_oversized", [row["code"] for row in outcome["blockers"]])


#: `GET /v1/models` as each local server answers it (sd:12654): llama.cpp adds its own `models` list beside
#: OpenAI's `data`; oMLX answers OpenAI's shape; Ollama names a model with its tag.
LLAMACPP = {"models": [{"name": "qwen3-8b.gguf", "model": "qwen3-8b.gguf"}], "object": "list",
            "data": [{"id": "qwen3-8b.gguf", "object": "model", "owned_by": "llamacpp"}]}
OMLX = {"object": "list", "data": [{"id": "mlx-community/Qwen3-8B-4bit", "object": "model", "owned_by": "omlx"}]}
OLLAMA = {"object": "list", "data": [{"id": "qwen3:latest", "object": "model", "created": 1, "owned_by": "library"}]}


@contextmanager
def models_server(answer):
    """A loopback server whose `GET /v1/models` answers `answer` (bytes, or JSON); `seen` lists each path asked."""
    seen: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 -- the stdlib name
            seen.append((self.path, self.headers.get("Authorization")))
            body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
            self.send_response(200 if self.path == "/v1/models" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class LocalEndpointTests(unittest.TestCase):
    """sd:12654: a local OpenAI-compatible reader (llama.cpp, oMLX, Ollama) is probed before it is chosen."""

    def setUp(self):
        sd_review.sd_registry.model_probe.cache_clear()

    def issues(self, url, model, environ=None, **fields):
        provider = sd_review.sd_registry.Provider(name="local-llm", vendor="local", bill="free", url=url,
                                                  model=model, roles=("reviewer",), **fields)
        return sd_review.sd_review_readiness.provider_issues(
            provider, {}, environ or {}, "/", {}, probe=sd_review.sd_registry.endpoint_issue)

    def test_each_local_shape_that_lists_the_model_is_ready(self):
        for shape, answer, model in (("llama.cpp", LLAMACPP, "qwen3-8b.gguf"),
                                     ("oMLX", OMLX, "mlx-community/Qwen3-8B-4bit"),
                                     ("Ollama", OLLAMA, "qwen3:latest"), ("Ollama untagged", OLLAMA, "qwen3")):
            with self.subTest(shape=shape), models_server(answer) as (url, seen):
                self.assertEqual(self.issues(url, model), [])
                self.assertEqual(seen, [("/v1/models", None)])

    def test_a_server_that_is_down_is_unavailable(self):
        with models_server(OMLX) as (url, _seen):
            pass  # the port is closed now
        issues = self.issues(url, "mlx-community/Qwen3-8B-4bit")
        self.assertEqual([(row["code"], row["boundary"]) for row in issues], [("endpoint_unavailable", "runtime")])
        self.assertIn(url.removeprefix("http://").removesuffix("/v1"), issues[0]["next_action"])

    def test_a_model_the_server_does_not_list_is_refused_by_name(self):
        for shape, answer in (("llama.cpp", LLAMACPP), ("oMLX", OMLX), ("Ollama", OLLAMA)):
            with self.subTest(shape=shape), models_server(answer) as (url, _seen):
                issues = self.issues(url, "qwen3-32b")
                self.assertEqual([row["code"] for row in issues], ["model_missing"])
                self.assertIn("'qwen3-32b'", issues[0]["next_action"])
        with models_server(OLLAMA) as (url, _seen):
            self.assertEqual([row["code"] for row in self.issues(url, "qwen")], ["model_missing"],
                             "a prefix is not the model")

    def test_an_answer_that_is_no_model_list_is_unavailable(self):
        for answer in (b"not json", b"[]", {"data": "x"}, {"data": [{"id": 3}]}, {"object": "list"},
                       b"\xff\xfe", b"{" * 100_000):
            with self.subTest(answer=str(answer)[:40]), models_server(answer) as (url, _seen):
                self.assertEqual([row["code"] for row in self.issues(url, "m")], ["endpoint_unavailable"])

    def test_an_interrupted_model_list_is_unavailable_not_a_crash(self):
        """A server that drops `/models` mid-answer is down; the review goes on (sd:12654)."""
        answer = mock.MagicMock()
        answer.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"")
        with mock.patch.object(sd_review.sd_registry, "_opener") as opener:
            opener.return_value.open.return_value = answer
            issues = self.issues("http://127.0.0.1:9/v1", "m")
        self.assertEqual([row["code"] for row in issues], ["endpoint_unavailable"])

    def test_no_probe_error_shows_the_key_or_the_url_credentials(self):
        """A readiness error is printed and stored, so it names only the host and port (sd:12654)."""
        key, opened = "fixture-token", mock.MagicMock()
        opened.__enter__.return_value.read.return_value = b"no list"
        echoed = mock.MagicMock()
        echoed.__enter__.return_value.read.return_value = json.dumps({"data": [{"id": f"Bearer {key}"}]}).encode()
        for case, answer, code in (
                ("refused", OSError(f"Bearer {key}"), "endpoint_unavailable"),
                ("wrapped", urllib.error.URLError(f"Bearer {key}"), "endpoint_unavailable"),
                ("invalid", ValueError(f"Bearer {key}"), "endpoint_unavailable"),
                ("protocol", http.client.HTTPException(f"Bearer {key}"), "endpoint_unavailable"),
                ("status", urllib.error.HTTPError(f"http://{key}", 401, key, Message(), None), "endpoint_unavailable"),
                ("no list", opened, "endpoint_unavailable"), ("echoed", echoed, "model_missing")):
            with self.subTest(case=case), mock.patch.object(sd_review.sd_registry, "_opener") as opener:
                sd_review.sd_registry.model_probe.cache_clear()
                opener.return_value.open.side_effect = [answer]
                issues = self.issues("http://user:url-secret@127.0.0.1:9/path-secret/v1?key=query-secret", "m",
                                     {"LOCAL_KEY": key}, env=("LOCAL_KEY",))
                self.assertEqual([row["code"] for row in issues], [code])
                self.assertNotRegex(json.dumps(issues), "fixture-token|url-secret|path-secret|query-secret")
                self.assertIn("127.0.0.1:9", issues[0]["next_action"])

    def test_a_key_that_ends_in_a_newline_or_a_malformed_url_is_not_shown(self):
        for case, url, key in (("newline key", None, "fixture-token\n"), ("non-latin key", None, "fixture-token\u2713"),
                               ("bad port", "http://127.0.0.1:fixture-token/v1", "k"),
                               ("no scheme", "//fixture-token@127.0.0.1:9/v1", "k")):
            with self.subTest(case=case), models_server(OMLX) as (served, seen):
                issues = self.issues(url or served, "m", {"LOCAL_KEY": key}, env=("LOCAL_KEY",))
                self.assertEqual([row["code"] for row in issues], ["endpoint_unavailable"])
                self.assertNotIn("fixture-token", json.dumps(issues))
                self.assertEqual(seen, [])

    def test_a_declared_key_goes_to_the_probe_and_a_remote_entry_is_not_probed(self):
        with models_server(OMLX) as (url, seen):
            self.assertEqual(self.issues(url, "mlx-community/Qwen3-8B-4bit", {"LOCAL_KEY": "k"},
                                         env=("LOCAL_KEY",)), [])
            self.assertEqual(seen, [("/v1/models", "Bearer k")])
        with mock.patch.object(sd_review.sd_registry, "_opener", side_effect=AssertionError("no request")):
            self.assertEqual(self.issues("https://api.example.test/v1", "m", {"K": "v"}, env=("K",)), [])

    def test_the_probe_runs_once_per_endpoint_and_model_in_a_run(self):
        with models_server(OMLX) as (url, seen):
            for _ in range(3):
                self.assertEqual(self.issues(url, "mlx-community/Qwen3-8B-4bit"), [])
            self.assertEqual(len(seen), 1)

    def test_an_unready_local_reader_blocks_only_when_no_reader_is_ready(self):
        with models_server(OMLX) as (url, _seen):
            pass
        local = sd_review.sd_registry.Provider(name="local-llm", vendor="local", bill="free", url=url, model="m",
                                               roles=("reviewer",))
        result = {"repo": "/", "codex_preflight": {"ok": True}, "requested_reviews": 1, "input_manifest": {}}
        readiness = sd_review.sd_review_readiness.review_readiness(
            result, [local], {}, probe=sd_review.sd_registry.endpoint_issue)
        self.assertEqual((readiness["status"], [row["code"] for row in readiness["blockers"]]),
                         ("blocked", ["endpoint_unavailable"]))


class LedgerReadinessTests(LedgerFixture):
    def test_explanation_does_not_release_orphans_or_write_ledger(self):
        self.seed()
        before = self.rows()
        client = FakeClient()
        with read_only_connections():
            result = self.review(client, explain=True)
        self.assertEqual(result["status"], "explained")
        self.assertEqual(before, self.rows())
        self.assertEqual(client.sent, [])
        self.assertEqual(self.runner.calls, [])
        self.assertNotIn("fixture", json.dumps(result["readiness"]))
