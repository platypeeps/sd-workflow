"""The aged-row and closed-key rules (sd:13584) and the indexes 062 adds.

Ninety days for judgment, closed shadow rows and released
runner runs; a week for request outcomes; thirty days for a closed contribution key, 190 for a lane key; any age
for a retired prefix. A row a live reader still reads as evidence stays. Ages are seeded by backdating the rows
and handing the prune its `now`; nothing sleeps.
"""

import json
import uuid
from datetime import timedelta
from unittest import mock

from sd_db import contributions, remote, retention
from sd_db.testing.wire import hub_only
from sd_db.writes import create_build, create_item, record_state

from .test_retention import NOW, PruneCase, ago


# Only a test that ages a run is `hub_only`: `removal._run_refusals` reads the hub's disk, which a remote
# connection refuses; `TheMarks` fails a mark on a test that meets no such refusal (sd:13584 lane gate).
class RowsCase(PruneCase):
    def age(self):
        return retention.age_rows(self.db, now=NOW)

    def count(self, table, where="1", args=()):
        return self.db.execute(f"SELECT count(*) FROM {table} WHERE {where}", args).fetchone()[0]


class TheJudgmentRows(RowsCase):
    def judgment(self, *, days, parent=None):
        return self.db.execute(
            "INSERT INTO judgment (timestamp, caller, stage, provider, primitive, outcome, parent)"
            " VALUES (?, 'fixture', 'fixture', 'fixture', 'classify', 'ok', ?)", (ago(days=days), parent)).lastrowid

    def test_past_ninety_days_a_row_goes_and_inside_it_stays(self):
        old, young = self.judgment(days=91), self.judgment(days=89)
        self.assertEqual(self.age()["judgment"], 1)
        self.assertEqual([row[0] for row in self.db.execute("SELECT id FROM judgment")], [young])
        self.assertNotIn(old, [row[0] for row in self.db.execute("SELECT id FROM judgment")])

    def test_an_old_ancestor_of_a_kept_row_stays(self):
        """`parent` is a foreign key: a row a kept row names, and its own parent, stay."""
        grand = self.judgment(days=200)
        parent = self.judgment(days=120, parent=grand)
        child = self.judgment(days=10, parent=parent)
        lone = self.judgment(days=150)
        self.assertEqual(self.age()["judgment"], 1)
        self.assertEqual(sorted(row[0] for row in self.db.execute("SELECT id FROM judgment")), [grand, parent, child])
        self.assertNotIn(lone, [row[0] for row in self.db.execute("SELECT id FROM judgment")])
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])


class TheRequestOutcomes(RowsCase):
    def test_past_a_week_an_outcome_goes(self):
        """A client asks the hub for an outcome for a minute (`remote.OUTCOME_BOUND`); at ninety days the table
        held 442,757 rows on 2026-12-25, 405,048 of them over a week old."""
        self.db.executemany("INSERT INTO request_outcome (id, committed_at) VALUES (?, ?)",
                            [("old", ago(days=8)), ("young", ago(days=6))])
        self.assertEqual(self.age()["request_outcome"], 1)
        # Over the wire the server records its own requests' outcomes here too: read the seeded two only.
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT id FROM request_outcome WHERE id IN ('old', 'young')")], ["young"])


class TheShadowRows(RowsCase):
    def shadow(self, url, *, state, days):
        self.db.execute("INSERT INTO shadow (tracker, url, kind, state, first_seen, last_seen)"
                        " VALUES ('github', ?, 'pull', ?, ?, ?)", (url, state, ago(days=days + 1), ago(days=days)))
        return url

    def urls(self):
        return sorted(row[0] for row in self.db.execute("SELECT url FROM shadow"))

    def test_a_closed_or_merged_row_unseen_ninety_days_goes(self):
        gone = [self.shadow("https://example.test/a/pull/1", state="merged", days=91),
                self.shadow("https://example.test/a/pull/2", state="closed", days=120)]
        kept = [self.shadow("https://example.test/a/pull/3", state="open", days=200),
                self.shadow("https://example.test/a/pull/4", state="merged", days=89),
                self.shadow("https://example.test/a/pull/5", state=None, days=200)]
        self.assertEqual(self.age()["shadow"], 2)
        self.assertEqual(self.urls(), sorted(kept))
        self.assertTrue(set(gone).isdisjoint(self.urls()))

    def test_a_row_an_open_item_links_stays(self):
        url = self.shadow("https://example.test/a/pull/6", state="merged", days=200)
        create_item(self.db, kind="task", title="Linked", repo=str(self.repo), status="ready",
                    source="github", external_id=url)
        self.assertEqual(self.age()["shadow"], 0)
        self.assertEqual(self.urls(), [url])


class TheRunnerRows(RowsCase):
    def seed_run(self, build, *, released_days=None, number=1, lease=True):
        ident = uuid.uuid4().hex
        stamp = ago(days=(released_days or 0) + 1)
        released = ago(days=released_days) if released_days is not None else None
        self.db.execute(
            "INSERT INTO runner_run (id, build, run, branch, owner, work_path, retained_path, created_at, updated_at,"
            " released_at) VALUES (?, ?, ?, 'item/one', 'fixture', '/work', '/retained', ?, ?, ?)",
            (ident, build, number, stamp, stamp, released))
        if lease:
            repo = self.db.execute("SELECT path FROM repo").fetchone()[0]
            self.db.execute("INSERT INTO runner_lease (run, repo, branch, exclusive, acquired_at, released_at)"
                            " VALUES (?, ?, ?, 1, ?, ?)", (ident, repo, f"item/{ident}", stamp, released))
        return ident

    def build(self):
        return create_build(self.db, role="author", status="done", item=self.item)

    def runs(self):
        return sorted(row[0] for row in self.db.execute("SELECT id FROM runner_run"))

    def test_with_no_aged_run_the_removal_check_does_not_run(self):
        """`removal._run_refusals` reads the store's file, which a remote connection refuses: with no run to
        age, retention does not call it (sd:13584 blocker 1)."""
        with mock.patch.object(retention.removal, "_run_refusals", side_effect=AssertionError("called")):
            self.assertEqual(self.age()["runner_run"], 0)

    @hub_only
    def test_a_run_released_past_ninety_days_goes_with_its_lease(self):
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        old = self.seed_run(self.build(), released_days=91)
        young = self.seed_run(self.build(), released_days=89)
        live = self.seed_run(self.build(), released_days=None)
        aged = self.age()
        self.assertEqual((aged["runner_run"], aged["runner_lease"]), (1, 1))
        self.assertEqual(self.runs(), sorted([young, live]))
        self.assertEqual(self.count("runner_lease", "run = ?", (old,)), 0)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_a_build_with_a_newer_or_open_run_keeps_every_run(self):
        """Later runs read the earlier ones (`run < ?`), so a build keeps its runs while one is recent."""
        build = self.build()
        first = self.seed_run(build, released_days=200, number=1)
        second = self.seed_run(build, released_days=10, number=2)
        other = self.build()
        third = self.seed_run(other, released_days=200, number=1)
        fourth = self.seed_run(other, released_days=None, number=2, lease=False)
        self.assertEqual(self.age()["runner_run"], 0)
        self.assertEqual(self.runs(), sorted([first, second, third, fourth]))

    def test_the_build_and_its_cost_stay(self):
        build = self.build()
        self.seed_run(build, released_days=91)
        self.age()
        self.assertEqual(self.count("build", "id = ?", (build,)), 1)


