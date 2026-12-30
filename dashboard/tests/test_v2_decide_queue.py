"""Decide's Ideas and Followups tabs (sd:11216).

What this slice promises: Decide reads Decisions, Scoring, Ideas and Followups; Ideas shows one idea at a time, the
oldest first, drawn by the item page's renderer, and its keys p, k and d promote, park and decline it through the
routes Tasks already posts, each with Undo, the next idea showing at once; Followups splits "I owe", overdue first,
from "Others owe me", the longest waited first, and only the latter takes a nudge draft; Today shows the overdue
followups the operator owes as one count that links the tab, never the list.

`decide-queue.js` runs under JavaScriptCore (osascript) against the stand-in page and shell `test_v2_tasks` uses.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import now_screen, pack_library, tasks_screen, v2
from sd_db import create_item, set_item_fields, workflow, writes
from support import NOW, ScreenCase, with_built_ins  # type: ignore[import-not-found]
from test_v2_tasks import SHELL, STAND_IN  # type: ignore[import-not-found]
from test_v2_today import OSASCRIPT  # type: ignore[import-not-found]
from test_workflow_actions import BrowserSession  # type: ignore[import-not-found]

V2 = Path(v2.__file__).resolve().parent
STATIC = V2 / "static"
#: Decide is a built-in plugin (sd:16357): its page serves once `sd plugin list` names it.
PLUGIN = pack_library().parent / "plugins" / "decide" / "pages"
JS = "".join((STATIC / name).read_text(encoding="utf-8") for name in ("markup.js", "commands.js"))
PAGE = "".join(path.read_text(encoding="utf-8") for path in (PLUGIN / "static" / "decide.js", STATIC / "item-view.js", PLUGIN / "static" / "decide-queue.js"))


def every_row(connection):
    """What Tasks and Decide read, as one document: a row of either page, whichever tab it is on (sd:15881)."""
    doc = tasks_screen.document(connection, now=NOW, done=True)
    held = {row["id"] for row in doc["rows"]}
    doc["rows"] += [row for row in tasks_screen.document(connection, now=NOW, decide=True)["rows"] if row["id"] not in held]
    return doc


class TheQueues(ScreenCase):
    def setUp(self):
        super().setUp()
        with_built_ins(self)
        self.old = create_item(self.connection, kind="idea", title="The oldest idea", status="planning",
                               body={"text": "Write the whole idea down."})
        self.connection.execute("UPDATE item SET created_at = '2026-08-01T00:00:00+00:00' WHERE id = ?", (self.old,))
        self.new = create_item(self.connection, kind="idea", title="A newer idea", status="planning")
        self.mine = create_item(self.connection, kind="followup", title="Send the notes", status="planning",
                                due="2099-01-01")
        self.late = create_item(self.connection, kind="followup", title="Reply about the date", status="planning",
                                due="2000-01-01")
        self.theirs = create_item(self.connection, kind="followup", title="Waiting on the quote", status="planning",
                                  fields={"owed_by": "others", "area": "personal"})
        self.task = create_item(self.connection, kind="task", title="A plain task", status="planning")
        self.connection.commit()
        self.doc = every_row(self.connection)
        self.details = {str(i): tasks_screen.details(self.connection, i, now=NOW)
                        for i in (self.old, self.new, self.mine, self.late, self.theirs)}

    #: What `/api/decide/leads` answers: no lead waits, until a test says otherwise (sd:14362).
    leads = [200, {"pool": [], "declined": [], "defaults": {"score": 10, "days": 14}}]

    def run_page(self, body, after_post=None):
        # after_post: the /api/tasks document once the page has posted a write, as the server reads it then.
        later = json.dumps(after_post if after_post is not None else self.doc)
        answer = f"""(path, body) => {{
  if (path === '/api/tasks?decide=1') return [200, JSON.parse(JSON.stringify(OUT.posts.length ? {later} : {json.dumps(self.doc)}))];
  if (path === '/api/decide/leads') return {json.dumps(self.leads)};
  if (path === '/api/triage/decline') return [200, {{ declined: body.items.map(i => i.item), refused: [], by: 'bulk Decline' }}];
  var m = path.match(/^\\/api\\/tasks\\/(\\d+)$/), d = {json.dumps(self.details)};
  if (m) return m[1] in d ? [200, d[m[1]]] : [404, {{ error: 'no item' }}];
  return [200, {{ item: {{ id: 1 }}, revision: 'b'.repeat(64) }}]; }}"""
        script = (STAND_IN + JS + "\nconst mk = window.markup.html;\n" + SHELL + f"\nANSWER = {answer};\n"
                  + "var VIEW = 'ideas'; window.shell.view.current = () => VIEW; var SELECTED = []; C.select = id => SELECTED.push(id);\n"
                  + "C.selected = () => SELECTED.length && SELECTED[SELECTED.length - 1] ? C.get(SELECTED[SELECTED.length - 1]) : undefined;\n"
                  + PAGE
                  + "\nvar R = {};\n(async () => { try {\n(WIN_LISTENERS.DOMContentLoaded || []).forEach(f => f());\n"
                  + "await flush(); await flush();\n" + body
                  + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; OUT.selected = SELECTED; OUT.toasts = OUT.toasts.map(t => [t.msg, !!t.undo]);"
                  + " return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_decide_asks_for_its_own_rows_alone(self):
        """sd:15863: Decide read every Tasks row, 3.5 MB, to list its ideas and followups."""
        out = self.run_page("R.gets = OUT.gets.filter(p => p.startsWith('/api/tasks'));")
        self.assertEqual(out["R"]["gets"][0], "/api/tasks?decide=1")
        every, mine = self.doc, tasks_screen.document(self.connection, now=NOW, decide=True)
        self.assertEqual(sorted(row["id"] for row in mine["rows"]),
                         sorted(row["id"] for row in every["rows"] if tasks_screen.on_decide(row)))
        self.assertNotIn(self.task, [row["id"] for row in mine["rows"]])
        self.assertEqual({key: mine[key] for key in ("decide", "ideas")}, {key: every[key] for key in ("decide", "ideas")})

    def test_decide_reads_four_tabs(self):
        out = self.run_page("R.views = window.PAGE_VIEWS.map(v => v.label);")
        self.assertEqual(out["R"]["views"], ["Decisions", "Scoring", "Ideas", "Followups"])
        self.assertEqual((out["counts"]["ideas"], out["counts"]["followups"]), (2, 3))
        # An idea or a followup waits on no ruling: the rail badge counts Decisions and Scoring only.
        self.assertTrue(all(a["n"] == 0 for a in out["attention"]), out["attention"])

    def test_read_again_reads_ideas_too_when_scoring_sets_its_own_after_decide(self):
        # Lead review of sd:11216: review.js's listener runs after decide.js's and replaced the wrapper, so Read again
        # read Scoring alone. The wrapper takes the page's later Read again as the one it runs.
        out = self.run_page("""window.PAGE_AGAIN = { title: 'scoring', run: () => { R.scoring = (R.scoring || 0) + 1; } };
