"""Jobs > Facets (sd:16400): what each scheduled job states about itself, from its file to the page.

The reads go through `fleet_routes.schedules`, as `/api/health/jobs` answers them; job-facets.js runs with health.js under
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
from sd_dashboard.v2 import fleet_routes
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
    "reader": '# Reads.\nJOB_PROMPT="SECRET-PROMPT\n# Review by: 2030-01-01\n"\nJOB_ALLOWED_TOOLS="Read Bash(secret-rule a:*) Bash(secret-rule (b):*), mcp__mail__list mcp__notes"\n'
              'JOB_MCP_SERVERS="mail notes"\nJOB_MODEL="small"\nJOB_RESULT_OK="^RESULT: ok$"\nJOB_DISALLOWED_TOOLS="Write $SHARED"\n',
    "loose": '# Loose.\nJOB_PROMPT="go"\n',
    "open": '# Open.\nJOB_PROMPT="go, then notify.sh"\nJOB_UNRESTRICTED=1\nJOB_CLAUDE_ARGS="--max-budget-usd 5 --model big"\n',
    "agent": '# Agent.\nJOB_COMMAND="claude --model \'mid\' --allowedTools \'Read Edit(/srv/a b)\' -p \'SECRET-PROMPT\'"\nJOB_RESULT_OK="^RESULT: ok$"\n',
    "both": '# Both.\nJOB_PROMPT="go"\nJOB_COMMAND="true"\n',
    "torn": '# Torn.\nJOB_COMMAND="true\n',
    "gone": None,
}


class TheFacets(health.Collectors, ScreenCase):
    run_doc, run_page, backend = health.TheScript.run_doc, health.TheScript.run_page, health.TheRoutinePanel.backend

    def schedules(self, files=JOBS, scheduled=True):
        """`files` as the page reads them, each with the JOB_SCHEDULE the runner asks for."""
        files = {name: f'JOB_SCHEDULE="0 7 * * *"\n{text}' if text and scheduled else text for name, text in files.items()}
        return fleet_routes.schedules(self.connection, self.backend(files), NOW)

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
        self.assertEqual(scope["reader"], ("ok", "4 tools", "2 MCP servers"))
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

    def test_each_setting_the_runner_refuses_is_refused_with_its_reason(self):
        """`load_job` in cron-jobs.sh refuses each of these for either verb, and `mcp_servers.py` the last three for a prompt."""
        prompt, command = 'JOB_PROMPT="go"\n', 'JOB_COMMAND="true"\n'
        for why, settings in {
            "it sets both JOB_ALLOWED_TOOLS and JOB_UNRESTRICTED": ["JOB_ALLOWED_TOOLS=Read\nJOB_UNRESTRICTED=1"],
            "a parenthesis or a quote with no partner": ["JOB_ALLOWED_TOOLS='Read Bash(ls'", "JOB_ALLOWED_TOOLS='Read)'", "JOB_ALLOWED_TOOLS='Bash(a \"b)'"],
            "names Skill": ['JOB_ALLOWED_TOOLS="Read Skill"', 'JOB_ALLOWED_TOOLS="Read,Skill(sample)"', 'MORE=Skill\nJOB_ALLOWED_TOOLS="Read $MORE"'],
            "JOB_UNRESTRICTED may only be 1": ["JOB_UNRESTRICTED=yes", "JOB_UNRESTRICTED=0"],
            "CRON_JOBS_TIMEOUT_GRACE is not": ["CRON_JOBS_TIMEOUT_GRACE=3601", "CRON_JOBS_TIMEOUT_GRACE=30s"],
            "JOB_TIMEOUT is not": ["JOB_TIMEOUT=soon", "JOB_TIMEOUT=1d", "JOB_TIMEOUT=1234567890", "JOB_TIMEOUT=m"],
            "JOB_CLAUDE_ARGS holds one of": ['JOB_CLAUDE_ARGS="--model a; b"', "JOB_CLAUDE_ARGS='#x'", "JOB_CLAUDE_ARGS='--x (a)'"],
            "JOB_CLAUDE_ARGS has a quote": ["JOB_CLAUDE_ARGS='--model \"a'"],
        }.items():
            for setting in settings:
                for verb in (prompt, command):
                    with self.subTest(setting=setting, verb=verb):
                        scope = self.schedules({"job": f"{verb}{setting}\n"})["jobs"][0]["facets"]["scope"]
                        self.assertEqual((scope["state"], scope["short"]), ("caution", "refused"))
                        self.assertIn(why, scope["text"])
        for servers in ("JOB_MCP_SERVERS=mail", 'JOB_ALLOWED_TOOLS="Read mcp__mailbox__list"\nJOB_MCP_SERVERS=mail', 'JOB_ALLOWED_TOOLS=mcp__a.b\nJOB_MCP_SERVERS=a.b'):
            self.assertEqual(self.marks("scope", {"job": f"{prompt}{servers}\n"})["job"][1], "refused")
        self.assertIn("it sets no JOB_SCHEDULE", self.schedules({"job": prompt}, scheduled=False)["jobs"][0]["facets"]["scope"]["text"])

    def test_settings_the_runner_takes_are_not_refused(self):
        for setting in ("JOB_ALLOWED_TOOLS='Read Bash(a \"(\" b:*) SkillMap'", "JOB_TIMEOUT=0000000090s", "CRON_JOBS_TIMEOUT_GRACE=3600", "CRON_JOBS_TIMEOUT_GRACE=",
                        "JOB_CLAUDE_ARGS='--model \"a b\"'", "JOB_CLAUDE_ARGS=' '", 'JOB_TIMEOUT="$LIMIT"', 'JOB_CLAUDE_ARGS="--add-dir $HOME/in"'):
            with self.subTest(setting=setting):
                self.assertNotEqual(self.marks("scope", {"job": f'JOB_PROMPT="go"\n{setting}\n'})["job"][1], "refused")

    def test_a_flag_counts_only_as_a_word_of_the_agents_own_command(self):
        """A prompt and an unused variable are no limit."""
        gaps = ("no limit", "no cap", "not known")
        for command, want in {
            "claude -p 'Explain --max-budget-usd 5 and --allowedTools Read; grep RESULT: in the docs'": gaps,
            "claude -p go -- --max-budget-usd 5": gaps,
            "claude -p go --allowedTools 'Read Edit(/a b)' Bash --max-budget-usd=5": ("3 tools", "$5", "not known"),
            "claude --max-budget-usd 5 --allowed-tools=Read -p go": ("1 tool", "$5", "not known"),
            "claude -p go --tools Read,Grep": ("2 tools", "no cap", "not known"),
            "claude --max-budget-usd 5 --max-budget-usd 7 -p go": ("no limit", "$7", "not known"),
            "X=1 /opt/claude -p go --permission-mode auto": ("mode auto", "no cap", "not known"),
            "claude -p 'Say --dangerously-skip-permissions' --allow-dangerously-skip-permissions": gaps,
            "claude -p go --dangerously-skip-permissions --allowedTools Read": ("all tools", "no cap", "not known"),
            'claude -p \\"\\$PROMPT\\" --max-budget-usd 5': ("no limit", "$5", "not known"),
            "gemini --prompt=go": ("not read", "not read", "not known"),
            "claude --print=go": gaps,
            "claude -p go --tools ''": ("not read", "no cap", "not known"),
        }.items():
            with self.subTest(command=command):
                facets = self.schedules({"job": f'OLD_ARGS="--max-budget-usd 5 --allowedTools Read"\nJOB_COMMAND="{command}"\n'})["jobs"][0]["facets"]
                self.assertEqual(tuple(facets[name]["short"] for name in ("scope", "spend", "proof")), want)

    def test_a_file_with_other_shell_states_its_comments_and_nothing_else(self):
        """sd:16539: such a line may change each setting, so none is guessed, and what the comments lack is no gap."""
        for line in ("OUT=$(claude -p go)", "OUT=`date`", "case x in\ny) JOB_TIMEOUT=5m ;;\nesac", "JOB_TIMEOUT=5m; JOB_MODEL=big", "if x; then\nJOB_COMMAND=false\nfi", 'JOB_ALLOWED_TOOLS+=" Bash"', ". ./more.sh",
                     "[ -d /x ] || JOB_COMMAND='exit 1'", "cat <<EOF\nJOB_MODEL=SECRET-PROMPT\nEOF", 'JOB_MODEL="never closed'):
            for verb in ("JOB_COMMAND=true", "JOB_PROMPT=go\nJOB_ALLOWED_TOOLS=Read\nJOB_CLAUDE_ARGS='--max-budget-usd 5'\nJOB_RESULT_OK=ok"):
                with self.subTest(line=line, verb=verb):
                    job = self.schedules({"job": f"# Mine.\n# Done when: x\nJOB_TIMEOUT=60\n{verb}\n{line}\n"})["jobs"][0]
                    self.assertEqual((job["about"], job["ai"]), ("Mine.", None))
                    self.assertEqual({name: facet["short"] for name, facet in job["facets"].items()},
                                     {"owns": "stated", "result": "x", "speaks": "on failure", **dict.fromkeys(("scope", "term", "fails", "spend", "proof"), "not read")})
                    self.assertRegex(job["facets"]["scope"]["text"], r"^Not read: line \d+ of its file is more than a comment or a plain setting\.$")
                    self.assertIn("What else the job says was not read.", job["facets"]["speaks"]["text"])
                    self.assertNotIn("SECRET-PROMPT", json.dumps(job))

    def test_a_command_that_is_no_plain_command_is_not_read(self):
        """sd:16539: a list, a substitution, a pipe or a program that only a run knows; the settings beside it stand."""
        for command in ("a; b", "a && b", "a || { rc=$?; exit $rc; }", "a | b", "x.sh $(date +%u)", "claude -p `cat x`", 'claude -p "$(cat x)" --max-budget-usd 5', "case x in y) a ;; esac", "if a; then b; fi", "a >b",
                        "claude -p go; echo ok", "claude -p go # --max-budget-usd 5", "claude $ARGS -p go", 'claude -p "go', "a\nb",
                        '"$AGENT" -p go', "$RUN", '"${CLAUDE:-claude}" -p go', 'sh -c "claude -p go"', 'bash -lc "x"', 'eval "claude -p go"', "timeout 60 claude -p go", "env A=1 claude -p go", "exec claude -p go", "xargs claude -p",
                        "sudo claude -p go", "! claude -p go", "caffeinate -s claude -p go", 'env -iS "claude -p go"', ". ./x.sh", 'claude "$FLAG" go', "echo SD_REPORT_ATTENTION: a; b", "a || notify.sh"):
            with self.subTest(command=command):
                job = self.schedules({"job": f"JOB_TIMEOUT=60\nJOB_COMMAND='{command}'\n"})["jobs"][0]
                self.assertEqual((job["ai"], *(job["facets"][name]["short"] for name in ("scope", "spend", "proof", "fails"))), (None, "not read", "not read", "not read", "60 s"))
                self.assertEqual(job["facets"]["speaks"]["sub"], "")
                self.assertIn("What else the job says was not read.", job["facets"]["speaks"]["text"])

    def test_a_prefix_never_makes_a_hidden_agent_a_script(self):
        """A word of the shell, an appended or indexed setting, or a program that runs its words may stand before the agent."""
        for prefix in ("!", "builtin", "coproc", "sudo", "sudo -u x", "doas", "setsid", "stdbuf -oL", "flock /x", "ionice", "arch -arm64", "A+=1", "A[0]=1", "A=1 B+=2", "A=1 !", "! time"):
            for agent in ('"$AGENT" -p go', 'sh -c "claude -p go"', 'eval "claude -p go"'):
                with self.subTest(prefix=prefix, agent=agent):
                    job = self.schedules({"job": f"JOB_COMMAND='{prefix} {agent}'\n"})["jobs"][0]
                    self.assertEqual((job["ai"], *(job["facets"][name]["short"] for name in ("scope", "spend", "proof"))), (None, "not read", "not read", "not read"))
        self.assertEqual(self.marks("scope", {"job": "JOB_COMMAND='A+=1 B[0]=2 claude -p go --tools Read'\n"})["job"], ("ok", "1 tool", "AI command"))

    def test_a_plain_command_that_runs_no_agent_is_a_script(self):
        for command in ("claude update", 'sh "$HOME/x.sh"', 'python3 "$HOME/x.py" "$ARG"', '"${SD_ROOT:-$HOME/sd}/bin/sd" builds dispatch', 'A="$B" sh x.sh', 'sh "$ROOT/a.sh" -p', 'find "$HOME/.codex/x" -name "*.sh" -delete'):
            with self.subTest(command=command):
                job = self.schedules({"job": f"JOB_COMMAND='{command}'\n"})["jobs"][0]
                self.assertEqual((job["ai"], *(job["facets"][name]["short"] for name in ("scope", "spend", "proof"))), (False, "script", "no model", "exit code"))

    def test_a_value_the_file_does_not_hold_is_not_read_never_a_limit_or_a_gap(self):
        for command, want in {
            'claude "$LIMIT" -p go': ("not read", "not read"), 'claude -p go --max-budget-usd "$CAP"': ("no limit", "not read"),
            'claude -p go --allowedTools "$TOOLS" --max-budget-usd 5': ("not read", "$5"), "codex exec go": ("not read", "not read"),
        }.items():
            with self.subTest(command=command):
                facets = self.schedules({"job": f"JOB_COMMAND='{command}'\n"})["jobs"][0]["facets"]
                self.assertEqual((facets["scope"]["short"], facets["spend"]["short"], facets["proof"]["short"]), (*want, "not known"))
        self.assertEqual([self.marks("scope", {"job": f'JOB_PROMPT="go"\n{line}\n'})["job"][1] for line in
                          ('JOB_ALLOWED_TOOLS="$TOOLS"', 'JOB_ALLOWED_TOOLS=Read\nJOB_CLAUDE_ARGS="$ARGS"', 'JOB_ALLOWED_TOOLS=Read\nJOB_CLAUDE_ARGS="--allowedTools Bash"', 'JOB_UNRESTRICTED="$FREE"',
                           'JOB_ALLOWED_TOOLS=Read\nJOB_CLAUDE_ARGS="--dangerously-skip-permissions"', 'JOB_CLAUDE_ARGS="--model big\n--dangerously-skip-permissions"')], ["not read"] * 4 + ["all tools"] * 2)

    def test_a_variable_the_command_uses_counts(self):
        used = 'BASE="--allowedTools Read"\nARGS="$BASE --max-budget-usd 5"\nJOB_COMMAND="claude ${ARGS} -p go"\n'
        self.assertEqual((self.marks("scope", {"used": used})["used"], self.marks("spend", {"used": used})["used"]), (("ok", "1 tool", "AI command"), ("ok", "$5", "default")))

    def test_a_file_cut_short_is_not_read(self):
        long = "# " + "x" * fleet_routes.JOB_FILE_BYTES + '\nJOB_COMMAND="true"\n'
        jobs = self.schedules({"long": long})["jobs"]
        self.assertEqual({facet["state"] for facet in jobs[0]["facets"].values()}, {"unknown"})
        self.assertIn("is larger than 64 KiB", jobs[0]["facets"]["scope"]["text"])

    def test_a_result_the_file_does_not_settle_proves_nothing(self):
        for wanted in ("$X", "${X:-ok}", "$@", "$?", "^$1"):
            self.assertEqual(self.marks("proof", {"job": f'JOB_PROMPT=go\nJOB_RESULT_OK="{wanted}"\n'})["job"][:2], ("unknown", "not known"), wanted)
        self.assertEqual(self.marks("proof", {"job": "JOB_PROMPT=go\nJOB_RESULT_OK='^RESULT: (ok$|done$)'\n"})["job"][0], "ok")

    def test_the_permission_flags_of_a_prompt_with_no_tool_list_count(self):
        """The runner adds --dangerously-skip-permissions to such a run, so another flag's effect is not known."""
        lines = {'JOB_CLAUDE_ARGS="--dangerously-skip-permissions"': ("caution", "all tools"), 'JOB_CLAUDE_ARGS="--permission-mode bypassPermissions"': ("caution", "all tools"),
                 'JOB_CLAUDE_ARGS="--permission-mode plan"': ("unknown", "not read"), 'JOB_CLAUDE_ARGS="--allowedTools Read"': ("unknown", "not read"),
                 "JOB_CLAUDE_ARGS=\"--tools ''\"": ("unknown", "not read"), 'JOB_UNRESTRICTED=1\nJOB_CLAUDE_ARGS="--tools Read"': ("unknown", "not read"),
                 'JOB_CLAUDE_ARGS="--model big"': ("gap", "no limit"), "JOB_ALLOWED_TOOLS=Read\nunset JOB_ALLOWED_TOOLS": ("gap", "no limit")}
        for line, want in lines.items():
            with self.subTest(line=line):
                self.assertEqual(self.marks("scope", {"job": f"JOB_PROMPT=go\n{line}\n"})["job"][:2], want)

    def test_a_notification_counts_only_where_the_job_says_or_runs_it(self):
        for command, want in {
            "echo SD_REPORT_ATTENTION: look": "or if it asks", "printf '%s' 'SD_REPORT_ATTENTION: a'": "or if it asks", 'claude -p "print SD_REPORT_ATTENTION: a"': "or if it asks",
            "sh /srv/notify.sh -b": "can notify", "A=1 /srv/notify.sh": "can notify", '"$ROOT/notify.sh"': "can notify", 'claude -p "run notify.sh"': "can notify",
            "cat /x/SD_REPORT_ATTENTION.md": "", "sh /x/SD_REPORT_ATTENTION": "", "grep -q SD_REPORT_ATTENTION: log": "", "cat notify.sh": "", "echo notify.sh": "", '"$ROOT/tidy.sh" notify.sh': "",
        }.items():
            with self.subTest(command=command):
                self.assertEqual(self.marks("speaks", {"job": f"JOB_COMMAND='{command}'\n" if "'" not in command else f'JOB_COMMAND="{command}"\n'})["job"][2], want)

    def test_a_longer_name_is_not_the_notification_it_holds(self):
        files = {name: f'JOB_COMMAND="{command}"\n' for name, command in {
            "line": "echo SD_REPORT_ATTENTION: look", "longer": "echo MY_SD_REPORT_ATTENTION_OFF", "tool": "sh /srv/notify.sh -b", "end": "sh notify.sh",
            "other": "sh /srv/dont-notify.sh", "copy": "cat notify.sh.bak"}.items()}
        files["denied"] = 'JOB_PROMPT="go"\nJOB_DISALLOWED_TOOLS="Bash(notify.sh:*)"\n'
        self.assertEqual({name: sub for name, (_, _, sub) in self.marks("speaks", files).items()},
                         {"line": "or if it asks", "longer": "", "tool": "can notify", "end": "can notify", "other": "", "copy": "", "denied": ""})

    def test_a_file_not_read_is_unknown_with_its_reason_never_a_gap(self):
        jobs = {job["name"]: job for job in self.schedules()["jobs"]}
        for name, why in (("gone", "no job file gone.job in "), ("both", "sets both JOB_PROMPT and JOB_COMMAND")):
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

    def view(self, body, search="", schedules=None, opens="facets", before=""):
        """The view on Jobs' document, with the panel shell.js would find and the shell's own filter helpers."""
        doc = {**self.run_doc(), "schedules": schedules or self.schedules()}
        shell = (V2 / "static" / "shell.js").read_text(encoding="utf-8")
        helpers = re.findall(r"^  function fseg\(.*?^  function help\(", shell, re.S | re.M)[0].rsplit("\n", 1)[0].rsplit("  // sd:5733", 1)[0]
        pre = (f"{before}PANELS.push('facets');\n(() => {{ const {{ html, plural }} = window.markup, num = String;\n{helpers}\n"
               "window.shell.list = { ...window.shell.list, fseg, tok: ftok, fbar, count }; \n"
               # shell.js's bar: one text per view, put back on shell:view and told by shell:filter; ?q= is the first view's.
               "const SQ = {}; let text = '', on = null, said = null;\n"
               "const set = v => { on = window.shell.view.current(); text = SQ[on] = v; const q = v.trim(), now = `${on}\\n${q}`; if (now === said) return; said = now;\n"
               "  document.dispatchEvent(new CustomEvent('shell:filter', { detail: { q, view: on } })); };\n"
               "window.shell.filter = (...a) => { if (a.length) set(String(a[0])); return text.trim(); };\n"
               "document.addEventListener('DOMContentLoaded', () => set(new URLSearchParams(location.search).get('q') || ''));\n"
               "document.addEventListener('shell:view', e => { if (e.detail.id !== on) set(SQ[e.detail.id] || ''); });\n"
               "window.shell.row = () => new URLSearchParams(location.search).get('row'); })();\n"
               + SCRIPT.read_text(encoding="utf-8")
               + "\nconst press = (host, f, v) => ELS[host].listeners.click[0]({ currentTarget: null, target: { closest: s => s === '[data-f]' ? { dataset: { f, v } } : null } });\n"
               "const names = () => [...ELS['facets-rows'].html.matchAll(/data-id=\"facets:([^\"]+)\"/g)].map(m => m[1]);\n")
        return self.run_page(body, doc, view=opens, page="jobs", pre=pre, search=search)["R"]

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

    def test_coming_back_to_the_view_reads_the_jobs_again(self):
        """A retry on Schedules changes a job while Facets is hidden."""
        R = self.view(self.AGAIN + """R.before = names().includes('late'); shell.view.show('jobs'); mend('late')(DOC.schedules.jobs);
shell.view.show('facets'); await flush(); R.after = names().includes('late');""", search="?facet=term&show=look")
        self.assertEqual((R["before"], R["after"]), (True, False))

    def test_times_count_from_this_views_own_reading(self):
        """Reports and Schedules set the page's clock to their readings, which may be older."""
        R = self.view(self.AGAIN + """const at = () => document.body.dataset.observed; R.read = at() === DOC.read && !!DOC.read;
shell.view.show('jobs'); document.body.dataset.observed = '2020-01-01T00:00:00Z'; shell.view.show('facets'); R.back = at() === DOC.read;
await flush(); STATUS = 500; await window.PAGE_AGAIN.run(); await flush(); R.failed = at() === undefined;""")
        self.assertEqual((R["read"], R["back"], R["failed"]), (True, True, True))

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

    def test_the_rail_counts_the_jobs_only_after_a_read_that_succeeded(self):
        count = "[OUT.counts.facets === undefined ? 'left to the shell' : OUT.counts.facets]"
        R = self.view(f"R.read = {count}; press('filters-facets', 'kind', 'ai'); R.ai = {count}; STATUS = 500; await window.PAGE_AGAIN.run(); await flush(); R.failed = {count};")
        self.assertEqual((R["read"], R["ai"], R["failed"]), ([12], [4], [None]))
        self.assertEqual(self.view(f"R.closed = {count};", opens="jobs")["closed"], [None])
        self.assertEqual(self.view(f"R.unread = {count};", schedules={"jobs": None, "error": "x"})["unread"], [None])

    def test_jobs_that_are_no_list_are_an_error_the_page_names(self):
        R = self.view("R.states = OUT.states; R.lamps = ELS['annunciator-facets'].html;", schedules={"jobs": {"tidy": 1}})
        self.assertIn("The jobs were not read: the answer held no jobs.", json.dumps(R["states"]))
        self.assertIn("not read", R["lamps"])

    def test_one_bad_entry_leaves_the_other_rows(self):
        """sd:16444: an answer with a job that lacks a facet, or is no job, stopped the view in its loading state."""
        whole = self.schedules({"tidy": JOBS["tidy"], "loose": JOBS["loose"]})
        good = next(job for job in whole["jobs"] if job["name"] == "tidy")
        some = {name: facet for name, facet in good["facets"].items() if name != "term"}
        bad = [{**good, "name": "part", "facets": {**some, "spend": None, "scope": {"state": "ok"}, "fails": {**good["facets"]["fails"], "state": "constructor"}}}, {**good, "name": "none", "facets": None, "ai": 1, "about": 3},
               {"name": "bare"}, {**good, "name": "plan", "schedule": [None], "last_run": 7}, {**good, "name": 5}, None, "tidy", {}]
        R = self.view("""R.names = names(); R.rows = ELS['facets-rows'].html; R.states = OUT.states; R.count = ELS['facets-count'].html;
ELS['facets-rows'].listeners.click[0]({ target: { closest: () => ({ dataset: { id: 'facets:bare' } }) } }); R.details = ELS.details.html;""", schedules={**whole, "jobs": [*bad, *whole["jobs"]]})
        self.assertEqual(sorted(R["names"]), ["bare", "loose", "none", "part", "plan", "tidy"])
        row = {name: re.findall(rf'<tr data-id="facets:{name}".*?</tr>', R["rows"], re.S)[0] for name in R["names"]}
        self.assertEqual({name: re.findall(r'<td class="unknown" data-facet="(\w+)"', html) for name, html in row.items() if name in ("part", "plan", "tidy")},
                         {"part": ["scope", "term", "fails", "spend"], "plan": ["cadence"], "tidy": []})
        self.assertIn('data-facet="term" data-label="Term" data-sort-value=""><span class="look">', row["part"])
        self.assertIn("Not read: the answer does not hold it.", R["details"])
        self.assertEqual([R["states"][-1]["kind"], R["states"][-1]["text"]], ["partial", "4 entries of the answer are no job this page can read. The other jobs are below."])

    def test_an_answer_with_no_readable_job_is_an_error_not_an_empty_list(self):
        R = self.view("R.states = OUT.states; R.lamps = ELS['annunciator-facets'].html; R.count = [OUT.counts.facets];", schedules={"jobs": [None, {}]})
        self.assertEqual((R["states"][-1]["kind"], R["states"][-1]["text"]), ("error", "The jobs were not read: the answer held no job this page can read. Reload retries it."))
        self.assertIn("not read", R["lamps"])
        self.assertEqual(R["count"], [None])

    def test_a_link_that_names_a_facets_filter_opens_facets(self):
        now, first = "R.view = shell.view.current();", "PANELS.push('reports'); window.PAGE_VIEWS = [{ id: 'reports', label: 'Reports' }];\n"
        for search in ("?kind=ai", "?show=look", "?facet=term"):
            R = self.view(now + "R.names = names().length;", search=search, opens="", before=first)
            self.assertEqual(R["view"], "facets", search)
            self.assertGreater(R["names"], 0)
        for search, opens in (("?kind=other", ""), ("?q=tidy", ""), ("?kind=ai", "jobs")):
            self.assertNotEqual(self.view(now, search=search, opens=opens, before=first)["view"], "facets", (search, opens))

    def test_a_link_that_opens_facets_keeps_its_text(self):
        """The bar keeps one text per view, and the page opens on another view first."""
        first = "PANELS.push('reports'); window.PAGE_VIEWS = [{ id: 'reports', label: 'Reports' }];\n"
        body = "R.names = names(); R.bar = shell.filter(); R.url = OUT.url; shell.view.show('reports'); R.other = shell.filter(); shell.view.show('facets'); await flush(); R.again = [names(), shell.filter()];"
        for opens in ("", "facets"):
            with self.subTest(opens=opens):
                R = self.view(body, search="?kind=ai&q=Read", opens=opens, before=first)
                self.assertEqual((R["names"], R["bar"], R["other"], R["again"]), (["reader"], "Read", "", [["reader"], "Read"]))
                self.assertIn("q,read", R["url"])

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

    def test_a_facet_not_read_sorts_last(self):
        R = self.view("R.rows = ELS['facets-rows'].html;")
        row = re.findall(r'<tr data-id="facets:gone".*?</tr>', R["rows"], re.S)[0]
        self.assertEqual(re.findall(r'data-facet="(\w+)"[^>]* data-sort-value=""', row), ["scope", "result", "speaks", "term", "fails", "spend", "proof"])

    def test_the_text_filter_reads_the_whole_responsibility_and_no_reason(self):
        files = {"wordy": f'# {"Moves the sample files. " * 20}Ends with zebra.\nJOB_COMMAND="true"\n', "bare": JOBS["bare"]}
        for q, want in (("zebra", ["wordy"]), ("comment", [])):
            self.assertEqual(self.view("R.names = names();", search=f"?q={q}", schedules=self.schedules(files))["names"], want)

    def test_clear_leaves_the_filters_alone_while_another_view_shows(self):
        R = self.view("const { clear } = window.PAGE_LIST; press('filters-facets', 'kind', 'ai'); window.shell.view.show('jobs'); R.away = [clear(), names().length];\n"
                      "window.shell.view.show('facets'); R.here = [clear(), names().length];")
        self.assertEqual((R["away"], R["here"]), ([False, 4], [True, 12]))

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