class TheClosedKeys(RowsCase):
    def key(self, key, body, *, days, count=2):
        ids = [record_state(self.db, "checkpoint", key=key, body={"step": step},
                            timestamp=ago(days=days, hours=count - step)) for step in range(count - 1)]
        return [*ids, record_state(self.db, "checkpoint", key=key, body=body, timestamp=ago(days=days))]

    def ids(self, key):
        return [row[0] for row in self.db.execute("SELECT id FROM state WHERE key=? ORDER BY id", (key,))]

    def close(self):
        return retention.drop_closed_keys(self.db, now=NOW)

    def test_a_closed_lane_entry_idle_190_days_goes_whole(self):
        merged = self.key("lane:example/repo:merged", {"status": "merged"}, days=191)
        owed = self.key("lane:example/repo:owed", {"status": "merged", "release": "owed"}, days=191)
        cancelled = self.key("lane:example/repo:cancelled", {"status": "cancelled"}, days=200)
        recent = self.key("lane:example/repo:recent", {"status": "merged"}, days=189)
        failed = self.key("lane:example/repo:failed", {"status": "failed"}, days=200)
        pending = self.key("lane:example/repo:pending", {"status": "merged", "delivery_pending": True}, days=200)
        chain = self.key("lane:example/repo:chain", {"status": "merged", "release": {"step": "version"}}, days=200)
        done = self.key("lane:example/repo:done", {"status": "merged", "release": {"step": "done"}}, days=200)
        self.assertEqual(self.close(), len(merged + cancelled + done))
        for each in ("merged", "cancelled", "done"):
            self.assertEqual(self.ids(f"lane:example/repo:{each}"), [])
        self.assertEqual(self.ids("lane:example/repo:owed"), owed)
        self.assertEqual(self.ids("lane:example/repo:recent"), recent)
        self.assertEqual(self.ids("lane:example/repo:failed"), failed)
        self.assertEqual(self.ids("lane:example/repo:pending"), pending)
        self.assertEqual(self.ids("lane:example/repo:chain"), chain)

    def test_a_body_that_does_not_read_is_kept_and_the_rest_still_goes(self):
        broken = [record_state(self.db, "checkpoint", key="lane:example/repo:broken", body="{not json",
                               timestamp=ago(days=200))]
        self.key("lane:example/repo:merged", {"status": "merged"}, days=191)
        self.assertEqual(self.close(), 2)
        self.assertEqual(self.ids("lane:example/repo:broken"), broken)

    def test_a_closed_contribution_goes_with_its_observe_heartbeat(self):
        url = "github:https://example.test/a/pull/1"
        self.key(f"contribution:{url}", {"observation": {"state": "merged"}}, days=31)
        record_state(self.db, "heartbeat", key=f"contribution-observe:{url}", body={"ok": True}, timestamp=ago(days=31))
        live = "github:https://example.test/a/pull/2"
        kept = self.key(f"contribution:{live}", {"observation": {"state": "open"}}, days=60)
        beat = record_state(self.db, "heartbeat", key=f"contribution-observe:{live}", body={"ok": True},
                            timestamp=ago(days=60))
        young = self.key("contribution:github:https://example.test/a/pull/3", {"observation": {"state": "closed"}},
                         days=29)
        self.assertEqual(self.close(), 3)
        self.assertEqual(self.ids(f"contribution:{url}") + self.ids(f"contribution-observe:{url}"), [])
        self.assertEqual(self.ids(f"contribution:{live}"), kept)
        self.assertEqual(self.ids(f"contribution-observe:{live}"), [beat])
        self.assertEqual(self.ids("contribution:github:https://example.test/a/pull/3"), young)

    def test_a_heartbeat_whose_contribution_stays_is_kept_however_old(self):
        """A missing heartbeat with no observation reads as a key never tried (`contribution_sync`)."""
        key = "github:https://example.test/a/pull/4"
        self.key(f"contribution:{key}", {"observation": None}, days=60)
        beat = record_state(self.db, "heartbeat", key=f"contribution-observe:{key}", body={"ok": False},
                            timestamp=ago(days=60))
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.ids(f"contribution-observe:{key}"), [beat])

    def test_a_no_item_record_stays_at_any_age(self):
        """Its index rows keep naming it: gone, a head it owns refuses every allocation and it cannot reopen."""
        closed = self.key("ship-review-no-item:example/repo:a", {"lifecycle": "closed", "phase": "reviewed"}, days=60)
        merged = self.key("ship-review-no-item:example/repo:b", {"lifecycle": "active", "phase": "merged"}, days=60)
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.ids("ship-review-no-item:example/repo:a"), closed)
        self.assertEqual(self.ids("ship-review-no-item:example/repo:b"), merged)

    def test_a_retired_prefix_goes_at_any_age_and_a_lookalike_stays(self):
        retired = [self.key(f"{prefix}x", {"step": 9}, days=1) for prefix in retention.RETIRED_CHECKPOINTS]
        lookalikes = [self.key(key, {"status": "merged"}, days=60)
                      for key in ("review-ack", "xreview-ack:x", "Review-ack:x", "review-acks:x")]
        self.assertEqual(self.close(), sum(map(len, retired)))
        self.assertEqual([self.ids(key) for key in ("review-ack", "xreview-ack:x", "Review-ack:x", "review-acks:x")],
                         lookalikes)
        self.assertEqual(set(retention.RETIRED_CHECKPOINTS),
                         {"review-ack:", "lane-request:", "sd-lane-pack:", "sd-gate-offload:"})

    def test_a_key_written_again_inside_the_age_stays(self):
        """The read and the delete are one statement under the write lock: a newer row keeps the key."""
        key = "lane:example/repo:revived"
        rows = self.key(key, {"status": "merged"}, days=40)
        rows.append(record_state(self.db, "checkpoint", key=key, body={"status": "merged"}, timestamp=ago(days=1)))
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.ids(key), rows)