R.title = window.PAGE_AGAIN.title; window.decideQueue.load = () => { R.queue = (R.queue || 0) + 1; };
await window.PAGE_AGAIN.run();""")
        self.assertEqual((out["R"].get("scoring"), out["R"].get("queue")), (1, 1))
        self.assertIn("ideas and followups", out["R"]["title"])

    def test_the_ideas_tab_shows_the_oldest_idea_in_full_and_its_keys(self):
        out = self.run_page("R.card = ELS['idea-card'].html; R.tally = ELS['ideas-tally'].html;"
                            "R.keys = ['idea.promote', 'idea.park', 'idea.decline'].map(id => cmd(id).key);")
        card = out["R"]["card"]
        self.assertIn(f"#{self.old} The oldest idea", card)
        self.assertNotIn("A newer idea", card)
        self.assertIn("Write the whole idea down.", card, "the item page's renderer draws the description")
        self.assertIn("days old", card)
        self.assertIn("2 ideas left", out["R"]["tally"])
        self.assertEqual(out["R"]["keys"], ["p", "k", "d"])
        self.assertEqual(out["selected"][-1], f"idea:{self.old}", "the card is the selection its keys act on")

    def test_d_declines_the_card_shows_the_next_and_undo_opens_it_again(self):
        out = self.run_page(f"""shellRun(cmd('idea.decline'), C.get('idea:{self.old}')); await flush(); await flush();
R.card = ELS['idea-card'].html; R.tally = ELS['ideas-tally'].html;
await OUT.toasts[OUT.toasts.length - 1].undo(); await flush();""")
        self.assertEqual(out["posts"][0][:2], [f"/api/items/{self.old}/status",
                                               {"status": "done", "revision": self.doc_row(self.old)["revision"]}])
        self.assertIn(f"#{self.new} A newer idea", out["R"]["card"])
        self.assertIn("1 idea left", out["R"]["tally"])
        self.assertEqual(out["toasts"][0], [f"Declined · #{self.old} The oldest idea", True])
        self.assertEqual(out["posts"][1][:2], [f"/api/items/{self.old}/status", {"status": "planning", "revision": "b" * 64}])

    def test_an_empty_ideas_queue_leaves_no_card_selected(self):
        """Lead review of sd:11216: the last card leaving kept its selection, so `.` then `d` acted on a gone idea."""
        out = self.run_page(f"""shellRun(cmd('idea.decline'), C.get('idea:{self.old}')); await flush(); await flush();
