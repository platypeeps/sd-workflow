"""HOA's Phone line view (sd:9763): rosters with names, this week's ring order, edit, redeploy and calls.

What this slice promises: `/api/hoa/phone` reads the env file's three rosters, names each number from its name line and
gives `phone-line.js`'s ring order for the week, and never the Twilio key. Edit writes one roster and its names at once,
mode 600, and refuses a file changed since the read. Redeploy runs the checkout's `deploy.py` only on confirm, at the
revision its dry-run plan was shown at. Calls reads Twilio's call list, named; a reply of the wrong shape is not read.

The checkout's `deploy.py` here is a stub that records its argv. No test reaches Twilio.
"""

from __future__ import annotations

import http.server
import json
import stat
import tempfile
import threading
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from sd_dashboard import hoa_phone
from sd_db import workflow
from test_workflow_actions import BrowserSession

STUB = r'''import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
with open(here / "runs.txt", "a") as runs:
    runs.write(json.dumps(sys.argv[1:]) + "\n")
print("update: LEAK_ROSTER" if "--dry-run" in sys.argv else "deployed")
'''

SID = "AC" + "0" * 32
ENV = f"""TWILIO_ACCOUNT_SID={SID}
TWILIO_API_KEY=SKexample
TWILIO_API_SECRET=example-secret
# a comment the operator keeps
LEAK_ROSTER=+13035550100,+13035550101,+13035550102
BOARD_ROSTER=
VOICEMAIL_EMAIL=board@example.test
# name +13035550100 Ada Example
# name +13035550101 Bö Example
"""