class KeysCase(RowsCase):
    """Seeds and reads checkpoint keys for the evidence tests."""

    def key(self, key, body, *, days):
        return [record_state(self.db, "checkpoint", key=key, body=body, timestamp=ago(days=days))]

    def ids(self, key):
        return [row[0] for row in self.db.execute("SELECT id FROM state WHERE key=? ORDER BY id", (key,))]

    def close(self):
        return retention.drop_closed_keys(self.db, now=NOW)

    def new_item(self, status="ready", **fields):
        item = create_item(self.db, kind="task", title="Evidence", repo=str(self.repo), status="ready")
        self.db.execute("UPDATE item SET status = ?, fields = ? WHERE id = ?", (status, json.dumps(fields), item))
        return item


class TheEvidenceKept(KeysCase):
    """sd:13584 class pass: a row a live reader reads as evidence stays; only rows no reader needs go."""

    # -- contribution keys --------------------------------------------------

    def test_a_closed_contribution_with_an_acknowledgement_or_dismissal_stays(self):
        acked = self.key("contribution:github:https://example.test/a/pull/1",
                         {"observation": {"state": "merged"}, "acknowledged": ["event-1"]}, days=60)
        dismissed = self.key("contribution:github:https://example.test/a/pull/2",
                             {"observation": {"state": "closed"}, "dismissed": {"state": "closed"}}, days=60)
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.ids("contribution:github:https://example.test/a/pull/1"), acked)
        self.assertEqual(self.ids("contribution:github:https://example.test/a/pull/2"), dismissed)

    def test_a_failed_observation_of_a_contribution_never_read_stays(self):
        """sd:14902: no read completed, so no checkpoint names the key; its failed heartbeat is the only trace."""
        url = "https://github.com/example/a/pull/9"
        waits = {"kind": "merge", "url": "https://github.com/example/a/pull/10"}
        item = self.new_item(contribution={"pull_url": url, "depends_on": [waits]})
        beats = {key: record_state(self.db, "heartbeat", key=f"contribution-observe:{key}",
                                   body={"ok": False, "reason": "GitHub said 503"}, timestamp=ago(days=60))
                 for key in (f"github:{url}", f"item:{item}")}
        unread = record_state(self.db, "heartbeat", key="contribution-observe:issue:https://example.test/a/issues/1",
                              body="{not json", timestamp=ago(days=60))
        before = contributions.projection(self.db)
        self.assertEqual(before[0]["freshness"]["reason"], "GitHub said 503")
        self.assertEqual(self.close(), 0)
        self.assertEqual(contributions.projection(self.db), before)
        for key, beat in beats.items():
            self.assertEqual(self.ids(f"contribution-observe:{key}"), [beat])
        self.assertEqual(self.ids("contribution-observe:issue:https://example.test/a/issues/1"), [unread])

    def test_a_closed_contribution_an_item_registers_stays(self):
        """Its notifications hold the followups it filed: gone, the next read files them again."""
        url = "https://example.test/a/pull/3"
        self.new_item(status="done", contribution={"pull_url": url})
        issue = "https://example.test/a/issues/4"
        self.new_item(contribution={"issue_url": issue})
        kept = self.key(f"contribution:github:{url}", {"observation": {"state": "merged"}}, days=60)
        also = self.key(f"contribution:issue:{issue}", {"observation": {"state": "closed"}}, days=60)
        other = "https://example.test/a/pull/30"
        self.key(f"contribution:github:{other}", {"observation": {"state": "merged"}}, days=60)
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.ids(f"contribution:github:{url}"), kept)
        self.assertEqual(self.ids(f"contribution:issue:{issue}"), also)
        self.assertEqual(self.ids(f"contribution:github:{other}"), [])

    def test_a_closed_contribution_with_open_attention_stays(self):
        """Age infers no finished work: an attention event is an action the operator still owes (ruling #137011)."""
        key = "contribution:github:https://example.test/a/pull/5"
        kept = self.key(key, {"observation": {"state": "merged"}, "attention": [{"id": "event:1"}]}, days=60)
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.ids(key), kept)

    def test_a_closed_contribution_with_a_pending_notification_stays(self):
        """A pending or in-flight notification, pull or issue, is not delivered yet (ruling #137011)."""
        kept = {}
        for key, status in (("contribution:github:https://example.test/a/pull/6", "pending"),
                            ("contribution:issue:https://example.test/a/issues/7", "pending"),
                            ("contribution:github:https://example.test/a/pull/8", "sending")):
            kept[key] = self.key(key, {"observation": {"state": "closed"},
                                       "notifications": {"event:1": {"status": status}}}, days=60)
        sent = "contribution:github:https://example.test/a/pull/9"
        self.key(sent, {"observation": {"state": "merged"}, "notifications": {"event:1": {"status": "sent"}}}, days=60)
        self.assertEqual(self.close(), 1)
        for key, ids in kept.items():
            self.assertEqual(self.ids(key), ids)
        self.assertEqual(self.ids(sent), [])

    def test_a_closed_contribution_a_dependency_names_stays(self):
        """`contributions._unmet` reads a merge dependency's own checkpoint: gone, the dependency reads unmet."""
        merge, issue = "https://example.test/a/pull/10", "https://example.test/a/issues/11"
        release = "https://example.test/a/pull/12"
        self.new_item(contribution={"pull_url": "https://example.test/b/pull/1", "depends_on": [
            {"kind": "merge", "url": merge.upper().replace("HTTPS://", "https://") + "/"},
            {"kind": "issue", "url": issue},
            {"kind": "release", "repo": "a/a", "contains_pull": release}]})
        kept = {key: self.key(key, {"observation": {"state": "merged"}}, days=60)
                for key in (f"contribution:github:{merge}", f"contribution:issue:{issue}",
                            f"contribution:github:{release}")}
        self.assertEqual(self.close(), 0)
        for key, ids in kept.items():
            self.assertEqual(self.ids(key), ids)

    def test_odd_shapes_keep_their_key_and_raise_nothing(self):
        """A body or a dependency of another shape is read, never trusted: it keeps its key, or names none."""
        self.new_item(contribution={"pull_url": "https://example.test/c/pull/1", "depends_on": ["x", 3, None]})
        self.new_item(contribution={"pull_url": "https://example.test/c/pull/2", "depends_on": {"url": "x"}})
        odd = {key: self.key(key, body, days=60) for key, body in (
            ("contribution:github:https://example.test/a/pull/20", {"observation": {"state": "merged"},
                                                                    "notifications": "x"}),
            ("contribution:github:https://example.test/a/pull/21", {"observation": {"state": "merged"},
                                                                    "notifications": {"e": "sent"}}),
            ("contribution:github:https://example.test/a/pull/22", {"observation": {"state": "merged"},
                                                                    "attention": {"id": "e"}}))}
        plain = "contribution:github:https://example.test/a/pull/23"
        self.key(plain, {"observation": {"state": "merged"}, "attention": [], "notifications": {}}, days=60)
        self.assertEqual(self.close(), 1)
        for key, ids in odd.items():
            self.assertEqual(self.ids(key), ids)
        self.assertEqual(self.ids(plain), [])

    def test_no_item_scan_runs_once_per_closed_key(self):
        """The registered and dependency url sets are read once per sweep, not once per closed key: per key,
        5,000 keys over 3,000 items held the write lock past the 5 s writer timeout (sd:13584 blocker 2)."""
        plan = self.db.execute("EXPLAIN QUERY PLAN SELECT 1 FROM state AS newest WHERE"
                               f" {retention._CONTRIBUTION_CLOSED}").fetchall()
        children: dict[int, list[int]] = {}
        for node, parent, _, _ in plan:
            children.setdefault(parent, []).append(node)
        detail = {node: text for node, _, _, text in plan}

        def below(node):
            return [detail[node]] + [text for child in children.get(node, []) for text in below(child)]
        correlated = [below(node) for node, text in detail.items() if text.startswith("CORRELATED")]
        self.assertEqual([lines for lines in correlated if any(" item" in line or " dependent" in line
                                                               for line in lines)], [])

    # -- lane keys ----------------------------------------------------------

    def test_a_merged_entry_owing_post_merge_stays(self):
        """An owed, claimed or unsettled post-merge pass is work the lane still owes (ruling #137011)."""
        done = self.new_item(status="done")
        marks = {"owed": "owed", "claimed": {"host": "example.test", "pid": 1, "token": "t", "at": "x"},
                 "unsettled": {"ran": "ok", "at": "x", "settle": "a" * 40}}
        kept = {name: self.key(f"lane:example/repo:{name}", {"id": name, "item": done, "status": "merged",
                                                              "post_merge": mark}, days=200)
                for name, mark in marks.items()}
        self.assertEqual(self.close(), 0)
        for name, ids in kept.items():
            self.assertEqual(self.ids(f"lane:example/repo:{name}"), ids)
        settled = self.new_item(status="done")
        self.key("lane:example/repo:settled", {"id": "s", "item": settled, "status": "merged",
                                               "post_merge": {"ran": "ok", "at": "x"}}, days=200)
        self.assertEqual(self.close(), 1)

    def test_a_merged_entry_of_an_open_item_stays(self):
        open_item, done = self.new_item(), self.new_item(status="done")
        kept = self.key(f"lane:example/repo:{open_item}", {"id": "a", "item": open_item, "status": "merged"}, days=200)
        closes = self.key("lane:example/repo:closes",
                          {"id": "b", "item": done, "closes": [open_item], "status": "merged"}, days=200)
        gone = self.key("lane:example/repo:gone", {"id": "c", "item": self.new_item(status="done"),
                                                   "status": "merged"}, days=200)
        shared = self.key("lane:example/repo:shared", {"id": "d", "item": done, "status": "merged"}, days=200)
        self.assertEqual(self.close(), len(gone))
        self.assertEqual(self.ids(f"lane:example/repo:{open_item}"), kept)
        self.assertEqual(self.ids("lane:example/repo:closes"), closes)
        # It names an item a kept entry names: an item's entries go together.
        self.assertEqual(self.ids("lane:example/repo:shared"), shared)

    def test_a_merged_entry_a_kept_entry_reads_stays(self):
        """A member's failed bundle entry reads its lead's merges (`build_base._bundle_ended`): both stay."""
        lead, member = self.new_item(status="done"), self.new_item(status="done")
        failed = self.key("lane:example/repo:failed", {"id": "f", "item": lead, "closes": [member], "status": "failed"},
                          days=200)
        merged = self.key("lane:example/repo:merged", {"id": "m", "item": lead, "status": "merged"}, days=200)
        chained = self.key("lane:example/repo:chained", {"id": "c", "item": self.new_item(status="done"),
                                                         "closes": [lead], "status": "merged"}, days=200)
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.ids("lane:example/repo:failed") + self.ids("lane:example/repo:merged")
                         + self.ids("lane:example/repo:chained"), failed + merged + chained)

    def test_an_entry_naming_an_item_with_no_row_stays(self):
        kept = self.key("lane:example/repo:ghost", {"id": "g", "item": 999999, "status": "merged"}, days=200)
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.ids("lane:example/repo:ghost"), kept)

    # -- shadow rows --------------------------------------------------------

    def shadow(self, url, *, days=200):
        self.db.execute("INSERT INTO shadow (tracker, url, kind, state, first_seen, last_seen)"
                        " VALUES ('github', ?, 'pull', 'merged', ?, ?)", (url, ago(days=days), ago(days=days)))

    def urls(self):
        return sorted(row[0] for row in self.db.execute("SELECT url FROM shadow"))

    def test_a_shadow_row_any_item_names_stays_as_its_readers_match_it(self):
        """`contributions._shadow_times` matches the url lowered, less a trailing slash, for any item."""
        self.shadow("https://example.test/A/pull/7/")
        self.new_item(status="done", contribution={"pull_url": "https://example.test/a/pull/7"})
        self.shadow("https://example.test/a/pull/8")
        create_item(self.db, kind="task", title="Linked", repo=str(self.repo), status="done",
                    source="github", external_id="https://example.test/a/pull/8")
        self.shadow("https://example.test/a/pull/9")
        self.assertEqual(self.age()["shadow"], 1)
        self.assertEqual(self.urls(), ["https://example.test/A/pull/7/", "https://example.test/a/pull/8"])

    # -- judgment rows ------------------------------------------------------

    def judgment(self, *, days, override=None, pair=None):
        return self.db.execute(
            "INSERT INTO judgment (timestamp, caller, stage, provider, primitive, outcome, override, pair)"
            " VALUES (?, 'fixture', 'fixture', 'fixture', 'classify', 'ok', ?, ?)",
            (ago(days=days), override, pair)).lastrowid

    def test_a_labelled_judgment_and_its_pair_stay(self):
        """An override is the operator's label: `compare` reads it on the jev row of its pair."""
        labelled = self.judgment(days=200, override="yes", pair="p1")
        paired = self.judgment(days=200, pair="p1")
        self.judgment(days=200, pair="p2")
        self.assertEqual(self.age()["judgment"], 1)
        self.assertEqual(sorted(row[0] for row in self.db.execute("SELECT id FROM judgment")), [labelled, paired])

    # -- runner runs --------------------------------------------------------

    def seed_run(self, build, *, days=200):
        ident = uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO runner_run (id, build, run, branch, owner, work_path, retained_path, created_at, updated_at,"
            " released_at) VALUES (?, ?, 1, 'build/sd-1', 'fixture', '/work', '/retained', ?, ?, ?)",
            (ident, build, ago(days=days), ago(days=days), ago(days=days)))
        return ident

    def runs(self):
        return sorted(row[0] for row in self.db.execute("SELECT id FROM runner_run"))

    def test_a_blocked_or_cancelled_build_keeps_its_runs_for_retry(self):
        """`build_queue.retry` reads the lead's latest run; gone, it refuses: "it never ran"."""
        blocked = self.seed_run(create_build(self.db, role="author", status="blocked", item=self.item))
        cancelled = self.seed_run(create_build(self.db, role="author", status="cancelled", item=self.item))
        self.assertEqual(self.age()["runner_run"], 0)
        self.assertEqual(self.runs(), sorted([blocked, cancelled]))

    def test_a_done_lead_with_a_member_left_to_retry_keeps_its_runs(self):
        lead = create_build(self.db, role="author", status="done", item=self.item)
        member = create_build(self.db, role="author", status="done", item=self.item)
        self.db.execute("UPDATE build SET parent = ?, status = 'blocked' WHERE id = ?", (lead, member))
        kept = self.seed_run(lead)
        self.assertEqual(self.age()["runner_run"], 0)
        self.assertEqual(self.runs(), [kept])


