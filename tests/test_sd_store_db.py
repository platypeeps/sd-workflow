"""`sd store` under the `db` driver: the rows are the source, through `sd_db.records` (sd:3975).

Every case runs `bin/sd` as a subprocess against a temporary home, whose
database the fixture creates, and a temporary vault that must stay empty:
under `db` the vault holds no base notes, and no verb writes one.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sd_db import connect, initialise, reads, records, workflow
from sd_db.database import local_path, transaction
from sd_db.writes import (
    add_note,
    create_item,
    reopen_note,
    resolve_note,
    set_item_fields,
    set_note_body,
    upsert_repo,
)

from tests.clean_env import clean_environment
from tests.test_sd_store import sd_module

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SD = REPO_ROOT / "bin" / "sd"

TIP = {
    "fields": ["status", "score", "my-rating", "slug", "url"],
    "initial-status": "inbox",
    "transitions": {"inbox": ["accepted", "declined"], "accepted": ["published", "declined"]},
    "human-only": {"decline": "declined"},
    "protected-fields": ["my-rating"],
    "unique-fields": ["slug"],
    "floor": {"score": 6},
    "sections": {"order": ["Tip", "Notes"], "template": "templates/tip.md"},
}
MAP = {"inbox": "planning", "accepted": "ready", "published": "done", "declined": "done"}
TEMPLATE = "# {{title}}\n\n## Tip\n\n## Notes\n"


class DbStoreFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        initialise(local_path(self.home))

    def run_sd(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SD), *args], capture_output=True, text=True,
                              env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.tmp / "config"),
                                                    OBSIDIAN_VAULT=str(self.vault)))

    def ok(self, *args: str) -> subprocess.CompletedProcess[str]:
        done = self.run_sd(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def refused(self, *args: str, says: str) -> None:
        before = self.state()
        done = self.run_sd(*args)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(says, done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(self.state(), before)

    def plugin(self, *, driver: str = "db", workflow: object = None, register: bool = True) -> pathlib.Path:
        root = self.tmp / "plugin"
        (root / "templates").mkdir(parents=True, exist_ok=True)
        (root / "templates" / "tip.md").write_text(TEMPLATE, encoding="utf-8")
        manifest = {"prefix": "pp", "interface": 1, "kinds": {"tip": TIP},
                    "store": {"driver": driver},
                    "workflow": {"tip": {"status": MAP}} if workflow is None else workflow}
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        if register:
            self.ok("plugin", "add", str(root))
        return root

    def rows(self) -> list[dict]:
        connection = connect(local_path(self.home))
        try:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM item WHERE source = 'vault' ORDER BY id")]
        finally:
            connection.close()

    def notes(self, item: int) -> list[tuple[str, str]]:
        connection = connect(local_path(self.home))
        try:
            return [(row["kind"], row["body"]) for row in connection.execute(
                "SELECT kind, body FROM note WHERE item = ? ORDER BY id", (item,))]
        finally:
            connection.close()

    def state(self) -> tuple:
        rows = self.rows()
        return (rows, [self.notes(row["id"]) for row in rows], sorted(self.vault.rglob("*")))

    def add(self, title: str = "First tip", *extra: str) -> dict:
        self.ok("store", "add", "pp.tip", title, "--field", "score=7", *extra)
        return self.rows()[-1]


class AnApprovedMove(DbStoreFixture):
    """`sd store set KIND IDS status STAGE --approval Q`: an agent makes a human-only move the operator
    approved on the dashboard, for the rows the question lists (sd:14364)."""

    OPTIONS = "Option: Approve (Recommended)\nOption: Leave them"

    def setUp(self) -> None:
        super().setUp()
        self.plugin()
        self.ids = [self.add(title)["id"] for title in ("Old one", "Old two", "Old three")]
        with self.store() as connection:
            self.host = create_item(connection, kind="task", title="Clear the inbox", status="planning")

    @contextlib.contextmanager
    def store(self):
        connection = connect(local_path(self.home), write=True)
        try:
            yield connection
        finally:
            connection.close()

    def ask(self, *lines: str) -> int:
        body = "\n".join(["Decline these tips?", *lines, self.OPTIONS])
        with self.store() as connection:
            return add_note(connection, self.host, "question", body, session="agent-1")

    def listing(self, *ids: int, stage: str = "declined") -> str:
        with self.store() as connection:
            read = reads.revisions(connection, ids or self.ids)
        return f"Move to {stage}: {', '.join(f'{item}@{revision[:16]}' for item, revision in read.items())}"

    def answer(self, question: int, option: str = "Approve (Recommended)", *, who: str = "dashboard",
               harness: str | None = None) -> int:
        """The two writes of the dashboard's answer, `decisions.answer`."""
        with self.store() as connection:
            ruled = workflow.add_item_note(connection, self.host, kind="decision", who=who,
                                           harness_session=harness, body=f"Ruling on note #{question}: {option}")
            workflow.resolve_item_note(connection, question, who=who)
            return ruled["note"]["id"]

    def approved(self, *lines: str) -> int:
        question = self.ask(*(lines or (self.listing(),)))
        self.answer(question)
        return question

    def move(self, question: int, *ids: int, stage: str = "declined") -> tuple[str, ...]:
        return ("store", "set", "pp.tip", ",".join(map(str, ids or self.ids)), "status", stage,
                "--approval", str(question))

    def stages(self) -> list[str]:
        return [row["stage"] for row in self.rows()]

    def test_an_approved_list_moves_every_row_once(self) -> None:
        question = self.approved()
        self.ok(*self.move(question))
        self.assertEqual(self.stages(), ["declined"] * 3)
        self.assertEqual([row["status"] for row in self.rows()], ["done"] * 3)
        for item in self.ids:
            [named] = [body for kind, body in self.notes(item) if f"approval note #{question} " in body]
            self.assertIn(f"on sd:{self.host}", named)
        self.refused(*self.move(question), says=f"approval note #{question} already moved it")

    def test_the_comment_names_the_session_that_ran_it(self) -> None:
        question = self.approved()
        done = subprocess.run([sys.executable, str(SD), *self.move(question)], capture_output=True, text=True,
                              env=clean_environment(HOME=str(self.home), CLAUDE_CODE_SESSION_ID="agent-7",
                                                    XDG_CONFIG_HOME=str(self.tmp / "config")))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(any(body.endswith("run by agent-7") for _, body in self.notes(self.ids[0])))

    def test_part_of_the_list_moves_and_the_rest_later(self) -> None:
        question = self.approved()
        self.ok(*self.move(question, self.ids[0]))
        self.assertEqual(self.stages(), ["declined", "inbox", "inbox"])
        self.ok(*self.move(question, *self.ids[1:]))
        self.assertEqual(self.stages(), ["declined"] * 3)

    def test_one_question_lists_two_stages(self) -> None:
        question = self.approved(self.listing(*self.ids[:2]), self.listing(self.ids[2], stage="accepted"))
        self.refused(*self.move(question), says="approved for 'accepted'")
        self.ok(*self.move(question, *self.ids[:2]))
        self.assertEqual(self.stages(), ["declined", "declined", "inbox"])

    def test_no_operator_answer_moves_nothing(self) -> None:
        open_ = self.ask(self.listing())
        self.refused(*self.move(open_), says="has no answer")
        agent = self.ask(self.listing())
        self.answer(agent, who="agent-1")
        self.refused(*self.move(agent), says="not the operator's dashboard answer")
        marked = self.ask(self.listing())
        self.answer(marked, harness="agent-1")
        self.refused(*self.move(marked), says="not the operator's dashboard answer")
        declined = self.ask(self.listing())
        self.answer(declined, "Leave them")
        self.refused(*self.move(declined), says="answered 'Leave them'")
        closed = self.ask(self.listing())
        with self.store() as connection:
            workflow.resolve_item_note(connection, closed, who="agent-1")
        self.refused(*self.move(closed), says="has no answer")

    def test_the_cli_writes_no_answer_that_counts(self) -> None:
        question = self.ask(self.listing())
        note = ("task", "note", str(self.host), "Approve", "--kind", "decision", "--answers", str(question))
        for who in ("dashboard", "agent-1"):
            with self.subTest(who=who):
                subprocess.run([sys.executable, str(SD), *note], capture_output=True, text=True,
                               env=clean_environment(HOME=str(self.home), LOGNAME=who, CLAUDE_CODE_SESSION_ID="",
                                                     XDG_CONFIG_HOME=str(self.tmp / "config")))
                before = self.state()
                done = self.run_sd(*self.move(question))
                self.assertEqual((done.returncode, self.state()), (1, before), done.stdout)

    def test_a_reversed_answer_moves_nothing(self) -> None:
        """Resolving the reopened question by hand does not bring the reversed answer back."""
        question = self.ask(self.listing())
        ruling = self.answer(question)
        with self.store() as connection:
            workflow.add_item_note(connection, self.host, kind="decision", who="dashboard",
                                   body=f"Reversed ruling #{ruling}: question #{question} asks again.")
        self.refused(*self.move(question), says="reversed")

    def test_a_row_outside_the_list_or_another_stage_refuses_the_whole_call(self) -> None:
        question = self.approved(self.listing(*self.ids[:2]))
        self.refused(*self.move(question), says=f"sd:{self.ids[2]} is not in its list")
        self.refused(*self.move(question, self.ids[0], stage="accepted"), says="approved for 'declined'")

    def test_a_row_changed_since_the_question_refuses(self) -> None:
        question = self.approved()
        self.ok("store", "set", "pp.tip", "Old two", "score", "9")
        self.refused(*self.move(question), says=f"sd:{self.ids[1]} changed since")
        self.ok(*self.move(question, self.ids[0], self.ids[2]))

    def test_a_question_on_a_row_it_lists_refuses_that_row(self) -> None:
        self.host = self.ids[0]
        question = self.approved()
        self.refused(*self.move(question), says=f"sd:{self.host} changed since")
        self.refused(*self.move(question), says=f"question sits on sd:{self.host}, which it lists: file it on "
                                                 f"another item, as a note on a row changes its revision")

    def test_the_help_says_where_the_question_goes(self) -> None:
        """sd:15361: the help names the host item and the 16-digit REV, so a first try gets both right."""
        done = self.run_sd("store", "set", "--help")
        said = " ".join(done.stdout.split())
        self.assertIn("file the question on an item it does not list", said)
        self.assertIn("16 hex digits", said)

    def test_every_change_to_a_listed_row_voids_its_approval(self) -> None:
        """A row's revision covers its columns and every note, so a change that leaves no new note and no new
        `updated_at` counts too: an earlier note resolved, reopened or rewritten."""
        changes = {
            "an earlier note resolved": lambda db, row, notes: resolve_note(db, notes[0]),
            "an earlier note reopened": lambda db, row, notes: reopen_note(db, notes[1]),
            "an earlier note rewritten": lambda db, row, notes: set_note_body(db, notes[2], "Other words"),
            "a later note": lambda db, row, notes: add_note(db, row, "comment", "Keep this one"),
            "fields set with updated_at kept": lambda db, row, notes: db.execute(
                "UPDATE item SET fields = json_set(fields, '$.score', '9') WHERE id = ?", (row,)),
            "a new title": lambda db, row, notes: set_item_fields(db, row, title="Another title"),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                row = self.add(f"Row with {name}")["id"]
                with self.store() as connection:
                    notes = [add_note(connection, row, kind, "An earlier note") for kind in ("action", "action", "comment")]
                    resolve_note(connection, notes[1])
                question = self.approved(self.listing(row))
                with self.store() as connection:
                    change(connection, row, notes)
                self.refused(*self.move(question, row), says=f"sd:{row} changed since")
                self.ok(*self.move(self.approved(self.listing(row)), row))

    def test_a_list_that_does_not_read_whole_approves_nothing(self) -> None:
        first = self.ids[0]
        row = f"{first}@{'0' * 16}"
        for lines, says in (
                (("Decline the old ones.",), "lists no"),
                ((f"Move to declined: {row} and the rest",), "does not read"),
                ((f"Move to declined: {first}",), "does not read"),
                ((f"Move to declined: {first}@",), "does not read"),
                ((f"Move to declined: {row[:-1]}",), "does not read"),
                ((f"Move to declined: {row}0",), "does not read"),
                ((f"Move to declined: {row[:-1]}F",), "does not read"),
                ((f"Move to declined: {row}", f"Move to accepted: {row}"), "twice"),
                ((f"  Move to declined: {first}-{self.ids[2]}",), "does not read"),
                ((f"Move to declined: {9 * 10 ** 30}@{'0' * 16}",), "does not read")):
            with self.subTest(lines=lines):
                self.refused(*self.move(self.approved(*lines), first), says=says)

    def test_a_row_refused_halfway_undoes_the_rows_before_it(self) -> None:
        self.ok("store", "set", "pp.tip", "Old one", "status", "accepted")
        question = self.approved(self.listing(stage="published"))
        self.refused(*self.move(question, stage="published"), says="'published' is not among them")
        self.ok(*self.move(question, self.ids[0], stage="published"))

    def test_the_stage_graph_and_protected_fields_still_hold(self) -> None:
        question = self.approved(self.listing(stage="published"))
        self.refused(*self.move(question, stage="published"), says="'published' is not among them")
        question = self.approved()
        self.refused("store", "set", "pp.tip", str(self.ids[0]), "my-rating", "4", "--approval", str(question),
                     says="`protected-fields` declares 'my-rating'")
        self.refused(*self.move(question, self.host), says="is not in its list")
        with self.store() as connection:
            task = create_item(connection, kind="task", title="No tip at all", status="planning")
        self.refused(*self.move(self.approved(self.listing(task)), task), says="is not a")

    def test_the_command_takes_ids_and_the_stage_alone(self) -> None:
        question = self.approved()
        before = self.state()
        for args in (("Old one", "status", "declined"), ("1,,2", "status", "declined"),
                     ("1", "score", "8"), ("1", "status", "declined", "--section", "Tip=x"),
                     ("1", "status", "declined", "--revision", "abc"), (str(10 ** 30), "status", "declined")):
            with self.subTest(args=args):
                done = self.run_sd("store", "set", "pp.tip", *args, "--approval", str(question))
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        for note in ("0", "-1", str(10 ** 30), "999999"):
            with self.subTest(note=note):
                done = self.run_sd("store", "set", "pp.tip", "1", "status", "declined", f"--approval={note}")
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(self.state(), before)


class TheRulesEntry(DbStoreFixture):
    def test_plugin_list_reports_each_kinds_validated_rules(self) -> None:
        self.plugin()
        [entry] = [one for one in json.loads(self.ok("plugin", "list", "--json").stdout) if not one.get("builtin")]
        self.assertEqual(entry["rules"]["tip"]["fields"], TIP["fields"])
        self.assertEqual(entry["rules"]["tip"]["human-only"], {"decline": "declined"})
        self.assertEqual(entry["rules"]["tip"]["floor"], {"score": 6})
        self.assertEqual(entry["store"]["driver"], "db")

    def test_the_library_reads_those_rules_through_this_pack(self) -> None:
        """`sd_db.records.rules_for` runs this checkout's `sd plugin list --json`, as an installed pack."""

        self.plugin()
        receipt = self.home / ".local/state/sd-ai-command-pack/installed.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps({"schema": 1, "checkout": str(REPO_ROOT), "commit": "0" * 40,
                                       "branch": "main", "dirty": False}), encoding="utf-8")
        environ = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.tmp / "config")}
        rules = records.rules_for("tip", home=self.home, environ=environ)
        self.assertEqual((rules.driver, rules.initial, rules.human_only, rules.protected, rules.floor),
                         ("db", "inbox", {"decline": "declined"}, ("my-rating",), {"score": 6}))
        self.assertEqual(rules.stages, MAP)

    def test_a_db_store_needs_a_workflow_map_for_every_kind(self) -> None:
        root = self.plugin(workflow={}, register=False)
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        del manifest["workflow"]
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        done = self.run_sd("plugin", "add", str(root))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("kind 'tip' has no `workflow` map", done.stderr)


