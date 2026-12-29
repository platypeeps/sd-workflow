"""Jobs > Facets (sd:16400): what each scheduled job states about itself, from its file to the page.

The reads go through `health_page.schedules`, as `/api/health/jobs` answers them; job-facets.js runs with health.js under
JavaScriptCore, as `test_v2_health` runs a page. Every job here is invented."""

from __future__ import annotations

import json
import pathlib
import re
import tempfile
import unittest
from unittest import mock

import collectors
import test_v2_health as health  # type: ignore[import-not-found]
from sd_dashboard.v2.pages import machines as health_page
from support import NOW, ScreenCase  # type: ignore[import-not-found]

V2 = health.V2
SCRIPT = V2 / "static" / "job-facets.js"

#: One invented job per case the view must tell apart.
JOBS = {
    "tidy": '# Tidies the sample folder.\n# Done when: the folder is empty\n# Review by: 2027-01-31\nJOB_COMMAND="tidy --all"\nJOB_TIMEOUT=10m\n',
    "bare": 'JOB_COMMAND="true"\nJOB_TIMEOUT=0\n',
    "late": '# Late.\n# Done when:\n# Review by: 2026-09-05\nJOB_COMMAND="echo SD_REPORT_ATTENTION: look"\n',
    "today": '# Due.\n# Done when: x\n# Review by: 2026-09-06\nJOB_COMMAND="true"\n',
    "typo": '# Typo.\n# Done when: <b>bold</b>\n# Review by: 2026-02-30\nJOB_COMMAND="true"\nJOB_TIMEOUT="$LIMIT"\n',
    "reader": '# Reads.\nJOB_PROMPT="SECRET-PROMPT\n# Review by: 2030-01-01\n"\nJOB_ALLOWED_TOOLS="Read Bash(secret-rule a:*) Bash(secret-rule (b):*), mcp__mail__list"\n'
              'JOB_MCP_SERVERS="mail notes"\nJOB_MODEL="small"\nJOB_RESULT_OK="^RESULT: ok$"\nJOB_DISALLOWED_TOOLS="Write $SHARED"\n',
    "loose": '# Loose.\nJOB_PROMPT="go"\n',
    "open": '# Open.\nJOB_PROMPT="go, then notify.sh"\nJOB_UNRESTRICTED=1\nJOB_CLAUDE_ARGS="--max-budget-usd 5 --model big"\n',
    "agent": '# Agent.\nJOB_COMMAND="cd /srv && claude --model \'mid\' --allowedTools \'Read Edit(/srv/a b)\' -p \'SECRET-PROMPT\'"\nJOB_RESULT_OK="^RESULT: ok$"\n',
    "both": '# Both.\nJOB_PROMPT="go"\nJOB_COMMAND="true"\n',
    "torn": '# Torn.\nJOB_COMMAND="true\n',
    "gone": None,
}


