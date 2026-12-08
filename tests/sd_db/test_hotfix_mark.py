"""`fields.hotfix`, the operator's mark on a workflow fix: `edit_item` sets `hot`, sets `super` only with the commit
`sd-ship hotfix pin` moved the hub to, and drops the mark on `off`; a bundle row's mark names the bundle in its note."""

import json
from typing import Any

from sd_db import upsert_repo
from sd_db.workflow import (
    WorkflowError,
    edit_item,
    item_hotfix,
    item_state,
    place_hot,
    place_unmarked,
)

from .test_build import Case

PACK = "~/repos/example/sd-workflow"


class TheMark(Case):
    def test_a_bundle_mark_names_the_bundle_and_rides_alone(self):
        upsert_repo(self.db, PACK, managed=1)
        lead, member = self.item(repo=PACK, fields={"area": "home"}), self.item(repo=PACK)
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

    def test_hot_refuses_outside_the_pack_and_system_and_off_clears_anywhere(self):
        """sd:12792: the design keeps hotfix to the pack and system; Hot took the mark on any repository."""
        for repo in (PACK, "/srv/example/system/", "~/repos/example/other",
                     "~/repos/example/sd-workflow-x", "~/repos/system-old"):
            upsert_repo(self.db, repo, managed=1)
        pack, system = self.item(repo=PACK), self.item(repo="/srv/example/system/")
        for item in (pack, system):
            with self.subTest(item=item):
                self.assertEqual(item_hotfix(edit_item(self.db, item, {"hotfix": "hot"}, who="operator")["item"]),
                                 "hot")
        for elsewhere in ("~/repos/example/other", "~/repos/example/sd-workflow-x", "~/repos/system-old", None):
            other = self.item(repo=elsewhere)
            before = item_state(self.db, other)["revision"]
            with self.subTest(repo=elsewhere), self.assertRaisesRegex(WorkflowError, "pack and system only"):
                edit_item(self.db, other, {"hotfix": "hot"}, who="operator")
            self.assertEqual(item_state(self.db, other)["revision"], before, "a refused mark wrote nothing")
        marked = self.item(repo="~/repos/example/other", fields={"hotfix": "hot"})
        cleared = edit_item(self.db, marked, {"hotfix": "off"}, who="operator")
        self.assertIsNone(item_hotfix(cleared["item"]))


class TheSuperMark(Case):
    PIN = "a" * 40

    def test_super_rides_on_a_pinned_commit_alone_and_its_note_names_it(self):
        upsert_repo(self.db, PACK, managed=1)
        item = self.item(repo=PACK, fields={"area": "home"})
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
        self.assertEqual(again["revision"], state["revision"], "a second pin at the same commit writes nothing")
        moved = edit_item(self.db, item, {"hotfix": "super"}, who="operator", pinned="b" * 40)
        self.assertEqual(moved["notes"][-1]["body"], f"Hotfix super by operator: the hub is pinned at {'b' * 40}",
                         "a pin of a super item at another commit names that commit")
        self.assertEqual(item_hotfix(moved["item"]), "super")
        back = edit_item(self.db, item, {"hotfix": "super"}, who="operator", pinned=self.PIN)
        self.assertEqual(back["notes"][-1]["body"], f"Hotfix super by operator: the hub is pinned at {self.PIN}",
                         "the newest note names the commit the hub is at")
        self.assertEqual(len(back["notes"]), len(moved["notes"]) + 1)
        cleared = edit_item(self.db, item, {"hotfix": "off"}, who="operator")
        self.assertIsNone(item_hotfix(cleared["item"]))


class TheSlot(Case):
    def test_a_slot_saved_as_an_index_survives_a_second_promotion_and_off_reads_the_enqueue_order(self):
        """Review of sd:12771: `place_hot` replaced an index saved before the anchor with an anchor read from the
        queue as it stands, so Off lost the slot. A later promotion keeps it; Off reads no index, as it cannot
        say which entries it counted, but puts the entry behind those the hub took before it."""
        rows: list[dict] = [{"id": name, "status": "pending", "position": number}
                            for number, name in enumerate("cab", 1)]
        entry = rows[2]
        entry.update(hotfix="hot", hotfix_slot=2)
        place_hot(rows, entry)
        self.assertEqual(entry["hotfix_slot"], 2)
        entry.pop("hotfix")
        place_unmarked(rows, entry, {"a": 1, "b": 2, "c": 3})
        self.assertEqual([row["id"] for row in sorted(rows, key=lambda row: row["position"])], ["c", "a", "b"])