shellRun(cmd('idea.decline'), C.get('idea:{self.new}')); await flush(); await flush();
R.card = ELS['idea-card'].html;""")
        self.assertIn("No idea waits", out["R"]["card"])
        self.assertIsNone(out["selected"][-1], out["selected"])

    def test_a_vault_idea_card_shows_its_base_body(self):
        """Lead review of sd:11216: a vault idea's text is its base body (`doc.base.body`), not the item body."""
        self.details[str(self.old)]["item"]["body"] = "{}"
        self.details[str(self.old)]["base"] = {"body": "The vault idea, in its own words."}
        out = self.run_page("R.card = ELS['idea-card'].html;")
        self.assertIn("The vault idea, in its own words.", out["R"]["card"])
        self.assertNotIn("No description.", out["R"]["card"])

    def test_read_again_reads_a_changed_card_again(self):
        """Lead review of sd:11216: a row read at a new revision reads its card's details again, as Tasks does."""
        out = self.run_page(f"""const answer = ANSWER, before = OUT.gets.length;
ANSWER = (path, body) => {{ const out = answer(path, body);
  if (path === '/api/tasks?decide=1') out[1].rows.forEach(r => {{ if (r.id === {self.old}) r.revision = 'c'.repeat(64); }});
  return out; }};
await window.decideQueue.load(); await flush(); await flush(); R.read = OUT.gets.slice(before);""")
        self.assertEqual(out["R"]["read"], ["/api/tasks?decide=1", f"/api/tasks/{self.old}", "/api/decide/leads"])

    def test_promote_and_park_post_the_edit_route_and_undo_reverses_each(self):
        out = self.run_page(f"""FIELD_VALUES = {{ repo: '/repos/example', check: 'make test passes' }};
shellRun(cmd('idea.promote'), C.get('idea:{self.old}')); await flush();
await OUT.toasts[OUT.toasts.length - 1].undo(); await flush(); await flush();
shellRun(cmd('idea.park'), C.get('idea:{self.new}')); await flush();
await OUT.toasts[OUT.toasts.length - 1].undo(); await flush();""")
        bodies = [(path, {k: v for k, v in body.items() if k != "revision"}) for path, body, _ in out["posts"]]
        self.assertEqual(bodies[:2], [
            (f"/api/items/{self.old}", {"kind": "task", "repo": "/repos/example",
                                        "body": "Write the whole idea down.\n\nAcceptance criteria:\n- make test passes"}),
            (f"/api/items/{self.old}", {"kind": "idea", "repo": None, "body": "Write the whole idea down."})])
        self.assertEqual(bodies[2][0], f"/api/items/{self.new}")
        # The edit route parks by status (sd:11275): it takes `parked`, true or false, and no `parked_at`.
        self.assertEqual(bodies[2:4], [(f"/api/items/{self.new}", {"parked": True}),
                                       (f"/api/items/{self.new}", {"parked": False})])

    def test_promote_of_a_repository_linked_idea_asks_first_and_is_one_write(self):
        """Last class pass of sd:11216. Class: one action sent as several writes. An idea may carry a repository
        (sd:5142), and a move back to kind idea must clear it in the same edit (workflow.REPO_LESS_KINDS), so no one
        edit undoes its Promote: a two-edit Undo cut short left the idea with no repository. Such an idea takes
        Promote → task, which asks first, says so and offers no Undo; every other act stays one write."""
        from sd_db import workflow

        checkout = self.repo("/repos/ideas")
        workflow.edit_item(self.connection, self.old, {"repo": checkout}, who="test")
        self.connection.commit()
        plain = self.run_page(f"const o = C.get('idea:{self.old}'); R.off = [C.offWhy(cmd('idea.promote'), o), C.offWhy(cmd('idea.promote-linked'), o)];")
        self.assertEqual(plain["R"]["off"], ["", "it has no repository: Promote moves it"])
        self.doc = every_row(self.connection)
        out = self.run_page(f"""const o = C.get('idea:{self.old}'); FIELD_VALUES = {{ check: 'make test passes' }};
R.off = [C.offWhy(cmd('idea.promote'), o), C.offWhy(cmd('idea.promote-linked'), o)];
R.said = cmd('idea.promote-linked').consequence(o); R.undo = typeof cmd('idea.promote-linked').undo;
R.keys = [cmd('idea.promote').key, cmd('idea.promote-linked').key];
shellRun(cmd('idea.promote-linked'), o); await flush(); await flush();""")
        r = out["R"]
        self.assertEqual(r["off"], ["it has a repository: Promote → task moves it", ""])
        self.assertEqual(r["keys"], ["p", "p"])
        self.assertEqual(r["undo"], "undefined")
        self.assertIn("no Undo", r["said"])
        self.assertEqual(out["confirms"], ["idea.promote-linked"])
        # The idea's own repository is typed in already (sd:11219).
        self.assertEqual([{k: v for k, v in body.items() if k != "revision"} for _, body, _ in out["posts"]],
                         [{"kind": "task", "repo": checkout,
                           "body": "Write the whole idea down.\n\nAcceptance criteria:\n- make test passes"}])
        self.assertEqual(out["toasts"][-1], [f"Promoted to a task · #{self.old} The oldest idea", False])
        # The library's rule this follows: no single edit makes the task an idea with its repository.
        workflow.edit_item(self.connection, self.old, {"kind": "task"}, who="test")
        for one in ({"kind": "idea"}, {"kind": "idea", "repo": checkout}):
            with self.subTest(one=one), self.assertRaises(workflow.WorkflowError):
                workflow.edit_item(self.connection, self.old, one, who="test")

    def test_every_act_on_the_queues_is_one_write(self):
        """The class, held: each run and each Undo on Ideas and Followups posts once, so none can stop half done."""
        out = self.run_page(f"""FIELD_VALUES = {{ repo: '/repos/example', check: 'make test passes' }};
const acts = [['idea.promote', 'idea:{self.old}'], ['idea.park', 'idea:{self.new}'],
  ['idea.decline', 'idea:{self.new}'], ['followup.done', 'followup:{self.mine}'], ['followup.snooze', 'followup:{self.late}']];
R.counts = [];
for (const [id, key] of acts) {{
  let n = OUT.posts.length; shellRun(cmd(id), C.get(key)); await flush(); await flush(); R.counts.push([id, 'run', OUT.posts.length - n]);
  n = OUT.posts.length; await OUT.toasts[OUT.toasts.length - 1].undo(); await flush(); await flush(); R.counts.push([id, 'undo', OUT.posts.length - n]);
}}""")
        self.assertEqual([c for c in out["R"]["counts"] if c[2] != 1], [])
        self.assertEqual(len(out["R"]["counts"]), 10)

    def test_promote_asks_the_repository_and_acceptance_check_and_makes_a_build_ready_task(self):
        """sd:11219: Promote asks which repository and what acceptance check inline; OK stays off until both are given,
        and one edit makes the idea a task in that repository whose description ends in its acceptance criteria, as
        the build brief reads them. The library takes that edit whole, and its Undo, also one edit, puts the idea back."""
        checkout = self.repo("/repos/example")
        self.connection.commit()
        out = self.run_page(f"""window.shell.repos = () => Promise.resolve([{{ path: '{checkout}', name: 'example' }}]);
await window.decideQueue.load(); await flush();
const o = C.get('idea:{self.old}'), fs = cmd('idea.promote').fields(o);
R.fields = fs.map(f => [f.name, !!f.required, (f.options || []).map(x => x.value)]);
FIELD_VALUES = {{ repo: '{checkout}', check: '' }}; shellRun(cmd('idea.promote'), o); await flush();
R.refused = OUT.toasts.map(t => t.msg); R.posted = OUT.posts.length;
FIELD_VALUES = {{ repo: '{checkout}', check: 'make test passes with 0 failures' }};
R.cli = cmd('idea.promote').cli(o, FIELD_VALUES);
shellRun(cmd('idea.promote'), o); await flush(); await flush();""")
        r = out["R"]
        self.assertEqual(r["fields"], [["repo", True, ["", checkout]], ["check", True, []]])
        self.assertEqual(r["posted"], 0, "an empty acceptance check runs nothing")
        self.assertIn("Acceptance check", r["refused"][0])
        self.assertIn(f"--kind task --belongs-to '{checkout}' --body", r["cli"])
        [(path, body, _)] = out["posts"]
        self.assertEqual(path, f"/api/items/{self.old}")
        state = workflow.edit_item(self.connection, self.old, {k: v for k, v in body.items() if k != "revision"},
                                   who="operator", expected_revision=body["revision"])
        self.assertEqual((state["item"]["kind"], state["item"]["repo"]), ("task", checkout))
        self.assertEqual(json.loads(state["item"]["body"])["text"],
                         "Write the whole idea down.\n\nAcceptance criteria:\n- make test passes with 0 failures")
        back = workflow.edit_item(self.connection, self.old, {"kind": "idea", "repo": None, "body": "Write the whole idea down."},
                                  who="operator")
        self.assertEqual((back["item"]["kind"], back["item"]["repo"], json.loads(back["item"]["body"])["text"]),
                         ("idea", None, "Write the whole idea down."))

    def test_promote_waits_on_the_cards_description(self):
        """sd:11219: Promote writes the card's description with the check appended, so it is off until that is read."""
        del self.details[str(self.old)]
        out = self.run_page(f"R.off = C.offWhy(cmd('idea.promote'), C.get('idea:{self.old}'));")
        self.assertEqual(out["R"]["off"], f"#{self.old}'s description is still being read")

    def age(self, item, stamp):
        self.connection.execute("UPDATE item SET created_at = ?, updated_at = ? WHERE id = ?", (stamp, stamp, item))
        self.connection.execute("UPDATE note SET timestamp = ? WHERE item = ?", (stamp, item))

    def test_an_idea_untouched_90_days_waits_in_stale_ideas_and_revive_brings_it_back(self):
        """sd:11220: an idea whose row and notes are all 90 days old leaves the queue for Stale ideas, read at the
        document's time, so no job writes a park; the tab's count leaves it out. Revive is one note write with the
        row's revision, and the idea joins the queue. A note inside 90 days, or a task, is never stale."""
        from datetime import datetime, timedelta

        now = datetime.fromisoformat(NOW.replace("Z", "+00:00"))
        stale = (now - timedelta(days=91)).isoformat(timespec="seconds")
        edge = (now - timedelta(days=89)).isoformat(timespec="seconds")
        self.age(self.old, stale)
        self.age(self.new, stale)
        workflow.add_item_note(self.connection, self.new, body="Still thinking", kind="comment", who="operator")
        self.connection.execute("UPDATE note SET timestamp = ? WHERE item = ? AND body = 'Still thinking'",
                                (edge, self.new))
        self.age(self.task, stale)
        self.connection.commit()
        self.doc = every_row(self.connection)
        self.assertEqual([self.doc_row(i)["stale"] for i in (self.old, self.new, self.task)], [True, False, False])
        self.assertEqual(self.doc["decide"]["ideas"], 1)
        revived = json.loads(json.dumps(self.doc))
        next(r for r in revived["rows"] if r["id"] == self.old)["stale"] = False
        out = self.run_page(f"""R.card = ELS['idea-card'].html; R.stale = ELS['stale-list'].html; R.hidden = ELS['ideas-stale'].hidden;
R.tally = ELS['stale-tally'].html; R.count = OUT.counts.ideas;
shellRun(cmd('idea.revive'), C.get('stale-idea:{self.old}')); await flush(); await flush();
R.after = ELS['stale-list'].html; R.hiddenAfter = ELS['ideas-stale'].hidden; R.cardAfter = ELS['idea-card'].html;""",
                            after_post=revived)
        r = out["R"]
        self.assertIn("A newer idea", r["card"])
        self.assertIn(f"#{self.old}</span> The oldest idea", r["stale"])
        self.assertIn("1 idea untouched 90 days", r["tally"])
        self.assertFalse(r["hidden"])
        self.assertEqual(r["count"], 1)
        [(path, body, _)] = out["posts"]
        self.assertEqual((path, body["kind"], body["revision"]),
                         (f"/api/items/{self.old}/notes", "comment", self.doc_row(self.old)["revision"]))
        self.assertTrue(r["hiddenAfter"])
        self.assertIn("The oldest idea", r["cardAfter"])
        self.assertEqual(out["toasts"][-1], [f"Revived · #{self.old} The oldest idea", False])
        workflow.add_item_note(self.connection, self.old, who="operator", expected_revision=body["revision"],
                               **{k: v for k, v in body.items() if k != "revision"})
        self.assertFalse(self.doc_row_of(every_row(self.connection), self.old)["stale"])

    def test_an_unreadable_stamp_keeps_an_idea_in_the_queue(self):
        """sd:11220: a stamp that does not read is no proof of 90 days untouched, so the idea stays in the queue."""
        self.age(self.old, "not a time")
        self.connection.commit()
        self.assertFalse(self.doc_row_of(every_row(self.connection), self.old)["stale"])

    def test_the_leads_queue_shows_its_rows_and_one_press_declines_the_old_ones(self):
        """sd:14362: News leads lists each waiting lead with its score and age; its Decline starts at score 10 and 14
        days, where the writing queues' 6 and 30 would move no lead, names the rows and posts them."""
        row = {"item": 701, "title": "Old <b>lead</b>", "score": 9.0, "age": 40, "revision": "d" * 64}
        self.leads = [200, {"pool": [row, {**row, "item": 702, "title": "New lead", "age": 3}],
                            "declined": [{"item": 700, "title": "Gone lead", "at": NOW, "by": "dashboard"}],
                            "defaults": {"score": 10, "days": 14}}]
        out = self.run_page("""const o = C.get('queue:lead'); R.hidden = ELS['leads-sec'].hidden; R.list = ELS['leads-list'].html;
R.tally = ELS['leads-tally'].html; R.off = C.offWhy(cmd('queue.decline'), o); R.said = cmd('queue.decline').consequence(o);
R.fields = cmd('queue.decline').fields(o).map(f => [f.name, f.value]);
shellRun(cmd('queue.decline'), o); await flush(); await flush();""")
        r = out["R"]
        self.assertFalse(r["hidden"])
        self.assertIn("Old &lt;b&gt;lead&lt;/b&gt;", r["list"])
        self.assertIn("New lead", r["list"])
        self.assertIn("Gone lead", r["list"])
        self.assertIn("score 9", r["list"])
        self.assertIn("40 days old", r["list"])
        self.assertIn("2 leads waiting", r["tally"])
        self.assertEqual(r["off"], "")
        self.assertEqual(r["fields"], [["score", "10"], ["days", "14"]])
        self.assertIn("Decline 1 below score 10 older than 14 days in News leads: #701", r["said"])
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/triage/decline", {
            "kind": "lead", "score": 10, "days": 14, "items": [{"item": 701, "revision": "d" * 64}]}]])

    def test_decline_opens_its_dialog_when_the_defaults_match_no_lead(self):
        """sd:15134: the dialog is where the score and age change, so Decline is on while any lead waits; the dialog
        names how many leads the typed values move, none at the defaults, and OK posts those."""
        lead = {"item": 702, "title": "New lead", "score": 9.0, "age": 3, "revision": "d" * 64}
        self.leads = [200, {"pool": [lead], "declined": [], "defaults": {"score": 10, "days": 14}}]
        out = self.run_page("""const o = C.get('queue:lead'), c = cmd('queue.decline'); R.list = ELS['leads-list'].html; R.off = C.offWhy(c, o);
R.said = [c.consequence(o, {}), c.consequence(o, { score: '10', days: '2' })];
shellRun(c, o); await flush(); R.posts = OUT.posts.length;
FIELD_VALUES = { days: '2' }; shellRun(c, o); await flush(); await flush();""")
        r = out["R"]
        self.assertEqual(r["off"], "")
        self.assertNotIn("disabled", r["list"])
        self.assertEqual(out["confirms"], ["queue.decline"] * 2)
        self.assertIn("Decline 0 below score 10 older than 14 days in News leads: none.", r["said"][0])
        self.assertIn("Decline 1 below score 10 older than 2 days in News leads: #702 New lead.", r["said"][1])
        self.assertEqual(r["posts"], 0, "OK at the defaults moves no lead, so it posts nothing")
        self.assertEqual([p[:2] for p in out["posts"]], [["/api/triage/decline", {
            "kind": "lead", "score": 10, "days": 2, "items": [{"item": 702, "revision": "d" * 64}]}]])

    def test_decline_is_off_when_no_lead_waits(self):
        self.leads = [200, {"pool": [], "defaults": {"score": 10, "days": 14}, "declined": [
            {"item": 700, "title": "Gone lead", "at": NOW, "by": "dashboard"}]}]
        out = self.run_page("R.off = C.offWhy(cmd('queue.decline'), C.get('queue:lead')); R.list = ELS['leads-list'].html;")
        self.assertEqual(out["R"]["off"], "no row waits")
        self.assertIn('disabled title="no lead waits"', out["R"]["list"])

    def test_a_declined_lead_shows_the_local_day(self):
        self.leads = [200, {"pool": [], "defaults": {"score": 10, "days": 14}, "declined": [
            {"item": 703, "title": "Gone lead", "at": "2026-12-16T00:11:00+00:00", "by": "dashboard"}]}]
        with patch.dict(os.environ, {"TZ": "Etc/GMT+7"}):
            out = self.run_page("R.list = ELS['leads-list'].html;")
        self.assertIn("declined 2026-12-15 by dashboard", out["R"]["list"])

    def test_the_leads_section_hides_with_no_lead_and_says_a_failed_read(self):
        out = self.run_page("R.hidden = ELS['leads-sec'].hidden;")
        self.assertTrue(out["R"]["hidden"])
        self.leads = [503, {"error": "database is locked"}]
        out = self.run_page("R.hidden = ELS['leads-sec'].hidden; R.list = ELS['leads-list'].html; R.card = ELS['idea-card'].html;")
        self.assertFalse(out["R"]["hidden"])
        self.assertIn("The leads were not read", out["R"]["list"])
        self.assertIn("The oldest idea", out["R"]["card"], "a failed leads read hides no idea")

    def test_a_vault_row_offers_none_of_the_three(self):
        row = next(r for r in self.doc["rows"] if r["id"] == self.old)
        row["base"] = "blog-idea"
        out = self.run_page(f"R.off = ['idea.promote', 'idea.park', 'idea.decline'].map(id => C.offWhy(cmd(id), C.get('idea:{self.old}')));")
        self.assertEqual(set(out["R"]["off"]), {"a blog-idea row moves by its stage: open its page"})

    def test_a_blog_idea_takes_accept_to_piece_which_asks_first_and_posts_its_revision(self):
        """sd:15336: a blog idea's card offered only "open its page"; Accept → piece makes it a Writing piece at
        Accepted from the card. It writes a file and moves the row, so it asks first, with an optional slug, and has
        no Undo. Another vault row and a plain idea say why they take none."""
        row = self.doc_row(self.old)
        row.update(base="blog-idea", stage="inbox")
        out = self.run_page(f"""const o = C.get('idea:{self.old}'), as = ch => ({{ ...o, row: {{ ...o.row, ...ch }} }});
R.off = [C.offWhy(cmd('idea.piece'), o), C.offWhy(cmd('idea.piece'), as({{ base: 'tip' }})),
  C.offWhy(cmd('idea.piece'), as({{ base: null }}))];
R.key = cmd('idea.piece').key; R.undo = typeof cmd('idea.piece').undo; R.said = cmd('idea.piece').consequence(o);
R.cli = [cmd('idea.piece').cli(o, {{ slug: '' }}), cmd('idea.piece').cli(o, {{ slug: 'short-name' }})];
FIELD_VALUES = {{ slug: ' short-name ' }}; shellRun(cmd('idea.piece'), o); await flush(); await flush();
R.card = ELS['idea-card'].html;""")
        self.assertEqual(out["R"]["off"], ["", "only a blog idea becomes a writing piece",
                                           "only a blog idea becomes a writing piece"])
        self.assertEqual((out["R"]["key"], out["R"]["undo"]), ("a", "undefined"))
        self.assertIn("Accepted", out["R"]["said"])
        self.assertIn("no Undo", out["R"]["said"])
        self.assertEqual(out["R"]["cli"], [f"sd writing promote {self.old}",
                                           f"sd writing promote {self.old} --slug 'short-name'"])
        self.assertEqual(out["confirms"], ["idea.piece"])
        self.assertEqual(out["posts"][0][:2], ["/api/decide/piece", {"item": self.old, "slug": "short-name",
                                                                   "revision": row["revision"]}])
        self.assertEqual(out["toasts"][-1], [f"Accepted as a writing piece · #{self.old} The oldest idea", False])
        self.assertNotIn("The oldest idea", out["R"]["card"], "the accepted idea leaves the card")

    def test_a_writing_piece_leaves_the_ideas_queue_on_every_read(self):
        """Review of build/sd-4665 (sd:15336): Accept → piece keeps the row's kind idea, so the next read put the
        accepted idea back on the card. A piece is decided: Decide's tab, its count and Today's line leave it out, and
        Tasks lists it, as it lists a parked idea."""
        set_item_fields(self.connection, self.old, piece="2026/a-post")
        self.connection.commit()
        self.doc = every_row(self.connection)
        self.assertIsNone(tasks_screen.on_decide(self.doc_row(self.old)))
        self.assertEqual(self.doc["decide"]["ideas"], 1)
        self.assertEqual(tasks_screen.ideas_waiting(self.connection, now=NOW), 1)
        out = self.run_page("await window.decideQueue.load(); R.card = ELS['idea-card'].html; R.tally = ELS['ideas-tally'].html;")
        self.assertNotIn("The oldest idea", out["R"]["card"])
        self.assertIn(f"#{self.new} A newer idea", out["R"]["card"])
        self.assertIn("1 idea left", out["R"]["tally"])
        self.assertEqual(out["counts"]["ideas"], 1)

    def test_followups_split_who_owes_with_the_overdue_row_first(self):
        out = self.run_page(f"""R.owe = ELS['owe-list'].html; R.owed = ELS['owed-list'].html; R.tally = ELS['owe-tally'].html;
R.nudge = [C.offWhy(cmd('followup.nudge'), C.get('followup:{self.theirs}')), C.offWhy(cmd('followup.nudge'), C.get('followup:{self.mine}'))];
shellRun(cmd('followup.nudge'), C.get('followup:{self.theirs}')); await flush();
R.said = (cmd('followup.nudge').consequence || (() => ''))(C.get('followup:{self.theirs}'));""")
        owe, owed = out["R"]["owe"], out["R"]["owed"]
        self.assertLess(owe.index("Reply about the date"), owe.index("Send the notes"), "the overdue row leads")
        self.assertIn("overdue · due 2000-01-01", owe)
        self.assertNotIn("Waiting on the quote", owe)
        self.assertIn("Waiting on the quote", owed)
        self.assertIn("waited", owed)
        self.assertIn("2 followups, 1 overdue", out["R"]["tally"])
        self.assertEqual(out["R"]["nudge"], ["", "only a followup someone else owes takes a nudge"])
        self.assertEqual(out["posts"][0][0], f"/api/items/{self.theirs}/draft-email")
        # Class pass of sd:11216: the nudge sends the item to Claude and writes to Gmail, so it asks first.
        self.assertEqual(out["confirms"], ["followup.nudge"])
        self.assertIn("Nothing is sent", out["R"]["said"])

    def test_the_area_pick_narrows_ideas_stale_ideas_and_followups_and_counts_each_area(self):
        """sd:15783: an area's page listed its ideas and followups because Decide's Area pick held for Decisions alone. The
        pick narrows both tabs, and the row a key acts on is never one the pick hides."""
        doc = json.loads(json.dumps(self.doc))
        for row in doc["rows"]:
            row["place"] = "hoa" if row["id"] in (self.old, self.late) else "personal"
        doc["rows"].append({**next(r for r in doc["rows"] if r["id"] == self.new), "id": 999, "title": "A stale idea", "stale": True})
        self.doc = doc
        r = self.run_page(f"""window.SHELL_AREAS = [{{ id: 'personal', label: 'Personal' }}, {{ id: 'hoa', label: 'HOA' }}];
const read = () => [ELS['idea-card'].html, ELS['ideas-tally'].html, ELS['owe-list'].html, ELS['owed-list'].html, ELS['stale-tally'].html, OUT.counts.ideas, OUT.counts.followups];
R.all = read(); R.areas = OUT.areaCounts;
VIEW = 'followups'; C.select('followup:{self.mine}'); window.shell.view.areaSet('hoa'); R.hoa = read(); R.cur = C.selected() ? C.selected().id : null;
VIEW = 'ideas'; window.shell.view.areaSet('personal'); R.own = read();""")["R"]
        self.assertEqual(r["areas"]["ideas"], {"all": 2, "hoa": 1, "personal": 1})
        self.assertEqual(r["areas"]["followups"], {"all": 3, "hoa": 1, "personal": 2})
        self.assertIn("The oldest idea", r["all"][0])
        self.assertEqual([r[k][5:] for k in ("all", "hoa", "own")], [[2, 3], [1, 1], [1, 2]])
        self.assertIn("Reply about the date", r["hoa"][2])
        self.assertNotIn("Send the notes", r["hoa"][2])
        self.assertIn("Nobody owes you a followup in this area.", r["hoa"][3])
        self.assertIsNone(r["cur"], "a followup the pick hides stayed selected, so x would close it")
        self.assertIn("A newer idea", r["own"][0])
        self.assertEqual([r[k][4] for k in ("all", "hoa")], ["<span>1 idea untouched 90 days</span>", "<span>0 ideas untouched 90 days</span>"])

    def test_a_nudge_is_off_for_a_followup_with_no_area_of_its_own(self):
        """Round 3 of build/sd-3311 (sd:11218): the draft goes to the account of the followup's own area, and the
        route refuses one with none, so the row says why instead of offering a press that fails."""
        bare = create_item(self.connection, kind="followup", title="Waiting, no area", status="planning",
                           fields={"owed_by": "others"})
        self.connection.commit()
        self.doc = every_row(self.connection)
        out = self.run_page(f"""R.off = [C.offWhy(cmd('followup.nudge'), C.get('followup:{bare}')), C.offWhy(cmd('followup.nudge'), C.get('followup:{self.theirs}'))];
shellRun(cmd('followup.nudge'), C.get('followup:{bare}')); await flush();""")
        self.assertEqual(out["R"]["off"], ["it has no area of its own: set Area on its page, so the draft goes to that account", ""])
        self.assertEqual(out["posts"], [])

    def test_a_nudge_is_on_for_a_sweep_wait_with_no_area(self):
        """Review of build/sd-3481 (sd:11218): the Work sweep files its wait with no area when Tasks name no work realm,
        and the draft route reads the account from its `work-sweep:` ref, so the row offers the nudge."""
        swept = create_item(self.connection, kind="followup", title="Waiting on the review", status="planning",
                            source="task-ref", external_id="work-sweep:gmail-m4", fields={"owed_by": "others"})
        self.connection.commit()
        self.doc = every_row(self.connection)
        out = self.run_page(f"R.off = C.offWhy(cmd('followup.nudge'), C.get('followup:{swept}'));")
        self.assertEqual(out["R"]["off"], "")

    def test_done_and_snooze_take_undo(self):
        import datetime

        # Snooze reads the queue again: the server's next read carries the new due date.
        to = (datetime.date.today() + datetime.timedelta(days=7)).isoformat()
        later = json.loads(json.dumps(self.doc))
        next(r for r in later["rows"] if r["id"] == self.late)["due"] = to
        out = self.run_page(f"""shellRun(cmd('followup.snooze'), C.get('followup:{self.late}')); await flush();
R.owe = ELS['owe-list'].html; await OUT.toasts[OUT.toasts.length - 1].undo(); await flush(); await flush();
shellRun(cmd('followup.done'), C.get('followup:{self.mine}')); await flush();
await OUT.toasts[OUT.toasts.length - 1].undo(); await flush();""", after_post=later)
        bodies = [(path, {k: v for k, v in body.items() if k != "revision"}) for path, body, _ in out["posts"]]
        self.assertEqual(bodies[0][0], f"/api/items/{self.late}")
        self.assertRegex(bodies[0][1]["due"], r"^\d{4}-\d\d-\d\d$")
        # Lead review of sd:11216: the queue lists a followup whatever its due date (`onDecide`), so a row that left
        # on Snooze came back on the next read; it stays, at its new date, as every read will draw it.
        self.assertIn("Reply about the date", out["R"]["owe"])
        self.assertIn(f"due {bodies[0][1]['due']}", out["R"]["owe"])
        self.assertEqual(bodies[1], (f"/api/items/{self.late}", {"due": "2000-01-01"}))
        self.assertEqual(bodies[2:], [(f"/api/items/{self.mine}/status", {"status": "done"}),
                                      (f"/api/items/{self.mine}/status", {"status": "planning"})])

    def test_a_snoozed_repeating_followup_that_turns_scheduled_leaves_the_queue(self):
        """Review of sd:11216 (decide-queue.js:142): Snooze moved a repeating followup's due date past its opening day,
        which makes it a scheduled occurrence (reads.opens_on_clause), Tasks' again; the queue kept the row and its
        Done, which would close the occurrence before it opens. Snooze reads the queue again."""
        import datetime

        rep = create_item(self.connection, kind="followup", title="Weekly check-in", status="planning",
                          due="2026-09-06", recurrence="FREQ=WEEKLY", recurrence_lead=0)
        self.connection.commit()
        self.doc = every_row(self.connection)
        self.assertEqual(tasks_screen.on_decide(self.doc_row(rep)), "followups")
        to = (datetime.date.today() + datetime.timedelta(days=7)).isoformat()
        workflow.edit_item(self.connection, rep, {"due": to}, who="operator")
        self.connection.commit()
        later = every_row(self.connection)
        self.assertIsNone(tasks_screen.on_decide(next(r for r in later["rows"] if r["id"] == rep)))
        out = self.run_page(f"""shellRun(cmd('followup.snooze'), C.get('followup:{rep}')); await flush(); await flush();
R.owe = ELS['owe-list'].html;""", after_post=later)
        self.assertEqual(out["posts"][0][0], f"/api/items/{rep}")
        self.assertNotIn("Weekly check-in", out["R"]["owe"])

    def test_a_snoozed_repeating_followup_leaves_before_the_read_again_answers(self):
        """sd:12307: between Snooze's write and the queue's next read, the row and its Done stayed on screen, so a
        second key closed an occurrence the write had just scheduled. It leaves at once, and a read that never
        answers does not bring it back."""
        rep = create_item(self.connection, kind="followup", title="Weekly check-in", status="planning",
                          due="2026-09-06", recurrence="FREQ=WEEKLY", recurrence_lead=0)
        self.connection.commit()
        self.doc = every_row(self.connection)
        out = self.run_page(f"""const A = ANSWER;
ANSWER = (path, body) => path === '/api/tasks?decide=1' && OUT.posts.length ? new Promise(() => {{}}) : A(path, body);
shellRun(cmd('followup.snooze'), C.get('followup:{rep}')); await flush(); await flush();
R.owe = ELS['owe-list'].html;""")
        self.assertEqual([p[0] for p in out["posts"]], [f"/api/items/{rep}"])
        self.assertNotIn("Weekly check-in", out["R"]["owe"])

    def test_the_idea_card_is_the_selection_only_while_ideas_shows(self):
        """Review of sd:11216 (decide-queue.js:114): Scoring no longer clears every selection on a view change, so
        Ideas releases its own card when another view shows, or p, k and d would act on an idea no one sees."""
        out = self.run_page("""R.shown = SELECTED[SELECTED.length - 1];
VIEW = 'followups'; document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: VIEW } })); await flush();
R.left = SELECTED[SELECTED.length - 1];
VIEW = 'ideas'; document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: VIEW } })); await flush();
R.back = SELECTED[SELECTED.length - 1];""")
        self.assertEqual((out["R"].get("shown"), out["R"].get("left"), out["R"].get("back")),
                         (f"idea:{self.old}", None, f"idea:{self.old}"))

    def test_a_parked_idea_leaves_the_tab_for_tasks_and_the_tally_links_it(self):
        """Class pass of sd:11216: Park left an idea on no page. A parked idea is Tasks' again, where Unpark is; the
        Ideas tally links it, and the tab and its count leave it out."""
        workflow.edit_item(self.connection, self.old, {"parked": True}, who="operator")
        self.connection.commit()
        self.doc = every_row(self.connection)
        self.assertEqual(self.doc["decide"]["ideas"], 1)
        self.assertIsNone(tasks_screen.on_decide(self.doc_row(self.old)))
        out = self.run_page("R.card = ELS['idea-card'].html; R.tally = ELS['ideas-tally'].html;")
        self.assertNotIn("The oldest idea", out["R"]["card"])
        self.assertIn('<a href="/tasks?parked=1">1 parked, on Tasks</a>', out["R"]["tally"])

    #: A change on the Kind select; R.focus is the select the redraw gives the keyboard back to.
    KIND = """const pickKind = value => ELS['ideas-kind'].listeners.change[0]({ target: { type: 'select-one', dataset: { pick: 'ikind' }, value },
  currentTarget: { querySelectorAll: () => [...ELS['ideas-kind'].html.matchAll(/<select [^>]*data-pick="(\\w+)"/g)].map(m => ({ dataset: { pick: m[1] }, focus() { R.focus = m[1]; } })) } });
"""

    def test_kind_is_a_dropdown_that_narrows_the_ideas_to_one_kind(self):
        """sd:15980: the kinds come from the rows and can grow, so they are the shell's single select, not a row of chips."""
        row = self.doc_row(self.new)
        self.doc["rows"].append({**row, "id": 990, "title": "A vault idea", "base": "blog-idea", "created": "2026-01-01"})
        out = self.run_page(self.KIND + """R.bar = ELS['ideas-kind'].html;
pickKind('idea'); R.picked = ELS['ideas-kind'].html; R.card = ELS['idea-card'].html; R.tally = ELS['ideas-tally'].html;
pickKind(''); R.back = ELS['ideas-tally'].html;""")["R"]
        self.assertIn('<label class="label" for="f-ikind">Kind</label><select id="f-ikind" class="fsel" data-pick="ikind">'
                      '<option value="" selected>All</option><option value="blog-idea">blog-idea</option>'
                      '<option value="idea">idea</option></select>', out["bar"])
        self.assertIn('<option value="idea" selected>idea</option>', out["picked"])
        self.assertIn("The oldest idea", out["card"])
        self.assertIn("2 ideas left", out["tally"])
        self.assertIn("3 ideas left", out["back"])
        self.assertEqual(out["focus"], "ikind", "the redraw replaced the select, so the pick lost the keyboard")

    def test_the_last_idea_of_the_picked_kind_leaving_shows_the_rest(self):
        """Class pass of sd:11216: with a kind picked, its last idea leaving hid the choice and kept the pick, so the
        tab showed no idea though one waited under another kind. The pick clears once its kind is gone."""
        row = self.doc_row(self.new)
        self.doc["rows"].append({**row, "id": 990, "title": "A vault idea", "base": "blog-idea", "created": "2026-01-01"})
        out = self.run_page(self.KIND + f"""pickKind('idea');
shellRun(cmd('idea.decline'), C.get('idea:{self.old}')); await flush(); await flush();
shellRun(cmd('idea.decline'), C.get('idea:{self.new}')); await flush(); await flush();
R.card = ELS['idea-card'].html; R.kind = ELS['ideas-kind'].html;""")
        self.assertIn("A vault idea", out["R"]["card"])
        self.assertEqual(out["R"]["kind"], "", "one kind left is no choice")

    def test_the_page_and_the_server_put_every_row_on_the_same_tab(self):
        """Last class pass of sd:11216: which tab lists a row was written three times (the server, Tasks' script,
        Decide's script), and they drifted: a parked idea was on no page. The scripts ask one copy, shell.onDecide,
        and this holds it to tasks_screen.on_decide over every kind, status, park and schedule."""
        base = self.doc_row(self.task)
        rows = [{**base, "kind": kind, "status": status, "parked": parked, "scheduled": scheduled, "machine": machine,
                 "piece": piece}
                for kind in ("task", "idea", "followup", "report") for status in ("planning", "ready", "done")
                for parked in (False, True) for scheduled in (None, "2026-12-01") for machine in (False, True)
                for piece in (None, "2026/a-post")]
        out = self.run_page(f"R.tabs = {json.dumps(rows)}.map(t => window.shell.onDecide(t, new Set({json.dumps(self.doc['ideas'])})));")
        self.assertEqual(out["R"]["tabs"], [tasks_screen.on_decide(row) for row in rows])
        self.assertEqual({tab for tab in out["R"]["tabs"]}, {None, "ideas", "followups"})

    def test_a_followup_a_run_filed_stays_on_tasks_off_the_followups_tab(self):
        """sd:11218: a followup a session or job run filed (its ref's source is a run's, such as open-threads or hub)
        is work for a session, not one the operator owes: Tasks keeps it, and Followups, its count and Today's line
        leave it out. The source part matches exactly, so a look-alike or an operator ref stays on the tab."""
        filed = {}
        for ref in ("open-threads:2026-12-06:lane-cancel", "hub:example-request", "advisory:2026-12-05:a",
                    "operator:a-thing", "open-threadsx:2026-12-06:b", "personal-sweep:gmail-m1"):
            filed[ref] = create_item(self.connection, kind="followup", title=f"Filed under {ref}", status="planning",
                                     due="2000-01-01", source="task-ref", external_id=ref)
        self.connection.commit()
        self.doc = every_row(self.connection)
        tabs = {ref: tasks_screen.on_decide(self.doc_row(item)) for ref, item in filed.items()}
        self.assertEqual(tabs, {"open-threads:2026-12-06:lane-cancel": None, "hub:example-request": None,
                                "advisory:2026-12-05:a": None, "operator:a-thing": "followups",
                                "open-threadsx:2026-12-06:b": "followups", "personal-sweep:gmail-m1": "followups"})
        self.assertEqual(self.doc["decide"]["followups"], 6)
        out = self.run_page("R.owe = ELS['owe-list'].html; R.tabs = OUT.counts;")
        self.assertNotIn("lane-cancel", out["R"]["owe"])
        self.assertIn("Filed under operator:a-thing", out["R"]["owe"])
        self.assertEqual(out["counts"]["followups"], 6)
        work = now_screen.work_rows(self.connection, NOW)
        [line] = [row for row in now_screen.needs([], work=work, live=set(), today=NOW[:10], lanes=[], briefs=[])
                  if row["id"] == "followups"]
        # The late one the test sets up, and the three late ones not a run's.
        self.assertEqual(line["links"][0]["n"], 4)

    def test_a_repeating_followups_done_asks_first_and_offers_no_undo(self):
        """Class pass of sd:11216: Done on a repeating followup opens its next occurrence and moves the rule to it, so
        a move back left two open rows. Like Tasks' Done → next occurrence, it asks first and offers no Undo; a repeating
        idea's Decline, the same close, is refused for its page. A one-off row keeps Done and Decline with Undo."""
        self.doc_row(self.mine).update(recurrence="FREQ=WEEKLY", next_due="2099-01-08")
        self.doc_row(self.old)["recurrence"] = "FREQ=MONTHLY"
        out = self.run_page(f"""const o = C.get('followup:{self.mine}'), i = C.get('idea:{self.old}');
R.off = [C.offWhy(cmd('followup.done'), o), C.offWhy(cmd('followup.complete'), o), C.offWhy(cmd('followup.complete'), C.get('followup:{self.late}')),
  C.offWhy(cmd('idea.decline'), i)];
R.keys = [cmd('followup.done').key, cmd('followup.complete').key, cmd('followup.complete').risk];
R.said = cmd('followup.complete').consequence(o);
shellRun(cmd('followup.complete'), o); await flush(); await flush();""")
        off = out["R"]["off"]
        self.assertIn("repeats", off[0])
        self.assertEqual(off[1], "")
        self.assertIn("does not repeat", off[2])
        self.assertIn("repeats", off[3])
        self.assertEqual(out["R"]["keys"], ["x", "x", "confirm"])
        self.assertIn("2099-01-08", out["R"]["said"])
        self.assertIn("no Undo", out["R"]["said"])
        self.assertEqual(out["confirms"], ["followup.complete"])
        self.assertEqual([(p, b["status"]) for p, b, _ in out["posts"]], [(f"/api/items/{self.mine}/status", "done")])
        self.assertFalse(any(undo for _, undo in out["toasts"]), out["toasts"])

    def test_skip_moves_past_an_idea_the_card_cannot_act_on(self):
        """Class pass of sd:11216: the card is the oldest idea, and a vault row takes none of p, k and d, so the oldest
        vault idea hid every idea behind it; Writing and Tasks send vault ideas here. Skip moves the card to the back of
        the queue and writes nothing: each idea is reachable, and after the last the first comes round again."""
        self.doc["rows"].append({**self.doc_row(self.new), "id": 990, "title": "A vault idea", "base": "blog-idea",
                                 "created": "2000-01-01"})
        out = self.run_page("""const card = () => ELS['idea-card'].html.match(/#(\\d+) /)[1], seen = [card()];
R.off = C.offWhy(cmd('idea.skip'), C.get('idea:990')); R.key = cmd('idea.skip').key;
for (let n = 0; n < 3; n++) { shellRun(cmd('idea.skip'), C.get('idea:' + seen[seen.length - 1])); await flush(); seen.push(card()); }
R.seen = seen;""")
        self.assertEqual((out["R"]["off"], out["R"]["key"]), ("", "s"))
        self.assertEqual(out["R"]["seen"], ["990", str(self.old), str(self.new), "990"])
        self.assertEqual(out["posts"], [])

    def doc_row(self, item):
        return next(r for r in self.doc["rows"] if r["id"] == item)

    @staticmethod
    def doc_row_of(doc, item):
        return next(r for r in doc["rows"] if r["id"] == item)


