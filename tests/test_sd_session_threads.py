"""The Stop hook that tells a session to file its open threads (pack sd:15857).

Each test runs the hook as Claude Code does, a process fed a Stop payload, under a scratch config, state and
transcript. Every payload is synthetic: example paths and an example session id, never a recorded file.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess  # nosec B404 - fixed argv, running the hook
import sys
import tempfile
import time
import unittest

from tests.clean_env import clean_environment

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / "bin" / "sd-session-threads"
SESSION = "00000000-0000-4000-8000-00000000e0e0"
#: The 13 keys a `claude -p` run's Stop payload held on 2026-12-25, with example values.
KEYS = {"background_tasks": [], "context_window": {}, "cwd": "/example/checkout", "effort": "medium",
        "hook_event_name": "Stop", "last_assistant_message": "Done.", "model": "example-model",
        "permission_mode": "auto", "prompt_id": "example-prompt", "session_crons": [], "session_id": SESSION,
        "stop_hook_active": False}


def call(name: str) -> str:
    """One transcript line: an assistant turn that calls the tool `name`."""
    return json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Next."}, {"type": "tool_use", "name": name, "input": {}}]}})


class StopHook(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = pathlib.Path(scratch.name)
        self.transcript = self.root / "projects" / "example" / f"{SESSION}.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.marker = self.root / "state" / "sd" / "threads" / f"{SESSION}.json"
        self.wrote(call("Write"))
        self.auto("threads")

    def auto(self, value: str | None, text: str | None = None) -> None:
        """Set `sd.auto` in the scratch machine config; None leaves the key out."""
        path = self.root / "config" / "sd-ai-command-pack" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text is not None else json.dumps(
            {"config": {"sd": {} if value is None else {"auto": value}}}), encoding="utf-8")

    def wrote(self, *lines: str, mode: str = "w") -> None:
        with self.transcript.open(mode, encoding="utf-8") as handle:
            handle.writelines(f"{line}\n" for line in lines)

    def mark(self, age: float, offset: int | None = None) -> None:
        """A marker written `age` seconds ago, at the transcript's size unless `offset` is given."""
        self.marker.parent.mkdir(parents=True, exist_ok=True)
        size = self.transcript.stat().st_size if offset is None else offset
        self.marker.write_text(json.dumps({"at": time.time() - age, "offset": size}), encoding="utf-8")

    def held(self) -> dict:
        return json.loads(self.marker.read_text(encoding="utf-8"))

    def scratch(self, **env: str) -> dict[str, str]:
        """What the hook's process reads here: an interactive session, no builder and no job, unless `env` says so.
        The test's own process may run in a builder or a job, so both variables are set, empty."""
        return {"HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "config"),
                "XDG_STATE_HOME": str(self.root / "state"), "CLAUDE_CODE_ENTRYPOINT": "cli",
                "SD_BUILD_RUN": "", "OTEL_RESOURCE_ATTRIBUTES": "", **env}

    def stop(self, payload: object = None, stdin: str | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        """Run the hook on a Stop payload."""
        document = {**KEYS, "transcript_path": str(self.transcript), **(payload if isinstance(payload, dict) else {})}
        result = subprocess.run(  # nosec B603 - fixed argv, a scratch HOME
            [sys.executable, str(HOOK)], input=json.dumps(document) if stdin is None else stdin,
            capture_output=True, text=True, timeout=30, check=False, env=clean_environment(**self.scratch(**env)))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def silent(self, payload: object = None, **env: str) -> None:
        result = self.stop(payload, **env)
        self.assertEqual((result.stdout, result.stderr), ("", ""))

    def spoke(self, payload: object = None, **env: str) -> str:
        result = self.stop(payload, **env)
        self.assertEqual(result.stderr, "")
        answer = json.loads(result.stdout)
        self.assertEqual((set(answer), answer["decision"]), ({"decision", "reason"}, "block"))
        return answer["reason"]

    def test_a_working_session_is_told_once_to_collect_and_not_again_for_half_an_hour(self) -> None:
        """The last rule: it speaks after a writing call, writes the marker first, and is quiet for 30 minutes."""
        reason = self.spoke()
        for phrase in ("file this session's open threads now", "ask the operator nothing", "Then stop",
                       str(REPO_ROOT / "skills" / "sd-next" / "references" / "open-threads.md")):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, reason)
        self.assertEqual(self.held()["offset"], self.transcript.stat().st_size)
        self.wrote(call("Bash"), mode="a")
        self.silent()  # work again, inside the half hour
        self.mark(age=31 * 60, offset=self.held()["offset"])
        self.spoke()  # the same work, once the half hour is over
        for name in ("Edit", "MultiEdit", "NotebookEdit", "Bash", "Agent"):
            with self.subTest(tool=name):
                self.mark(age=31 * 60)
                self.wrote(call(name), mode="a")
                self.spoke()

    def test_an_unset_key_is_silent(self) -> None:
        """Rule 1: off unless `sd.auto` names `threads`; nothing else is read, so even bad input is silent."""
        for value in (None, "push", "rule,enqueue,push"):
            with self.subTest(value=value):
                self.auto(value)
                self.silent()
        for text in ("{not json", "[]", json.dumps({"config": {"sd": {"auto": "threads,bogus"}}}),
                     json.dumps({"config": {"sd": []}})):
            with self.subTest(config=text):
                self.auto(None, text)
                self.silent()
        self.auto(None)
        result = self.stop(stdin="{not json")
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertFalse(self.marker.exists())
        self.auto("push,threads")
        self.spoke()

    def test_input_that_is_no_stop_payload_is_silent(self) -> None:
        """Rule 2."""
        for stdin in ("{not json", "[]", "null", ""):
            with self.subTest(stdin=stdin):
                result = self.stop(stdin=stdin)
                self.assertEqual((result.stdout, result.stderr), ("", ""))
        for payload in ({"hook_event_name": "SubagentStop"}, {"hook_event_name": "SessionEnd"},
                        {"session_id": "../outside"}, {"session_id": None}, {"transcript_path": None}):
            with self.subTest(payload=payload):
                self.silent(payload)
        self.assertFalse(self.marker.parent.exists())

    def test_stop_hook_active_is_silent_and_marks_collected(self) -> None:
        """Rule 3: the collection's own stop asks for no second one, and its calls are not work the next time."""
        self.spoke()
        asked = self.held()
        self.wrote(call("Bash"), call("Bash"), mode="a")  # the collection files its threads
        self.silent({"stop_hook_active": True})
        self.assertEqual(self.held(), {"at": asked["at"], "offset": self.transcript.stat().st_size})
        self.mark(age=31 * 60, offset=self.held()["offset"])
        self.silent()  # past the half hour: the collection's calls are behind the offset
        self.wrote(call("Edit"), mode="a")
        self.spoke()

    def test_another_hooks_continuation_is_silent_and_marks_nothing(self) -> None:
        """Rule 3, lead ruling 2026-12-25: `stop_hook_active` is true after any stop hook's block. With no marker
        of this hook's, or one older than the half hour, the stop is silent and the work stays to collect."""
        self.silent({"stop_hook_active": True})
        self.assertFalse(self.marker.exists())
        self.mark(age=31 * 60, offset=0)
        before = self.held()
        self.silent({"stop_hook_active": True})
        self.assertEqual(self.held(), before)
        self.spoke()

    def test_an_agent_id_is_silent(self) -> None:
        """Rule 4: a subagent or a teammate files no thread of its lead's. Each form is silent, also when a stop
        hook continued it and the lead's marker is young: a teammate shares its lead's session id."""
        inside = self.transcript.parent / SESSION / "subagents" / "agent-example-0000.jsonl"
        inside.parent.mkdir(parents=True)
        inside.write_text(call("Write") + "\n", encoding="utf-8")
        for payload in ({"agent_id": "example-0000"}, {"agent_transcript_path": str(inside)},
                        {"transcript_path": str(inside)}):
            with self.subTest(payload=sorted(payload)):
                self.silent(payload)
                self.assertFalse(self.marker.exists())
        self.mark(age=60, offset=0)
        before = self.held()
        for payload in ({"agent_id": "example-0000"}, {"transcript_path": str(inside)}):
            with self.subTest(continued=sorted(payload)):
                self.silent({**payload, "stop_hook_active": True})
                self.assertEqual(self.held(), before)

    def test_a_print_run_a_builder_and_a_job_stay_silent(self) -> None:
        """Rules 5 to 7, on the 13 keys a `claude -p` run's payload held: no caller reads a collection as its reply."""
        self.silent(CLAUDE_CODE_ENTRYPOINT="sdk-cli")
        self.silent(SD_BUILD_RUN="example-run")
        self.silent(OTEL_RESOURCE_ATTRIBUTES="service.name=example,sd.job=example-job")
        self.assertFalse(self.marker.exists())
        self.spoke(OTEL_RESOURCE_ATTRIBUTES="service.name=example")

    def test_an_attribute_whose_key_only_ends_in_sd_job_is_no_job(self) -> None:
        """Rule 6 (lead review, sd:15857): `other.sd.job=dev` holds `sd.job=`, and an interactive session with that
        attribute was read as a scheduled run and got no collection."""
        self.spoke(OTEL_RESOURCE_ATTRIBUTES="service.name=example,other.sd.job=dev")

    def test_an_entrypoint_other_than_cli_is_silent(self) -> None:
        """Rule 7: a surface whose value was never read gets no collection."""
        for value in ("", "claude-desktop", "sdk-ts", "CLI"):
            with self.subTest(entrypoint=value):
                self.silent(CLAUDE_CODE_ENTRYPOINT=value)
        self.assertFalse(self.marker.exists())

    def test_background_work_is_silent(self) -> None:
        """Rule 8: a lead that waits on builders stops again, so it is not asked at every turn."""
        self.silent({"background_tasks": [{"id": "example"}]})
        self.silent({"session_crons": [{"id": "example"}]})
        self.assertFalse(self.marker.exists())

    def test_a_reading_session_is_silent(self) -> None:
        """Rule 10: no writing call since the last collection is no work."""
        reads = (call("Read"), call("Grep"), json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_use", "name": "Write"}]}}), "{not json", json.dumps([1]), json.dumps({"type": "assistant"}),
            json.dumps({"type": "assistant", "message": {"content": "Write"}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": []}]}}))
        self.wrote(*reads)
        self.silent()
        self.assertFalse(self.marker.exists())
        self.wrote(call("Write"))
        self.mark(age=31 * 60)  # the call sits before the offset
        self.wrote(*reads, mode="a")
        self.silent()

    def test_a_call_whose_line_holds_a_line_separator_is_work(self) -> None:
        """sd:15932: U+2028 may stand unescaped inside a JSON string, and splitting there hid the call."""
        self.wrote(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Next.\u2028\x85"}, {"type": "tool_use", "name": "Write"}]}}, ensure_ascii=False))
        self.spoke()

    def test_a_long_or_a_replaced_transcript_counts_from_what_it_can_read(self) -> None:
        """More than 2 MB past the offset counts as work; a transcript smaller than the offset is read whole."""
        self.wrote(*[json.dumps({"type": "user", "pad": "x" * 1000})] * 2200)
        self.spoke()
        self.wrote(call("Write"))
        self.mark(age=31 * 60, offset=10_000_000)
        self.spoke()

    def test_a_broken_marker_and_a_raised_error_let_the_session_stop(self) -> None:
        """Fail open: a marker that does not read counts as none, and any error exits 0 with one line."""
        self.marker.parent.mkdir(parents=True)
        for text in ("{not json", "[]", json.dumps({"at": "soon"}), json.dumps({"at": 1})):
            with self.subTest(marker=text):
                self.marker.write_text(text, encoding="utf-8")
                self.spoke()
        self.mark(age=31 * 60)
        result = self.stop({"transcript_path": str(self.root / "no-such.jsonl")})
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("sd-session-threads: letting the session stop", result.stderr)
        self.marker.unlink()
        self.marker.parent.rmdir()
        self.marker.parent.parent.mkdir(parents=True, exist_ok=True)
        self.marker.parent.write_text("a file where the marker folder goes", encoding="utf-8")
        result = self.stop()  # the marker cannot be written, so the hook does not speak
        self.assertEqual(result.stdout, "")
        self.assertIn("sd-session-threads: letting the session stop", result.stderr)

    def test_speaking_removes_markers_older_than_a_week(self) -> None:
        old, recent = self.marker.with_name("old-session.json"), self.marker.with_name("recent-session.json")
        self.marker.parent.mkdir(parents=True)
        for path, days in ((old, 8), (recent, 6)):
            path.write_text("{}", encoding="utf-8")
            os.utime(path, (time.time() - days * 86400,) * 2)
        self.spoke()
        self.assertEqual((old.exists(), recent.exists(), self.marker.exists()), (False, True, True))

    def test_a_silent_run_imports_no_sd_db(self) -> None:
        """The cost of a stop: with the key off or on, a silent path loads `sd_lib` and no `sd_db`."""
        probe = ("import runpy, sys\n"
                 "try:\n    runpy.run_path(sys.argv[1], run_name='__main__')\n"
                 "except SystemExit:\n    pass\n"
                 "print(sorted(name for name in sys.modules if name == 'sd_db' or name.startswith(('sd_db.', 'sd_'))))")
        document = json.dumps({**KEYS, "transcript_path": str(self.transcript), "background_tasks": [{"id": "x"}]})
        for value in (None, "threads"):
            with self.subTest(auto=value):
                self.auto(value)
                result = subprocess.run(  # nosec B603 - fixed argv, a scratch HOME
                    [sys.executable, "-c", probe, str(HOOK)], input=document, capture_output=True, text=True,
                    timeout=30, check=False, env=clean_environment(**self.scratch()))
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(result.stdout.strip(), "['sd_lib']")


    def test_the_text_names_a_section_the_reference_holds(self) -> None:
        """The hook points at a heading: a rename of one without the other fails here."""
        self.assertIn('the section "Unprompted" of', self.spoke())
        reference = (REPO_ROOT / "skills" / "sd-next" / "references" / "open-threads.md").read_text(encoding="utf-8")
        self.assertIn("\n## Unprompted\n", reference)
        help_page = (REPO_ROOT / "docs" / "installation.md").read_text(encoding="utf-8")
        self.assertIn("`Stop`, for `sd-session-threads`", help_page)


if __name__ == "__main__":
    unittest.main()