class TheFacets(health.Collectors, ScreenCase):
    run_doc, run_page, backend = health.TheScript.run_doc, health.TheScript.run_page, health.TheRoutinePanel.backend

    def schedules(self, files=JOBS):
        return health_page.schedules(self.connection, self.backend(files), NOW)

    def marks(self, facet, files=JOBS):
        return {job["name"]: (job["facets"][facet]["state"], job["facets"][facet]["short"], job["facets"][facet]["sub"]) for job in self.schedules(files)["jobs"]}

    def test_the_two_header_lines_are_facets_and_no_part_of_the_jobs_words(self):
        about = {job["name"]: job["about"] for job in self.schedules()["jobs"]}
        self.assertEqual((about["tidy"], about["reader"], about["bare"], about["gone"]), ("Tidies the sample folder.", "Reads.", "", ""))
        self.assertEqual({k: v for k, v in self.marks("result").items() if k in ("tidy", "late", "bare")},
                         {"tidy": ("ok", "the folder is empty", ""), "late": ("gap", "unstated", ""), "bare": ("gap", "unstated", "")})
        term = self.marks("term")
        self.assertEqual(term["tidy"], ("ok", "31 Jan", "2027"))
        self.assertEqual(term["late"], ("caution", "passed", "2026-09-05"))
        self.assertEqual(term["today"], ("ok", "6 Sep", "2026"), "a review is due on its day, and passed the day after")
        self.assertEqual(term["typo"], ("caution", "bad date", ""))
        self.assertEqual(term["reader"], ("gap", "no date", ""), "a date inside the prompt is the prompt's text")

    def test_the_toolbox_leaves_the_header_lines_out_of_a_jobs_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "tidy.job"
            path.write_text(JOBS["tidy"] or "")
            with mock.patch.object(collectors, "SYSTEM", pathlib.Path(tmp)), mock.patch.object(collectors, "run", return_value=""), \
                    mock.patch.object(pathlib.Path, "home", return_value=pathlib.Path(tmp)), mock.patch.object(collectors, "cron_job_files", return_value=[path]):
                self.assertEqual(collectors.collect_toolbox()["jobs"][0]["desc"], "Tidies the sample folder.")

    def test_scope_spend_proof_and_failure_say_what_the_runner_does(self):
        scope, spend, proof, fails = (self.marks(facet) for facet in ("scope", "spend", "proof", "fails"))
        self.assertEqual(scope["tidy"], ("ok", "script", ""))
        self.assertEqual(scope["reader"], ("ok", "3 tools", "2 MCP servers"))
        self.assertEqual(scope["loose"], ("gap", "no limit", "AI prompt"))
        self.assertEqual(scope["open"], ("caution", "all tools", "AI prompt"))
        self.assertEqual(scope["agent"], ("ok", "2 tools", "AI command"))
        self.assertEqual(spend["tidy"], ("ok", "no model", ""))
        self.assertEqual(spend["reader"], ("gap", "no cap", "small"), "no job has a money cap: that is a gap, never a pass")
        self.assertEqual(spend["loose"], ("gap", "no cap", "default"))
        self.assertEqual(spend["open"], ("ok", "$5", "big"))
        self.assertEqual(spend["agent"], ("gap", "no cap", "mid"))
        self.assertEqual(proof["tidy"], ("ok", "exit code", ""))
        self.assertEqual(proof["reader"], ("ok", "RESULT line", ""))
        self.assertEqual(proof["loose"], ("gap", "no proof", ""))
        self.assertEqual(proof["agent"], ("caution", "not checked", ""), "the runner reads JOB_RESULT_OK for a prompt only")
        self.assertEqual(fails["tidy"], ("ok", "10 min", ""))
        self.assertEqual(fails["bare"], ("caution", "no limit", ""))
        self.assertEqual(fails["late"], ("ok", "2 h", "default"))
        self.assertEqual(fails["typo"], ("unknown", "not read", ""))
        self.assertEqual({job["name"]: job["ai"] for job in self.schedules()["jobs"] if job["name"] in ("tidy", "agent", "reader", "gone")},
                         {"tidy": False, "agent": True, "reader": True, "gone": None})

    def test_a_command_job_is_not_credited_with_a_prompt_jobs_limits(self):
        """The runner reads each of these variables for a JOB_PROMPT only (docs/design/jobs.md), so none is a limit or a model here."""
        ignored = ('JOB_CLAUDE_ARGS="--max-budget-usd 5 --allowedTools Read --model big"\nJOB_MODEL="small"\nJOB_ALLOWED_TOOLS="Read Bash(notify.sh:*)"\n'
                   'JOB_DISALLOWED_TOOLS="Write"\nJOB_MCP_SERVERS="mail"\n')
        files = {"agent": f'JOB_COMMAND="claude -p go"\n{ignored}', "own": f'TOOLS="--allowedTools Edit"\nJOB_COMMAND="claude $TOOLS -p go"\n{ignored}',
                 "script": 'JOB_COMMAND="true"\nJOB_CLAUDE_ARGS="claude -p"\n'}
        self.assertEqual(self.marks("scope", files), {"agent": ("gap", "no limit", "AI command"), "own": ("ok", "1 tool", "AI command"), "script": ("ok", "script", "")})
        self.assertEqual(self.marks("spend", files), {"agent": ("gap", "no cap", "default"), "own": ("gap", "no cap", "default"), "script": ("ok", "no model", "")})
        self.assertEqual({sub for _, _, sub in self.marks("speaks", files).values()}, {""})

    def test_tool_settings_the_runner_refuses_are_a_caution_not_a_limit(self):
        """`load_job` refuses the file for either verb, so no run has the tools it names."""
        files = {"pair": 'JOB_PROMPT="go"\nJOB_ALLOWED_TOOLS=Read\nJOB_UNRESTRICTED=1\n', "command": 'JOB_COMMAND="true"\nJOB_ALLOWED_TOOLS=Read\nJOB_UNRESTRICTED=1\n',
                 "word": 'JOB_PROMPT="go"\nJOB_UNRESTRICTED=yes\n'}
        self.assertEqual(self.marks("scope", files), dict.fromkeys(files, ("caution", "refused", "")))
        self.assertIn("The runner refuses this file", self.schedules(files)["jobs"][0]["facets"]["scope"]["text"])

    def test_a_longer_name_is_not_the_notification_it_holds(self):
        files = {name: f'JOB_COMMAND="{command}"\n' for name, command in {
            "line": "echo SD_REPORT_ATTENTION: look", "longer": "echo $MY_SD_REPORT_ATTENTION_OFF", "tool": "sh /srv/notify.sh -b", "end": "sh notify.sh",
            "other": "sh /srv/dont-notify.sh", "copy": "cat notify.sh.bak"}.items()}
        files["denied"] = 'JOB_PROMPT="go"\nJOB_DISALLOWED_TOOLS="Bash(notify.sh:*)"\n'
        self.assertEqual({name: sub for name, (_, _, sub) in self.marks("speaks", files).items()},
                         {"line": "or if it asks", "longer": "", "tool": "can notify", "end": "can notify", "other": "", "copy": "", "denied": ""})

    def test_a_file_not_read_is_unknown_with_its_reason_never_a_gap(self):
        jobs = {job["name"]: job for job in self.schedules()["jobs"]}
        for name, why in (("gone", "no job file gone.job in "), ("torn", "a quote opened on line 2 is never closed"), ("both", "sets both JOB_PROMPT and JOB_COMMAND")):
            with self.subTest(job=name):
                self.assertEqual({facet["state"] for facet in jobs[name]["facets"].values()}, {"unknown"})
                self.assertIn(why, jobs[name]["facets"]["term"]["text"])

    def test_engagement_names_the_report_and_the_phone_push(self):
        """cron-jobs.sh pushes once for a failed run that did not grade its data safe, and files a report for each failure."""
        jobs = {job["name"]: job["facets"]["speaks"] for job in self.schedules()["jobs"]}
        self.assertIn("files a report on Today, and pushes to your phone once unless it says its data is safe", jobs["tidy"]["text"])
        self.assertEqual({name: job["sub"] for name, job in jobs.items() if job["sub"]}, {"late": "or if it asks", "open": "can notify"},
                         "a row differs only where its file names the line or the tool")

    def test_no_prompt_or_tool_rule_reaches_the_page(self):
        text = json.dumps(self.schedules())
        self.assertNotRegex(text, "SECRET-PROMPT|secret-rule|/srv/a b")
        self.assertIn("mail, notes", text)

    def view(self, body, search="", schedules=None):
        """The view on Jobs' document, with the panel shell.js would find and the shell's own filter helpers."""
        doc = {**self.run_doc(), "schedules": schedules or self.schedules()}
        shell = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
        helpers = re.findall(r"^  function fseg\(.*?^  function help\(", shell, re.S | re.M)[0].rsplit("\n", 1)[0].rsplit("  // sd:5733", 1)[0]
        pre = (f"PANELS.push('facets');\n(() => {{ const {{ html, plural }} = window.markup, num = String;\n{helpers}\n"
               "window.shell.list = { ...window.shell.list, fseg, tok: ftok, fbar, count }; window.shell.filter = () => {};\n"
               "window.shell.row = () => new URLSearchParams(location.search).get('row'); })();\n"
               + SCRIPT.read_text(encoding="utf-8")
               + "\nconst press = (host, f, v) => ELS[host].listeners.click[0]({ currentTarget: null, target: { closest: s => s === '[data-f]' ? { dataset: { f, v } } : null } });\n"
               "const names = () => [...ELS['facets-rows'].html.matchAll(/data-id=\"facets:([^\"]+)\"/g)].map(m => m[1]);\n")
        return self.run_page(body, doc, view="facets", page="jobs", pre=pre, search=search)["R"]

    def test_the_matrix_draws_a_row_per_job_and_says_each_gap_in_words(self):
        R = self.view("R.names = names(); R.rows = ELS['facets-rows'].html; R.count = ELS['facets-count'].html;")
        self.assertEqual(sorted(R["names"]), sorted(JOBS))
        self.assertEqual(R["count"], "12 jobs")
        row = {name: re.findall(rf'<tr data-id="facets:{name}".*?</tr>', R["rows"], re.S)[0] for name in JOBS}
        self.assertIn('<b>tidy</b><span class="sub">Tidies the sample folder.</span>', row["tidy"])
        self.assertIn('data-facet="result" data-label="Key result"><span class="has">the folder is empty</span>', row["tidy"], "the overview shows the result itself")
        self.assertIn('<td class="gap" data-facet="term" data-label="Term" data-sort-value=""><span class="hole">no date</span></td>', row["bare"])
        self.assertIn('<span class="hole">no owner text</span>', row["bare"])
        self.assertIn('<span class="g-caution" aria-hidden="true">▲</span> passed</span><span class="sub">2026-09-05</span>', row["late"])
        self.assertIn('<span class="g-unknown" aria-hidden="true">▨</span> not read', row["gone"])
        self.assertEqual({name: len(re.findall("<td ", html)) for name, html in row.items()}, dict.fromkeys(JOBS, 10))

    def test_a_facets_line_counts_the_jobs_that_state_it_and_lists_the_others(self):
        R = self.view("""R.strip = ELS['facet-strip'].html; press('facet-strip', 'facet', 'term'); R.term = names(); R.url = OUT.url; R.tok = ELS['filters-facets'].html;
press('filters-facets', 'show', 'look'); R.look = names(); press('filters-facets', 'kind', 'ai'); R.none = [names(), ELS['facets-rows'].html, ELS.details.html];
press('filters-facets', 'show', 'gap'); R.ai = names(); press('facet-strip', 'facet', 'term'); R.off = names();""")
        line = re.findall(r'data-v="term".*?</button>', R["strip"], re.S)[0]
        self.assertIn('<span class="n">2 of 12<span class="sr"> state it</span></span><span class="open">10 open</span>', line)
        self.assertEqual(sorted(R["term"]), sorted(set(JOBS) - {"tidy", "today"}))
        self.assertIn("Term open", R["tok"])
        self.assertEqual(sorted(R["look"]), ["both", "gone", "late", "torn", "typo"])
        self.assertEqual(sorted(R["ai"]), ["agent", "loose", "open", "reader"])
        self.assertEqual(sorted(R["off"]), ["agent", "loose", "open", "reader"])

    def test_a_filter_that_matches_nothing_says_so_and_empties_details(self):
        R = self.view("press('filters-facets', 'kind', 'ai'); press('filters-facets', 'show', 'gap'); press('facet-strip', 'facet', 'cadence'); R.rows = ELS['facets-rows'].html; R.details = ELS.details.html;")
        self.assertIn("No job matches.", R["rows"])
        self.assertIn("Select a job to see its facets.", R["details"])

    #: What Details show, and a second read of the jobs that `change` edits.
    AGAIN = """const head = () => (ELS.details.html.match(/<h2>([^<]*)/) || [])[1] || ELS.details.html;
const again = async change => { change(DOC.schedules.jobs); await window.PAGE_AGAIN.run(); await flush(); };
const mend = name => jobs => { for (const f of Object.values(jobs.find(j => j.name === name).facets)) f.state = 'ok'; };
"""

    def test_a_refresh_that_takes_the_selected_job_out_of_the_list_moves_or_clears_details(self):
        two = {name: JOBS[name] for name in ("late", "typo")}
        R = self.view(self.AGAIN + """R.before = [names(), head()]; await again(mend('late')); R.moved = [names(), head()];
await again(mend('typo')); R.cleared = [names(), head()];""", search="?facet=term&show=look&row=facets:late", schedules=self.schedules(two))
        self.assertEqual([sorted(R["before"][0]), R["before"][1]], [["late", "typo"], "late"])
        self.assertEqual(R["moved"], [["typo"], "typo"])
        self.assertEqual(R["cleared"][0], [])
        self.assertIn("Select a job to see its facets.", R["cleared"][1])

    def test_the_first_read_does_not_select_a_job_the_filter_hides(self):
        R = self.view(self.AGAIN + "R.names = names(); R.head = head();", search="?facet=term&show=look&row=facets:tidy")
        self.assertNotIn("tidy", R["names"])
        self.assertEqual(R["head"], R["names"][0])

    def test_the_text_filter_stays_in_the_address(self):
        R = self.view("R.names = names(); press('filters-facets', 'kind', 'script'); R.url = OUT.url; press('filters-facets', 'q', ''); R.off = OUT.url;", search="?q=Tidies")
        self.assertEqual(R["names"], ["tidy"], "a link's text filters the first read")
        self.assertEqual((R["url"], R["off"]), ("kind,script,q,tidies", "kind,script"))

    def test_no_installed_job_is_a_read_that_found_none(self):
        R = self.view("R.lamps = ELS['annunciator-facets'].html; R.states = OUT.states;", schedules=self.schedules({}))
        self.assertNotIn("not read", R["lamps"])
        self.assertIn("none installed", R["lamps"])
        self.assertIn("No scheduled job is installed", json.dumps(R["states"]))

    def test_jobs_that_are_no_list_are_an_error_the_page_names(self):
        R = self.view("R.states = OUT.states; R.lamps = ELS['annunciator-facets'].html;", schedules={"jobs": {"tidy": 1}})
        self.assertIn("The jobs were not read: the answer held no jobs.", json.dumps(R["states"]))
        self.assertIn("not read", R["lamps"])

    def test_a_link_opens_the_view_filtered(self):
        R = self.view("R.names = names();", search="?kind=ai&show=look")
        self.assertEqual(sorted(R["names"]), ["agent", "open"])

    def test_a_row_opens_every_facet_with_links_to_its_schedule_and_reports(self):
        R = self.view("""ELS['facets-rows'].listeners.click[0]({ target: { closest: () => ({ dataset: { id: 'facets:typo' } }) } }); R.details = ELS.details.html;""")
        details = R["details"]
        self.assertEqual(re.findall(r"<dt[^>]*>([^<]+)</dt>", details),
                         ["Responsibility", "Scope", "Cadence", "Key result", "Engagement", "Term", "Status", "Failure", "Spend", "Proof"])
        self.assertIn('href="/jobs?row=cron:typo#view=jobs"', details)
        self.assertIn('href="/jobs?job=typo#view=reports"', details)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", details)
        self.assertIn("“# Review by: 2026-02-30” is not a date", details)

    def test_a_job_launchd_has_not_loaded_is_not_called_installed(self):
        found = self.schedules()
        for job in found["jobs"]:
            job["state"] = "unloaded" if job["name"] == "tidy" else "idle"
        R = self.view("""const pick = id => { ELS['facets-rows'].listeners.click[0]({ target: { closest: () => ({ dataset: { id } }) } }); return ELS.details.html; };
R.off = pick('facets:tidy'); R.on = pick('facets:bare');""", schedules=found)
        self.assertIn("Installed, idle.", R["on"])
        self.assertIn("</span> unloaded</span>", R["off"])
        self.assertNotIn("Installed", R["off"])

    def test_term_and_fails_sort_as_a_date_and_a_time(self):
        """The shell sorts a cell by data-sort-value, else by its words, where 2 Apr comes before 8 Mar and 10 min before 2 h."""
        R = self.view("R.rows = ELS['facets-rows'].html;")
        keys = {name: dict(re.findall(r'data-facet="(term|fails)"[^>]* data-sort-value="([^"]*)"', re.findall(rf'<tr data-id="facets:{name}".*?</tr>', R["rows"], re.S)[0])) for name in JOBS}
        self.assertEqual(keys["tidy"], {"term": "2027-01-31", "fails": "600"})
        self.assertEqual(keys["late"], {"term": "2026-09-05", "fails": "7200"})
        self.assertEqual(keys["typo"], {"term": "", "fails": ""}, "what is not read sorts last")
        self.assertGreater(int(keys["bare"]["fails"]), 10 ** 6, "no limit is the longest")

    def test_a_path_in_a_jobs_words_breaks_at_its_separators(self):
        R = self.view("R.rows = ELS['facets-rows'].html;", schedules=self.schedules({"path": '# Reads samples/long_name.md.\nJOB_COMMAND="true"\n'}))
        self.assertIn('<span class="sub">Reads samples/<wbr>long_<wbr>name.<wbr>md.</span>', R["rows"])

    def test_a_long_responsibility_folds_and_a_short_one_does_not(self):
        long = "Moves the sample files. " * 20
        R = self.view("""const pick = id => { ELS['facets-rows'].listeners.click[0]({ target: { closest: () => ({ dataset: { id } }) } }); return ELS.details.html; };
R.long = pick('facets:wordy'); R.short = pick('facets:tidy');""", schedules=self.schedules({"wordy": f'# {long}\nJOB_COMMAND="true"\n', "tidy": JOBS["tidy"]}))
        self.assertIn(f'<details class="whole"><summary><span class="words">{long.strip()}</span>', R["long"], "Show all holds every word")
        self.assertNotIn("<details", R["short"])

    def test_jobs_that_were_not_read_say_why_and_draw_no_row(self):
        R = self.view("R.names = names(); R.states = OUT.states; R.lamps = ELS['annunciator-facets'].html;",
                      schedules={"jobs": None, "error": "launchctl refused", "days": [], "cadence": None, "cadence_error": ""})
        self.assertEqual(R["names"], [])
        self.assertIn("The jobs were not read: launchctl refused", json.dumps(R["states"]))
        self.assertIn('data-state="unknown"', R["lamps"])


if __name__ == "__main__":
    unittest.main()