class TheWrites(DbStoreFixture):
    def setUp(self) -> None:
        super().setUp()
        self.plugin()

    def test_add_writes_a_row_and_no_note(self) -> None:
        row = self.add("First tip", "--section", "Tip=Use the flag.")
        self.assertEqual((row["kind"], row["stage"], row["status"], row["path"]),
                         ("idea", "inbox", "planning", "tip/First tip.md"))
        fields = json.loads(row["fields"])
        self.assertEqual((fields["kind"], fields["score"], fields["my-rating"]), ("tip", "7", None))
        self.assertNotIn("status", fields)
        self.assertEqual(json.loads(row["body"])["markdown"], "# First tip\n\n## Tip\n\nUse the flag.\n\n## Notes\n")
        self.assertEqual(sorted(self.vault.rglob("*")), [])

    def register_checkout(self) -> str:
        connection = connect(local_path(self.home))
        try:
            return upsert_repo(connection, str(self.tmp / "plugin"))
        finally:
            connection.close()

    def test_add_files_the_row_under_the_plugins_checkout(self) -> None:
        # sd:15029: a repo-less row lands in Today's Unassociated group.
        self.assertIsNone(self.add("Unfiled tip")["repo"])  # an unregistered checkout files nothing
        checkout = self.register_checkout()
        self.assertEqual(self.add()["repo"], checkout)

    def test_add_refuses_a_human_only_stage_and_a_protected_field(self) -> None:
        self.refused("store", "add", "pp.tip", "T", "--field", "score=7", "--field", "status=declined",
                     says="`human-only` reserves 'decline'")
        self.refused("store", "add", "pp.tip", "T", "--field", "score=7", "--field", "my-rating=5",
                     says="`protected-fields` declares 'my-rating'")

    def test_set_moves_the_stage_with_its_notes(self) -> None:
        row = self.add()
        self.ok("store", "set", "pp.tip", "First tip", "status", "accepted")
        moved = self.rows()[-1]
        self.assertEqual((moved["stage"], moved["status"]), ("accepted", "ready"))
        self.assertEqual(self.notes(row["id"])[1:], [
            ("comment", "Stage inbox -> accepted by sd store"),
            ("status_change", "planning -> ready by sd store: stage inbox -> accepted")])

    def test_set_refuses_what_an_agent_may_not_do(self) -> None:
        self.add()
        self.add("Second tip", "--field", "slug=taken")
        for args, says in ((("status", "declined"), "`human-only` reserves 'decline'"),
                           (("my-rating", "4"), "`protected-fields` declares 'my-rating'"),
                           (("status", "published"), "'published' is not among them"),
                           (("score", "5"), "`floor` puts 'score' at 6"),
                           (("slug", "taken"), "`unique-fields` declares 'slug' unique"),
                           (("colour", "red"), "declares no field 'colour'")):
            with self.subTest(args=args):
                self.refused("store", "set", "pp.tip", "First tip", *args, says=says)

    def test_set_section_edits_one_section_and_keeps_the_rest_verbatim(self) -> None:
        self.add("First tip", "--section", "Tip=Use the flag.")
        self.ok("store", "set-section", "pp.tip", "First tip", "--section", "Notes=Seen twice.")
        body = json.loads(self.rows()[-1]["body"])["markdown"]
        self.assertEqual(body, "# First tip\n\n## Tip\n\nUse the flag.\n\n## Notes\n\nSeen twice.\n")
        again = self.ok("store", "set-section", "pp.tip", "First tip", "--section", "Notes=Seen twice.")
        self.assertIn("already holds", again.stdout)

    def test_a_fenced_heading_line_in_section_text_is_text(self) -> None:
        """sd:10784: a shell comment `## ...` in a fenced example refused, though the
        reader skips fences and reads the text back as one section."""
        code = "Run it:\n```sh\n## build first\nmake\n```"
        self.add("First tip", "--section", f"Tip={code}")
        self.assertEqual(self.ok("store", "get", "pp.tip", "First tip", "--section", "Tip").stdout, code + "\n")
        self.ok("store", "set-section", "pp.tip", "First tip", "--section", f"Notes={code}")
        self.assertEqual(self.ok("store", "get", "pp.tip", "First tip", "--section", "Notes").stdout, code + "\n")
        inside = "```html\n<div>\n$$\n## a comment\n```"  # a risky start inside the fence is code too
        self.ok("store", "set-section", "pp.tip", "First tip", "--section", f"Notes={inside}")
        self.assertEqual(self.ok("store", "get", "pp.tip", "First tip", "--section", "Notes").stdout, inside + "\n")
        for text in ("x\n## Notes", "```\n## Notes", "```\n```\n## Notes", "~~~\n## Notes\n```",
                     "- item\n  ```\n## Notes\n  ```", " ```\n## Notes\n ```",
                     # Last-round class pass: each a place a line scan and the renderer disagree on a fence.
                     "```\n ```\n## Notes\n```", "````\n ```\n````\n```\n   ```\n## Notes\n```",
                     "<!--\n```\n-->\n## Notes\n```", "<div>\n```\n\n## Notes\n```",
                     "  <pre>\n```\n</pre>\n## Notes\n```", "$$\n```\n$$\n## Notes\n```",
                     "%%\n```\n%%\n## Notes\n```"):
            with self.subTest(text=text):
                self.refused("store", "set-section", "pp.tip", "First tip", "--section", f"Tip={text}",
                             says="its own `## ` heading")

    def test_a_fence_one_section_opens_never_moves_the_headings(self) -> None:
        """Final-round class pass: section text is vetted alone, but its fences are read with the
        whole body. A fence one section leaves open is closed by the next section's opener, so that
        section's fenced `## ` line reads as a heading, and a later edit deleted the real one."""
        opened, fenced = "```sh\necho hello", "Keep this explanation.\n```\n## Example\n```"
        self.refused("store", "add", "pp.tip", "Both at once", "--field", "score=7",
                     "--section", f"Tip={opened}", "--section", f"Notes={fenced}", says="leaves a code fence open")
        self.refused("store", "add", "pp.tip", "Open alone", "--field", "score=7",
                     "--section", f"Tip={opened}", says="leaves a code fence open")
        # Ruling round: a fenced `## Notes` stood in for the real one in a compare of sorted titles.
        twin = "Keep this explanation.\n```\n## Notes\n```"
        self.refused("store", "add", "pp.tip", "A twin heading", "--field", "score=7",
                     "--section", "Tip=```", "--section", f"Notes={twin}", says="leaves a code fence open")
        self.add("First tip", "--section", f"Notes={fenced}")
        before = self.ok("store", "get", "pp.tip", "First tip").stdout
        for verb in ("set", "set-section"):
            with self.subTest(verb=verb):
                self.refused("store", verb, "pp.tip", "First tip", "--section", f"Tip={opened}",
                             says="leaves a code fence open")
                self.refused("store", verb, "pp.tip", "First tip", "--section", f"Notes={twin}",
                             "--section", "Tip=```", says="leaves a code fence open")
        self.assertEqual(self.ok("store", "get", "pp.tip", "First tip").stdout, before)
        self.ok("store", "set-section", "pp.tip", "First tip", "--section", "Tip=```sh\necho hello\n```")
        self.assertEqual(self.ok("store", "get", "pp.tip", "First tip", "--section", "Notes").stdout,
                         fenced + "\n")

    def test_section_text_ending_in_an_html_block_is_kept(self) -> None:
        """Lane review: the fence probe set `## end` right under the text, so
        an HTML block the blank line the write adds would end swallowed it."""
        html = "<div>note</div>"
        self.add("First tip", "--section", f"Tip={html}")
        self.ok("store", "set-section", "pp.tip", "First tip", "--section", f"Notes={html}")
        self.ok("store", "set", "pp.tip", "First tip", "--section", f"Tip={html}\n<p>more</p>")
        self.assertEqual(self.ok("store", "get", "pp.tip", "First tip", "--section", "Notes").stdout, html + "\n")
        self.ok("store", "set-section", "pp.tip", "First tip", "--section", "Notes=")
        self.refused("store", "set-section", "pp.tip", "First tip", "--section", "Notes=<!-- open",
                     says="inside the raw block")

    def test_a_python_only_line_break_in_section_text_is_text(self) -> None:
        """Last-round class pass on sd:10962: `splitlines` broke section text at
        a form feed or U+2028, so `text<FF>```sh` read as an open fence and
        was refused, and a stored one came back as two lines."""
        for char in ("\x0c", "\x85", "\u2028"):
            with self.subTest(char=repr(char)):
                title, text = f"Tip {ord(char)}", f"text{char}```sh"
                self.add(title, "--section", f"Tip={text}")
                self.ok("store", "set-section", "pp.tip", title, "--section", f"Notes=a{char}## Tip")
                self.ok("store", "set", "pp.tip", title, "--section", f"Tip={text} more")
                for section, kept in (("Tip", f"{text} more"), ("Notes", f"a{char}## Tip")):
                    got = self.ok("store", "get", "pp.tip", title, "--section", section).stdout
                    self.assertEqual(got, kept + "\n")
        # A closing run takes spaces and tabs only: an NBSP after it leaves the fence open.
        self.add("Open", "--section", "Tip=fine")
        self.refused("store", "set-section", "pp.tip", "Open", "--section", "Tip=```\ncode\n```\u00a0",
                     says="leaves a code fence open")

    def test_a_whole_body_keeps_the_declared_sections_readable(self) -> None:
        """sd:11909: a whole body skips the template, so it must carry the headings the section verbs read."""
        good = self.tmp / "good.md"
        good.write_text("# T\n\n## Tip\n\nWhole.\n\n## Notes\n", encoding="utf-8")
        self.ok("store", "add", "pp.tip", "Whole", "--field", "score=7", "--body-file", str(good))
        self.assertEqual(self.ok("store", "get", "pp.tip", "Whole", "--section", "Tip").stdout, "Whole.\n")
        self.ok("store", "set-section", "pp.tip", "Whole", "--section", "Notes=Later.")
        for name, text in {"twice.md": "## Tip\n\na\n\n## Tip\n\nb\n\n## Notes\n",
                           "none.md": "Just prose.\n",
                           "open.md": "## Tip\n\n## Notes\n\n```\nopen\n"}.items():
            path = self.tmp / name
            path.write_text(text, encoding="utf-8")
            self.refused("store", "add", "pp.tip", name, "--field", "score=7", "--body-file", str(path),
                         says="whole body")
        tasks = self.tmp / "tasks" / "Imported"
        tasks.mkdir(parents=True)
        (tasks / "SKILL.md").write_text("Just prose.\n", encoding="utf-8")
        self.refused("store", "import", "pp.tip", str(tasks.parent), says="Imported")

    def test_a_missing_row_refuses(self) -> None:
        self.refused("store", "set", "pp.tip", "No such tip", "score", "8", says="no tip row has the title")