class PhoneLine(BrowserSession):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.hoa = root / "hoa"
        (self.hoa / "board" / "phone-line").mkdir(parents=True)
        (self.hoa / "board" / "phone-line" / "deploy.py").write_text(STUB)
        self.repo(str(self.hoa))
        self.env = root / "twilio.env"
        self.env.write_text(ENV)
        self.env.chmod(0o600)
        for name, value in (("ENV", self.env), ("LOCK", root / "state" / "lock")):
            patch = mock.patch.object(hoa_phone, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def read(self, path="/api/hoa/phone"):
        status, _, body = self.request(path, headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def runs(self):
        try:
            return [json.loads(x) for x in (self.hoa / "board" / "phone-line" / "runs.txt").read_text().splitlines()]
        except FileNotFoundError:
            return []

    def test_the_view_names_each_member_gives_the_ring_order_and_never_the_key(self):
        doc = self.read()
        self.assertEqual(doc["state"], "read", doc)
        leak = doc["groups"][0]
        self.assertEqual([(m["number"], m["name"]) for m in leak["members"]],
                         [("+13035550100", "Ada Example"), ("+13035550101", "Bö Example"), ("+13035550102", "")])
        self.assertEqual(doc["groups"][1]["members"], [])
        self.assertNotIn("example-secret", json.dumps(doc))
        self.assertNotIn("SKexample", json.dumps(doc))

    def test_the_ring_order_turns_by_one_each_monday_utc(self):
        # 1970-01-05 was the first Monday: week 1. Sunday 23:59 UTC is still the week before.
        self.assertEqual(hoa_phone.week(datetime(1970, 1, 4, 23, 59, tzinfo=timezone.utc)), 0)
        self.assertEqual(hoa_phone.week(datetime(1970, 1, 5, 0, 0, tzinfo=timezone.utc)), 1)
        self.assertEqual(hoa_phone.rotate(["a", "b", "c"], 4), ["b", "c", "a"])
        doc = hoa_phone.document(self.connection, now=datetime(1970, 1, 5, tzinfo=timezone.utc), path=self.env)
        self.assertEqual([m["number"] for m in doc["groups"][0]["order"]], ["+13035550101", "+13035550102", "+13035550100"])

    def test_a_roster_the_env_file_lacks_is_not_shown_as_ringing_no_one(self):
        """sd:11083: `deploy.py` never deletes a variable only Twilio holds, so a roster line the file lacks keeps
        ringing Twilio's roster after a redeploy. The view said "no one: straight to voicemail" for it."""
        doc = self.read()
        board, arc = doc["groups"][1], doc["groups"][2]
        self.assertEqual((board["in_file"], board["order"]), (True, []), "BOARD_ROSTER= is empty: no one rings")
        self.assertEqual((arc["in_file"], arc["order"]), (False, None), "ARC_ROSTER is not in the file")

    def test_an_edit_writes_one_roster_and_its_names_at_once_and_keeps_the_rest(self):
        revision = self.read()["revision"]
        members = [{"name": "Cy  Example", "number": "+17205550199"}, {"name": "Ada Example", "number": "+13035550100"}]
        status, _, body = self.post("/api/hoa/phone/roster", {"group": "BOARD", "members": members, "revision": revision})
        self.assertEqual(status, 200, body)
        text = self.env.read_text()
        self.assertIn("BOARD_ROSTER=+17205550199,+13035550100\n", text)
        self.assertIn("# name +17205550199 Cy Example\n", text)
        self.assertEqual(text.count("# name +13035550100 Ada Example"), 1)
        for kept in ("TWILIO_API_SECRET=example-secret", "# a comment the operator keeps",
                     "LEAK_ROSTER=+13035550100,+13035550101,+13035550102", "VOICEMAIL_EMAIL=board@example.test"):
            self.assertIn(kept, text)
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)
        self.assertEqual([m["name"] for m in self.read()["groups"][1]["members"]], ["Cy Example", "Ada Example"])
        self.assertEqual(self.runs(), [], "an edit deploys nothing")

    def test_a_save_of_one_roster_keeps_every_name_line_it_does_not_own(self):
        """Review of build/sd-2373, class: a save of one roster rewrote name lines outside it. It dropped
        every name line (hoa_phone.py:177) and wrote back only roster numbers' (:189), so a name for a number
        on no roster, such as a caller's, was erased; and an empty name it sent (:172) erased the name of a
        number another roster also holds. Now only the saved roster's own numbers' lines change."""
        caller = "# name +17205550123 Example Caller"
        cases = (("a number on no roster", ENV + caller + "\n", "LEAK",
                  [{"name": "Ada Example", "number": "+13035550100"}], caller),
                 ("a number on another roster, sent unnamed", ENV.replace("BOARD_ROSTER=", "BOARD_ROSTER=+13035550101"),
                  "BOARD", [{"name": "", "number": "+13035550101"}], "# name +13035550101 Bö Example"),
                 ("a number dropped here but on another roster", ENV.replace("BOARD_ROSTER=", "BOARD_ROSTER=+13035550101"),
                  "BOARD", [], "# name +13035550101 Bö Example"))
        for name, text, group, members, kept in cases:
            with self.subTest(case=name):
                self.env.write_text(text)
                status, _, body = self.post("/api/hoa/phone/roster", {"group": group, "members": members,
                                                                      "revision": self.read()["revision"]})
                self.assertEqual(status, 200, body)
                self.assertEqual(self.env.read_text().count(kept + "\n"), 1, self.env.read_text())

    def test_a_save_drops_the_names_of_its_own_removed_or_unnamed_members(self):
        status, _, body = self.post("/api/hoa/phone/roster", {"group": "LEAK", "members": [
            {"name": "", "number": "+13035550100"}], "revision": self.read()["revision"]})
        self.assertEqual(status, 200, body)
        text = self.env.read_text()
        self.assertNotIn("Ada Example", text, "a member sent unnamed on no other roster loses its name")
        self.assertNotIn("Bö Example", text, "a member removed from its only roster loses its name")

    def test_an_edit_saves_bare_us_numbers_as_e164_and_keeps_their_names(self):
        """sd:11131: the live env file holds bare 10-digit US numbers. Edit prefills them, and the save refused
        each one as not E.164, so no roster could be edited. A US number, ten digits or eleven with the leading 1,
        with or without separators, is saved as +1 and its digits; its name moves to the E.164 name line, which
        another roster holding the bare number reads too."""
        self.env.write_text(ENV.replace("LEAK_ROSTER=+13035550100,+13035550101,+13035550102",
                                        "LEAK_ROSTER=3035550100,3035550101,3035550102")
                            .replace("BOARD_ROSTER=", "BOARD_ROSTER=3035550101")
                            .replace("# name +13035550100 Ada Example\n# name +13035550101 Bö Example\n", "")
                            + "# name 3035550100 Ada Bare\n# name 3035550101 Bö Bare\n")
        doc = self.read()
        members = [{"name": "Ada Bare", "number": "3035550100"}, {"name": "Bö Bare", "number": "(303) 555-0101"},
                   {"name": "", "number": "1 303.555.0102"}]
        status, _, body = self.post("/api/hoa/phone/roster", {"group": "LEAK", "members": members,
                                                              "revision": doc["revision"]})
        self.assertEqual(status, 200, body)
        text = self.env.read_text()
        self.assertIn("LEAK_ROSTER=+13035550100,+13035550101,+13035550102\n", text)
        self.assertIn("BOARD_ROSTER=3035550101\n", text, "another roster is not rewritten")
        self.assertEqual(text.count("# name +13035550100 Ada Bare\n"), 1, text)
        self.assertNotIn("# name 3035550100 ", text, "the saved roster's bare name line is replaced, not kept")
        # BOARD holds 3035550101 bare: a name belongs to the number, so its one line is E.164, which BOARD reads.
        self.assertNotIn("# name 3035550101 ", text)
        self.assertEqual(text.count("# name +13035550101 Bö Bare\n"), 1, text)
        self.assertNotIn("# name +13035550102", text, "an unnamed member gets no name line")
        doc = self.read()
        self.assertEqual([(m["number"], m["name"]) for m in doc["groups"][1]["members"]], [("3035550101", "Bö Bare")])
        self.assertEqual([m["name"] for m in doc["groups"][0]["members"]], ["Ada Bare", "Bö Bare", ""])

    def test_a_save_matches_name_lines_to_rosters_in_either_spelling(self):
        """Lead review of sd:11131 at 8f3b0bb8a: a save kept a name line only when another roster held the number
        in the same spelling. With LEAK_ROSTER=3035550100, BOARD_ROSTER=+13035550100 and Ada's line bare, saving
        LEAK empty deleted the line, and BOARD lost Ada's name. A save now matches by the E.164 form."""
        base = "TWILIO_ACCOUNT_SID=x\n"
        cases = (("another roster holds it as +1", "LEAK_ROSTER=3035550100\nBOARD_ROSTER=+13035550100\n# name 3035550100 Ada\n",
                  "LEAK", [], 1, ["Ada"]),
                 ("another roster holds it bare", "LEAK_ROSTER=+13035550100\nBOARD_ROSTER=3035550100\n# name +13035550100 Ada\n",
                  "LEAK", [], 1, ["Ada"]),
                 ("the saved roster held it as +1 under a bare line", "LEAK_ROSTER=+13035550100\nBOARD_ROSTER=\n# name 3035550100 Ada\n",
                  "LEAK", [], 0, []),
                 ("a sent name replaces the other spelling's line", "LEAK_ROSTER=3035550100\nBOARD_ROSTER=+13035550100\n# name 3035550100 Ada\n",
                  "LEAK", [{"name": "Ada Lovelace", "number": "3035550100"}], 0, ["Ada Lovelace"]))
        for name, text, group, members, ada_lines, board in cases:
            with self.subTest(case=name):
                self.env.write_text(base + text)
                status, _, body = self.post("/api/hoa/phone/roster", {"group": group, "members": members,
                                                                      "revision": self.read()["revision"]})
                self.assertEqual(status, 200, body)
                after = self.env.read_text()
                self.assertEqual(len([x for x in after.splitlines() if x.startswith("# name") and x.endswith(" Ada")]),
                                 ada_lines, after)
                self.assertEqual([m["name"] for m in self.read()["groups"][1]["members"]], board, after)
                self.assertLessEqual(after.count("# name"), 1, after)

    def test_a_save_refuses_a_number_whose_name_lines_disagree_and_writes_nothing(self):
        """Lane review of sd:11131 at ed914ac9d and lead review at d8fe73cfd: one number in two spellings with a
        different name on each line. Each save kept one name and lost or moved the other: BOARD lost "Board
        contact", or read "Leak contact". A save now refuses a number whose name lines disagree, and writes
        nothing; the operator keeps one name line and saves again."""
        cases = (("LEAK +1, BOARD bare", "LEAK_ROSTER=+13035550100\nBOARD_ROSTER=3035550100\n"
                  "# name +13035550100 Ada\n# name 3035550100 Board contact\n", "Ada", "Board contact"),
                 ("LEAK bare, BOARD +1", "LEAK_ROSTER=3035550100\nBOARD_ROSTER=+13035550100\n"
                  "# name 3035550100 Leak contact\n# name +13035550100 Board contact\n", "Leak contact", "Board contact"))
        for name, text, leak, board in cases:
            with self.subTest(case=name):
                self.env.write_text("TWILIO_ACCOUNT_SID=x\n" + text)
                before = self.env.read_text()
                doc = self.read()
                self.assertEqual(([m["name"] for m in doc["groups"][0]["members"]],
                                  [m["name"] for m in doc["groups"][1]["members"]]), ([leak], [board]))
                members = [{"name": m["name"], "number": m["number"]} for m in doc["groups"][0]["members"]]
                status, _, body = self.post("/api/hoa/phone/roster", {"group": "LEAK", "members": members,
                                                                      "revision": doc["revision"]})
                self.assertEqual(status, 400, body)
                self.assertEqual(self.env.read_text(), before, "a refused save wrote the file")
                self.assertIn("has two names in twilio.env", body["error"])
                self.assertIn("keep one name line for it", body["error"])

    def test_every_accepted_save_leaves_one_name_line_per_number_in_e164(self):
        """Lead review at 419524c94, by invariant: a name belongs to a number, not to a roster or a spelling. Over
        both rosters holding one number, each in either spelling, every set of name lines and every save action,
        a save is refused with the file unchanged, or accepted with at most one name line for the number, in +1
        form; and an unchanged save of each roster after it is accepted too."""
        bare, plus = "3035550100", "+13035550100"
        line_sets = {"none": [], "bare only": [(bare, "Ada")], "+1 only": [(plus, "Ada")],
                     "both agreeing": [(bare, "Ada"), (plus, "Ada")], "both disagreeing": [(bare, "Ada"), (plus, "Bo")]}

        def save(group, action=None):
            doc = hoa_phone.document(self.connection, path=self.env)
            index = {"LEAK": 0, "BOARD": 1}[group]
            members = [{"name": m["name"], "number": m["number"]} for m in doc["groups"][index]["members"]]
            if action == "rename":
                members = [{**m, "name": "Ada Lovelace"} for m in members]
            elif action == "remove":
                members = []
            elif action == "add a name":
                members = [{**m, "name": m["name"] or "Cy"} for m in members]
            hoa_phone.write_roster({"group": group, "members": members, "revision": doc["revision"]},
                                   path=self.env)(self.connection)

        def names(group):
            doc = hoa_phone.document(self.connection, path=self.env)
            return doc["groups"][{"LEAK": 0, "BOARD": 1}[group]]["members"][0]["name"]

        def lines(text):
            return [x for x in text.splitlines() if hoa_phone.NAME_LINE.fullmatch(x.strip())]

        for leak in (bare, plus):
            for board in (bare, plus):
                for set_name, named in line_sets.items():
                    for group in ("LEAK", "BOARD"):
                        for action in ("unchanged", "rename", "remove", "add a name"):
                            case = f"LEAK={leak} BOARD={board} {set_name}, {action} {group}"
                            with self.subTest(case=case):
                                text = (f"TWILIO_ACCOUNT_SID=x\nLEAK_ROSTER={leak}\nBOARD_ROSTER={board}\n"
                                        + "".join(f"# name {n} {name}\n" for n, name in named))
                                self.env.write_text(text)
                                other = "BOARD" if group == "LEAK" else "LEAK"
                                was = names(other)
                                try:
                                    save(group, action)
                                except ValueError:
                                    self.assertEqual(self.env.read_text(), text, case)
                                    self.assertEqual(set_name, "both disagreeing", case)
                                    continue
                                after = lines(self.env.read_text())
                                self.assertLessEqual(len(after), 1, (case, after))
                                self.assertEqual([x for x in after if not x.startswith(f"# name {plus} ")], [],
                                                 (case, after))
                                # The other roster holds the same number: it reads the name this save left.
                                want = {"rename": "Ada Lovelace", "add a name": was or "Cy"}.get(action, was)
                                self.assertEqual(names(other), want, (case, after))
                                for again in ("LEAK", "BOARD"):
                                    save(again)
                                    self.assertLessEqual(len(lines(self.env.read_text())), 1, (case, again))

    def test_an_edit_of_a_file_changed_since_the_read_writes_nothing(self):
        revision = self.read()["revision"]
        self.env.write_text(ENV + "ARC_ROSTER=+13035550188\n")
        before = self.env.read_text()
        status, _, body = self.post("/api/hoa/phone/roster", {"group": "LEAK", "members": [], "revision": revision})
        self.assertEqual(status, 409, body)
        self.assertEqual(self.env.read_text(), before)

    def test_an_edit_with_a_bad_number_or_name_is_refused_before_anything_is_written(self):
        revision = self.read()["revision"]
        # sd:11131: ten US digits are a number now; nine, eleven not after a 1, letters or a plus with separators are not.
        for member in ({"name": "Ada", "number": "303555010"}, {"name": "Ada", "number": "23035550100"},
                       {"name": "Ada", "number": "303555O100"}, {"name": "Ada", "number": "+1 303 555 0100"},
                       {"name": "Ada\nLEAK_ROSTER=+1", "number": "+13035550100"},
                       {"name": "x" * 61, "number": "+13035550100"},
                       {"name": "Ada", "number": "+13035550100,+13035550101"}):
            with self.subTest(member=member):
                status, _, body = self.post("/api/hoa/phone/roster", {"group": "LEAK", "members": [member], "revision": revision})
                self.assertEqual(status, 400, body)
                self.assertEqual(self.env.read_text(), ENV)
        twice = [{"name": "", "number": "303-555-0100"}, {"name": "", "number": "+13035550100"}]
        status, _, body = self.post("/api/hoa/phone/roster", {"group": "LEAK", "members": twice, "revision": revision})
        self.assertEqual((status, self.env.read_text()), (400, ENV), body)
        self.assertIn("twice", body["error"])
        status, _, _ = self.post("/api/hoa/phone/roster", {"group": "TWILIO_API", "members": [], "revision": revision})
        self.assertEqual(status, 400)

    def test_redeploy_runs_only_on_confirm_at_the_planned_revision(self):
        status, _, body = self.post("/api/hoa/phone/plan", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["output"], "update: LEAK_ROSTER")
        self.assertEqual(self.runs(), [["--env", str(self.env), "--dry-run"]])
        status, _, body = self.post("/api/hoa/phone/redeploy", {"revision": body["revision"], "confirm": False})
        self.assertEqual(status, 400, body)
        self.assertEqual(len(self.runs()), 1, "no confirm, no deploy")
        planned = self.read()["revision"]
        self.env.write_text(ENV + "ARC_ROSTER=+13035550188\n")
        status, _, body = self.post("/api/hoa/phone/redeploy", {"revision": planned, "confirm": True})
        self.assertEqual(status, 409, body)
        self.assertEqual(len(self.runs()), 1, "a file changed since the plan deploys nothing")
        status, _, body = self.post("/api/hoa/phone/plan", {})
        self.assertEqual(status, 200, body)
        status, _, body = self.post("/api/hoa/phone/redeploy", {"revision": body["revision"], "confirm": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.runs()[-1], ["--env", str(self.env)])
        status, _, body = self.post("/api/hoa/phone/redeploy", {"revision": self.read()["revision"], "confirm": True})
        self.assertEqual(status, 409, body)
        self.assertEqual(len(self.runs()), 3, "one Redeploy per plan")

    def test_redeploy_with_a_roster_read_revision_and_no_plan_is_refused(self):
        """Lane review at a9f4b4338 (#95496): Redeploy took any revision that matched the file, so the
        roster read's revision deployed a change no dry run had shown. Plan records its revision on the
        server; Redeploy refuses (409) unless it is the last one planned, and a save after the plan voids it."""
        status, _, body = self.post("/api/hoa/phone/redeploy", {"revision": self.read()["revision"], "confirm": True})
        self.assertEqual(status, 409, body)
        self.assertEqual(self.runs(), [], "no plan, no deploy")
        status, _, body = self.post("/api/hoa/phone/plan", {})
        self.assertEqual(status, 200, body)
        status, _, body = self.post("/api/hoa/phone/roster", {"group": "ARC", "members": [
            {"name": "", "number": "+13035550177"}], "revision": body["revision"]})
        self.assertEqual(status, 200, body)
        status, _, body = self.post("/api/hoa/phone/redeploy", {"revision": self.read()["revision"], "confirm": True})
        self.assertEqual(status, 409, body)
        self.assertEqual(len(self.runs()), 1, "a save after the plan voids it")

    def test_calls_are_named_and_a_reply_of_the_wrong_shape_is_not_read(self):
        reply = {"calls": [{"start_time": "Sat, 28 Nov 2026 20:00:00 +0000", "direction": "outbound-dial",
                            "from": "+17205550123", "to": "+13035550100", "status": "completed", "duration": "14"}]}
        with mock.patch.object(hoa_phone, "_fetch", return_value=json.dumps(reply).encode()) as fetch:
            doc = self.read("/api/hoa/phone/calls")
        self.assertEqual((doc["state"], doc["rows"][0]["to_name"], doc["rows"][0]["from_name"]), ("read", "Ada Example", ""))
        self.assertIn(f"/Accounts/{SID}/Calls.json", fetch.call_args.args[0])
        blank = {**reply["calls"][0], "status": ""}
        partial = {k: v for k, v in reply["calls"][0].items() if k != "to"}
        for bad in ({"calls": "none"}, {"calls": [{"from": 5}]}, ["x"], {"calls": [{}]}, {"calls": [blank]},
                    {"calls": [partial]}):
            with self.subTest(bad=bad), mock.patch.object(hoa_phone, "_fetch", return_value=json.dumps(bad).encode()):
                doc = self.read("/api/hoa/phone/calls")
                self.assertEqual((doc["state"], doc["rows"]), ("unknown", []))

    def test_an_interrupted_twilio_reply_is_not_read_and_no_server_error(self):
        """sd:11083: a reply cut short raised `http.client.IncompleteRead`, not an OSError, so the read was an
        HTTP 500 instead of "not read"."""
        import http.client
        for error in (http.client.IncompleteRead(b'{"calls": ['), http.client.BadStatusLine("x")):
            with self.subTest(error=type(error).__name__), mock.patch.object(hoa_phone, "_fetch", side_effect=error):
                doc = self.read("/api/hoa/phone/calls")
                self.assertEqual((doc["state"], doc["rows"]), ("unknown", []))
                self.assertIn("did not read", doc["reason"])

    def test_an_edit_through_a_symlinked_env_file_keeps_the_link(self):
        target = self.env.with_name("real.env")
        self.env.rename(target)
        self.env.symlink_to(target)
        status, _, body = self.post("/api/hoa/phone/roster", {"group": "ARC", "members": [], "revision": self.read()["revision"]})
        self.assertEqual(status, 200, body)
        self.assertTrue(self.env.is_symlink())
        self.assertIn("ARC_ROSTER=\n", target.read_text())

    def test_without_the_env_file_the_view_says_why_and_a_write_refuses(self):
        self.env.unlink()
        doc = self.read()
        self.assertEqual(doc["state"], "unknown")
        self.assertIn("is not there", doc["reason"])
        status, _, body = self.post("/api/hoa/phone/plan", {})
        self.assertEqual(status, 400, body)
        self.assertEqual(self.runs(), [])

    def test_an_edit_that_keeps_an_unnamed_member_saves_and_writes_no_name_for_it(self):
        # The view shows +13035550102 with no name; sending the roster back as read must save, not refuse.
        doc = self.read()
        members = [{"name": m["name"], "number": m["number"]} for m in doc["groups"][0]["members"]]
        status, _, body = self.post("/api/hoa/phone/roster", {"group": "LEAK", "members": members, "revision": doc["revision"]})
        self.assertEqual(status, 200, body)
        text = self.env.read_text()
        self.assertIn("LEAK_ROSTER=+13035550100,+13035550101,+13035550102\n", text)
        self.assertNotIn("# name +13035550102", text)
        self.assertEqual([m["name"] for m in self.read()["groups"][0]["members"]], ["Ada Example", "Bö Example", ""])

    # Review of build/sd-2373: each step below read the env file, checked it, then wrote or deployed it, with no lock
    # across the three. Class: a revision check another writer can pass between the check and the use. Each
    # instance lets a second save land inside the first one's window; it must be refused, the first one's work kept.
    @staticmethod
    def status(answer):
        return answer[0] if isinstance(answer, tuple) else 200

    def second_save(self, revision):
        return hoa_phone.write_roster({"group": "ARC", "members": [{"name": "", "number": "+13035550177"}],
                                       "revision": revision})(self.connection)

    def test_two_saves_from_one_revision_never_both_land(self):
        revision = self.read()["revision"]
        real, inner = hoa_phone._replace, []

        def racing(path, text):
            if not inner:
                inner.append(None)
                inner[0] = self.second_save(revision)  # lands between the first save's check and its write
            real(path, text)

        with mock.patch.object(hoa_phone, "_replace", racing):
            first = hoa_phone.write_roster({"group": "BOARD", "members": [{"name": "", "number": "+17205550199"}],
                                            "revision": revision})(self.connection)
        self.assertEqual(self.status(inner[0]), 409, inner)
        self.assertIn("BOARD_ROSTER=+17205550199\n", self.env.read_text())
        self.assertNotIn("+13035550177", self.env.read_text())
        self.assertEqual(first["revision"], self.read()["revision"])
        with self.assertRaises(workflow.StaleItem):  # the route's 409: the revision the page read is gone
            self.second_save(revision)

    def test_a_save_during_a_plan_or_a_redeploy_is_refused(self):
        for name, step in (("plan", lambda: hoa_phone.plan({})),
                           ("redeploy", lambda: hoa_phone.redeploy({"revision": hoa_phone.plan({})(self.connection)[
                               "revision"], "confirm": True}))):
            with self.subTest(step=name):
                revision, inner, real = self.read()["revision"], [], hoa_phone._deploy

                def racing(*args, r=revision, inner=inner, real=real):
                    inner.append(self.second_save(r))  # lands while deploy.py reads the file
                    return real(*args)

                with mock.patch.object(hoa_phone, "_deploy", racing):
                    out = step()(self.connection)
                self.assertEqual(self.status(inner[0]), 409, inner)
                self.assertEqual(self.env.read_text(), ENV)
                if name == "plan":
                    self.assertEqual(out["revision"], revision, "the plan's revision is the file deploy.py read")


class CallFetch(BrowserSession):
    def test_a_redirect_is_refused_and_never_carries_the_key(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                if self.path == "/calls":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            hoa_phone._fetch(f"http://127.0.0.1:{server.server_port}/calls", "SKexample", "example-secret")
        caught.exception.close()
        self.assertEqual(caught.exception.code, 302)
        self.assertEqual([path for path, _ in seen], ["/calls"], "the redirect was followed with the key")
