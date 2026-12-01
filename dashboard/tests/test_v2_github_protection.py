"""GitHub > Protection (sd:11202, Health > GitHub until then).

`/api/github/protection` is `health_screen.part` of `GITHUB`: each registered repo's branch protection and each public
managed repo's secret scanning, as the nightly sync stored them, and its `attention` is the GitHub page's rail badge.
`protection.js` draws a table per area when the view first shows; the Dependabot alerts stay the Dependabot view's.
"""

import json
import re
import subprocess
import time
import unittest
from pathlib import Path

from sd_dashboard import health_screen, v2
from sd_db import upsert_repo
from support import NOW, ScreenCase
from test_v2_health import ALERTED, SNOOZE_JS, protection_of
from test_v2_tasks import MARKUP_JS, SHELL, STAND_IN
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
SCRIPT = V2 / "static" / "protection.js"
PAGE_JS = SCRIPT.read_text(encoding="utf-8") if SCRIPT.exists() else ""


class TheRoute(BrowserSession):

    def test_the_github_page_serves_the_protection_view_and_its_read_needs_a_session(self):
        upsert_repo(self.connection, "/checkouts/widget", remote="git@github.com:example/widget.git")
        self.connection.execute("UPDATE repo SET managed = 1")
        body = {"alerts": {"secret_scanning": {"visibility": "public", "setting": "disabled"}}}
        self.connection.execute("INSERT INTO repo_protection (repo, observed_at, status, default_branch, body) "
                                "VALUES ('/checkouts/widget', ?, 'protected', 'main', ?)", (NOW, json.dumps(body)))
        self.connection.commit()
        status, _, answer = self.request("/api/github/protection", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, answer)
        found = json.loads(answer)
        self.assertEqual([area["id"] for area in found["areas"]], ["sec", "prot"])
        self.assertIn("sec:off:/checkouts/widget", [row["id"] for row in found["areas"][0]["rows"]])
        self.assertEqual([row["id"] for row in found["areas"][1]["rows"]], ["prot:/checkouts/widget"])
        self.assertEqual(found["attention"]["state"], "caution")
        self.assertNotEqual(self.request("/api/github/protection")[0], 200)
        status, _, page = self.request("/github", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        self.assertIn('id="view-protection"', page)
        scripts = re.findall(r'<script src="/ui/([^"?]+)', page)
        self.assertLess(scripts.index("github.js"), scripts.index("protection.js"))
        self.assertLess(scripts.index("protection.js"), scripts.index("shell.js"))
        self.assertEqual(self.request("/ui/protection.js")[0], 200)
        # Review round 1: the snoozed and ignored rows are listed under the view, each with its restore.
        self.assertIn('id="protection-snoozed"', page)
        self.assertLess(scripts.index("snooze.js"), scripts.index("commands.js"))
        github = next(entry for entry in v2.registry.PAGES if entry.section == "GitHub")
        self.assertEqual(github.count, "/api/github/protection")

    def test_open_dependabot_alerts_light_the_github_badge(self):
        """Lead review: Health's Dependencies area lit its badge for a critical Dependabot alert; once the alerts
        moved to GitHub > Dependabot (sd:11202), the GitHub badge must count them, a row per repo as Health did:
        warning for critical, high or a count past the first page, caution for the rest."""
        alerts = {"critical": {"open": 1, "more": False, "severity": {"critical": 1}},
                  "medium": {"open": 2, "more": False, "severity": {"medium": 2}}}
        observed = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # the route judges staleness by the clock
        for name, dependabot in alerts.items():
            upsert_repo(self.connection, f"/checkouts/{name}", remote=f"git@github.com:example/{name}.git")
            body = {"alerts": {"dependabot": dependabot, "secret_scanning": {"visibility": "private"}}}
            self.connection.execute("INSERT INTO repo_protection (repo, observed_at, status, default_branch, body) "
                                    "VALUES (?, ?, 'protected', 'main', ?)", (f"/checkouts/{name}", observed, json.dumps(body)))
        self.connection.execute("UPDATE repo SET managed = 1")
        self.connection.commit()

        def badge():
            status, _, answer = self.request("/api/github/protection", headers={"Cookie": self.cookie})
            self.assertEqual(status, 200, answer)
            found = json.loads(answer)
            loud = [row["id"] for area in found["areas"] for row in area["rows"] if row["state"] in ("warning", "caution")]
            self.assertEqual(loud, [])  # Protection and Security raise nothing here: the badge is the alerts'
            return found["attention"]

        self.assertEqual((badge()["state"], badge()["n"]), ("warning", 1))
        self.connection.execute("DELETE FROM repo_protection WHERE repo = '/checkouts/critical'")
        self.connection.commit()
        self.assertEqual((badge()["state"], badge()["n"]), ("caution", 1))


class TheScript(ScreenCase):
    """protection.js against the stand-in page: it reads when the view shows and draws protection and security rows."""

    def run_page(self, body, answer):
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL
                  + "\nANSWER = " + answer + ";\n" + SNOOZE_JS + PAGE_JS
                  + "\nvar R = {};\nconst show = () => document.dispatchEvent(new CustomEvent('shell:view', { detail: { id: 'protection', first: true } }));\n"
                  + "(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def doc(self):
        return health_screen.part(self.connection, "github", now=NOW, protection=protection_of(ALERTED[:5]))

    def test_the_view_reads_once_shown_and_draws_protection_and_security_rows(self):
        doc = self.doc()
        out = self.run_page("R.before = OUT.gets.length; show(); await flush(); R.prot = ELS['protection'].html;"
                            " R.sec = ELS['security'].html; R.tally = ELS['protection-tally'].html;",
                            f"(path, body) => [200, {json.dumps(doc)}]")
        self.assertEqual((out["R"]["before"], out["gets"]), (0, ["/api/github/protection"]))
        prot, sec = out["R"]["prot"], out["R"]["sec"]
        # One row per repo, a column per check: GAP with its sentence, and an unread repo has no cell.
        self.assertIn('<a href="https://github.com/group/alpha/settings/branches" target="_blank" rel="noopener noreferrer">group/alpha</a>', prot)
        self.assertIn("<b>GAP</b> no approving review is required", prot)
        gamma = re.search(r'<tr data-id="prot:/checkouts/gamma">.*?</tr>', prot, re.S).group(0)
        self.assertNotIn("GAP", gamma)
        self.assertIn("<td>not read</td>", gamma)
        self.assertIn("protected · 1 unprotected · 1 unknown", prot)
        self.assertIn("group/alpha: 1 open secret-scanning alert", sec)
        self.assertIn('href="https://github.com/group/alpha/security/secret-scanning"', sec)
        self.assertIn("group/delta: public, secret scanning off", sec)
        loud = sum(row["state"] in ("warning", "caution") for area in doc["areas"] for row in area["rows"])
        self.assertEqual(out["counts"], {"protection": loud})
        self.assertIn(f"{loud} findings", out["R"]["tally"])

    def test_a_snoozed_or_ignored_row_is_listed_with_its_restore(self):
        """Review round 1: a row the server moved to `snoozed` left the page with no Unignore or Unsnooze."""
        doc = self.doc()
        sec, prot = doc["areas"]
        ignored = dict(sec["rows"].pop(0), until="forever", seen="seen-a")
        alpha = next(r for r in prot["rows"] if r["id"] == "prot:/checkouts/alpha")
        prot["rows"].remove(alpha)
        snoozed = dict(alpha, until="2026-09-07T08:00:00Z", seen="seen-b")
        sec["snoozed"], prot["snoozed"] = [ignored], [snoozed]
        out = self.run_page("show(); await flush(); R.list = ELS['protection-snoozed'].html; R.prot = ELS['protection'].html;"
                            f" R.tally = ELS['protection-tally'].html; const o = C.get('ignored:{ignored['id']}');"
                            " R.kinds = [o && o.type, (C.get('snoozed:prot:/checkouts/alpha') || {}).type];"
                            " await REG.find(c => c.id === 'ignored row.unignore').run(o); await flush();",
                            f"(path, body) => [200, {json.dumps(doc)}]")
        self.assertIn(ignored["what"], out["R"]["list"])
        self.assertIn("ignored until it changes", out["R"]["list"])
        self.assertIn("Snoozed · 2", out["R"]["list"])
        self.assertEqual(out["R"]["kinds"], ["ignored row", "snoozed row"])
        self.assertIn(["/api/snooze", {"page": "health", "row": ignored["id"], "until": None, "seen": "seen-a"}],
                      [p[:2] for p in out["posts"]])
        alpha_row = re.search(r'<tr data-id="prot:/checkouts/alpha">.*?</tr>', out["R"]["prot"], re.S).group(0)
        self.assertIn("snoozed", alpha_row)
        self.assertIn("2 snoozed", out["R"]["tally"])

    def test_each_read_hands_its_attention_to_the_rail_badge(self):
        """Lead review: Refresh from GitHub rereads Protection, and a finding that appears or clears must move the
        GitHub badge, as Health's reread did (health.js attention()); the badge is the read's `attention`."""
        doc = self.doc()
        out = self.run_page("R.seen = []; window.shell.attention = a => R.seen.push(a); show(); await flush();"
                            " await window.githubProtection.again(); await flush();",
                            f"(path, body) => [200, {json.dumps(doc)}]")
        self.assertEqual(out["R"]["seen"], [doc["attention"], doc["attention"]])

    def test_a_reread_before_the_view_shows_still_moves_the_badge(self):
        """Lead review: the badge counts the Dependabot alerts too, so Read again or the end of Refresh from GitHub on
        the Dependabot or Pull requests view must reread it, though Protection was never shown."""
        doc = self.doc()
        out = self.run_page("R.seen = []; window.shell.attention = a => R.seen.push(a);"
                            " await window.githubProtection.again(); await flush();",
                            f"(path, body) => [200, {json.dumps(doc)}]")
        self.assertEqual((out["gets"], out["R"]["seen"]), (["/api/github/protection"], [doc["attention"]]))

    def test_a_failed_read_says_so_and_has_no_count(self):
        out = self.run_page("show(); await flush(); R.prot = ELS['protection'].html;",
                            "(path, body) => [500, { error: 'database is locked' }]")
        self.assertIn("Protection was not read: ", out["R"]["prot"])
        self.assertEqual(out["counts"], {"protection": None})

    def test_an_area_whose_reader_failed_names_why_in_place_of_its_table(self):
        doc = self.doc()
        doc["areas"][0].update(error="the Security reader failed", rows=[])
        out = self.run_page("show(); await flush(); R.sec = ELS['security'].html;", f"(path, body) => [200, {json.dumps(doc)}]")
        self.assertEqual(out["R"]["sec"], '<p class="why"><b>Not read:</b> the Security reader failed</p>')


    def test_a_failed_collector_is_no_count_and_the_tally_names_it(self):
        """sd:11372: both readers failed, and the tally read "nothing wants you" with a count of 0."""
        doc = self.doc()
        for area in doc["areas"]:
            area.update(error="the collector failed", rows=[])
        out = self.run_page("show(); await flush(); R.tally = ELS['protection-tally'].html;",
                            f"(path, body) => [200, {json.dumps(doc)}]")
        self.assertEqual(out["counts"], {"protection": None})
        self.assertNotIn("nothing wants you", out["R"]["tally"])
        self.assertIn("Security and Protection not read", out["R"]["tally"])

if __name__ == "__main__":
    unittest.main()
