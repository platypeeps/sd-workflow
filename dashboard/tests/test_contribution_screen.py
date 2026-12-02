"""Contribution fixtures other suites share, the error page, and the rail badge.

The classic screen these tests drew was removed in sd:11307."""

import unittest

from sd_dashboard import contribution_screen, pages
from sd_db import contributions
from support import ScreenCase


def contribution(number=1, lane="awaiting_you", **changes):
    key = f"github:https://github.com/example/project/pull/{number}"
    row = {"key": key, "revision": "a" * 64, "item_id": None,
        "url": key.removeprefix("github:"), "repo": "example/project", "title": f"Contribution {number}",
        "local_status": None, "external_state": "OPEN", "lane": lane, "needs_you": True,
        "reasons": ["Maintainer requested a change"], "event_ids": [f"event-{number}"],
        "observed_at": "2026-09-09T12:00:00Z", "freshness": {"status": "current", "reason": "Complete observation"},
        "blocked_on": None, "depends_on": [], "local_clone": None, "local_branch": None,
        "tested_commit": None, "evidence": [], "notification_state": {},
        "attention_sources": [{"key": key, "revision": "a" * 64,
            "event_ids": [f"event-{number}"], "reasons": ["Maintainer requested a change"]}]}
    row.update(changes)
    return row


def seed_registered(connection):
    url = "https://github.com/example/project/pull/14"
    dependency = {"kind": "merge", "url": "https://github.com/example/library/pull/3"}
    item = contributions.capture(connection, title="Ready patch <safe>",
        changes={"pull_url": url, "depends_on": [dependency]}, who="operator")["item"]["id"]
    observation = {"complete": True, "observed_at": "2026-09-09T12:00:00Z",
        "operator": {"id": "1", "login": "author"}, "author": {"id": "1", "login": "author"},
        "repo": "example/project", "title": "Upstream patch", "state": "open", "head": "a" * 40,
        "base": "b" * 40, "draft": False, "mergeable": "mergeable", "ci": "success", "ci_head": "a" * 40,
        "ci_ids": ["check:1"], "why": ["author"], "blocking_labels": [], "labels": [], "reviews": [],
        "events": [{"id": "comment:1", "at": "2026-09-09T11:00:00Z", "actor_id": "2", "kind": "comment",
            "maintainer": True, "mentions_operator": False, "url": url + "#issuecomment-1"}]}
    contributions.observe_pull(connection, url, observation,
        expected_revision=contributions.snapshot(connection, "github:" + url)["revision"])
    contributions.observe_dependencies(connection, item,
        [{"dependency": dependency, "state": "satisfied", "proof": {
            "url": dependency["url"], "merged": True, "merge_commit_sha": "d" * 40}}],
        observed_at="2026-09-09T12:00:00Z", expected_revision=contributions.snapshot(connection, f"item:{item}")["revision"])
    return item


class TheErrorPage(ScreenCase):
    def test_an_error_page_renders_inside_the_v2_shell(self):
        """sd:3586 PR 6: a 404 or 503 page is a shell page under Today, with its message and the way back."""
        body = pages.error_page(404, "Nothing at /nowhere<x>.")
        self.assertIn('<body data-page="Today" data-scope="today">', body)
        self.assertIn('<div class="shell"><main id="main" class="classic">', body)
        self.assertIn("<title>404 · system</title>", body)
        self.assertIn("Nothing at /nowhere&lt;x&gt;.", body)
        self.assertIn('<a href="/">Back to Today</a>', body)
        self.assertNotIn("/static/dashboard.css", body)


class TheBadge(unittest.TestCase):
    def test_rows_waiting_on_the_operator_count_in_every_scope_and_theirs_do_not(self):
        # sd:3446: the rail's Contributions badge, from the totals, so a cut row list still counts in full.
        counts = {"internal": {"newly_unblocked": 300, "awaiting_you": 100, "awaiting_them": 9},
                  "external": {"newly_unblocked": 0, "awaiting_you": 2, "awaiting_them": 40}}
        self.assertEqual(contribution_screen._attention(counts), {"state": "caution", "n": 402, "what": "contributions want you"})
        counts = {side: dict.fromkeys(("newly_unblocked", "awaiting_you"), 0) | {"awaiting_them": 5} for side in counts}
        self.assertEqual(contribution_screen._attention(counts), {"state": "ok", "n": 0, "what": "contributions want you"})