class TheReadersOfOldRuns(RowsCase):
    """Lead ruling #134761: an aged run of a done build stays while Fix, Drop, the claim check or
    `draft.design` still reads it: a bundle with an open item, and an item's newest design run."""

    def bundle(self, *, outcome="lane_failed"):
        """A done lead on a done item, its in_progress member, and one run released 200 days ago."""
        lead_item = create_item(self.db, kind="task", title="Lead", repo=str(self.repo), status="ready")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (lead_item,))
        self.db.execute("UPDATE item SET status = 'in_progress' WHERE id = ?", (self.item,))
        lead = create_build(self.db, role="author", status="done", item=lead_item)
        member = create_build(self.db, role="author", status="done", item=self.item, parent=lead)
        self.db.execute("UPDATE build SET scope = 'build', run_count = 1 WHERE id IN (?, ?)", (lead, member))
        run = self.seed_run(lead, outcome=outcome)
        self.db.commit()
        return lead, run

    def seed_run(self, build, *, outcome="done", repo=None, branch="build/sd-1"):
        ident = uuid.uuid4().hex
        stamp = ago(days=200)
        self.db.execute(
            "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, outcome,"
            " detail, created_at, updated_at, released_at)"
            " VALUES (?, ?, 1, ?, ?, 'fixture', '/work', '/retained', ?, 'lane entry e1 failed: x', ?, ?, ?)",
            (ident, build, repo, branch, outcome, stamp, stamp, stamp))
        return ident

    def test_fix_still_reads_the_lane_failed_run_of_a_bundle_with_an_open_item(self):
        from sd_db.build_base import BuildRefused
        from sd_db.build_lane import lane_fix_check
        _, run = self.bundle()
        self.age()
        with self.assertRaises(BuildRefused) as refused:
            lane_fix_check(self.db, run)
        self.assertNotIn(f"no build run {run}", str(refused.exception))

    def test_drop_still_reads_the_lane_failed_run_of_a_bundle_with_an_open_item(self):
        from sd_db.build_base import BuildRefused
        from sd_db.build_queue import drop_plan
        self.bundle()
        self.age()
        try:
            drop_plan(self.db, self.item)
        except BuildRefused as refused:
            self.assertNotIn("it never ran", str(refused))

    def test_the_claim_check_still_holds_an_item_its_bundle_s_lane_entry_failed(self):
        from sd_db.build_claim import _claim_held
        self.bundle()
        self.age()
        # A cutoff after every note, so no note holds it: only the run can.
        self.assertTrue(_claim_held(self.db, self.item, "9999-01-01T00:00:00+00:00"))

    def test_draft_design_still_reads_the_repository_its_newest_design_run_read(self):
        from sd_db import draft
        other = self.root / "other"
        other.mkdir()
        upsert = __import__("sd_db.writes", fromlist=["upsert_repo"]).upsert_repo
        upsert(self.db, str(other), remote="https://example.invalid/other.git")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        drafted = create_build(self.db, role="author", status="done", item=self.item)
        self.db.execute("UPDATE build SET scope = 'draft' WHERE id = ?", (drafted,))
        run = self.seed_run(drafted, repo=str(other), branch=draft.branch(self.item))
        self.db.execute("INSERT INTO note (item, kind, body, session, timestamp) VALUES (?, 'comment', ?, ?, ?)",
                        (self.item, f"{draft.DESIGN}\n\nThe plan.", draft.session(run), ago(days=200)))
        self.db.commit()
        self.age()
        self.assertIsNone(draft.design(self.db, self.item))

    @hub_only
    def test_an_unstarted_draft_holds_back_no_other_run_or_lease(self):
        """A draft build with no run yet made the design keep list hold a NULL, and `NOT IN` a NULL kept
        every run and lease (review of build/sd-3754)."""
        waiting = create_item(self.db, kind="task", title="Waiting", repo=str(self.repo), status="ready")
        queued = create_build(self.db, role="author", status="queued", item=waiting)
        self.db.execute("UPDATE build SET scope = 'draft' WHERE id = ?", (queued,))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        done = create_build(self.db, role="author", status="done", item=self.item)
        run = self.seed_run(done)
        repo = self.db.execute("SELECT path FROM repo").fetchone()[0]
        self.db.execute("INSERT INTO runner_lease (run, repo, branch, exclusive, acquired_at, released_at)"
                        " VALUES (?, ?, 'item/x', 1, ?, ?)", (run, repo, ago(days=200), ago(days=200)))
        aged = self.age()
        self.assertEqual((aged["runner_run"], aged["runner_lease"]), (1, 1))

    def retained_run(self, *, clone=True, root=True):
        """A done item's aged run whose `retained_path` is `<root>/<build>/<run>/clone`, as removal reads it."""
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        done = create_build(self.db, role="author", status="done", item=self.item)
        run = self.seed_run(done)
        path = self.root / "retained" / str(done) / "1" / "clone"
        if root:
            path.parent.mkdir(parents=True)
        if clone:
            path.mkdir()
        self.db.execute("UPDATE runner_run SET retained_path = ? WHERE id = ?", (str(path), run))
        self.db.commit()
        return run

    def removal_runs(self):
        from sd_db.removal import plan_item
        plan = plan_item(self.db, self.item, home=self.home)
        return [entry["row"]["id"] for entry in plan["rows"] if entry["table"] == "runner_run"]

    @hub_only
    def test_a_run_whose_retained_clone_is_on_disk_stays_for_removal_i6(self):
        """`removal` I6 and P4 refuse while a released run's retained clone is on disk; pruning the run hid the
        clone from them, so the item's records went with uncommitted work still in it (sd:13584 blocker 1)."""
        run = self.retained_run()
        self.assertEqual(self.removal_runs(), [run])
        self.assertEqual(self.age()["runner_run"], 0)
        self.assertEqual(self.removal_runs(), [run])

    @hub_only
    def test_a_run_whose_retained_volume_is_absent_stays_as_unchecked(self):
        run = self.retained_run(clone=False, root=False)
        self.assertEqual(self.age()["runner_run"], 0)
        self.assertEqual(self.count("runner_run", "id = ?", (run,)), 1)

    @hub_only
    def test_a_run_with_a_stray_journal_entry_stays_for_the_runner(self):
        """I6's other on-disk check: a `.partial` beside the run's journal pair is the runner's to reconcile."""
        run = self.retained_run(clone=False)
        journal = self.state / "runner-journal"
        journal.mkdir(exist_ok=True)
        (journal / f"{run}.partial").write_text("{}")
        self.assertEqual(self.age()["runner_run"], 0)

    @hub_only
    def test_a_run_whose_retained_clone_is_gone_still_goes(self):
        run = self.retained_run(clone=False)
        self.assertEqual(self.age()["runner_run"], 1)
        self.assertEqual(self.count("runner_run", "id = ?", (run,)), 0)

    @hub_only
    def test_a_done_bundle_whose_items_are_all_done_still_goes(self):
        """A `build`-scope run stays for `reads.review_costs` (TheNamedReaders); another scope goes."""
        lead, run = self.bundle()
        self.db.execute("UPDATE build SET scope = 'item' WHERE id = ?", (lead,))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        self.assertEqual(self.age()["runner_run"], 1)
        self.assertEqual(self.count("runner_run", "id = ?", (run,)), 0)



