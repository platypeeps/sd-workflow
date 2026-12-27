"""Failed jobs carry a rule's class, and Jev only shadows it (sd:1166, sd:2095).

No test here reaches the real `jev`: `document` asks nothing unless handed a
command, and the command here is a stub that writes down what it was asked.
The stub answers `enabled STAGE` from that stage's variable, as `jev` does.
"""

import hashlib
import json
import os
import stat
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from sd_dashboard import job_failures, now_screen
from support import NOW, ScreenCase
from test_now_screen import JobsBackend, fleet_document, repo

#: A stub `jev`: one line of argv per call and the state it read, then
#: `enabled` honours JEV_JOB_TRIAGE and `score` prints the loudest level, so a
#: row that used Jev's answer would read differently from one that did not.
STUB = """#!/bin/sh
printf '%s\\n' "$*" >> "$JEV_STUB_LOG"
printf '%s\\n' "${JEV_RUN:-}" >> "$JEV_STUB_LOG.run"
case "$1" in
  enabled) case "${JEV_JOB_TRIAGE:-}" in 0|off|false|no|disabled) exit 3 ;; esac; exit 0 ;;
  score) cat >> "$JEV_STUB_STATE"; printf '\\n' >> "$JEV_STUB_STATE"; echo 3 ;;
esac
"""

SECRET = "private-log-line-example"


def failed(name="nightly-sync", code=1, killed=None):
    return {"name": name, "state": "failed", "last_exit": code, "last_signal": killed}


class Classify(ScreenCase):
    """The first rule that matches wins; the reason names the rule, not the log."""

    def log(self, *runs):
        path = Path(self.tmp.name) / "nightly-sync.log"
        path.write_text("".join(f"[nightly-sync] 2026-09-27T02:00:00-0600 starting (cwd: /)\n{run}" for run in runs))
        return path

    def test_a_crash_signal_needs_a_person_and_a_stop_is_probably_transient(self):
        self.assertEqual(job_failures.classify(failed(code=0, killed=11), None),
                         {"score": 3, "class": "needs a person", "why": "crashed with signal 11"})
        self.assertEqual(job_failures.classify(failed(code=None, killed=9), None)["class"], "probably transient")

    def test_an_exit_code_that_says_what_happened_decides_before_the_log(self):
        log = self.log("Could not resolve host: example.test\n")
        self.assertEqual(job_failures.classify(failed(code=127), log)["why"], "command not found (exit 127)")
        self.assertEqual(job_failures.classify(failed(code=124), log)["class"], "probably transient")

    def test_a_dns_failure_in_the_last_run_is_transient(self):
        found = job_failures.classify(failed(), self.log("curl: (6) Could not resolve host: example.test\n"))
        self.assertEqual(found, {"score": 0, "class": "transient", "why": "a DNS failure in the last run's log"})

    def test_a_person_signature_outranks_a_transient_one_in_the_same_run(self):
        found = job_failures.classify(failed(), self.log("connection refused\nHTTP 401 Unauthorized\n"))
        self.assertEqual(found["class"], "needs a person")
        self.assertEqual(found["why"], "an authentication failure in the last run's log")

    def test_only_the_last_run_is_read(self):
        log = self.log("Could not resolve host: example.test\nFAILED rc=1\n", "something else went wrong\n")
        self.assertEqual(job_failures.classify(failed(), log),
                         {"score": 2, "class": "unclear", "why": "no rule matched exit 1"})

    def test_no_log_and_no_rule_is_unclear(self):
        self.assertEqual(job_failures.classify(failed(code=3), Path(self.tmp.name) / "absent.log")["class"], "unclear")

    def test_the_reason_never_carries_log_text(self):
        found = job_failures.classify(failed(), self.log(f"{SECRET}\nCould not resolve host: secret.example.test\n"))
        self.assertNotIn("secret", json.dumps(found))
        self.assertNotIn("private-log-line", json.dumps(found))

    def test_an_expired_login_names_the_login_not_only_the_failure(self):
        # sd:6964: the login rows sit before the generic authentication rule.
        found = job_failures.classify(failed(), self.log("Not logged in · Please run /login\nFAILED rc=1\n"))
        self.assertEqual(found, {"score": 3, "class": "needs a person", "why": "an expired Claude login in the last run's log"})


