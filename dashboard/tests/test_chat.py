"""Chat (sd:5294): the right pane's question goes to one bounded, read-only `claude -p`, and its answer comes back.

`claude` is test_claude_env's shell double, named by `CLAUDE_BIN`: it journals its argv, stdin, working directory and
the token it saw, then prints the reply the test set. `HOME` is a disposable folder, so the operator's own
`~/.config/shell/env.sh` is never sourced and no test reaches claude.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import chat, claude_env, help_screen, places, v2
from sd_dashboard.v2 import pages as registry
from sd_dashboard.v2 import plugins as v2_plugins
from sd_dashboard.v2.pages import Area, Page
from sd_db import upsert_repo
from sd_db.testing import patience
from support import bound_from
from test_claude_env import DOUBLE
from test_workflow_actions import BrowserSession

REPLY = "The next step is the review of sd:12.\n"
#: The pack's documentation, the one folder a run reads outside its checkout (sd:16197).
DOCS = Path(__file__).resolve().parents[2] / "docs"
ARGV = ["-p", "--model", "sonnet", "--restricted", "--strict-mcp-config", "--tools", "Read,Grep,Glob",
        "--add-dir", str(DOCS), "--no-session-persistence"]


#: The longest `MODEL_TIMEOUT` a test here lets a hung run reach, and how long `bound_from` waits for its pid file.
HUNG_BOUND = 3
PID_WAIT = 10


class ChatCase(BrowserSession):
    #: A hung run spends the wait for its pid file, its bound and the kill inside one request; 5 s left a loaded gate
    #: about 2 s past the 3 s bound and the first ask timed out in `_read_status` (sd:7144).
    http_timeout = PID_WAIT + HUNG_BOUND + 12

    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        self.double, self.home = root / "double", root / "home"
        self.double.mkdir()
        self.home.mkdir()
        claude = root / "claude"
        claude.write_text(DOUBLE)
        claude.chmod(0o755)
        (self.double / "reply").write_text(REPLY)
        environment = patch.dict(os.environ, {"CLAUDE_BIN": str(claude), "DOUBLE_DIR": str(self.double),
                                              "HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("DOUBLE_TOKEN", None)
        self.addCleanup(self.reap)

    def reap(self):
        for name in ("pid", "escaped"):
            try:
                os.kill(int((self.double / name).read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass

    def hung(self):
        """The double hangs, and a run's bound counts from its child's pid file (sd:6299)."""
        (self.double / "hang").write_text("")
        return bound_from(claude_env, self.double / "pid")

    def ask(self, **body):
        return self.post("/api/chat", {"scope": "fleet", "page": "Today", "text": "What is next?", **body})

    def ran(self) -> bool:
        return (self.double / "argv").exists()

    def cwd(self) -> Path:
        return Path((self.double / "cwd").read_text().strip())

    def stdin(self) -> str:
        return (self.double / "stdin").read_text()


class TheRequest(ChatCase):
    def test_a_question_gets_the_answer_of_a_read_only_run_and_writes_nothing(self):
        before = self.snapshot()
        status, _, answer = self.ask()
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer, {"answer": REPLY.strip(), "where": str(chat.CHECKOUT)})
        self.assertEqual((self.double / "argv").read_text().split("\n")[:-1], ARGV)
        self.assertEqual(self.cwd(), chat.CHECKOUT.resolve())
        stdin = self.stdin()
        self.assertTrue(stdin.startswith(chat.PROMPT), stdin)
        self.assertIn("Page: Today (scope: fleet)\n", stdin)
        self.assertTrue(stdin.endswith("Question:\nWhat is next?\n"), stdin)
        self.assertEqual(self.snapshot(), before)

    def test_the_prompt_sends_a_setup_question_to_the_docs_first_and_asks_for_the_page_address(self):
        self.assertEqual(self.ask()[0], 200)
        stdin = self.stdin()
        for part in (str(DOCS), "start from troubleshooting.md", help_screen.DOCS_SITE, "do not cover it"):
            self.assertIn(part, stdin)
        self.assertTrue((DOCS / "troubleshooting.md").is_file())

    def test_a_docs_folder_with_a_space_stays_one_argument_and_file_issue_gets_none(self):
        folder = self.home / "a b"
        folder.mkdir()
        with patch.object(chat, "DOCS", folder):
            self.assertEqual(self.ask()[0], 200)
        argv = (self.double / "argv").read_text().split("\n")
        self.assertEqual(argv[argv.index("--add-dir") + 1:][:2], [str(folder), "--no-session-persistence"])
        self.assertNotIn("--add-dir", claude_env.CLAUDE)

    def test_the_token_is_sourced_from_env_sh_on_the_same_line(self):
        (self.home / ".config" / "shell").mkdir(parents=True)
        (self.home / ".config" / "shell" / "env.sh").write_text("export DOUBLE_TOKEN=from-env-sh\n")
        self.assertEqual(self.ask()[0], 200)
        self.assertEqual((self.double / "token").read_text(), "from-env-sh")

    def test_the_question_reaches_no_shell(self):
        status, _, _ = self.ask(text="$(touch pwned) `touch pwned2`")
        self.assertEqual(status, 200)
        self.assertIn("Question:\n$(touch pwned) `touch pwned2`\n", self.stdin())
        self.assertEqual(sorted(p.name for p in chat.CHECKOUT.glob("pwned*")), [])
        self.assertNotIn("pwned", (self.double / "argv").read_text())

    def test_a_post_without_the_csrf_token_runs_nothing(self):
        status, _, _ = self.post("/api/chat", {"text": "What is next?"}, **{"X-SD-CSRF": "0" * 64})
        self.assertEqual(status, 403)
        self.assertFalse(self.ran())

    def test_a_bad_body_is_refused_and_runs_nothing(self):
        for body in ({"text": ""}, {"text": "   "}, {"text": "x" * (chat.TEXT_MAX + 1)}, {"text": 7},
                     {"text": "hi", "model": "opus"}, {"scope": "../etc", "text": "hi"},
                     {"text": "hi", "selected": {"item": "12"}}, {"text": "hi", "selected": {"item": 0}},
                     {"text": "hi", "selected": {"label": "x" * (chat.LABEL_MAX + 1)}},
                     {"text": "hi", "selected": {"cmd": "rm"}}, {"text": "hi", "selected": []}):
            with self.subTest(body=body):
                status, _, answer = self.post("/api/chat", body)
                self.assertEqual(status, 400, answer)
        self.assertFalse(self.ran())


class TheContext(ChatCase):
    def test_the_selected_item_is_read_here_and_its_repo_is_the_directory(self):
        checkout = Path(self.tmp.name) / "other"
        checkout.mkdir()
        item = self.item("Plan the review", kind="task", repo=self.repo(str(checkout)))
        self.note(item, "Pat wants the plan by Friday.", kind="comment")
        selected = {"id": f"t{item}", "type": "item", "label": f"#{item} Plan", "item": item}
        status, _, answer = self.ask(page="Tasks", scope="tasks", selected=selected)
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["where"], str(checkout))
        self.assertEqual(self.cwd(), checkout.resolve())
        stdin = self.stdin()
        self.assertIn(f"Selected row: item #{item} Plan (id t{item})\n", stdin)
        self.assertIn(f"# Selected item sd:{item}: Plan the review\n", stdin)
        self.assertIn("Pat wants the plan by Friday.", stdin)

    def test_an_item_whose_repo_is_gone_answers_503_and_runs_nothing(self):
        gone = str(Path(self.tmp.name) / "gone")
        item = self.item("Plan the review", kind="task", repo=self.repo(gone))
        status, _, answer = self.ask(scope="pack", selected={"id": "a", "type": "item", "label": "x", "item": item})
        self.assertEqual(status, 503)
        self.assertEqual(answer["error"], f"No answer: sd:{item} names {gone}, which is not a directory on this machine.")
        self.assertFalse(self.ran())

    def test_a_missing_item_answers_404_and_frees_the_lock(self):
        status, _, _ = self.ask(selected={"id": "a", "type": "item", "label": "x", "item": 999})
        self.assertEqual(status, 404)
        self.assertFalse(self.ran())
        self.assertEqual(self.ask()[0], 200)

    def test_the_pack_scope_runs_in_the_pack_checkout(self):
        pack = Path(self.tmp.name) / "pack"
        (pack / "lib").mkdir(parents=True)
        with patch("sd_dashboard.pack_library", return_value=pack / "lib"):
            status, _, answer = self.ask(scope="pack", page="Skills")
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.cwd(), pack.resolve())

    def test_an_areas_scope_runs_in_the_one_checkout_its_plugin_names(self):
        """sd:16355: the area's plugin names the checkout, in its `repos` key. With none registered, or two, the run is
        in the dashboard's own checkout: a guess would answer about the wrong one."""
        board, second = Path(self.tmp.name) / "board", Path(self.tmp.name) / "board-two"
        page = Page(section="Board", routes=("/board",), html="x.html", item="sd:16355", area=Area("box", realm="board"))
        with patch.object(registry, "PAGES", [*v2.CORE, page]), patch.object(places, "plugin_repos", return_value={"board": [f"{board}*"]}):
            self.assertEqual(chat.checkout(self.connection, "board", None), chat.CHECKOUT)
            for made in (board, second):
                made.mkdir()
            upsert_repo(self.connection, str(board))
            status, _, answer = self.ask(scope="board", page="Board")
            self.assertEqual((status, self.cwd()), (200, board.resolve()), answer)
            upsert_repo(self.connection, str(second))
            self.assertEqual(chat.checkout(self.connection, "board", None), chat.CHECKOUT)
        self.assertEqual(chat.checkout(self.connection, "board", None), chat.CHECKOUT, "no plugin, no such area")

    def test_an_areas_scope_whose_checkouts_did_not_read_answers_nothing_and_says_why(self):
        """Review of sd:16355: a failed read gave no checkout, so the run answered from the dashboard's own, unsaid."""
        board = Path(self.tmp.name) / "board"
        board.mkdir()
        upsert_repo(self.connection, str(board))
        page = Page(section="Board", routes=("/board",), html="x.html", item="sd:16355", area=Area("box", realm="board"))
        text, locked = "sd_dashboard.setting_rows.text", ValueError("database is locked")
        cases = (("the realms row", (None, "row", "not read: database is locked"), [{}], "database is locked"),
                 ("a skipped realm line", ("realm|board|Board", "row", ""), [{}], "line 1: not realm|"),
                 ("the plugin's key", (None, "row", ""), [locked], "board.repos did not read: database is locked"))
        for name, row, keys, why in cases:
            with self.subTest(name), patch.object(registry, "PAGES", [*v2.CORE, page]), patch(text, return_value=row), \
                    patch("sd_dashboard.pack_call", side_effect=keys), \
                    patch.object(v2_plugins, "LOADED", [{"prefix": "board", "repos_key": True}]), \
                    patch.object(places, "_REPOS", {"at": float("-inf"), "found": {}}):
                status, _, answer = self.ask(scope="board", page="Board")
                self.assertEqual(status, 503, answer)
                self.assertIn(why, answer["error"])
                self.assertFalse(self.ran(), "a run started")
        # A plugin that declares no such key is no failed read: the run is in the dashboard's own checkout.
        with patch.object(registry, "PAGES", [*v2.CORE, page]), patch(text, return_value=(None, "row", "")), \
                patch("sd_dashboard.pack_call", side_effect=locked), patch.object(v2_plugins, "LOADED", [{"prefix": "board", "repos_key": False}]), \
                patch.object(places, "_REPOS", {"at": float("-inf"), "found": {}}):
            self.assertEqual(chat.checkout(self.connection, "board", None), chat.CHECKOUT)