PIECE_TEMPLATE = "---\ntitle: \"\"\ntype: blog\nstatus: idea\ncreated: YYYY-MM-DD\nupdated: YYYY-MM-DD\n---\n\n## Draft\n"


class TheAcceptRoute(BrowserSession):
    """sd:15336: `/api/decide/piece` makes a blog idea a Writing piece at Accepted, through `writing.promote`."""

    def setUp(self):
        super().setUp()
        with_built_ins(self)
        from sd_db import upsert_repo

        self.repo = Path(self.tmp.name) / "writing"
        (self.repo / "templates").mkdir(parents=True)
        (self.repo / "templates/piece-template.md").write_text(PIECE_TEMPLATE)
        upsert_repo(self.connection, str(self.repo))
        self.idea = create_item(self.connection, kind="idea", title="An example blog idé", source="vault", repo=str(self.repo),
                                external_id="blog-idea:blog-idea/An example blog idé.md", stage="inbox",
                                fields={"kind": "blog-idea"}, body={"markdown": "## Thesis\n\nA thesis.\n"})
        self.connection.commit()

    @patch("sd_db.writing.now", lambda: NOW)  # the piece key holds the year
    def test_accept_makes_the_piece_once_and_a_second_press_is_stale(self):
        payload = {"item": self.idea, "revision": workflow.item_state(self.connection, self.idea)["revision"],
                   "slug": "  "}
        for bad in ({**payload, "revision": "x"}, {"item": self.idea}, {**payload, "item": "1"},
                    {**payload, "slug": 7}, {**payload, "who": "x"}):
            with self.subTest(payload=bad):
                self.assertEqual(self.post("/api/decide/piece", bad)[0], 400)
        status, _, state = self.post("/api/decide/piece", payload)
        self.assertEqual(status, 200, state)
        row = workflow.item_state(self.connection, self.idea)["item"]
        self.assertEqual((row["stage"], row["status"], row["piece"]), ("accepted", "ready", f"{NOW[:4]}/an-example-blog-ide"))
        written = self.repo / "content" / row["piece"] / "index.md"
        self.assertIn("A thesis.", written.read_text())
        before = written.read_bytes()
        self.assertEqual(self.post("/api/decide/piece", payload)[0], 409)
        self.assertEqual(written.read_bytes(), before)

    def test_a_refusal_writes_no_file_and_says_why(self):
        (self.repo / "templates/piece-template.md").unlink()
        payload = {"item": self.idea, "revision": workflow.item_state(self.connection, self.idea)["revision"]}
        status, _, body = self.post("/api/decide/piece", payload)
        self.assertEqual(status, 400)
        self.assertIn("piece-template.md", body["error"])
        self.assertFalse((self.repo / "content").exists())
        self.assertIsNone(workflow.item_state(self.connection, self.idea)["item"]["piece"])


