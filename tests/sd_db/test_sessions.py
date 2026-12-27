"""The session registry (pack sd:6024): which session holds which worktree, on which machine.

Each test writes real heartbeat rows into a scratch database and real git
worktrees under a scratch folder; times are handed in, nothing sleeps.
"""

from __future__ import annotations

import json
import subprocess  # nosec B404 - fixed argv: git and the hook
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import sd_db
from sd_db import retention, sessions
from sd_db.writes import create_item, record_state

from tests.clean_env import clean_environment

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOK = REPO_ROOT / "bin" / "sd-session-beat"
T0 = "2026-10-25T10:00:00+00:00"
T1 = "2026-10-25T10:00:30+00:00"
T2 = "2026-10-25T10:02:00+00:00"
LATE = "2026-10-26T10:00:01+00:00"
HUB, SATELLITE = "hub", "satellite"


def git(*args: str) -> str:
    env = {**clean_environment(), "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.test",
           "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.test"}
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


class Registry(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        sd_db.initialise(home=self.home)
        self.db = sd_db.connect(sd_db.default_path(self.home), write=True)
        self.addCleanup(self.db.close)
        self.repo = self.root / "repo"
        git("init", "-q", "-b", "main", str(self.repo))
        git("-C", str(self.repo), "commit", "-q", "--allow-empty", "-m", "first")

    def worktree(self, name: str, branch: str) -> Path:
        tree = self.root / "worktrees" / name
        git("-C", str(self.repo), "worktree", "add", "-q", "-b", branch, str(tree))
        return tree

    def beat(self, session: str, *trees: Path, machine: str = HUB, now: str = T0) -> bool:
        found = sessions.worktrees([str(tree) for tree in trees])
        return sessions.beat(self.db, session, machine=machine, cwd=str(self.root), found=found, now=now)

    def holders(self, tree: Path, machine: str = HUB, now: str = T1, **kwargs) -> list[str]:
        return [entry["session"] for entry in sessions.holders(self.db, str(tree), machine=machine, now=now, **kwargs)]

    def rows(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM state WHERE kind = 'heartbeat' AND key LIKE 'session:%'").fetchone()[0]


class Worktrees(Registry):
    def test_a_path_in_a_linked_worktree_names_it_its_repository_branch_and_item(self):
        tree = self.worktree("pack-session-registry-6024", "session-registry-6024")
        (tree / "lib").mkdir()
        found = sessions.worktrees([str(tree / "lib" / "new-file.py")])
        self.assertEqual(found, [{"path": str(tree), "repo": str(self.repo), "branch": "session-registry-6024",
                                  "item": 6024}])

    def test_a_build_branch_names_its_lead_builds_item_not_the_build(self):
        """pack sd:8125: build/sd-<n> carries the bundle's lead build id, not an item id."""
        other = [create_item(self.db, kind="task", title=f"Unrelated {n}", status="ready") for n in range(3)][-1]
        item = create_item(self.db, kind="task", title="Lead item", status="ready")
        self.db.execute("INSERT INTO build (item, role, status, scope) VALUES (?, 'author', 'queued', 'item')",
                        (item,))
        lead = self.db.execute("SELECT MAX(id) FROM build").fetchone()[0]
        self.assertNotEqual(lead, item)
        tree = self.worktree("pack-build", f"build/sd-{lead}")
        self.assertIsNone(sessions.worktrees([str(tree)])[0]["item"], "no database, no item named")
        self.assertEqual(sessions.worktrees([str(tree)], self.db)[0]["item"], item)
        gone = self.worktree("pack-build-gone", f"build/sd-{other + lead + 100}")
        self.assertIsNone(sessions.worktrees([str(gone)], self.db)[0]["item"], "no build, no item named")

    def test_an_explicit_sd_number_wins_over_a_later_number(self):
        """pack sd:15116 review: `sd-14233-retry-2` names item 14233, not 2; a branch with no `sd` keeps its last."""
        cases = {"sd-14233-retry-2": 14233, "fix/sd-15116-v2": 15116, "review/sd5106-x-7": 5106,
                 "session-registry-6024": 6024, "b5106-sessions": 5106, "no-number-here": None}
        self.assertEqual(cases, {branch: sessions.item_of(branch) for branch in cases})

    def test_a_main_checkout_or_a_plain_folder_holds_nothing(self):
        (self.root / "plain").mkdir()
        self.assertEqual(sessions.worktrees([str(self.repo), str(self.root / "plain"), "/"]), [])

    def test_a_bash_command_names_its_paths(self):
        payload = {"cwd": "/somewhere", "tool_input": {"command": "cd /a/b && git -C ~/c status; make check X='/d/e'"}}
        self.assertEqual(sessions.touched(payload), ["/somewhere", "/a/b", "~/c", "/d/e"])
        self.assertEqual(sessions.touched({"tool_input": {"file_path": "/x/y.py"}}), ["/x/y.py"])

    def test_a_quoted_or_relative_bash_path_is_read_whole(self):
        """pack sd:6152: a quoted path with a space was cut at the space, a relative one was dropped.
        A relative path resolves against the payload's cwd, or the folder a `cd` before it named."""
        def paths(command: str, cwd: str | None = "/w/base") -> list[str]:
            return sessions.touched({"cwd": cwd, "tool_input": {"command": command}})[1 if cwd else 0:]

        self.assertEqual(paths('make -C "/tmp/work trees/pack" check'), ["/tmp/work trees/pack"])
        self.assertEqual(paths("make -C ../worktrees/pack check"), ["/w/worktrees/pack"])
        self.assertEqual(paths("cd /a/b && git -C ./c status"), ["/a/b", "/a/b/c"])
        self.assertEqual(paths("PYTHONPATH=.ci/pack/lib:lib:/x/lib python3"), ["/w/base/.ci/pack/lib", "/x/lib"])
        self.assertEqual(paths("git -C ../pack status", cwd=None), [])
        self.assertEqual(paths("curl https://example.test/a/b"), [])
        self.assertEqual(paths("pytest --rootdir=/r/s --co -k a/b"), ["/r/s", "/w/base/a/b"])

    def test_a_quoted_script_is_read_for_its_paths(self):
        """pack sd:6152 review: shlex made a quoted script one word, read whole as a relative filename, so
        `sh -c 'cd <worktree> && ...'` held no worktree. A word that is a script is read as a command again."""
        def paths(command: str) -> list[str]:
            return sessions.touched({"cwd": "/w/base", "tool_input": {"command": command}})[1:]

        self.assertEqual(paths("sh -c 'cd /tmp/worktrees/pack && make test'"), ["/tmp/worktrees/pack"])
        self.assertEqual(paths('bash -lc "cd ../pack && make"'), ["/w/pack"])
        self.assertEqual(paths("zsh -c 'make -C /a/b check'"), ["/a/b"])
        self.assertEqual(paths("sh -c '/usr/bin/make -C /a/b'"), ["/usr/bin/make", "/a/b"])
        self.assertEqual(paths("python3 -c \"import os; os.listdir('/p/q')\""), ["/p/q"])
        self.assertEqual(paths("node -e \"require('fs').readdirSync('/n/m')\""), ["/n/m"])
        self.assertEqual(paths('eval "cd /e/f && ls"'), ["/e/f"])
        self.assertEqual(paths("python3 - <<'EOF'\nprint(open(\"/h/d x\").read())\nEOF"), ["/h/d x"])
        self.assertEqual(paths("python3 - <<'EOF'\nprint(\"it's /h/e\")\nEOF"), ["/h/e"])
        self.assertEqual(paths('git commit -m "fix the /a/b path"'), ["/a/b"])
        self.assertEqual(paths("echo \"/a/b; cd /c\""), ["/a/b", "/c"])
        self.assertEqual(paths('make -C "/tmp/work trees/pack" check'), ["/tmp/work trees/pack"])

    def test_touched_holds_on_extreme_commands(self):
        """Property: any command string returns bounded absolute or home paths and never raises."""
        cases = ["", " ", "'", '"', "\\", "''\"\"", "'unclosed /a", '"a \'b\' "/c d"', "$(cd /e && ls ../f)",
                 "/" * 5000, "x " * 20000 + "/late", "a" * 1_000_000, "'" + "/b" * 500_000,
                 "cd /ü/ñ && ls ./日本 '/😀 x'", "a\x00b /n\x00ul",
                 "echo \"'\\\"/q\\\"'\"", ";;&&||<<>>((", "cd", "cd ''", "-C", "=:=:", "~", "~/", "../" * 3000]
        cases += ["".join(chr(c) for c in range(start, start + 400)) for start in (0, 0x2000, 0x10000)]
        cases += ["sh -c '" + "cd /a && " * 3000 + "'", "bash -c " + "'(" * 8000, "eval " + "\"$(" * 4000,
                  "sh -c \"sh -c 'sh -c \\\"sh -c /deep\\\"'\"", "python3 -c \"print('/ü x')\"",
                  "node -e " + "'" + "x y " * 6000 + "'", "cat <<'EOF'\nit's /h\n" + "a b\n" * 5000 + "EOF",
                  "sh -c ''", "eval", "-c", "sh -c '\x00/n'"]
        for command in cases:
            with self.subTest(command=command[:40]):
                found = sessions.touched({"cwd": "/w/base", "tool_input": {"command": command}})
                self.assertLessEqual(len(found), 1 + sessions.MAX_COMMAND_PATHS)
                for path in found:
                    self.assertIsInstance(path, str)
                    self.assertTrue(path.startswith(("/", "~/")), path)
        self.assertEqual(sessions.touched({"cwd": "/w", "tool_input": {"command": "cd /ü/ñ && ls ./日本 '/😀 x'"}}),
                         ["/w", "/ü/ñ", "/ü/ñ/日本", "/😀 x"])


class Beats(Registry):
    def test_a_beat_is_one_row_per_session(self):
        one, two = self.worktree("one", "feat/one"), self.worktree("two", "feat/two")
        self.assertTrue(self.beat("session-a", one, now=T0))
        self.assertTrue(self.beat("session-a", two, now=T1))
        self.assertEqual(self.rows(), 1)
        self.assertEqual((self.holders(one), self.holders(two)), (["session-a"], ["session-a"]))

    def test_a_beat_inside_a_minute_with_nothing_new_writes_nothing(self):
        one = self.worktree("one", "feat/one")
        self.assertTrue(self.beat("session-a", one, now=T0))
        self.assertFalse(self.beat("session-a", one, now=T1))
        self.assertTrue(self.beat("session-a", one, now=T2))
        self.assertEqual(sessions.live(self.db, now=T2)[0]["beat"], T2)

    def test_a_mention_named_again_inside_a_beats_minute_is_as_new_as_its_last_naming(self):
        """sd:14984: a beat for another tree keeps the row fresh; the skip must not leave this mention's time old."""
        one, two = self.worktree("one", "feat/one"), self.worktree("two", "feat/two")
        mention = [{**entry, "mention": True} for entry in sessions.worktrees([str(one)])]

        def named(now: str) -> bool:
            return sessions.beat(self.db, "session-a", machine=HUB, cwd=None, found=mention, now=now)

        self.assertTrue(named("2026-10-25T07:59:00+00:00"))
        self.beat("session-a", two, now=T0)
        self.assertEqual(self.holders(one, now=T0), [])
        self.assertTrue(named(T1))
        self.assertEqual(self.holders(one, now="2026-10-25T11:59:00+00:00"), ["session-a"])
        self.assertFalse(named("2026-10-25T10:00:45+00:00"))

    def test_a_stale_beat_holds_nothing(self):
        one = self.worktree("one", "feat/one")
        self.beat("session-a", one, now=T0)
        self.assertEqual(self.holders(one, now=LATE), [])
        self.assertEqual(sessions.live(self.db, now=LATE), [])

    def test_a_session_that_works_on_elsewhere_does_not_renew_a_hold(self):
        """sd:15959: a session's beat, renewed all day in the main checkout, kept a tree it left a day ago.
        A hold whose own time does not read falls back to its row's beat: unknown keeps the tree."""
        one, two = self.worktree("one", "feat/one"), self.worktree("two", "feat/two")
        self.beat("session-a", one, now=T0)
        self.beat("session-a", two, now="2026-10-26T09:00:00+00:00")
        self.assertEqual(self.holders(one, now="2026-10-26T09:59:00+00:00"), ["session-a"])
        self.assertEqual((self.holders(one, now=LATE), self.holders(two, now=LATE)), ([], ["session-a"]))
        for stamp in ('"no time"', "null", "7"):
            with self.subTest(stamp):
                self.db.execute("UPDATE state SET body = json_set(body, '$.worktrees[1].at', json(?))", (stamp,))
                self.assertEqual(self.holders(one, now=LATE), ["session-a"])

    def test_a_write_just_after_a_beat_elsewhere_renews_an_old_hold(self):
        """sd:15959 review: the beat of another tree throttled the write, and the old hold then ran out under it."""
        one, two = self.worktree("one", "feat/one"), self.worktree("two", "feat/two")
        for case, payload in (("edit", {"tool_name": "Edit", "tool_input": {"file_path": str(one / "a.py")}}),
                              ("cwd", {"tool_name": "Bash", "cwd": str(one), "tool_input": {"command": "make"}})):
            with self.subTest(case):
                self.beat(case, one, now=T0)
                self.beat(case, two, now="2026-10-26T12:00:00+00:00")
                self.assertEqual(self.holders(one, now="2026-10-26T12:00:05+00:00"), [])
                for now, wrote in (("2026-10-26T12:00:10+00:00", True), ("2026-10-26T12:00:20+00:00", False)):
                    self.assertEqual(sessions.beat(self.db, case, machine=HUB, cwd=str(self.root), now=now,
                                                   found=sessions.held_by(payload)), wrote)
                    self.assertEqual(self.holders(one, now=now), [case])
                sessions.end(self.db, case)

    def test_a_mention_adds_two_hours_to_a_hold_and_never_a_day(self):
        """sd:16006: `git -C <tree> status` renewed a full hold for a day. The tree is free `ends` hours after the
        first write, whichever of the hold and the last mention runs out later."""
        one, two = self.worktree("one", "feat/one"), self.worktree("two", "feat/two")

        def at(hours: float) -> str:
            return (datetime.fromisoformat(T0) + timedelta(hours=hours)).isoformat(timespec="seconds")

        for case, touches, ends in (("early", [(1, True)], 24), ("late", [(23, True)], 25),
                                    ("again", [(1, True), (2, True), (23, True), (24.5, True)], 26.5),
                                    ("after the hold", [(30, True)], 32), ("a write after", [(1, True), (3, False)], 27),
                                    ("a mention first", [(-1, True), (0, False), (1, True)], 24)):
            with self.subTest(case):
                for hours, mention in sorted([(0, False), *touches]):
                    self.beat(case, two, now=at(hours - 0.1))
                    found = [{**entry, **({"mention": True} if mention else {})} for entry in sessions.worktrees([str(one)])]
                    sessions.beat(self.db, case, machine=HUB, cwd=None, found=found, now=at(hours))
                self.beat(case, two, now=at(ends))
                around = self.holders(one, now=at(ends - 0.1)), self.holders(one, now=at(ends + 0.1))
                sessions.end(self.db, case)
                self.assertEqual(around, ([case], []))

    def test_a_mention_of_a_hold_whose_time_does_not_read_keeps_the_hold(self):
        """sd:16006: unknown keeps the tree, by its row's beat, after a mention as before one."""
        one = self.worktree("one", "feat/one")
        mention = [{**entry, "mention": True} for entry in sessions.worktrees([str(one)])]
        self.beat("session-a", one, now=T0)
        self.db.execute("UPDATE state SET body = json_remove(body, '$.worktrees[0].at')")
        for now in (T2, "2026-10-25T11:00:00+00:00"):
            sessions.beat(self.db, "session-a", machine=HUB, cwd=None, found=mention, now=now)
        self.assertEqual(self.holders(one, now="2026-10-26T09:00:00+00:00"), ["session-a"])

    def test_two_sessions_hold_one_worktree(self):
        one = self.worktree("one", "feat/one")
        self.beat("session-a", one)
        self.beat("session-b", one)
        self.assertEqual(sorted(self.holders(one)), ["session-a", "session-b"])
        self.assertEqual(sessions.end(self.db, "session-a"), 1)
        self.assertEqual(self.holders(one), ["session-b"])
        self.assertEqual(self.holders(one, exclude=("session-b",)), [])

    def test_another_machines_session_holds_nothing_here(self):
        one = self.worktree("one", "feat/one")
        self.beat("session-s", one, machine=SATELLITE)
        self.assertEqual(self.holders(one, machine=HUB), [])
        self.assertEqual(self.holders(one, machine=SATELLITE), ["session-s"])

    def test_the_prune_deletes_a_stale_session_row_and_keeps_the_rest(self):
        one = self.worktree("one", "feat/one")
        self.beat("session-old", one, now=T0)
        self.beat("session-new", one, now="2026-10-26T09:00:00+00:00")
        record_state(self.db, "heartbeat", key="cron-report:probe", body={}, timestamp=T0)
        removed = retention.compact_heartbeats(self.db, now=datetime.fromisoformat(LATE).astimezone(UTC))
        self.assertEqual(removed, 1)
        keys = {row[0] for row in self.db.execute("SELECT key FROM state WHERE kind = 'heartbeat'")}
        self.assertEqual(keys, {"session:session-new", "cron-report:probe"})


class Hook(Registry):
    def hook(self, payload: dict, home: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(  # nosec B603 - fixed argv, a scratch HOME
            [sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True,
            env=clean_environment(HOME=str(home or self.home)), check=False)

    def test_a_tool_call_in_a_worktree_holds_it_and_the_session_end_frees_it(self):
        tree = self.worktree("one", "feat/sd-77")
        done = self.hook({"hook_event_name": "PreToolUse", "session_id": "session-a", "cwd": str(self.root),
                          "tool_name": "Bash", "tool_input": {"command": f"cd {tree} && make check"}})
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
        found = sessions.live(self.db)
        self.assertEqual([(entry["session"], entry["item"]) for entry in found], [("session-a", 77)])
        self.assertEqual([entry["path"] for entry in found[0]["worktrees"]], [str(tree)])
        self.hook({"hook_event_name": "SessionEnd", "session_id": "session-a"})
        self.assertEqual(sessions.live(self.db), [])

    def call(self, tool: str, tool_input: dict, cwd: Path | None = None) -> None:
        done = self.hook({"hook_event_name": "PreToolUse", "session_id": "session-a", "cwd": str(cwd or self.root),
                          "tool_name": tool, "tool_input": tool_input})
        self.assertEqual((done.returncode, done.stderr), (0, ""))

    def held_after(self, tree: Path, hours: float) -> bool:
        later = (datetime.now(UTC) + timedelta(hours=hours)).isoformat(timespec="seconds")
        return any(entry["path"] == str(tree) for session in sessions.live(self.db, now=later)
                   for entry in session["worktrees"])

    def test_a_named_tree_is_held_for_two_hours(self):
        """sd:14984: a `[ -d ]` test and `git -C <tree> status` held a merged, clean tree for a day.
        sd:15959: so did `sh -c '...'` round the same reads. No command line says what it works in."""
        for name, tool, given in (("bash", "Bash", {"command": "[ -d {0} ] && git -C {0} status 2>/dev/null | head -5"}),
                                  ("rtk", "Bash", {"command": "rtk git -C {0} --no-pager log --oneline\nls {0}"}),
                                  ("script", "Bash", {"command": "rtk proxy sh -c 'for t in {0}; do git -C {0} status; done'"}),
                                  ("cd", "Bash", {"command": "cd {0} && git status"}),
                                  ("redirect", "Bash", {"command": "echo x > {0}/notes"}),
                                  ("commit", "Bash", {"command": "git -C {0} commit -m x"}),
                                  ("read", "Read", {"file_path": "{0}/README.md"})):
            with self.subTest(name):
                tree = self.worktree(name, f"feat/{name}")
                self.call(tool, {key: value.format(tree) for key, value in given.items()})
                self.assertEqual((self.held_after(tree, 1.9), self.held_after(tree, 2.1)), (True, False))

    def test_a_cwd_or_a_write_holds_a_tree_for_a_day(self):
        for name, tool, given in (("edit", "Edit", {"file_path": "{0}/README.md"}),
                                  ("notebook", "NotebookEdit", {"notebook_path": "{0}/a.ipynb"}),
                                  ("other", "SomeNewWriter", {"path": "{0}/a"})):
            with self.subTest(name):
                tree = self.worktree(name, f"feat/{name}")
                self.call(tool, {key: value.format(tree) for key, value in given.items()})
                self.assertTrue(self.held_after(tree, 23))
        inside = self.worktree("inside", "feat/inside")
        self.call("Bash", {"command": "git status"}, cwd=inside)
        self.assertTrue(self.held_after(inside, 23))

    def test_a_write_within_a_minute_of_a_mention_still_holds_and_a_later_mention_keeps_it(self):
        """The one-beat-a-minute skip must not drop the write, nor a mention demote it."""
        tree = self.worktree("one", "feat/one")
        self.call("Read", {"file_path": f"{tree}/README.md"})
        self.call("Edit", {"file_path": f"{tree}/README.md"})
        self.assertTrue(self.held_after(tree, 23))
        mention = [{**entry, "mention": True} for entry in sessions.worktrees([str(tree)])]
        later = (datetime.now(UTC) + timedelta(hours=1)).isoformat(timespec="seconds")
        sessions.beat(self.db, "session-a", machine=HUB, cwd=None, found=mention, now=later)
        self.assertTrue(self.held_after(tree, 23))

    def teammate_call(self, command: str, **fields) -> dict:
        return {"hook_event_name": "PreToolUse", "session_id": "session-a", "agent_id": "agent-1",
                "cwd": str(self.root), "tool_name": "Bash",
                "tool_input": {"command": command, "description": "Note it", "timeout": 600000}, **fields}

    def test_a_teammates_sd_call_gets_its_mark_and_keeps_the_rest_of_its_input(self):
        """pack sd:6046: a teammate shares its lead's session id; the payload's `agent_id` tells it apart."""
        done = self.hook(self.teammate_call("cd /tmp && sd task note 7 'Done' --kind decision"))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        printed = json.loads(done.stdout)["hookSpecificOutput"]
        self.assertEqual(printed, {"hookEventName": "PreToolUse", "updatedInput": {
            "command": "export SD_AGENT_SESSION=session-a:agent-1; cd /tmp && sd task note 7 'Done' --kind decision",
            "description": "Note it", "timeout": 600000}})
        self.assertEqual([entry["session"] for entry in sessions.live(self.db)], ["session-a"])

    def test_the_mark_names_sd_and_sd_commands_by_name_or_path_only(self):
        """pack sd:6046: a call that runs no `sd` is not rewritten, so its permission check is the same."""
        for command in ("sd task show 7", "bin/sd task note 7 x", "~/.local/bin/sd-ship lane status",
                        "make test; sd-review -C /tmp", "(sd today)"):
            with self.subTest(command=command):
                self.assertTrue(self.hook(self.teammate_call(command)).stdout)
        for command in ("ls ~/repos/platypeeps/sd-workflow/bin", "git log --grep sd:6046", "echo sdx",
                        "cat sd_work.py"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(self.teammate_call(command)).stdout, "")

    def test_the_lead_another_tool_or_an_unsafe_id_gets_no_mark(self):
        """pack sd:6046: the lead's payload has no `agent_id`; an id outside the safe set never reaches a shell."""
        lead = self.teammate_call("sd task note 7 x")
        del lead["agent_id"]
        for payload in (lead, self.teammate_call("sd task note 7 x", tool_name="Edit"),
                        self.teammate_call("sd task note 7 x", agent_id="a1; rm -rf ~"),
                        self.teammate_call("sd task note 7 x", session_id="s$(id)"),
                        self.teammate_call("sd task note 7 x", hook_event_name="SessionEnd")):
            with self.subTest(payload=payload):
                done = self.hook(payload)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))

    def test_an_unreadable_database_still_marks_a_teammates_call(self):
        """pack sd:6046: the mark needs no database; a failed beat leaves it in place."""
        empty = self.root / "empty-home"
        empty.mkdir()
        done = self.hook(self.teammate_call("sd task show 7"), home=empty)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("SD_AGENT_SESSION=session-a:agent-1", done.stdout)

    def test_an_unreadable_database_is_silent(self):
        empty = self.root / "empty-home"
        empty.mkdir()
        done = self.hook({"hook_event_name": "PreToolUse", "session_id": "session-a"}, home=empty)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
