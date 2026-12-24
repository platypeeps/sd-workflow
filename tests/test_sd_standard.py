"""`sd fleet standard` (sd:5610): one repository brought to the managed standard, against an in-process GitHub.

The fake answers `sd_ci.Call` from a model of one repository and applies the
writes to it, so a second plan reads what the first apply wrote. The database
is a throwaway one and the checkout a fresh `git init`; nothing leaves the
machine.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock
from urllib.parse import unquote

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))
    sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))

import sd_fleet  # noqa: E402
import sd_standard  # noqa: E402

from tests.clean_env import clean_environment  # noqa: E402

PREFIX = "repos/{owner}/{repo}"
REMOTE = "https://github.com/example/widget.git"


def model(**changes: Any) -> dict:
    """A private owned repository that holds none of the standard, as a fresh repository does."""
    state = {
        "repo": {"full_name": "example/widget", "default_branch": "main", "private": True,
                 "html_url": "https://github.com/example/widget", "permissions": {"admin": True},
                 "squash_merge_commit_title": "COMMIT_OR_PR_TITLE", "squash_merge_commit_message": "COMMIT_MESSAGES",
                 "allow_squash_merge": True, "allow_merge_commit": True,
                 "allow_rebase_merge": True, "delete_branch_on_merge": False, "has_issues": True,
                 "has_wiki": True, "has_projects": True},
        "classic": None, "rulesets": {}, "actions": {"enabled": True}, "workflows": [],
        "alerts": True, "issues": [], "fail": {},
    }
    state.update(changes)
    return state


class FakeGitHub:
    def __init__(self, state: dict) -> None:
        self.state = state
        self.log: list[tuple[str, str, Any]] = []

    @property
    def writes(self) -> list[tuple[str, str, Any]]:
        return [entry for entry in self.log if entry[0] != "GET"]

    def __call__(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        self.log.append((method, path, copy.deepcopy(body)))
        state = self.state
        route = path[len(PREFIX):].split("?")[0]
        if f"{method} {route}" in state["fail"]:
            status, message = state["fail"][f"{method} {route}"]
            return status, {"message": message}
        branch = state["repo"]["default_branch"]
        if (method, route) == ("GET", ""):
            return 200, copy.deepcopy(state["repo"])
        if (method, route) == ("PATCH", ""):
            for key, value in body.items():
                if key == "security_and_analysis":
                    state["repo"].setdefault(key, {}).update(value)
                else:
                    state["repo"][key] = value
            return 200, state["repo"]
        if (method, route) == ("GET", "/branches"):
            return 200, [{"name": branch, "protected": state["classic"] is not None}]
        base = f"/branches/{branch}/protection"
        if route == base:
            if method == "GET":
                return (404, {"message": "Branch not protected"}) if state["classic"] is None else (200, state["classic"])
            if method == "PUT":
                state["classic"] = {
                    "required_status_checks": dict(body["required_status_checks"],
                                                   contexts=[c["context"] for c in body["required_status_checks"]["checks"]]),
                    "enforce_admins": {"enabled": body["enforce_admins"]},
                    "required_pull_request_reviews": body["required_pull_request_reviews"],
                }
                return 200, state["classic"]
        if route == f"{base}/required_status_checks" and method == "PATCH":
            state["classic"]["required_status_checks"] = dict(body, contexts=[c["context"] for c in body["checks"]])
            return 200, state["classic"]["required_status_checks"]
        if route == f"{base}/enforce_admins" and method == "POST":
            state["classic"]["enforce_admins"] = {"enabled": True}
            return 200, state["classic"]["enforce_admins"]
        if route == f"{base}/required_pull_request_reviews" and method == "PATCH":
            state["classic"]["required_pull_request_reviews"].update(body)
            return 200, state["classic"]["required_pull_request_reviews"]
        if route.startswith("/rules/branches/") and method == "GET":
            rules = []
            for key, ruleset in sorted(state["rulesets"].items()):
                rules += [dict(rule, ruleset_id=int(key), ruleset_source_type="Repository") for rule in ruleset["rules"]]
            return 200, rules
        match = re.fullmatch(r"/rulesets/(\d+)", route)
        if match and method == "GET":
            return 200, state["rulesets"][match[1]]
        if route == "/actions/permissions":
            if method == "PUT":
                state["actions"]["enabled"] = body["enabled"]
            return 200, state["actions"]
        if route == "/actions/workflows" and method == "GET":
            return 200, {"total_count": len(state["workflows"]), "workflows": state["workflows"]}
        if route == "/vulnerability-alerts":
            if method == "GET":
                return (200, None) if state["alerts"] else (404, {"message": "Vulnerability alerts are disabled."})
            state["alerts"] = method == "PUT"
            return 200, None
        if route == "/issues" and method == "GET":
            return 200, state["issues"]
        return 404, {"message": f"Not Found: {method} {unquote(path)}"}


class Stamp:
    """`sd_fleet.plan_repo`'s answer, set by each test; the apply writes through `sd_fleet.apply`."""

    def __init__(self) -> None:
        self.changes: list[sd_fleet.Change] = []
        self.refused: list[str] = []

    def __call__(self, root: pathlib.Path, remote: str | None, ci: str = "local") -> sd_fleet.Plan:
        self.ci = ci
        written = [change for change in self.changes
                   if not (change.where == "local" and (root / change.path).exists())]
        return sd_fleet.Plan(root=str(root), slug="example/widget", base="worktree", changes=list(written),
                             refused=list(self.refused))