class TheTodayLine(ScreenCase):
    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def test_today_counts_the_overdue_followups_i_owe_and_links_the_tab(self):
        """Today lists no followup row; the overdue ones the operator owes are one count linking Decide's Followups."""
        late = create_item(self.connection, kind="followup", title="Reply about the date", status="planning",
                           due="2000-01-01")
        create_item(self.connection, kind="followup", title="Also late", status="planning", due="2000-01-02")
        create_item(self.connection, kind="followup", title="They are late", status="planning", due="2000-01-01",
                    fields={"owed_by": "others"})
        task = create_item(self.connection, kind="task", title="A late task", status="planning", due="2000-01-01")
        self.connection.commit()
        work = now_screen.work_rows(self.connection, NOW)
        listed = now_screen.needs([], work=work, live=set(), today=NOW[:10], lanes=[], briefs=[])
        members = [m for row in listed for m in (row.get("members") or [row])]
        self.assertNotIn(late, [m.get("item") for m in members])
        self.assertIn(task, [m.get("item") for m in members])
        [line] = [row for row in listed if row["id"] == "followups"]
        self.assertEqual(line["links"], [{"label": "I owe, overdue", "n": 2, "href": "/decide?area=all#view=followups"}])
        self.assertEqual(line["what"], "2 followups you owe are overdue")

    def test_today_counts_writing_pieces_waiting_on_the_operator(self):
        """sd:11230: Today has one line, "Writing: N in review, N ready to publish", linking the sdw Board at each
        stage; a parked piece, an idea that is no piece and other stages count nothing, and none waiting is no line."""
        self.assertEqual(now_screen.writing_rows(self.connection), [])

        def piece(stage, slug, *, parked=False):
            item = create_item(self.connection, kind="idea", title=f"Piece {slug}", status="in_progress", stage=stage)
            set_item_fields(self.connection, item, piece=slug)
            if parked:  # the row a piece's own park control leaves, without its file move
                writes.park(self.connection, item, who="operator", reason="later")
            return item

        piece("review", "a")
        piece("review", "b")
        piece("ready", "c")
        piece("drafting", "d")
        piece("review", "e", parked=True)
        create_item(self.connection, kind="idea", title="No piece", status="planning", stage="review")
        self.connection.commit()
        [line] = now_screen.writing_rows(self.connection)
        self.assertEqual(line["what"], "Writing: 2 in review, 1 ready to publish")
        self.assertEqual(line["links"], [{"label": "Review", "n": 2, "href": "/sdw/writing?stage=review"},
                                         {"label": "Ready", "n": 1, "href": "/sdw/writing?stage=ready"}])
        listed = now_screen.needs(now_screen.writing_rows(self.connection), work=[], live=set(), today=NOW[:10],
                                  lanes=[], briefs=[])
        self.assertEqual([row["id"] for row in listed], ["writing"])

    def test_today_asks_five_ideas_a_day_and_counts_as_the_ideas_tab_does(self):
        """sd:11222: Today's "to decide" line asks up to five ideas and links Decide's Ideas; its count is the tab's
        (open, unparked, not stale), so the two agree. Fewer waiting asks that many; none waiting raises no line."""
        self.assertEqual(now_screen.decide_rows(self.connection, NOW), [])
        ideas = [create_item(self.connection, kind="idea", title=f"Idea {n}", status="planning") for n in range(8)]
        workflow.edit_item(self.connection, ideas[0], {"parked": True}, who="operator")
        stamp = "2026-01-01T00:00:00+00:00"
        self.connection.execute("UPDATE item SET created_at = ?, updated_at = ? WHERE id = ?", (stamp, stamp, ideas[1]))
        self.connection.execute("UPDATE note SET timestamp = ? WHERE item = ?", (stamp, ideas[1]))
        workflow.change_status(self.connection, ideas[2], "done", who="operator")
        self.connection.commit()
        doc = every_row(self.connection)
        [line] = now_screen.decide_rows(self.connection, NOW)
        self.assertEqual(doc["decide"]["ideas"], 5)
        self.assertEqual(line["what"], "5 to decide today")
        self.assertEqual(line["links"], [{"label": "Ideas", "n": 5, "href": "/decide?area=all#view=ideas"}])
        for item in ideas[3:6]:
            workflow.change_status(self.connection, item, "done", who="operator")
        self.connection.commit()
        [line] = now_screen.decide_rows(self.connection, NOW)
        self.assertEqual((line["what"], line["detail"]), ("2 to decide today", "2 of 2 ideas wait on Decide"))
        work = now_screen.work_rows(self.connection, NOW)
        listed = now_screen.needs(now_screen.decide_rows(self.connection, NOW), work=work, live=set(), today=NOW[:10],
                                  lanes=[], briefs=[])
        self.assertEqual([row["id"] for row in listed if row["id"] == "decide-ideas"], ["decide-ideas"])