class TheNamedReaders(KeysCase):
    """Ruling #138311: each prune kind keeps the rows a named reader still reads (failure table, sd:13584)."""

    def aged_run(self, scope, *, days=200, outcome="done"):
        build = create_build(self.db, role="author", status="done", item=self.item)
        self.db.execute("UPDATE build SET scope = ?, run_count = 1 WHERE id = ?", (scope, build))
        ident = uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO runner_run (id, build, run, branch, owner, work_path, retained_path, outcome,"
            " review_round, created_at, updated_at, released_at)"
            " VALUES (?, ?, 1, 'build/sd-1', 'fixture', '/work', '/retained', ?, 2, ?, ?, ?)",
            (ident, build, outcome, ago(days=days), ago(days=days), ago(days=days)))
        return ident

    def runs(self):
        return sorted(row[0] for row in self.db.execute("SELECT id FROM runner_run"))

    def closed_shadow(self, url, **columns):
        names = ", ".join(columns)
        self.db.execute(
            f"INSERT INTO shadow (tracker, url, kind, state, first_seen, last_seen{', ' if names else ''}{names})"
            f" VALUES (?, ?, ?, 'closed', ?, ?{', ?' * len(columns)})",
            ("github", url, "issue", ago(days=200), ago(days=200), *columns.values()))

    def urls(self):
        return sorted(row[0] for row in self.db.execute("SELECT url FROM shadow"))

    def test_the_metrics_six_month_ci_range_still_reads_a_45_day_old_lane_entry(self):
        """`metrics_screen._ranged` reads lane entries over six calendar months (`_ci`)."""
        done = self.new_item(status="done")
        kept = self.key("lane:example/repo:recent", {"id": "r", "item": done, "status": "merged"}, days=45)
        self.key("lane:example/repo:old", {"id": "o", "item": self.new_item(status="done"), "status": "merged"},
                 days=191)
        self.assertEqual(self.close(), 1)
        self.assertEqual(self.ids("lane:example/repo:recent"), kept)
        self.assertEqual(self.ids("lane:example/repo:old"), [])

    def test_a_repository_s_newest_lane_entry_stays_for_the_person_merged_share(self):
        """`metrics_screen.person_merged` reads the repositories the lane serves from the lane entries, each
        `repository` without case: a repository's newest entry stays at any age, and its older ones still go.
        A `repository` of another shape names none, and raises nothing."""
        def entry(name, repository, days):
            key = f"lane:v1:example/{name}:{name}"
            return key, self.key(key, {"id": name, "repository": repository, "item": self.new_item(status="done"),
                                       "status": "merged"}, days=days)
        older, _ = entry("older", "example/alpha", 300)
        newest, kept = entry("newest", "Example/Alpha", 200)
        only, alone = entry("only", "example/beta", 400)
        odd = [entry(f"odd{n}", shape, 200)[0] for n, shape in enumerate((["example/alpha"], {"a": 1}, 7, None))]
        self.assertEqual(self.close(), 1 + len(odd))
        self.assertEqual((self.ids(newest), self.ids(only)), (kept, alone))
        for key in (older, *odd):
            self.assertEqual(self.ids(key), [])
        self.assertEqual(self.close(), 0)  # a second night keeps the same ones

    def test_review_costs_still_counts_an_aged_build_run(self):
        """`reads.review_costs`, Metrics' all-time reviews panel, reads every `build`-scope run."""
        from sd_db import reads
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        run = self.aged_run("build")
        self.db.execute("INSERT INTO cost (timestamp, source, pass, tokens_in, tokens_out, usd)"
                        " VALUES (?, 'run', ?, 10, 5, 1.5)", (ago(days=200), run))
        before = reads.review_costs(self.db)[self.item]
        self.assertEqual(self.age()["runner_run"], 0)
        self.assertEqual(reads.review_costs(self.db)[self.item], before)

    @hub_only
    def test_a_run_a_cost_row_cites_stays(self):
        """`build.run_spent` and the delivery costs sum cost rows by their run (`cost.pass`)."""
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        cited, bare = self.aged_run("teammate"), self.aged_run("teammate")
        self.db.execute("INSERT INTO cost (timestamp, source, pass, usd) VALUES (?, 'run', ?, 1)",
                        (ago(days=200), cited))
        self.assertEqual(self.age()["runner_run"], 1)
        self.assertEqual(self.runs(), [cited])
        self.assertNotIn(bare, self.runs())

    @hub_only
    def test_a_run_whose_log_an_open_note_cites_stays(self):
        """`expire_build_logs` keeps a log an open item cites; `build_run._released` reads its run."""
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.item,))
        cited, bare = self.aged_run("teammate"), self.aged_run("teammate")
        other = self.new_item()
        self.db.execute("INSERT INTO note (item, kind, body, session, timestamp) VALUES (?, 'action', ?, 'x', ?)",
                        (other, f"see /logs/build/{cited}.jsonl", ago(days=1)))
        self.assertEqual(self.age()["runner_run"], 1)
        self.assertEqual(self.runs(), [cited])
        self.assertNotIn(bare, self.runs())

    def test_a_filed_shadow_row_stays(self):
        """`repos` reads the operator's own login from any `filed` row to leave their issues out."""
        self.closed_shadow("https://example.test/a/issues/1", reason="filed", author="operator")
        self.closed_shadow("https://example.test/a/issues/2")
        self.assertEqual(self.age()["shadow"], 1)
        self.assertEqual(self.urls(), ["https://example.test/a/issues/1"])

    def test_a_filed_and_assigned_shadow_row_stays(self):
        """`reason` names the stronger of assigned and filed; `filed_view` reads `filed`, so a row with
        `filed = 1` and `reason = 'assigned'` is the operator's own filing too (sd:13584 blocker 3)."""
        self.closed_shadow("https://example.test/a/issues/5", reason="assigned", filed=1)
        self.closed_shadow("https://example.test/a/issues/6", reason="assigned", filed=0)
        self.assertEqual(self.age()["shadow"], 1)
        self.assertEqual(self.urls(), ["https://example.test/a/issues/5"])

    def test_a_shadow_row_an_item_ref_names_stays(self):
        """Tasks' `shadow_people` reads a task-ref item's creator from its shadow row by repo and number."""
        self.closed_shadow("https://example.test/Owner/Repo/issues/3", repo="Owner/Repo", number=3)
        self.closed_shadow("https://example.test/owner/repo/issues/4", repo="owner/repo", number=4)
        create_item(self.db, kind="task", title="Ref", repo=str(self.repo), status="done",
                    source="task-ref", external_id="github:owner/repo#3")
        self.assertEqual(self.age()["shadow"], 1)
        self.assertEqual(self.urls(), ["https://example.test/Owner/Repo/issues/3"])

    def test_a_shadow_row_a_jira_ref_names_stays(self):
        self.closed_shadow("https://jira.example.test/browse/LOG-7")
        self.closed_shadow("https://jira.example.test/browse/LOG-70")
        self.db.execute("UPDATE shadow SET tracker = 'jira'")
        create_item(self.db, kind="task", title="Ref", repo=str(self.repo), status="done",
                    source="task-ref", external_id="jira:LOG-7")
        self.assertEqual(self.age()["shadow"], 1)
        self.assertEqual(self.urls(), ["https://jira.example.test/browse/LOG-7"])

    def test_a_jira_row_a_pull_request_s_text_names_stays(self):
        """sd:16115: the No ticket filter reads the ticket of a build from `body_keys`."""
        for key in ("LOG-7", "LOG-70", "TEAM_OPS-7"):
            self.closed_shadow(f"https://jira.example.test/browse/{key}")
        self.db.execute("UPDATE shadow SET tracker = 'jira'")
        self.closed_shadow("https://example.test/owner/repo/pull/5", reason="filed", body_keys='["LOG-7", "TEAM_OPS-7"]')
        self.assertEqual(self.age()["shadow"], 1)
        self.assertEqual(self.urls(), ["https://example.test/owner/repo/pull/5", "https://jira.example.test/browse/LOG-7",
                                       "https://jira.example.test/browse/TEAM_OPS-7"])

    def test_a_jira_row_a_contribution_s_title_or_branch_names_stays(self):
        """`contributions._with_shadow` links the Jira rows a contribution's titles and branches name
        (`shadow_sync.jira_keys`): a pull's shadow title or branch, an item's title or `local_branch`, a
        contribution key's observed title. Each such row stays; a key no text names still goes."""
        from sd_db import shadow_sync
        for key in ("LOG-12", "LOG-13", "LOG-14", "LOG-15", "LOG-16", "LOG-17"):
            self.closed_shadow(f"https://jira.example.test/browse/{key}")
        self.db.execute("UPDATE shadow SET tracker = 'jira'")
        self.db.execute("INSERT INTO shadow (tracker, url, kind, state, first_seen, last_seen, title, branch)"
                        " VALUES ('github', 'https://example.test/a/pull/20', 'pull', 'open', ?, ?,"
                        " 'Retry LOG-13 sends', 'feature/LOG-12-retry')", (ago(days=1), ago(days=1)))
        create_item(self.db, kind="task", title="Fix LOG-14 timeouts", repo=str(self.repo), status="ready")
        self.new_item(contribution={"local_branch": "fix/LOG-15"})
        self.key("contribution:github:https://example.test/a/pull/21",
                 {"observation": {"state": "open", "title": "LOG-16: name it"}}, days=1)
        self.assertEqual(self.age()["shadow"], 1)
        named = ["LOG-12", "LOG-13", "LOG-14", "LOG-15", "LOG-16"]
        self.assertEqual(sorted(shadow_sync.jira_rows(self.db, [*named, "LOG-17"])), named)
        self.assertEqual([row["key"] for row in shadow_sync.jira_links(self.db, "x", "feature/LOG-12-retry")],
                         ["LOG-12"])

    def test_a_jira_key_after_an_escaped_letter_in_stored_json_stays(self):
        """An item's fields and a checkpoint body are stored by `json.dumps`, which writes `—` as `\\u2014`:
        a key right after it is still a key to `_with_shadow`, which reads the decoded text, so its row
        stays."""
        for key in ("LOG-12", "LOG-16", "LOG-17"):
            self.closed_shadow(f"https://jira.example.test/browse/{key}")
        self.db.execute("UPDATE shadow SET tracker = 'jira'")
        self.new_item(contribution={"local_branch": "fix/—LOG-12"})
        self.key("contribution:github:https://example.test/a/pull/21",
                 {"observation": {"state": "open", "title": "Fix—LOG-16"}}, days=1)
        self.assertEqual(self.age()["shadow"], 1)
        self.assertEqual(self.urls(), ["https://jira.example.test/browse/LOG-12",
                                       "https://jira.example.test/browse/LOG-16"])

    def test_decoded_reads_any_column_value(self):
        """Not a string, not JSON, nested past the recursion limit, empty or a bare JSON string: each
        gives its text, never an error that would stop the prune."""
        deep = "[" * 100_000 + '"x"' + "]" * 100_000
        self.assertEqual(retention._decoded(None), [])
        self.assertEqual(retention._decoded(7), [])
        self.assertEqual(retention._decoded(""), [""])
        self.assertEqual(retention._decoded("fix/LOG-1 {"), ["fix/LOG-1 {"])
        self.assertEqual(retention._decoded(deep)[0], deep)
        self.assertEqual(retention._decoded('"a\\u2014LOG-2"'), ['"a\\u2014LOG-2"', "a—LOG-2"])
        self.assertIn("kéLOG-3", retention._decoded('{"k\\u00e9LOG-3": [1, null]}'))

    def test_a_shadow_row_a_kept_contribution_names_stays(self):
        """`contributions._shadow_facts` reads the title and dates of each contribution key's url."""
        url = "https://example.test/a/pull/11"
        self.key(f"contribution:github:{url}", {"observation": {"state": "open"}}, days=1)
        self.closed_shadow(url)
        self.closed_shadow("https://example.test/a/pull/12")
        self.assertEqual(self.age()["shadow"], 1)
        self.assertEqual(self.urls(), [url])

    def test_an_item_contribution_key_stays_whatever_it_holds(self):
        """`contributions._unmet` reads `item:N`'s dependency observation: only url keys close."""
        done = self.new_item(status="done")
        kept = self.key(f"contribution:item:{done}", {"observation": {"state": "merged"}}, days=60)
        self.assertEqual(self.close(), 0)
        self.assertEqual(self.ids(f"contribution:item:{done}"), kept)