class TheReads(DbStoreFixture):
    def setUp(self) -> None:
        super().setUp()
        self.plugin()
        self.add("First tip", "--section", "Tip=Use the flag.", "--field", "url=https://example.test/a")
        self.add("Second tip")
        self.ok("store", "set", "pp.tip", "Second tip", "status", "accepted")

    def test_list_reads_rows_with_status_as_the_stage(self) -> None:
        listed = json.loads(self.ok("store", "list", "pp.tip", "--json").stdout)
        self.assertEqual([(row["title"], row["status"], row["score"]) for row in listed],
                         [("First tip", "inbox", "7"), ("Second tip", "accepted", "7")])
        accepted = json.loads(self.ok("store", "list", "pp.tip", "--status", "accepted", "--json", "--full").stdout)
        self.assertEqual([(row["title"], row["body"]) for row in accepted],
                         [("Second tip", "# Second tip\n\n## Tip\n\n## Notes\n")])
        text = self.ok("store", "list", "pp.tip").stdout
        self.assertIn("inbox\t7\t?\t?\thttps://example.test/a\tFirst tip", text)

    def test_get_reads_one_row_its_fields_and_a_section(self) -> None:
        got = json.loads(self.ok("store", "get", "pp.tip", "First tip", "--json").stdout)
        self.assertEqual((got["title"], got["path"], got["fields"]["status"], got["fields"]["url"]),
                         ("First tip", "tip/First tip.md", "inbox", "https://example.test/a"))
        self.assertNotIn("kind", got["fields"])
        self.assertEqual(self.ok("store", "get", "pp.tip", "First tip", "--section", "Tip").stdout,
                         "Use the flag.\n")
        whole = self.ok("store", "get", "pp.tip", "First tip").stdout
        self.assertTrue(whole.startswith("=== First tip ===\n---\nstatus: inbox\nscore: 7\nmy-rating:\n"), whole)
        self.assertTrue(whole.endswith("---\n# First tip\n\n## Tip\n\nUse the flag.\n\n## Notes\n"), whole)


