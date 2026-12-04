"""Messages (sd:11382): the route, its read and Mark read, and messages.js drawing the groups."""

from __future__ import annotations

import json
import re
import subprocess

from sd_dashboard import server
from sd_db import messages, writes
from test_v2_tasks import MARKUP_JS, STAND_IN, V2
from test_v2_today import OSASCRIPT, Refused
from test_workflow_actions import BrowserSession

MESSAGES_JS = (V2 / "static" / "messages.js").read_text(encoding="utf-8")


def file_run(connection):
    writes.set_setting(connection, messages.WATCHERS_KEY, "proj-example-watch\nproj-quiet-watch\n")
    messages.add(connection, {"watcher": "proj-example-watch", "summary": "The deploy question is open.", "messages": [
        {"id": "1.1", "text": "Can we ship <b>today</b>?", "at": "2026-11-30T17:00:00Z", "author": "alex",
         "url": "https://example.test/p11"},
        {"id": "1.2", "thread": "1.1", "text": "Yes, after the gate.", "at": "2026-11-30T17:30:00Z", "own": True},
        {"id": "1.3", "thread": "1.1", "text": "Thanks — merci.", "at": "2026-11-30T17:40:00Z", "author": "alex"},
        {"id": "2.1", "text": "Unrelated note", "at": "2026-11-30T16:00:00Z", "author": "sam"}]})
    # A row no add would take, as an older writer could leave it: the page links no other scheme either.
    connection.execute("UPDATE message SET url = 'javascript:alert(1)' WHERE source_id = '2.1'")


class ThePage(BrowserSession):
    def test_the_route_reads_the_groups_and_mark_read_moves_forward_only(self):
        file_run(self.connection)
        status, headers, body = self.request("/messages")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Security-Policy"], server.CSP)
        self.assertIn("<title>Messages · system</title>", body)
        self.assertEqual(Refused(body).found, [])
        for path in re.findall(r'(?:src|href)="(/ui/[^"]+)"', body):
            self.assertEqual(self.request(path)[0], 200, path)
        self.assertEqual(self.request("/api/messages")[0], 403)
        status, _, body = self.request("/api/messages", headers={"Cookie": self.cookie})
        doc = json.loads(body)
        self.assertEqual([(g["watcher"], g["unread"]) for g in doc["watchers"]], [("proj-example-watch", 4), ("proj-quiet-watch", 0)])
        group = doc["watchers"][0]
        first, mark = group["messages"][0]["id"], group["mark"]
        status, _, answer = self.post("/api/messages/read", {"watcher": "proj-example-watch", "to": first})
        self.assertEqual((status, answer.get("read_id")), (200, first), answer)
        status, _, answer = self.post("/api/messages/read", {"watcher": "proj-example-watch", "to": mark})
        self.assertEqual((status, answer.get("read_id")), (200, mark), answer)
        status, _, answer = self.post("/api/messages/read", {"watcher": "proj-example-watch", "to": first})
        self.assertEqual((status, answer.get("read_id")), (200, mark), answer)
        status, _, body = self.request("/api/messages", headers={"Cookie": self.cookie})
        self.assertEqual(json.loads(body)["watchers"][0]["unread"], 0)
        for bad in ({"watcher": "proj-unknown-watch", "to": first}, {"watcher": "proj-example-watch"},
                    {"watcher": "proj-example-watch", "to": "2026-11-30T10:00:00Z"}, {"watcher": "proj-quiet-watch", "to": first},
                    {"watcher": "proj-example-watch", "to": mark + 100}):
            self.assertEqual(self.post("/api/messages/read", bad)[0], 400, bad)


class TheScript(BrowserSession):
    def run_page(self, doc):
        script = (STAND_IN + MARKUP_JS + f"\nconst DOC = {json.dumps(doc)};\n" + r"""
window.shell = { read: spec => ({ load: async () => { try { spec.adopt(JSON.parse(JSON.stringify(DOC))); spec.draw(); } catch (e) { OUT.error = String(e) + ' ' + e.stack; } }, reread() {} }),
  post: async (p, b) => { OUT.posts.push([p, b]); return {}; }, toast: m => OUT.toasts.push(m) };
""" + MESSAGES_JS + """
var R = {};
(async () => { try { (WIN_LISTENERS.DOMContentLoaded || []).forEach(f => f()); for (let i = 0; i < 50; i++) await null;
  R.sub = ELS.sub.textContent; R.groups = ELS.groups.html; } catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();
function run() { OUT.R = R; return JSON.stringify(OUT); }
""")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out["R"]

    def test_a_group_shows_its_summary_then_threads_newest_first_with_replies_in_order(self):
        file_run(self.connection)
        out = self.run_page(messages.read(self.connection))
        self.assertEqual(out["sub"], "2 watchers · 4 new")
        groups = out["groups"]
        self.assertIn('data-watcher="proj-example-watch" open', groups)
        self.assertIn("The deploy question is open.", groups)
        # The thread with the newest reply first; its replies in the order they were sent.
        order = [groups.index(s) for s in ("Can we ship", "Yes, after the gate.", "Thanks — merci.", "Unrelated note")]
        self.assertEqual(order, sorted(order))
        self.assertIn("<b>You</b>", groups)
        self.assertIn("&lt;b&gt;today&lt;/b&gt;", groups)
        self.assertNotIn("javascript:", groups)
        self.assertIn('href="https://example.test/p11"', groups)
        mark = messages.read(self.connection)["watchers"][0]["mark"]
        self.assertIn(f'data-read="proj-example-watch" data-to="{mark}"', groups)
        self.assertEqual(groups.count('class="msg new"') + groups.count('class="msg own new"'), 4)
        self.assertIn("The watcher has kept no summary.", groups)

    def test_each_group_counts_its_new_messages_and_none_at_zero(self):
        """sd:12066. The count of a group's new messages is a chip beside its name; a group at zero shows none."""
        file_run(self.connection)
        out = self.run_page(messages.read(self.connection))
        heads = re.findall(r"<summary>(.*?)</summary>", out["groups"], re.S)
        self.assertEqual(len(heads), 2, out["groups"])
        self.assertRegex(heads[0], r'^proj-example-watch <span class="count" title="4 new messages">4 new</span> ')
        self.assertNotIn('class="count"', heads[1])
        self.assertNotIn(" new", heads[1])

    def test_new_is_the_reads_flag_not_the_sent_time(self):
        """Review of build/sd-2560: a message filed after the mark, sent before it, drew as read."""
        file_run(self.connection)
        doc = messages.read(self.connection)
        group = doc["watchers"][0]
        messages.mark_read(self.connection, "proj-example-watch", group["mark"])
        messages.add(self.connection, {"watcher": "proj-example-watch", "messages": [
            {"id": "0.9", "text": "Sent early, filed late", "at": "2026-11-30T08:00:00Z", "author": "sam"}]})
        out = self.run_page(messages.read(self.connection))
        late = re.search(r'<div class="msg([^"]*)">\s*<span class="meta"><b>sam</b>[^<]*</span>\s*<p class="text">Sent early', out["groups"])
        self.assertEqual(late.group(1), " new")
        self.assertEqual(out["groups"].count(" new\""), 1)
        self.assertIn(f'data-to="{messages.read(self.connection)["watchers"][0]["mark"]}"', out["groups"])

    def test_no_watcher_listed_says_where_to_list_one(self):
        out = self.run_page(messages.read(self.connection))
        self.assertEqual(out["sub"], "No watchers listed")
        self.assertIn('href="/settings#f-dashboard.message_watchers"', out["groups"])