class Login(ScreenCase):
    """sd:6964: an expired login in a job's output is the Health Credentials row whose Sign in fixes it.

    Each line is one a tool printed in the operator's job logs, its account made an example, except where a test says."""

    def row(self, text):
        found = job_failures.login(text)
        return found and (found["family"], found["row"], found["href"])

    def test_workspace_mcp_names_the_google_account_it_needs(self):
        line = ("Error calling tool 'search_gmail_messages': **ACTION REQUIRED: Google Authentication Needed for Google Gmail "
                "for 'Ops@Example.test'**\\n\\n1. Open this URL in your browser")
        self.assertEqual(self.row(line), ("google", "cred:google:ops@example.test",
                                          "/jobs?area=cred&row=cred%3Agoogle%3Aops%40example.test#view=jobs"))

    def test_a_job_that_says_it_in_its_own_words_finds_the_account_on_a_later_line(self):
        # cold-outreach-triage, sd:6951: the first match names no account, the RESULT line does.
        text = ("Triage did not run. The Gmail search returned \"ACTION REQUIRED: Google Authentication Needed\" for the "
                "work account.\nRESULT: unavailable, workspace-mcp Gmail auth expired for ops@example.test\n")
        self.assertEqual(self.row(text)[1], "cred:google:ops@example.test")
        self.assertEqual(self.row("- google_workspace_mcp OAuth expired for `me@example.test`.")[1], "cred:google:me@example.test")

    def test_a_google_login_with_no_account_filters_credentials_to_the_google_rows(self):
        self.assertEqual(self.row("`search_gmail_messages` returned \"Google Authentication Needed\"."),
                         ("google", None, "/jobs?area=cred&q=Google+login#view=jobs"))

    def test_claude_signed_out_is_the_claude_row(self):
        for line in ("Not logged in · Please run /login",
                     "[ERROR] API auth_error: OAuth refresh token is no longer valid; run /login to re-authenticate",
                     "Failed to authenticate: OAuth session expired and could not be refreshed"):
            with self.subTest(line=line):
                self.assertEqual(self.row(line), ("claude", "cred:claude", "/jobs?area=cred&row=cred%3Aclaude#view=jobs"))

    def test_an_aws_login_names_its_profile_when_the_line_does(self):
        botocore = ("botocore.exceptions.LoginRefreshRequired: Your session has expired or credentials have changed. "
                    "Please reauthenticate using 'aws login'.")
        self.assertEqual(self.row(botocore), ("aws", None, "/jobs?area=cred&q=AWS+profile#view=jobs"))
        self.assertEqual(self.row("botocore.errorfactory.AccessDeniedException: An error occurred (AccessDeniedException) "
                                  "when calling the CreateOAuth2Token operation: The refresh token has expired")[0], "aws")
        # Not from a log: botocore's SSO message beside the line that signs the profile in, as a wrapper prints both.
        self.assertEqual(self.row("Error when retrieving token from sso: Token has expired and refresh failed; "
                                  "run aws sso login --profile dev-ro")[1], "cred:aws:dev-ro")

    def test_an_aws_profile_keeps_its_case_and_its_whole_name(self):
        """sd:7153: the row is `aws:<name>` as `~/.aws/config` spells it, so the name passes through untouched."""
        lead = "Error when retrieving token from sso: Token has expired and refresh failed; run "
        cases = {
            "aws sso login --profile Example-Prod.Admin_RO": "Example-Prod.Admin_RO",
            "aws login --profile=Org.Admin+ops@example.test": "Org.Admin+ops@example.test",
            "aws sso login --profile 'Team/Dev:Read'": "Team/Dev:Read",
            'aws sso login --profile "Sandbox Admin"': "Sandbox Admin",
            "`aws sso login --profile Dev-RO`, then retry.": "Dev-RO",
            "aws sso login --profile Dev-RO.": "Dev-RO",
        }
        for tail, profile in cases.items():
            with self.subTest(tail=tail):
                found = job_failures.login(lead + tail)
                self.assertEqual((found["account"], found["row"]), (profile, f"cred:aws:{profile}"))
                self.assertEqual(found["href"], "/jobs?" + urlencode({"area": "cred", "row": f"cred:aws:{profile}"}) + "#view=jobs")

    def test_strongdm_signed_out_is_the_sdm_row(self):
        # The text sdm's own binary holds; no job log has caught it yet.
        line = "the strongDM listener did not load its internal state yet or the user is not logged in."
        self.assertEqual(self.row(line), ("sdm", "cred:sdm", "/jobs?area=cred&row=cred%3Asdm#view=jobs"))

    def test_no_login_cause_is_none(self):
        for text in ("HTTP 401 Unauthorized", "mirror failed", "", "  ok      .local/bin/sdm-login",
                     "No space left on device\nNot logged in · Please run /login"):
            with self.subTest(text=text):
                self.assertIsNone(job_failures.login(text))

    def test_the_reason_names_the_rule_never_the_account(self):
        found = job_failures.login("workspace-mcp Gmail auth expired for ops@example.test")
        self.assertEqual(found["why"], "an expired Google login")


