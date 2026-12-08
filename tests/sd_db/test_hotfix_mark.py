"""`fields.hotfix`, the operator's mark on a workflow fix: `edit_item` sets `hot`, sets `super` only with the commit
`sd-ship hotfix pin` moved the hub to, and drops the mark on `off`; a bundle row's mark names the bundle in its note."""

import json
from typing import Any

from sd_db.workflow import (
    WorkflowError,
    edit_item,
    hotfix_refusal,
    item_hotfix,
    item_state,
)

from .test_build import Case


class TheMark(Case):
    def test_a_bundle_mark_names_the_bundle_and_rides_alone(self):
        lead, member = self.item(fields={"area": "home"}), self.item()
        state = edit_item(self.db, lead, {"hotfix": "hot"}, who="dashboard", bundle=[lead, member])
        self.assertEqual(json.loads(state["item"]["fields"]), {"area": "home", "hotfix": "hot"})
        self.assertEqual(item_hotfix(state["item"]), "hot")
        self.assertEqual(state["notes"][-1]["body"], f"Hotfix hot by dashboard on bundle #{lead}, #{member}")
        refused: list[tuple[dict, list]] = [({"hotfix": "off", "title": "x"}, [lead]), ({"hotfix": "off"}, [member]),
                                            ({"hotfix": "off"}, ["7"]), ({"title": "x"}, [lead])]
        for changes, bundle in refused:
            with self.subTest(changes=changes, bundle=bundle), self.assertRaisesRegex(WorkflowError, "bundle"):
                edit_item(self.db, lead, changes, who="dashboard", bundle=bundle)
        cleared = edit_item(self.db, lead, {"hotfix": "off"}, who="dashboard", bundle=[lead, member])
        self.assertEqual(json.loads(cleared["item"]["fields"]), {"area": "home"})
        self.assertEqual(cleared["notes"][-1]["body"], f"Hotfix off by dashboard on bundle #{lead}, #{member}")

    def test_super_and_unknown_marks_refuse_and_unreadable_fields_read_as_none(self):
        item = self.item()
        before = item_state(self.db, item)["revision"]
        for mark, said in (("super", "sd-ship hotfix pin"), ("warm", "hotfix must be one of"), (True, "hotfix must")):
            with self.subTest(mark=mark), self.assertRaisesRegex(WorkflowError, said):
                edit_item(self.db, item, {"hotfix": mark}, who="operator")
        self.assertEqual(item_state(self.db, item)["revision"], before, "a refused mark wrote nothing")
        for fields in ("{", "[]", '{"hotfix": "super2"}', None):
            with self.subTest(fields=fields):
                self.assertIsNone(item_hotfix({"fields": fields}))


class TheSuperMark(Case):
    PIN = "a" * 40

    def test_super_rides_on_a_pinned_commit_alone_and_its_note_names_it(self):
        item = self.item(fields={"area": "home"})
        before = item_state(self.db, item)["revision"]
        refused: list[tuple[dict, Any]] = [({"hotfix": "hot"}, self.PIN), ({"hotfix": "super", "title": "x"}, self.PIN),
                   ({"hotfix": "super"}, "a" * 12), ({"hotfix": "super"}, "A" * 40), ({"hotfix": "super"}, "a" * 40 + "\n"),
                   ({"hotfix": "super"}, 7)]
        for changes, pinned in refused:
            with self.subTest(changes=changes, pinned=pinned), self.assertRaisesRegex(WorkflowError, "pinned commit"):
                edit_item(self.db, item, changes, who="operator", pinned=pinned)
        self.assertEqual(item_state(self.db, item)["revision"], before, "a refused pin wrote nothing")
        state = edit_item(self.db, item, {"hotfix": "super"}, who="operator", pinned=self.PIN)
        self.assertEqual(item_hotfix(state["item"]), "super")
        self.assertEqual(json.loads(state["item"]["fields"]), {"area": "home", "hotfix": "super"})
        self.assertEqual(state["notes"][-1]["body"], f"Hotfix super by operator: the hub is pinned at {self.PIN}")
        again = edit_item(self.db, item, {"hotfix": "super"}, who="operator", pinned=self.PIN)
        self.assertEqual(again["revision"], state["revision"], "a second pin of a super item writes nothing")
        cleared = edit_item(self.db, item, {"hotfix": "off"}, who="operator")
        self.assertIsNone(item_hotfix(cleared["item"]))

    def test_hotfix_refusal_names_each_row_edit_item_refuses_and_no_other(self):
        """`sd-ship hotfix pin` asks `hotfix_refusal` before it moves the hub, so it must agree with the edit."""
        rows = [self.item(kind="task"), self.item(kind="followup"), self.item(kind="idea", status="planning"),
                self.item(fields={"area": "home"})]
        rows.append(self.item())
        self.db.execute("UPDATE item SET fields = '[' WHERE id = ?", (rows[-1],))
        for item in rows:
            row = item_state(self.db, item)["item"]
            said = hotfix_refusal(row)
            with self.subTest(kind=row["kind"], fields=row["fields"]):
                try:
                    edit_item(self.db, item, {"hotfix": "super"}, who="operator", pinned=self.PIN)
                except WorkflowError as error:
                    self.assertIsNotNone(said, f"edit refused ({error}) where hotfix_refusal said nothing")
                    self.assertIn(said, str(error))
                else:
                    self.assertIsNone(said)