class UniqueStatus(DbStoreFixture):
    def test_a_db_store_refuses_a_unique_status(self) -> None:
        """Under `db` the status is the stage, which no `unique-fields` check reads."""

        root = self.plugin(register=False)
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        manifest["kinds"]["tip"]["unique-fields"] = ["status"]
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        done = self.run_sd("plugin", "add", str(root))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("`unique-fields` cannot name `status`", done.stderr)


class StaleRead(DbStoreFixture):
    def test_a_write_between_the_read_and_the_edit_refuses_and_keeps_that_write(self) -> None:
        """`set` edits at the revision it read: a note added in between makes it refuse, not overwrite."""

        self.plugin()
        row = self.add()
        real = records.get_row

        def raced(*args: object, **kwargs: object) -> dict:
            found = real(*args, **kwargs)
            other = connect(local_path(self.home))
            try:
                with transaction(other):
                    add_note(other, found["id"], "comment", "another writer", session="test")
            finally:
                other.close()
            return found

        env = {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.tmp / "config"),
               "OBSIDIAN_VAULT": str(self.vault)}
        err = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(records, "get_row", raced), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = sd_module().main(["store", "set", "pp.tip", "First tip", "score", "9"])
        self.assertEqual(code, 1, err.getvalue())
        self.assertIn("changed; reload it", err.getvalue())
        self.assertEqual(json.loads(self.rows()[-1]["fields"])["score"], "7")
        self.assertEqual(self.notes(row["id"])[-1], ("comment", "another writer"))