class Standard(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name).resolve()
        self.root = self.home / "widget"
        self.root.mkdir()
        subprocess.run(["git", "-C", str(self.root), "init", "-q", "-b", "main"], check=True, env=clean_environment())
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin", REMOTE], check=True,
                       env=clean_environment())
        from sd_db import connect, initialise, upsert_repo

        self.database = self.home / "sd.db"
        initialise(self.database)
        self.connection = connect(self.database)
        self.addCleanup(self.connection.close)
        upsert_repo(self.connection, str(self.root), remote=REMOTE)
        self.github = FakeGitHub(model())
        self.stamp = Stamp()
        self.branch = ("main", "main")
        self.owners: tuple[str, ...] = ("example",)
        self.reviewers: Any = lambda root: {"chain": [], "consent": {}, "refusal": ""}

    def sources(self) -> sd_standard.Sources:
        return sd_standard.Sources(self.github, self.connection, self.owners, self.stamp, lambda root: self.branch,
                                   self.reviewers)

    def row(self) -> dict:
        return dict(self.connection.execute("SELECT * FROM repo").fetchone())

    def plan(self) -> sd_standard.Plan:
        return sd_standard.build_plan(self.root, self.sources())

    def run_verb(self, *, apply: bool = False, digest: str | None = None, lock=None) -> tuple[int, dict]:
        stream = io.StringIO()
        args = argparse.Namespace(apply=apply, digest=digest, json=True, database=self.database)
        code = sd_standard.standard(args, sources=self.sources(), stream=stream, root=self.root,
                                    lock=lock or (lambda slug: contextlib.nullcontext()))
        return code, json.loads(stream.getvalue())

    def states(self, plan: sd_standard.Plan) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for step in plan.steps:
            out.setdefault(step.state, []).append(f"{step.key} {step.subject}")
        return out

    # --- the preview -----------------------------------------------------------

    def test_an_unmanaged_manual_row_previews_the_whole_standard_and_writes_nothing(self) -> None:
        before = self.row()
        code, out = self.run_verb()
        self.assertEqual(code, 0)
        self.assertEqual(self.github.writes, [])
        self.assertEqual(self.row(), before)
        changed = {step["key"] for step in out["steps"] if step["state"] == "change"}
        self.assertEqual(changed, {"G1", "G2", "G3", "G4", "G5", "G6", "G9", "D1", "D2", "D3", "D4", "D5"})
        self.assertFalse(out["managed"])
        self.assertFalse(out["used_before"])

    def printed(self, **reviewers: Any) -> str:
        self.reviewers = lambda root: reviewers
        stream = io.StringIO()
        sd_standard.standard(argparse.Namespace(apply=False, digest=None, json=False, database=self.database),
                             sources=self.sources(), stream=stream, root=self.root)
        return stream.getvalue()

    def test_the_dry_run_names_the_reviewers_and_what_allows_them(self) -> None:
        """sd:15627: a repository turned managed with no word of who then reads its private diff."""
        consent = {"source": "machine-configured", "path": "/config.json", "policy": "configured"}
        chain = [{"provider": "one", "vendor": "acme", "eligible": True, "reason": ""},
                 {"provider": "two", "vendor": "other", "eligible": False, "reason": "two is capped"}]
        out = self.printed(chain=chain, consent=consent, refusal="")
        self.assertIn("reviewers of its diff: one (acme); passed over: two is capped; "
                      "consent: machine-configured (/config.json)\n", out)
        self.assertIn("reviewers of its diff: none; passed over: no standing authorization; consent: none (/config.json)\n",
                      self.printed(chain=[], consent={**consent, "source": "none"}, refusal="no standing authorization"))
        self.assertIn("reviewers of its diff: unknown (no answer)\n", self.printed(unknown="no answer"))
        digests = {line for text in (out, self.printed(unknown="no answer")) for line in text.splitlines()
                   if line.startswith("digest ")}
        self.assertEqual(digests, {f"digest {self.plan().plan_digest}"})
        self.assertEqual(self.github.writes, [])
        self.assertEqual(self.run_verb()[1]["reviewers"], {"unknown": "no answer"})

    def test_a_reviewer_answer_of_another_shape_is_unknown(self) -> None:
        good = {"chain": [], "consent": {}, "refusal": ""}
        for other in ({"chain": [{"vendor": "acme", "eligible": True}]}, {"chain": None}, {"consent": None}):
            with self.subTest(other=other):
                self.assertRegex(self.printed(**{**good, **other}),
                                 r"reviewers of its diff: unknown \((KeyError|TypeError|AttributeError): .+\)\n")

    def test_an_apply_asks_for_no_reviewers(self) -> None:
        self.reviewers = lambda root: self.fail("information of the dry run alone")
        self.assertEqual(self.run_verb(apply=True)[0], 0)

    def test_the_reviewers_are_the_ones_sd_review_explains(self) -> None:
        git = ["git", "-C", str(self.root), "-c", "user.name=operator", "-c", "user.email=operator@example.test"]
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True, env=clean_environment())
        found = sd_standard.explained_reviewers(self.root, self.database)
        said = json.loads(subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin/sd-review"), "--explain", "--json", "--database", str(self.database)],
            cwd=self.root, capture_output=True, text=True, check=True,
            env=clean_environment(HOME=os.environ["HOME"], XDG_CONFIG_HOME=os.environ["XDG_CONFIG_HOME"])).stdout)
        self.assertTrue(found["chain"])
        self.assertEqual(found, {"chain": said["chain"], "consent": said["authorization"],
                                 "refusal": said["consent_refusal"]})
        answers = (dict(returncode=2, stdout="", stderr="sd-review: error: no database\n"),
                   dict(returncode=0, stdout="[]", stderr=""), dict(returncode=0, stdout="", stderr=""),
                   dict(returncode=0, stdout=json.dumps({**said, "registry_refusal": "torn\nat line 3"}), stderr=""))
        for answer in answers:
            with self.subTest(answer=answer["stdout"][:20]), mock.patch.object(
                    sd_standard.sd_lib, "run_group", return_value=subprocess.CompletedProcess([], **answer)):
                unknown = sd_standard.explained_reviewers(self.root, self.database)
                self.assertEqual((list(unknown), len(unknown["unknown"].splitlines())), (["unknown"], 1))

    def test_apply_reaches_the_standard_and_a_second_plan_finds_nothing(self) -> None:
        code, out = self.run_verb(apply=True)
        self.assertEqual(code, 0, out)
        self.assertNotIn("change", self.states(self.plan()))
        put = [entry for entry in self.github.writes if entry[0] == "PUT" and entry[1].endswith("/protection")]
        self.assertEqual(put[0][2], sd_standard.PROTECTION_BODY)
        self.assertIn("restrictions", put[0][2])
        self.assertIsNone(put[0][2]["restrictions"])
        row = self.row()
        self.assertEqual((row["managed"], row["runner_merge"], row["ci"]), (1, "auto", "local"))

    def test_the_lane_steps_run_last(self) -> None:
        keys = [step.key for step in self.plan().steps]
        self.assertEqual(keys[-2:], ["D1", "D2"])

    # --- D5: the merge method GitHub lands, declared (sd:15103) ----------------

    def policy(self) -> dict:
        from sd_db import repos

        return (repos.declarations(self.connection, str(self.root)) or {}).get("policy") or {}

    def merge_step(self) -> sd_standard.Step:
        return next(step for step in self.plan().steps if step.key == "D5")

    def test_an_employer_rebase_only_repository_declares_rebase(self) -> None:
        """sd:15103: a work-owner repository with no merge_method was taken for squash, and prepare
        refused as merge_method_not_allowed; the standard declares what GitHub allows."""
        self.owners = ("someone-else",)
        self.github.state["repo"].update(allow_squash_merge=False, allow_merge_commit=False)
        self.assertEqual((self.merge_step().state, self.merge_step().after), ("change", "rebase"))
        code, out = self.run_verb(apply=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.policy()["merge_method"], "rebase")
        self.assertEqual(self.merge_step().state, "ok")
        self.assertEqual(self.github.writes, [])

    def test_the_base_ruleset_narrows_the_declared_method(self) -> None:
        self.owners = ("someone-else",)
        self.github = FakeGitHub(model(rulesets={"7": {
            "id": 7, "name": "guard", "target": "branch", "enforcement": "active", "source_type": "Repository",
            "bypass_actors": [], "rules": [{"type": "pull_request",
                                            "parameters": {"allowed_merge_methods": ["merge"]}}]}}))
        self.assertEqual(self.merge_step().after, "merge")

    def test_an_owned_repository_reads_rebase_as_g3_leaves_it(self) -> None:
        self.github.state["repo"].update(allow_squash_merge=False, allow_merge_commit=False)
        self.assertEqual(self.merge_step().state, "skip")

    def test_a_declared_method_is_kept(self) -> None:
        from sd_db import repos

        repos.set_declaration(self.connection, str(self.root), "policy", {"merge_method": "merge"})
        self.github.state["repo"].update(allow_merge_commit=False)
        self.assertEqual((self.merge_step().state, self.merge_step().before), ("ok", "merge"))

    def test_unread_rulesets_declare_nothing(self) -> None:
        self.github = FakeGitHub(model(fail={"GET /rules/branches/main": (502, "Bad Gateway")}))
        self.assertEqual(self.merge_step().state, "unknown")

    def test_settings_that_leave_a_method_out_declare_nothing(self) -> None:
        """Ruling on sd:15103: settings with no squash field declared rebase, a later pick, for good."""
        self.owners = ("someone-else",)
        del self.github.state["repo"]["allow_squash_merge"]
        step = self.merge_step()
        self.assertEqual(step.state, "unknown")
        self.assertIn("allow_squash_merge", step.detail)

    def test_an_incomplete_ruleset_declares_nothing(self) -> None:
        """Review of sd:15103: a ruleset answer with no enforcement read as no rule, so D5 declared squash
        where the ruleset allows only rebase."""
        self.owners = ("someone-else",)
        self.github = FakeGitHub(model(rulesets={"7": {
            "id": 7, "name": "guard", "target": "branch", "source_type": "Repository", "bypass_actors": [],
            "rules": [{"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}]}}))
        step = self.merge_step()
        self.assertEqual(step.state, "unknown")
        self.assertIn("enforcement", step.detail)
        code, out = self.run_verb(apply=True)
        self.assertNotIn("merge_method", self.policy())

    # --- Dependabot alerts: off is a kept choice (sd:5611) --------------------

    def test_alerts_off_read_as_a_kept_choice_and_are_never_turned_on(self) -> None:
        self.github = FakeGitHub(model(alerts=False))
        alerts = [step for step in self.plan().steps if step.key == "G7"]
        self.assertEqual([(step.state, step.before) for step in alerts], [("ok", "off")])
        self.assertIn("kept choice", alerts[0].detail)
        self.run_verb(apply=True)
        self.assertFalse([entry for entry in self.github.writes if "vulnerability-alerts" in entry[1]])
        self.assertFalse(self.github.state["alerts"])

    def test_an_alerts_read_that_fails_is_unknown_not_off(self) -> None:
        self.github = FakeGitHub(model(fail={"GET /vulnerability-alerts": (502, "Bad Gateway")}))
        alerts = [step for step in self.plan().steps if step.key == "G7"]
        self.assertEqual(alerts[0].state, "unknown")

    # --- what it never touches -------------------------------------------------

    def test_an_employer_repository_gets_no_github_write(self) -> None:
        self.owners = ("someone-else",)
        code, out = self.run_verb(apply=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.github.writes, [])
        self.assertEqual(self.row()["managed"], 1)

    def test_a_ruleset_skips_protection_and_is_never_written(self) -> None:
        ruleset = {"id": 7, "name": "guard", "target": "branch", "enforcement": "active",
                   "source_type": "Repository", "source": "example/widget", "bypass_actors": [],
                   "rules": [{"type": "pull_request", "parameters": {}}]}
        self.github = FakeGitHub(model(rulesets={"7": ruleset}))
        protection = [step for step in self.plan().steps if step.key == "G1"]
        self.assertEqual([step.state for step in protection], ["skip"])
        self.run_verb(apply=True)
        self.assertFalse([entry for entry in self.github.writes if "/rulesets" in entry[1] or "/protection" in entry[1]])

    # --- G9 waits on G1: workflows go off only once sd/local-gate is the required check ----------------

    def actions_writes(self) -> list:
        return [entry for entry in self.github.writes if "/actions" in entry[1]]

    def test_the_actions_filter_sees_an_actions_write(self) -> None:
        """Pack sd:8823: the log holds the full prefixed path, so a `startswith` filter saw nothing."""
        code, out = self.run_verb(apply=True)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.actions_writes())

    def test_unread_protection_holds_the_lane_steps(self) -> None:
        """Pack sd:8823: a G1 that was not read is no protection known to require sd/local-gate."""
        self.github = FakeGitHub(model(fail={"GET /branches/main/protection": (502, "Bad Gateway")}))
        code, out = self.run_verb(apply=True)
        results = {step["key"]: step.get("result") for step in out["steps"] if step["key"] in sd_standard.LAST}
        self.assertTrue(all(str(result).startswith("held") for result in results.values()), results)
        self.assertEqual(self.row()["managed"], 0)
        self.assertEqual(code, sd_standard.EXIT_FAILED)

    def test_a_ruleset_holds_actions_on(self) -> None:
        ruleset = {"id": 7, "name": "guard", "target": "branch", "enforcement": "active",
                   "source_type": "Repository", "source": "example/widget", "bypass_actors": [],
                   "rules": [{"type": "required_status_checks", "parameters": {
                       "required_status_checks": [{"context": "ci/test"}]}}]}
        self.github = FakeGitHub(model(rulesets={"7": ruleset}))
        self.assertEqual([step.state for step in self.plan().steps if step.key == "G9"], ["skip"])
        self.run_verb(apply=True)
        self.assertEqual(self.actions_writes(), [])

    def test_unread_protection_holds_actions_on(self) -> None:
        self.github = FakeGitHub(model(fail={"GET /branches/main/protection": (502, "Bad Gateway")}))
        self.assertEqual([step.state for step in self.plan().steps if step.key == "G9"], ["skip"])

    def test_a_failed_protection_write_holds_actions_on(self) -> None:
        self.github = FakeGitHub(model(fail={"PUT /branches/main/protection": (422, "Validation Failed")}))
        code, out = self.run_verb(apply=True)
        self.assertEqual(code, sd_standard.EXIT_FAILED)
        results = {step["key"]: step.get("result") for step in out["steps"] if step["key"] == "G9"}
        self.assertTrue(results["G9"].startswith("held"), results)
        self.assertEqual(self.actions_writes(), [])

    def test_open_issues_keep_issues_on(self) -> None:
        self.github = FakeGitHub(model(issues=[{"number": 3}, {"number": 4, "pull_request": {}}]))
        issues = [step for step in self.plan().steps if step.key == "G5"][0]
        self.assertEqual(issues.state, "skip")
        self.assertIn("1 open issue", issues.detail)
        self.run_verb(apply=True)
        self.assertTrue(self.github.state["repo"]["has_issues"])

    def test_an_existing_classic_object_changes_only_through_its_sub_objects(self) -> None:
        classic = {"required_status_checks": {"strict": True, "contexts": [sd_standard.CONTEXT],
                                              "checks": [{"context": sd_standard.CONTEXT}]},
                   "enforce_admins": {"enabled": False},
                   "required_pull_request_reviews": {"required_approving_review_count": 2}}
        self.github = FakeGitHub(model(classic=classic))
        self.run_verb(apply=True)
        touched = sorted({(method, path.rsplit("/protection", 1)[-1]) for method, path, _ in self.github.writes
                          if "/protection" in path})
        self.assertEqual(touched, [("PATCH", "/required_pull_request_reviews"), ("POST", "/enforce_admins")])
        self.assertEqual(self.github.state["classic"]["required_pull_request_reviews"]["required_approving_review_count"], 0)

    def test_classic_protection_without_checks_or_reviews_is_a_skip_naming_the_page(self) -> None:
        self.github = FakeGitHub(model(classic={"enforce_admins": {"enabled": True}}))
        protection = {step.subject: step for step in self.plan().steps if step.key == "G1"}
        skipped = [step for step in protection.values() if step.state == "skip"]
        self.assertEqual(len(skipped), 2)
        self.assertTrue(all("example/widget/settings/branches" in step.detail for step in skipped))

    # --- evidence ties ---------------------------------------------------------

    def test_a_github_answer_for_another_repository_refuses(self) -> None:
        self.github.state["repo"]["full_name"] = "example/other"
        with self.assertRaisesRegex(sd_standard.StandardRefusal, "different repositories"):
            self.plan()

    def test_a_stale_digest_refuses_and_writes_nothing(self) -> None:
        digest = self.plan().plan_digest
        self.github.state["repo"]["allow_rebase_merge"] = False
        with self.assertRaisesRegex(sd_standard.StandardRefusal, "changed since the preview"):
            self.run_verb(apply=True, digest=digest)
        self.assertEqual(self.github.writes, [])
        self.assertEqual(self.row()["managed"], 0)

    def test_the_previewed_digest_applies(self) -> None:
        _, preview = self.run_verb()
        code, out = self.run_verb(apply=True, digest=preview["digest"])
        self.assertEqual(code, 0, out)
        self.assertTrue(out["applied"])

    def test_a_held_ship_lock_refuses_before_any_write(self) -> None:
        def held(slug: str):
            raise sd_standard.StandardRefusal(f"ship lock held for {slug}")
        with self.assertRaisesRegex(sd_standard.StandardRefusal, "ship lock held for example/widget"):
            self.run_verb(apply=True, lock=held)
        self.assertEqual(self.github.writes, [])

    # --- steps and failures ----------------------------------------------------

    def test_a_failed_step_stops_nothing_but_the_lane_steps(self) -> None:
        self.github = FakeGitHub(model(fail={"PATCH ": (422, "Validation Failed")}))
        code, out = self.run_verb(apply=True)
        self.assertEqual(code, sd_standard.EXIT_FAILED)
        results = {(step["key"], step["subject"]): step.get("result") for step in out["steps"]}
        self.assertTrue(results[("G2", "Squash commits")].startswith("failed: Squash commits: Validation Failed"))
        self.assertIn("; live: change", results[("G2", "Squash commits")])
        self.assertEqual(results[("G9", "Actions")], "changed")
        self.assertEqual(results[("D3", "ci")], "changed")
        self.assertTrue(results[("D1", "managed")].startswith("held"))
        self.assertEqual(self.row()["managed"], 0)
        self.github.state["fail"] = {}
        code, out = self.run_verb(apply=True)
        self.assertEqual(code, 0, out)
        self.assertNotIn("change", self.states(self.plan()))

    def test_a_tracked_jenkinsfile_keeps_ci_off_the_local_gate(self) -> None:
        """sd:11975: a repository whose checks run in Jenkins keeps `ci` github; one the operator moved to
        local stays local. An untracked Jenkinsfile, or one under another name, is no Jenkins repository."""
        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                           env=clean_environment())

        def d3() -> tuple[str, str]:
            step = next(step for step in self.plan().steps if step.key == "D3")
            return step.state, step.detail

        (self.root / "Jenkinsfile.old").write_text("pipeline {}\n")
        git("add", "Jenkinsfile.old")
        git("-c", "user.name=operator", "-c", "user.email=operator@example.test", "commit", "-qm", "old")
        (self.root / "Jenkinsfile").write_text("pipeline {}\n")
        self.assertEqual(d3()[0], "change", "an untracked Jenkinsfile counts for nothing")
        git("add", "Jenkinsfile")
        git("-c", "user.name=operator", "-c", "user.email=operator@example.test", "commit", "-qm", "ci")
        state, detail = d3()
        self.assertEqual(state, "skip")
        self.assertIn("Jenkinsfile", detail)
        code, out = self.run_verb(apply=True)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.row()["ci"], "github")
        from sd_db import repos

        repos.set_ci(self.connection, str(self.root), "local")
        self.assertEqual(d3()[0], "ok")

    def test_a_repository_kept_off_the_local_gate_gets_no_step_that_needs_it(self) -> None:
        """Review of build/sd-2969: where D3 keeps `ci` (a tracked Jenkinsfile, or declared jenkins checks),
        nothing posts `sd/local-gate`. So G1 must not require it, G9 must not turn the workflows off, and the
        stamp plans for the `ci` the row keeps."""
        from sd_db import repos

        def kept(why: str, ci: str) -> None:
            before = copy.deepcopy(self.github.state)
            steps = {step.key: step for step in self.plan().steps if step.key in ("G1", "G9")}
            self.assertEqual({key: step.state for key, step in steps.items()}, {"G1": "skip", "G9": "skip"}, why)
            self.assertIn(sd_standard.CONTEXT, steps["G1"].detail)
            self.assertEqual(self.stamp.ci, ci, why)
            code, out = self.run_verb(apply=True)
            self.assertEqual(code, 0, out)
            gate = [entry for entry in self.github.writes
                    if "/protection" in entry[1] or "/actions/" in entry[1]]
            self.assertEqual(gate, [], why)
            for part in ("classic", "actions", "workflows"):
                self.assertEqual(self.github.state[part], before[part], why)
            self.assertNotIn("change", self.states(self.plan()), why)
            # Lane review of sd:11975: with no protection set up, runner_merge=auto made every merge refuse.
            self.assertNotEqual(repos.policy_merge(self.row()["declarations"]), "auto", why)

        (self.root / "Jenkinsfile").write_text("pipeline {}\n")
        for args in (("add", "Jenkinsfile"), ("-c", "user.name=operator", "-c",
                                               "user.email=operator@example.test", "commit", "-qm", "ci")):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                           env=clean_environment())
        kept("a tracked Jenkinsfile", "github")
        self.github = FakeGitHub(model())
        repos.set_declaration(self.connection, str(self.root), "policy", {
            "ci": {"provider": "jenkins", "url": "http://127.0.0.1:10168", "job": "team/widget/PR-{pr}"}})
        kept("declared jenkins checks", "jenkins")

    def test_a_run_stopped_after_any_step_finishes_on_the_next(self) -> None:
        first = self.plan()
        changes = [(step.key, step.subject) for step in first.steps if step.state == "change"]
        for stop in range(len(changes)):
            with self.subTest(stop=changes[stop]):
                self.setUp()
                plan = self.plan()
                done = [step for step in plan.steps if step.state == "change"][:stop + 1]
                for step in done:
                    step.write()
                left = [(step.key, step.subject) for step in self.plan().steps if step.state == "change"]
                self.assertEqual(left, changes[stop + 1:])
                self.run_verb(apply=True)
                self.assertNotIn("change", self.states(self.plan()))

    # --- the checkout ----------------------------------------------------------

    def test_untracked_files_are_written_and_tracked_ones_filed_once(self) -> None:
        self.stamp.changes = [sd_fleet.Change("CLAUDE.local.md", "local", None, "block\n"),
                              sd_fleet.Change(".claude/settings.json", "tracked", None, "{}\n")]
        self.run_verb(apply=True)
        self.assertEqual((self.root / "CLAUDE.local.md").read_text(), "block\n")
        self.assertFalse((self.root / ".claude/settings.json").exists())
        plan = self.plan()
        self.assertEqual([step.state for step in plan.steps if step.subject == "tracked fleet files"], ["pending"])
        self.assertEqual([step.state for step in plan.steps if step.subject == "stamp item"], ["ok"])
        self.run_verb(apply=True)
        items = self.connection.execute("SELECT count(*) FROM item WHERE title = ?", (sd_standard.STAMP_TITLE,))
        self.assertEqual(items.fetchone()[0], 1)

    def test_a_checkout_off_its_default_branch_gets_no_file(self) -> None:
        self.branch = ("feature", "main")
        self.stamp.changes = [sd_fleet.Change("CLAUDE.local.md", "local", None, "block\n")]
        step = [step for step in self.plan().steps if step.subject == "CLAUDE.local.md"][0]
        self.assertEqual(step.state, "skip")
        self.run_verb(apply=True)
        self.assertFalse((self.root / "CLAUDE.local.md").exists())

    # --- the row ---------------------------------------------------------------

    def test_the_review_declaration_keeps_its_other_keys(self) -> None:
        from sd_db import repos

        repos.set_declaration(self.connection, str(self.root), "review", {"severity_floor": "high"})
        self.run_verb(apply=True)
        held = repos.declarations(self.connection, str(self.root))["review"]
        self.assertEqual(held, {"severity_floor": "high", "copilot_review": {"automatic_deep": False}})

    def test_lane_history_reads_as_used_before(self) -> None:
        from sd_db import workflow

        self.assertFalse(self.plan().used_before)
        workflow.capture_task(self.connection, title="shipped", repo=str(self.root), who="test")
        item = self.connection.execute("SELECT id FROM item WHERE title = 'shipped'").fetchone()[0]
        self.connection.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'status_change', ?)",
                                (item, "2026-10-21T00:00:00+00:00", "in_progress -> done by sd-ship: delivered"))
        self.connection.commit()
        self.assertTrue(self.plan().used_before)