class OneAtATime(ChatCase):
    def test_a_request_outwaits_a_hung_run_and_its_kill(self):
        """sd:7144: a 5 s request gave up on a run that the server killed 3 s after its child started."""
        self.assertGreaterEqual(self.http_timeout, PID_WAIT + HUNG_BOUND + 10)

    def test_a_second_question_while_one_runs_is_refused(self):
        first = {}
        with self.hung(), patch.object(claude_env, "MODEL_TIMEOUT", HUNG_BOUND):
            thread = threading.Thread(target=lambda: first.update(answer=self.ask()))
            thread.start()
            deadline = time.monotonic() + patience(10)
            while not (self.double / "pid").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((self.double / "pid").exists(), "the first run never reached its hang")
            status, _, answer = self.ask(text="And then?")
            thread.join()
        self.assertEqual(status, 409)
        self.assertEqual(answer["error"], "A chat answer is still running; ask again when it is shown.")
        self.assertEqual(first["answer"][0], 504)

    def test_a_timeout_kills_the_run_and_frees_the_lock(self):
        with self.hung(), patch.object(claude_env, "MODEL_TIMEOUT", 1):
            status, _, answer = self.ask()
        self.assertEqual(status, 504)
        self.assertEqual(answer["error"], "No answer: claude -p gave no answer in 1 s.")
        self.assertTrue((self.double / "pid").exists(), "the run never reached its hang, so it wrote no pid file")
        pid = int((self.double / "pid").read_text())
        for _ in range(40):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail(f"the run's child {pid} outlived the timeout")
        (self.double / "hang").unlink()
        self.assertEqual(self.ask()[0], 200)

    def test_the_run_ends_by_its_own_alarm_when_no_dashboard_waits(self):
        # A restart leaves the run without the runner that would kill it; the line's alarm still ends it.
        (self.double / "hang").write_text("")
        with patch.object(claude_env, "MODEL_TIMEOUT", 0), patch.object(chat, "GRACE", 1):
            run = subprocess.Popen(["sh", "-c", chat.line()], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   start_new_session=True)
        try:
            code = run.wait(timeout=10)
        finally:
            if run.poll() is None:
                os.killpg(run.pid, signal.SIGKILL)
        self.assertEqual(code, -signal.SIGALRM)