class ThePrune(RowsCase):
    @hub_only
    def test_the_prune_ages_rows_and_closed_keys_and_its_report_counts_them(self):
        self.db.execute("INSERT INTO request_outcome (id, committed_at) VALUES ('old', ?)", (ago(days=91),))
        record_state(self.db, "checkpoint", key="lane:example/repo:merged", body={"status": "merged"},
                     timestamp=ago(days=191))
        pruned = retention.prune(self.db, self.backup(), now=NOW)
        self.assertEqual((pruned.counts["rows"], pruned.counts["checkpoints"]), (1, 1))
        report = self.db.execute("SELECT * FROM item WHERE id=?", (pruned.report,)).fetchone()
        self.assertEqual(json.loads(report["fields"])["report"]["removed"]["rows"], 1)
        self.assertIn("1 aged row(s) removed", json.loads(report["body"])["text"])


class TheIndexes(RowsCase):
    def test_migration_62_adds_the_three_indexes(self):
        found = {row[0]: row[1] for row in self.db.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='index'")}
        self.assertEqual(found.get("note_by_kind_resolved"), "note")
        self.assertEqual(found.get("shadow_by_tracker_state"), "shadow")
        self.assertEqual(found.get("request_outcome_by_committed"), "request_outcome")
        columns = [row[2] for row in self.db.execute("PRAGMA index_info(note_by_kind_resolved)")]
        self.assertEqual(columns, ["kind", "resolved_at"])


class TheAges(RowsCase):
    def test_the_ages_are_the_ruling_s(self):
        self.assertEqual(retention.ROW_AGE, timedelta(days=90))
        self.assertEqual(retention.OUTCOME_AGE, timedelta(days=7))
        self.assertGreater(retention.OUTCOME_AGE.total_seconds(), remote.OUTCOME_BOUND)
        self.assertEqual(retention.CLOSED_KEY_AGE, timedelta(days=30))
        self.assertEqual(retention.LANE_KEY_AGE, timedelta(days=190))