class GithubMethod(unittest.TestCase):
    """`sd_protection.github_method` over GitHub answers of every shape (sd:15103)."""

    def test_odd_answers_pick_nothing_they_do_not_say(self) -> None:
        import sd_protection

        unread = {"rules": [], "rulesets": {}, "error": "HTTP 502"}
        empty = {"rules": [], "rulesets": {}, "error": ""}
        linear = {"rules": [{"type": "required_linear_history", "ruleset_id": 1}],
                  "rulesets": {1: {"id": 1, "enforcement": "active", "bypass_actors": []}}, "error": ""}
        every = dict.fromkeys(sd_protection.ALLOW_FIELD.values(), True)
        cases = [
            (None, empty, None), ([], empty, None), ("allow_squash_merge", empty, None),
            (every, unread, None), ({}, empty, None),
            ({"allow_squash_merge": "true", "allow_rebase_merge": 1}, empty, None),
            ({"allow_merge_commit": True, "allow_rebase_merge": False, "allow_squash_merge": False}, linear,
             None),
            ({"allow_merge_commit": True, "allow_rebase_merge": True, "allow_squash_merge": False}, linear,
             "rebase"),
            (every, empty, "squash"),
        ]
        for metadata, read, want in cases:
            with self.subTest(metadata=metadata, read=read["error"]):
                self.assertEqual(sd_protection.github_method(metadata, read), want)

    def test_an_incomplete_ruleset_answer_picks_nothing(self) -> None:
        """Review of sd:15103: a partial answer read as "every method allowed", and that answer was
        declared for good. A rule with no ruleset id, a ruleset with no known enforcement, and a
        pull_request rule whose method list is not a list of names are each an incomplete answer."""
        import sd_protection

        every = dict.fromkeys(sd_protection.ALLOW_FIELD.values(), True)
        rebase_only = {"type": "pull_request", "parameters": {"allowed_merge_methods": ["rebase"]}}
        active = {"id": 1, "enforcement": "active", "bypass_actors": []}
        cases = {
            "no ruleset id": ([dict(rebase_only)], {}),
            "ruleset id a string": ([dict(rebase_only, ruleset_id="1")], {}),
            "rule not an object": ([dict(rebase_only, ruleset_id=1), "pull_request"], {1: active}),
            "no enforcement": ([dict(rebase_only, ruleset_id=1)], {1: {"id": 1}}),
            "unknown enforcement": ([dict(rebase_only, ruleset_id=1)], {1: {"id": 1, "enforcement": "on"}}),
            "methods not a list": ([{"type": "pull_request", "ruleset_id": 1,
                                     "parameters": {"allowed_merge_methods": "rebase"}}], {1: active}),
            "methods not names": ([{"type": "pull_request", "ruleset_id": 1,
                                    "parameters": {"allowed_merge_methods": [None]}}], {1: active}),
            "parameters not an object": ([{"type": "pull_request", "ruleset_id": 1, "parameters": []}],
                                         {1: active}),
        }
        for name, (rules, rulesets) in cases.items():
            with self.subTest(name):
                read = {"rules": rules, "rulesets": rulesets, "error": ""}
                self.assertIsNone(sd_protection.github_method(every, read))
                self.assertTrue(sd_protection.ruleset_gap(read))
        # Review round 2 of sd:15103: an answer with no rules list, a rule with no type, and a pull_request
        # rule with no parameters or no method list each read as "every method allowed".
        missing = {
            "rules missing": (None, {}),
            "rules not a list": ({"type": "pull_request"}, {}),
            "rule with no type": ([{"ruleset_id": 1, "parameters": {"allowed_merge_methods": ["rebase"]}}],
                                  {1: active}),
            "no parameters": ([{"type": "pull_request", "ruleset_id": 1}], {1: active}),
            "no method list": ([{"type": "pull_request", "ruleset_id": 1,
                                 "parameters": {"required_approving_review_count": 1}}], {1: active}),
            # Ruling on sd:15103: a blank type is no type; `landing_rules` skipped it and picked squash.
            "rule with an empty type": ([dict(rebase_only, type="", ruleset_id=1)], {1: active}),
            "rule with a blank type": ([dict(rebase_only, type=" \n", ruleset_id=1)], {1: active}),
        }
        for name, (rules, rulesets) in missing.items():
            with self.subTest(name):
                read = {"rulesets": rulesets, "error": ""} | ({} if rules is None else {"rules": rules})
                self.assertIsNone(sd_protection.github_method(every, read))
                self.assertTrue(sd_protection.ruleset_gap(read))
        # Ruling on sd:15103 (declare only on a complete read): `read_rulesets` dropped a rules entry that
        # is no object before `ruleset_gap` saw it, and settings that leave a merge field out picked a
        # later method in the order.
        pages = {"rules": [None, dict(rebase_only, ruleset_id=1)], "ruleset": active}
        fetched = sd_protection.read_rulesets(
            lambda endpoint: (200, pages["rules"] if "/rules/" in endpoint else pages["ruleset"]),
            "repos/operator/example", "main")
        self.assertTrue(sd_protection.ruleset_gap(fetched))
        self.assertIsNone(sd_protection.github_method(every, fetched))
        complete = {"rules": [dict(rebase_only, ruleset_id=1)], "rulesets": {1: active}, "error": ""}
        for field in sd_protection.ALLOW_FIELD.values():
            with self.subTest(f"{field} not reported"):
                partial = {key: value for key, value in every.items() if key != field}
                self.assertIsNone(sd_protection.github_method(partial, complete))
                self.assertIn(field, sd_protection.declaration_gap(partial, complete))
        self.assertEqual(sd_protection.declaration_gap(every, complete), "")
        self.assertEqual((sd_protection.github_method(every, complete), sd_protection.ruleset_gap(complete)),
                         ("rebase", ""))


if __name__ == "__main__":
    unittest.main()