class TheFailures(ChatCase):
    def test_a_failed_run_is_no_answer_and_names_its_last_line(self):
        (self.double / "exit").write_text("1")
        (self.double / "reply").write_text("Not logged in\n")
        status, _, answer = self.ask()
        self.assertEqual(status, 503)
        self.assertEqual(answer["error"], "No answer: claude -p exited 1: Not logged in.")

    def test_an_empty_reply_is_no_answer(self):
        (self.double / "reply").write_text("\n")
        status, _, answer = self.ask()
        self.assertEqual(status, 503)
        self.assertEqual(answer["error"], "No answer: claude -p answered nothing.")

    def test_a_path_under_home_shows_as_a_tilde(self):
        """sd:14379: an answer showed a full home log path. A path under HOME shows as ~; a longer folder name that
        starts with the home's, a path that only holds it further in, and HOME alone in a word stay as written."""
        home = str(self.home)
        (self.double / "reply").write_text(f"Log: {home}/logs/run.log, cwd {home}. Not {home}x/a or /private{home}/b.\n")
        status, _, answer = self.ask()
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["answer"], f"Log: ~/logs/run.log, cwd ~. Not {home}x/a or /private{home}/b.")

    def test_a_home_path_a_shell_would_not_expand_stays(self):
        """Review of sd:14379: a shell expands `~` only at a word's start, so a quoted path or one after `=` or `:`
        turned into a path that does not exist when pasted. Those stay; a bare word or one in backticks shortens."""
        home = str(self.home)
        reply = (f'cd "{home}/my dir" && cat \'{home}/a\' && X={home}/b PATH=/bin:{home}/c\n'
                 f"`{home}/d` ({home}/e)\n")
        (self.double / "reply").write_text(reply)
        status, _, answer = self.ask()
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["answer"], (f'cd "{home}/my dir" && cat \'{home}/a\' && X={home}/b PATH=/bin:{home}/c\n'
                                            "`~/d` (~/e)"))

    def test_a_sibling_folder_and_a_path_inside_a_quoted_string_stay(self):
        """Second review of sd:14379: `<home>.old/log` drew as `~.old/log`, another folder, and a path after a space
        inside quotes (`grep -F "cwd <home>/repos"`) took a `~` no shell expands there. Both stay. A sentence's
        closing period and an apostrophe in prose are no folder name and no quote: those paths still shorten."""
        home = str(self.home)
        kept = (f"cat {home}.old/log {home},v {home}:x\n"
                f'grep -F "cwd {home}/repos" run.log\n'
                f"sh -c 'cat {home}/a' and \"{home}\"\n")
        (self.double / "reply").write_text(kept + f"It's in {home}/logs, not {home}. Don't use ({home}/b).\n")
        status, _, answer = self.ask()
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["answer"], kept + "It's in ~/logs, not ~. Don't use (~/b).")

    def test_a_long_answer_is_cut(self):
        (self.double / "reply").write_text("x" * (chat.ANSWER_MAX + 50))
        status, _, answer = self.ask()
        self.assertEqual(status, 200)
        self.assertEqual(len(answer["answer"]), chat.ANSWER_MAX)
        self.assertTrue(answer["answer"].endswith("…"))