class NoDatabase(DbStoreFixture):
    def test_a_database_that_cannot_open_refuses_rather_than_reading_empty(self) -> None:
        self.plugin()
        local_path(self.home).unlink()
        done = self.run_sd("store", "list", "pp.tip", "--json")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("the `db` store driver", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_a_query_that_fails_after_the_open_refuses_without_a_traceback(self) -> None:
        self.plugin()
        broken = sqlite3.connect(local_path(self.home))
        broken.execute("PRAGMA foreign_keys = OFF")
        broken.execute("ALTER TABLE item RENAME TO item_gone")
        broken.commit()
        broken.close()
        done = self.run_sd("store", "list", "pp.tip", "--json")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("no such table: item", done.stderr)
        self.assertNotIn("Traceback", done.stderr)


class TheEditorsRevision(DbStoreFixture):
    """A section update guarded by the revision the editor read (sd:10621)."""

    def setUp(self) -> None:
        super().setUp()
        self.plugin()
        self.add("First tip", "--section", "Tip=Use the flag.")

    def read(self, *extra: str) -> dict:
        return json.loads(self.ok("store", "get", "pp.tip", "First tip", "--json", *extra).stdout)

    def test_get_reports_the_revision_it_read(self) -> None:
        whole = self.read()
        part = self.read("--section", "Tip")
        self.assertEqual(part, {"section": "Tip", "text": "Use the flag.", "revision": whole["revision"]})
        self.assertRegex(whole["revision"], r"^[0-9a-f]{64}$")

    def test_a_write_after_the_editors_read_refuses_the_stale_update(self) -> None:
        read = self.read("--section", "Notes")["revision"]
        self.ok("store", "set-section", "pp.tip", "First tip", "--section", "Notes=Someone else.")
        for verb in ("set-section", "set"):
            with self.subTest(verb=verb):
                self.refused("store", verb, "pp.tip", "First tip", "--revision", read,
                             "--section", "Notes=Mine.", says="changed; reload it")
        self.assertIn("Someone else.", self.read()["body"])

    def test_the_revision_the_editor_read_lets_the_update_through(self) -> None:
        for verb in ("set-section", "set"):
            with self.subTest(verb=verb):
                read = self.read()["revision"]
                self.ok("store", verb, "pp.tip", "First tip", "--revision", read,
                        "--section", f"Notes=By {verb}.")
                self.assertIn(f"By {verb}.", self.read()["body"])

    def test_an_empty_revision_refuses(self) -> None:
        done = self.run_sd("store", "set-section", "pp.tip", "First tip", "--revision", " ",
                           "--section", "Notes=Mine.")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("--revision", done.stderr)


ROUTINE = {
    "fields": ["status", "description", "model", "notes"],
    "initial-status": "active",
    "transitions": {"active": ["paused"], "paused": ["active"]},
}
#: A prompt with its own frontmatter, headings, a fence, non-ASCII text and a CRLF line: all of it verbatim.
PROMPT = ("---\nname: example\n---\n\nDo the thing.\n\n## Who\n\nThe operator, café `x`.\r\n\n"
          "```\n## not a section\n```\n")


class Routines(DbStoreFixture):
    """sd:11253: routine prompts as whole-body rows; a job reads one with `get --field body`."""

    def plugin(self, **_: object) -> pathlib.Path:
        root = self.tmp / "plugin"
        root.mkdir(exist_ok=True)
        manifest = {"prefix": "pp", "interface": 1, "kinds": {"routine": getattr(self, "kind", ROUTINE)},
                    "store": {"driver": "db"},
                    "workflow": {"routine": {"status": {"active": "done", "paused": "done"}}}}
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.ok("plugin", "add", str(root))
        return root

    def setUp(self) -> None:
        super().setUp()
        self.plugin()

    def file(self, name: str, text: str) -> pathlib.Path:
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def body(self, title: str) -> str:
        """The body as bytes on stdout, decoded with no newline translation, so a CR shows."""
        done = subprocess.run([sys.executable, str(SD), "store", "get", "pp.routine", title, "--field", "body"],
                              capture_output=True,
                              env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.tmp / "config"),
                                                    OBSIDIAN_VAULT=str(self.vault)))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.decode("utf-8")

    def test_a_headed_prompt_round_trips_through_add_and_get(self) -> None:
        self.ok("store", "add", "pp.routine", "example", "--body-file", str(self.file("p.md", PROMPT)),
                "--field", "model=opus")
        self.assertEqual(self.body("example"), PROMPT)
        self.assertEqual(self.ok("store", "get", "pp.routine", "example", "--field", "model").stdout, "opus\n")

    def test_a_body_from_stdin_is_kept_verbatim(self) -> None:
        done = subprocess.run([sys.executable, str(SD), "store", "add", "pp.routine", "piped", "--body-file", "-"],
                              input=PROMPT.encode(), capture_output=True,
                              env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.tmp / "config"),
                                                    OBSIDIAN_VAULT=str(self.vault)))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.body("piped"), PROMPT)

    def test_an_empty_or_sectioned_whole_body_refuses(self) -> None:
        self.refused("store", "add", "pp.routine", "blank", "--body-file", str(self.file("e.md", " \n")),
                     says="--body-file")
        done = self.run_sd("store", "add", "pp.routine", "mixed", "--body-file", str(self.file("p.md", PROMPT)),
                           "--section", "Who=x")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.rows(), [])

    def test_get_refuses_a_field_the_row_lacks(self) -> None:
        self.ok("store", "add", "pp.routine", "example", "--body-file", str(self.file("p.md", PROMPT)))
        self.refused("store", "get", "pp.routine", "example", "--field", "colour", says="'colour'")

    def test_set_replaces_the_whole_body_verbatim(self) -> None:
        # sd:13710: a routine's body edits from the CLI, read back exactly as written.
        self.ok("store", "add", "pp.routine", "example", "--body-file", str(self.file("p.md", PROMPT)))
        edited = "---\nname: example\n---\n# Changed\n\nNew steps, caf\u00e9.\n"
        self.ok("store", "set", "pp.routine", "example", "--body-file", str(self.file("q.md", edited)),
                "--field", "model=sonnet")
        self.assertEqual(self.body("example"), edited)
        self.assertEqual(self.ok("store", "get", "pp.routine", "example", "--field", "model").stdout, "sonnet\n")
        self.ok("store", "set", "pp.routine", "example", "--body-file", str(self.file("r.md", "Body only.\n")))
        self.assertEqual(self.body("example"), "Body only.\n")

    def test_set_refuses_an_empty_whole_body_or_one_mixed_with_sections(self) -> None:
        self.ok("store", "add", "pp.routine", "example", "--body-file", str(self.file("p.md", PROMPT)))
        self.refused("store", "set", "pp.routine", "example", "--body-file", str(self.file("e.md", " \n")),
                     says="--body-file")
        done = self.run_sd("store", "set", "pp.routine", "example", "--body-file", str(self.file("q.md", "X.\n")),
                           "--section", "Who=x")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.body("example"), PROMPT)

    def tasks(self, **skills: str) -> pathlib.Path:
        root = self.tmp / "tasks"
        for name, text in skills.items():
            self.file(f"tasks/{name}/SKILL.md", text)
        self.file("tasks/settings.vault.json", "{}")
        return root

    def test_import_twice_writes_once(self) -> None:
        root = self.tasks(**{"alpha": PROMPT, "beta-two": "Beta.\n"})
        connection = connect(local_path(self.home))
        try:
            checkout = upsert_repo(connection, str(self.tmp / "plugin"))
        finally:
            connection.close()
        self.ok("store", "import", "pp.routine", str(root))
        first = self.state()
        self.assertEqual([row["title"] for row in self.rows()], ["alpha", "beta-two"])
        self.assertEqual(self.body("alpha"), PROMPT)
        self.assertEqual({row["repo"] for row in self.rows()}, {checkout})  # sd:15029
        self.assertIn("unchanged", self.ok("store", "import", "pp.routine", str(root)).stdout)
        self.assertEqual(self.state(), first)

    def test_import_refuses_to_overwrite_a_row_edited_in_sd(self) -> None:
        root = self.tasks(alpha="Alpha.\n")
        self.ok("store", "import", "pp.routine", str(root))
        self.ok("store", "set", "pp.routine", "alpha", "--field", "notes=edited")
        self.file("tasks/gamma/SKILL.md", "Gamma.\n")
        self.file("tasks/alpha/SKILL.md", "Alpha, changed in the vault.\n")
        self.refused("store", "import", "pp.routine", str(root), says="alpha")
        self.assertEqual(self.body("alpha"), "Alpha.\n")

    def test_import_skips_a_symlinked_skill_and_reads_no_file_outside(self) -> None:
        root = self.tasks(alpha="Alpha.\n")
        outside = self.file("secret.md", "not a routine\n")
        (root / "linked").mkdir()
        (root / "linked" / "SKILL.md").symlink_to(outside)
        self.refused("store", "import", "pp.routine", str(root), says="linked")


class ReservedImport(DbStoreFixture):
    """sd:11908: `store add` refused a first stage `human-only` reserves; `store import` wrote rows there."""

    kind = {**ROUTINE, "human-only": {"activate": "active"}}
    plugin, file, tasks = Routines.plugin, Routines.file, Routines.tasks

    def setUp(self) -> None:
        super().setUp()
        self.plugin()

    def test_import_refuses_a_first_stage_reserved_for_the_operator(self) -> None:
        root = self.tasks(alpha="Alpha.\n")
        self.refused("store", "import", "pp.routine", str(root), says="`human-only` reserves 'activate'")
        self.assertEqual(self.rows(), [])
        self.refused("store", "add", "pp.routine", "alpha", "--body-file", str(self.file("a.md", "A.\n")),
                     says="`human-only` reserves 'activate'")


if __name__ == "__main__":
    unittest.main()