class NowRows(ScreenCase):
    def fleet(self, area):
        return fleet_document(area, repos=[repo("pushy", ahead=1)])

    def test_a_failed_job_row_ends_with_its_class_and_keeps_its_rank(self):
        jobs = JobsBackend(self.tmp.name, jobs=[("nightly-sync", "failed", 127, None), ("stopped", "interrupted", None, 9)])
        rows = now_screen.document(self.connection, now=NOW, fleet=self.fleet, jobs=jobs)["rows"]
        row = rows[0]
        self.assertEqual((row["rank"], row["id"]), (now_screen.FAILED, "job:nightly-sync:127"))
        self.assertTrue(row["detail"].endswith(" · triage: needs a person, command not found (exit 127)"), row["detail"])
        self.assertEqual(row["triage"]["score"], 3)
        self.assertEqual(row["retry"], "launchctl kickstart fixture/nightly-sync")
        # Only a failed job is classified.
        self.assertNotIn("triage", rows[1])


class Shadow(ScreenCase):
    """Jev is asked in the background and what it answers changes nothing."""

    def setUp(self):
        super().setUp()
        job_failures._asked.clear()
        self.addCleanup(job_failures._asked.clear)
        folder = Path(self.tmp.name)
        self.stub = folder / "jev"
        self.stub.write_text(STUB)
        self.stub.chmod(self.stub.stat().st_mode | stat.S_IEXEC)
        self.calls, self.state = folder / "calls", folder / "state"
        pins = {"JEV_STUB_LOG": str(self.calls), "JEV_STUB_STATE": str(self.state), "JEV_METER": "0",
                "JEV_CORPUS": "0", "JEV_TRACES_URL": "0"}
        environment = patch.dict(os.environ, pins)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("JEV_JOB_TRIAGE", None)
        self.jobs = JobsBackend(self.tmp.name, jobs=[("nightly-sync", "failed", 1, None), ("quiet", "idle", 0, None)])
        (self.jobs.cron_root / "logs" / "nightly-sync.log").write_text(
            f"[nightly-sync] 2026-09-27T02:00:00-0600 starting (cwd: /)\n{SECRET}\nCould not resolve host: example.test\n")

    def document(self, jev, wait=30):
        threads = []
        real = job_failures.shadow

        def kept(rows, command):
            thread = real(rows, command)
            threads.append(thread)
            return thread

        with patch.object(job_failures, "shadow", kept):
            document = now_screen.document(self.connection, now=NOW, fleet=lambda area: fleet_document(area), jobs=self.jobs,
                                           jev=jev)
        for thread in threads:
            if thread is not None:
                thread.join(wait)
        return document, threads

    def calls_made(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_jev_is_gated_then_asked_with_the_rules_answer_as_its_shadow(self):
        plain, _ = self.document(None)
        shadowed, _ = self.document([str(self.stub)])
        self.assertEqual(shadowed, plain)
        calls = self.calls_made()
        self.assertEqual(calls[0], "enabled JEV_JOB_TRIAGE --record --caller local-project-dashboard --stage JEV_JOB_TRIAGE")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1].startswith("score "), calls[1])
        self.assertIn("--shadow 0 --caller local-project-dashboard --stage JEV_JOB_TRIAGE", calls[1])
        self.assertIn("--levels transient,probably transient,unclear,needs a person", calls[1])

    def test_the_score_names_the_row_by_hash_and_the_pass_is_one_run(self):
        """`--subject` hashes the row id, never the job name; one `JEV_RUN` per pass (sd:2953)."""
        self.document([str(self.stub)])
        calls = self.calls_made()
        # What an outcome recomputes from the row id `job:<name>:<exit code>`.
        digest = hashlib.sha256(b"job:nightly-sync:1\n").hexdigest()[:16]
        self.assertTrue(calls[1].endswith(f" --subject job-triage:{digest}"), calls[1])
        runs = Path(f"{self.calls}.run").read_text().split()
        self.assertEqual(len(runs), 2, runs)
        self.assertEqual(len(set(runs)), 1, runs)
        self.assertRegex(runs[0], r"^job-triage-\d{8}T\d{6}-[0-9a-f]{4}$")

    def test_what_jev_sees_is_the_name_the_outcome_and_the_rule_and_no_log_line(self):
        self.document([str(self.stub)])
        state = json.loads(self.state.read_text())
        self.assertEqual(state, {"job": "nightly-sync", "state": "failed", "outcome": "nightly-sync failed with exit 1",
                                 "rule_class": "transient", "rule_reason": "a DNS failure in the last run's log"})
        self.assertNotIn("private-log-line", self.state.read_text())

    def test_a_stage_switched_off_asks_only_the_gate(self):
        os.environ["JEV_JOB_TRIAGE"] = "off"
        self.document([str(self.stub)])
        self.assertEqual([call.split()[0] for call in self.calls_made()], ["enabled"])

    def test_one_failure_is_asked_once(self):
        self.document([str(self.stub)])
        _, threads = self.document([str(self.stub)])
        self.assertEqual(threads, [None])
        self.assertEqual(len(self.calls_made()), 2)

    def test_a_later_run_with_the_same_outcome_is_asked_again(self):
        """The memo keys on the run, not on the outcome (sd:2904)."""
        self.document([str(self.stub)])
        seen = self.jobs.inspect
        # launchd's run counter moved; the exit code, and so the row id, did not.
        with patch.object(self.jobs, "inspect", lambda name: {**seen(name), "runs": 2}):
            self.document([str(self.stub)])
        self.assertEqual([call.split()[0] for call in self.calls_made()], ["enabled", "score"] * 2)

    def test_the_same_run_seen_again_is_not_asked_again(self):
        """A revision moves on a request or a restore too; the run does not."""
        self.document([str(self.stub)])
        seen = self.jobs.inspect
        with patch.object(self.jobs, "inspect", lambda name: {**seen(name), "_observation": "changed"}):
            _, threads = self.document([str(self.stub)])
        self.assertEqual(threads, [None])
        self.assertEqual(len(self.calls_made()), 2)

    def test_a_jev_that_never_answers_is_ended_at_the_deadline(self):
        """sd:3530 (review 2026-10-12, A1 F4): a hung `jev` held the shadow thread for the life of the server."""
        hung = Path(self.tmp.name) / "hung-jev"
        hung.write_text('#!/bin/sh\ncase "$1" in enabled) exit 0 ;; esac\nexec sleep 30\n')
        hung.chmod(hung.stat().st_mode | stat.S_IEXEC)
        with patch.object(job_failures, "JEV_DEADLINE", 0.5):
            _, threads = self.document([str(hung)], wait=5)
        self.assertFalse(threads[0].is_alive(), "the shadow thread still waits on a jev that never answers")

    def test_no_command_asks_nothing(self):
        _, threads = self.document(None)
        self.assertEqual(threads, [None])
        self.assertEqual(self.calls_made(), [])
