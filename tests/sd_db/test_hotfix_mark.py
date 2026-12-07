"""`fields.hotfix`, the operator's mark on a workflow fix: `edit_item` sets `hot`, refuses `super` until its hub
pin exists, and drops the mark on `off`; a bundle row's mark names the bundle in its note."""

import json

from sd_db.workflow import WorkflowError, edit_item, item_hotfix, item_state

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
        for mark, said in (("super", "not available yet"), ("warm", "hotfix must be one of"), (True, "hotfix must")):
            with self.subTest(mark=mark), self.assertRaisesRegex(WorkflowError, said):
                edit_item(self.db, item, {"hotfix": mark}, who="operator")
        self.assertEqual(item_state(self.db, item)["revision"], before, "a refused mark wrote nothing")
        for fields in ("{", "[]", '{"hotfix": "super2"}', None):
            with self.subTest(fields=fields):
                self.assertIsNone(item_hotfix({"fields": fields}))
