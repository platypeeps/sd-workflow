"""Fixtures for `lib/sd_pack/sd_fleet.py`: `sd fleet stamp` over throwaway repositories.

Every repository here is a temporary git checkout with a github.com origin
URL that is never contacted: `origin/HEAD` is a local ref the fixture sets,
and nothing fetches. The repository rows are handed in; the one row the stamp
reads, the `status` declaration (sd:5109), lives in a database under the
fixture's scratch `HOME`.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))
    sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))

import sd_fleet  # noqa: E402
import sd_install  # noqa: E402
import sd_lib  # noqa: E402
import sd_setup_github  # noqa: E402
import sd_setup_guard  # noqa: E402
import sd_workflow_files  # noqa: E402

from tests.row_seed import seed_declaration  # noqa: E402

#: The real lookup, which `Fleet.setUp` replaces so no test reaches GitHub.
SIGNED_IN_OWNER = sd_fleet.signed_in_owner

PIN = "1" * 40
CI = "name: ci\non:\n  pull_request:\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: true\n"


def git(root: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


def args(**overrides) -> argparse.Namespace:
    values = {"dry_run": True, "only": [], "pin": PIN, "json": False}
    values.update(overrides)
    return argparse.Namespace(**values)


CLASSIC = "repos/{owner}/{repo}/branches/main/protection"
RULES = "repos/{owner}/{repo}/rules/branches/main?per_page=30&page=1"
#: What `gh api` says, as `sd_lib.gh_api` passes it on, for an admin's bare branch.
NOT_PROTECTED = (None, "gh: Branch not protected (HTTP 404)")
GATING_RULESET = {7: {"id": 7, "name": "main", "enforcement": "active", "bypass_actors": []}}
PULL_REQUEST_RULE = {"type": "pull_request", "ruleset_id": 7,
                     "parameters": {"required_approving_review_count": 0}}


def remote(*, admin: bool = True, fork: bool = False, others: tuple[str, ...] = (),
           classic: tuple = NOT_PROTECTED, rules: tuple = ([], ""), rulesets: dict | None = None):
    """An `ask` seam answering the three ownership questions and the default
    branch's two protection reads; nothing reaches the network. The default
    is a branch GitHub positively reports unprotected: classic 404 to an
    admin, and no rule from any ruleset."""
    people = [{"login": "me", "permissions": {"push": True}}]
    people += [{"login": who, "permissions": {"push": True}} for who in others]
    answers = {sd_lib.VIEWER_QUERY: ({"login": "me"}, ""),
               sd_lib.REPOSITORY_QUERY: ({"full_name": "o/r", "fork": fork, "default_branch": "main",
                                          "permissions": {"admin": admin}}, ""),
               sd_lib.COLLABORATOR_QUERY: (people, ""),
               CLASSIC: classic, RULES: rules}
    for ruleset_id, value in (rulesets or {}).items():
        answers[f"repos/{{owner}}/{{repo}}/rulesets/{ruleset_id}"] = value if isinstance(value, tuple) else (value, "")
    return lambda endpoint, root: answers[endpoint]


def snapshot(root: pathlib.Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and ".git" not in p.relative_to(root).parts}


class Fleet(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        # `sd.fleet_owners` is a workflow database row (sd:3989), found under
        # `HOME`: an empty home here, or the operator's row decides the owners.
        self.home = self.tmp / "home"
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config")})
        patcher.start()
        self.addCleanup(patcher.stop)
        # With no owners set, the owner is the signed-in `gh` login: no network here.
        signed_in = mock.patch.object(sd_fleet, "signed_in_owner", lambda: ("example-org",))
        signed_in.start()
        self.addCleanup(signed_in.stop)

    def repo(self, name: str, files: dict[str, str] | None = None, *, owner: str = "example-org",
             local: str | None = None) -> tuple[pathlib.Path, str]:
        root = self.tmp / name
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.email", "t@example.com")
        git(root, "config", "user.name", "t")
        git(root, "config", "maintenance.auto", "false")
        remote = f"https://github.com/{owner}/{name}"
        git(root, "remote", "add", "origin", remote)
        for rel, text in {"README.md": "x\n", **(files or {})}.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, bytes):
                (root / rel).write_bytes(text)
            else:
                (root / rel).write_text(text, encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "init")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        if local is not None:
            (root / "CLAUDE.local.md").write_text(local, encoding="utf-8")
        return root, remote

    def declare(self, root: pathlib.Path, value: dict) -> None:
        """`root`'s `status` declaration, on its row in the scratch database (sd:5109)."""
        seed_declaration(self.home, root, "status", value)

    @staticmethod
    def declare_lines(plan: dict) -> list[str]:
        """The adapted lines that hand the operator an `sd db repo declare` command."""
        return [line for line in plan["adapted"] if "run: sd db repo declare" in line]

    def run_stamp(self, rows, cwd=None, ask=None, ci="github", **overrides) -> tuple[int, str]:
        out = io.StringIO()
        code = sd_fleet.fleet_stamp(args(**overrides), rows=lambda: rows, stream=out, cwd=cwd,
                                    ask=ask or remote(), ci=lambda root: ci)
        return code, out.getvalue()

    def plan(self, rows, cwd=None, ask=None, ci="github", **overrides) -> list[dict]:
        code, text = self.run_stamp(rows, cwd, ask, ci, json=True, **overrides)
        return json.loads(text)["repos"]


class DryRun(Fleet):
    def test_bare_repository_gets_every_file(self) -> None:
        root, remote = self.repo("bare")
        [plan] = self.plan([(root, remote)])
        paths = [change["path"] for change in plan["changes"]]
        self.assertEqual(paths, [".github/workflows/sd-review-route.yml", ".github/dependabot.yml",
                                 ".github/workflows/sd-check.yml", ".gitignore", "AGENTS.md", "CLAUDE.md",
                                 ".claude/settings.json", "CLAUDE.local.md", "docs/dashboard"])
        self.assertIn(f"review-route@{PIN}", plan["changes"][0]["diff"])
        self.assertEqual(plan["refused"], [])
        [line] = self.declare_lines(plan)
        self.assertIn(f"sd db repo declare {root} status", line)

    def test_ci_local_lays_no_workflow_and_says_why(self) -> None:
        """sd:1843: `repo.ci = local` gets no route, guard or check workflow;
        the declaration, the ignore line and the local files are unchanged."""
        root, remote = self.repo("local-ci")
        [plan] = self.plan([(root, remote)], ci="local")
        paths = [change["path"] for change in plan["changes"]]
        self.assertEqual(paths, [".gitignore", "AGENTS.md", "CLAUDE.md", ".claude/settings.json", "CLAUDE.local.md",
                                 "docs/dashboard"])
        [line] = [line for line in plan["adapted"] if line.startswith("workflows: none laid")]
        self.assertIn("repo.ci is local", line)
        self.assertIn("sd/local-gate", line)

    def test_ci_local_names_the_removal_of_a_tracked_route_workflow(self) -> None:
        """Its absence is not drift under `repo.ci = local`; its presence is a
        dead file, and the plan names the supported way to remove it."""
        root, remote = self.repo("local-route", {sd_fleet.ROUTE_PATH: "name: sd-review route\n"})
        [plan] = self.plan([(root, remote)], ci="local")
        self.assertNotIn(sd_fleet.ROUTE_PATH, [change["path"] for change in plan["changes"]])
        [line] = [line for line in plan["adapted"] if line.startswith(sd_fleet.ROUTE_PATH)]
        self.assertIn("sd-review setup-github --remove", line)

    def test_ci_github_lays_the_workflows_as_before(self) -> None:
        root, remote = self.repo("github-ci")
        [plan] = self.plan([(root, remote)], ci="github")
        paths = [change["path"] for change in plan["changes"]]
        self.assertIn(sd_fleet.ROUTE_PATH, paths)
        self.assertIn(sd_fleet.CHECK_PATH, paths)
        self.assertFalse(any("repo.ci" in line for line in plan["adapted"]))

    def test_dry_run_writes_nothing(self) -> None:
        root, remote = self.repo("quiet")
        before = snapshot(root)
        code, text = self.run_stamp([(root, remote)])
        self.assertEqual(code, sd_fleet.EXIT_OK)
        self.assertEqual(snapshot(root), before)
        self.assertFalse((root / "docs" / "dashboard").exists())
        self.assertIn("dry run: nothing was written", text)

    def test_diff_is_against_origin_head_not_the_checkout(self) -> None:
        root, remote = self.repo("stale", {".gitignore": "docs/dashboard/\n"})
        (root / ".gitignore").write_text("", encoding="utf-8")  # the working tree says otherwise
        [plan] = self.plan([(root, remote)])
        self.assertNotIn(".gitignore", [change["path"] for change in plan["changes"]])

    def test_existing_pull_request_workflow_is_kept_and_no_check_is_laid(self) -> None:
        root, remote = self.repo("ci", {".github/workflows/ci.yml": CI})
        [plan] = self.plan([(root, remote)])
        self.assertNotIn(sd_fleet.CHECK_PATH, [change["path"] for change in plan["changes"]])
        self.assertTrue(any(line.startswith(sd_fleet.CHECK_PATH) for line in plan["adapted"]))

    def test_an_existing_check_workflow_is_never_replaced(self) -> None:
        own = CI.replace("name: ci", "name: sd-check").replace("- run: true", "- run: npm test")
        root, remote = self.repo("owned-check", {sd_fleet.CHECK_PATH: own})
        [plan] = self.plan([(root, remote)])
        self.assertNotIn(sd_fleet.CHECK_PATH, [change["path"] for change in plan["changes"]])
        self.assertTrue(any(line.startswith(f"{sd_fleet.CHECK_PATH}: kept as written") for line in plan["adapted"]))

    def test_a_route_workflow_at_an_older_pin_gets_the_new_pin(self) -> None:
        old = sd_setup_github.workflow_text(sd_setup_github.action_reference("a" * 40))
        root, remote = self.repo("old-pin", {sd_fleet.ROUTE_PATH: old})
        [plan] = self.plan([(root, remote)])
        [route] = [change for change in plan["changes"] if change["path"] == sd_fleet.ROUTE_PATH]
        self.assertIn(f"review-route@{PIN}", route["diff"])
        self.assertFalse(any(line.startswith(sd_fleet.ROUTE_PATH) for line in plan["refused"]))

    def test_the_check_workflow_fails_a_run_whose_checkout_is_not_its_head(self) -> None:
        """sd:1818: the check workflow carries the route workflow's head check, after its checkout."""
        text = sd_fleet.check_workflow_text()
        check = text.index(sd_setup_guard.HEAD_CHECK_STEP)
        self.assertLess(text.index("- name: Check out the pull request"), check)
        self.assertLess(check, text.index("- name: The diff has no whitespace errors"))

    def test_workflows_laid_before_the_head_check_move_forward(self) -> None:
        """sd:1818: a stamped file as the stamp wrote it before the head check
        is the pack's own text, so the stamp replaces it; neither is refused
        nor kept as the repository's."""
        old_route = sd_setup_github.workflow_text(sd_setup_github.action_reference("a" * 40))
        root, remote = self.repo("pre-1818", {
            sd_fleet.ROUTE_PATH: old_route.replace(sd_setup_guard.HEAD_CHECK_STEP, ""),
            sd_fleet.CHECK_PATH: sd_fleet.check_workflow_text().replace(sd_setup_guard.HEAD_CHECK_STEP, "")})
        [plan] = self.plan([(root, remote)])
        changed = {change["path"]: change["diff"] for change in plan["changes"]}
        for path in (sd_fleet.ROUTE_PATH, sd_fleet.CHECK_PATH):
            with self.subTest(path=path):
                self.assertIn("+          HEAD_SHA: ${{ github.event.pull_request.head.sha }}", changed[path])
                self.assertFalse(any(line.startswith(path) for line in plan["refused"] + plan["adapted"]))

    def test_a_customised_route_workflow_is_refused_not_replaced(self) -> None:
        # #1169 review: a job the repository added to the route workflow was
        # dropped by a routine stamp, where setup-github refuses without --force.
        own = sd_setup_github.workflow_text(sd_setup_github.action_reference(PIN)) + (
            "  security-check:\n    runs-on: ubuntu-latest\n    steps:\n      - run: true\n")
        root, remote = self.repo("own-route", {sd_fleet.ROUTE_PATH: own})
        [plan] = self.plan([(root, remote)])
        self.assertNotIn(sd_fleet.ROUTE_PATH, [change["path"] for change in plan["changes"]])
        [refused] = [line for line in plan["refused"] if line.startswith(sd_fleet.ROUTE_PATH)]
        self.assertIn("--force", refused)

    def test_employer_repository_gets_no_unprotected_declaration(self) -> None:
        root, remote = self.repo("work", owner="employer-org")
        [plan] = self.plan([(root, remote)])
        self.assertEqual(self.declare_lines(plan), [])
        self.assertTrue(any("protection stands" in line for line in plan["adapted"]))

    def test_co_owned_repository_gets_files_but_no_declaration(self) -> None:
        root, remote_url = self.repo("shared")
        [plan] = self.plan([(root, remote_url)], ask=remote(others=("colleague",)))
        paths = [change["path"] for change in plan["changes"]]
        self.assertIn(sd_fleet.ROUTE_PATH, paths)
        self.assertEqual(self.declare_lines(plan), [])

    def test_fork_or_unadministered_remote_gets_no_tracked_file(self) -> None:
        for name, ask in (("fork", remote(fork=True)), ("visitor", remote(admin=False))):
            root, remote_url = self.repo(name)
            [plan] = self.plan([(root, remote_url)], ask=ask)
            self.assertEqual({change["where"] for change in plan["changes"]}, {"local"}, name)
            self.assertTrue(plan["refused"][0].startswith("tracked files:"), name)

    def test_declared_gaps_are_kept_in_the_command_that_adds_the_unprotected_one(self) -> None:
        gaps = [{"id": gap, "state": state, "because": f"ruleset gap {gap} (#566)", "since": "2026-09-24", "until": "u"}
                for gap, state in (("reviews", {"required_approving_review_count": 0}),
                                   ("bypass", {"bypass": ["main (#42): DeployKey (always)"]}), ("strict", {"strict": False}))]
        root, remote = self.repo("system")
        self.declare(root, {"accepted_gaps": gaps})
        [plan] = self.plan([(root, remote)])
        [line] = self.declare_lines(plan)
        words = shlex.split(line.split("run: ", 1)[1])
        self.assertEqual(words[:6], ["sd", "db", "repo", "declare", str(root), "status"])
        self.assertEqual(json.loads(words[6]), {"accepted_gaps": [*gaps, sd_fleet.UNPROTECTED_ENTRY]})
        self.assertEqual(sd_workflow_files.parse_acknowledgements(json.loads(words[6]))[1], [])

    def test_a_row_that_already_accepts_the_gap_is_kept(self) -> None:
        root, remote = self.repo("declared")
        self.declare(root, {"accepted_gaps": [sd_fleet.UNPROTECTED_ENTRY]})
        [plan] = self.plan([(root, remote)])
        self.assertEqual(self.declare_lines(plan), [])
        self.assertTrue(any(line.startswith(f"{sd_fleet.STATUS_DECLARATION}: kept as declared")
                            for line in plan["adapted"]), plan["adapted"])

    def test_a_status_file_in_the_tree_is_not_read(self) -> None:
        """sd:5109: `.github/sd-status.json` is retired; only the row declares a gap."""
        current = json.dumps({"accepted_gaps": [sd_fleet.UNPROTECTED_ENTRY]}) + "\n"
        root, remote = self.repo("old-file", {".github/sd-status.json": current})
        [plan] = self.plan([(root, remote)])
        self.assertEqual(len(self.declare_lines(plan)), 1)
        self.assertNotIn(".github/sd-status.json", [change["path"] for change in plan["changes"]])

    def test_repository_that_forbids_ci_gets_no_workflow(self) -> None:
        declared = {"accepted_gaps": [{
            "id": "unprotected", "state": {"branch_protection": False},
            "because": "One account pushes, and CLAUDE.md forbids adding CI to it.",
            "since": "2026-09-21", "until": "u"}]}
        shapes = {"hoa": ({}, declared),
                  "rule-only": ({"CLAUDE.md": "# rules\n\n- No CI, no Copilot on this repo. Don't add workflows.\n"},
                                None)}
        for name, (files, status) in shapes.items():
            root, remote = self.repo(name, files)
            if status is not None:
                self.declare(root, status)
            [plan] = self.plan([(root, remote)])
            paths = [change["path"] for change in plan["changes"]]
            for workflow in (sd_fleet.ROUTE_PATH, sd_fleet.DEPENDABOT_PATH, sd_fleet.CHECK_PATH):
                self.assertNotIn(workflow, paths, name)
            self.assertTrue(any(line.startswith("workflows: none laid") for line in plan["adapted"]), name)

    def test_malformed_status_is_refused(self) -> None:
        root, remote = self.repo("broken")
        self.declare(root, {"accepted_gaps": "nope"})
        code, _ = self.run_stamp([(root, remote)])
        [plan] = self.plan([(root, remote)])
        self.assertEqual(code, sd_fleet.EXIT_REFUSED)
        self.assertTrue(plan["refused"][0].startswith(f"tracked files: the {sd_fleet.STATUS_DECLARATION} does not read"))
        self.assertNotIn(sd_fleet.ROUTE_PATH, [change["path"] for change in plan["changes"]])

    def test_a_database_that_does_not_answer_refuses_the_tracked_half(self) -> None:
        """An unread declaration neither forbids CI nor permits proposing it (sd:5109)."""
        root, remote = self.repo("dark-row")
        unread = sd_lib.DatabaseUnreadable("the workflow database did not open")
        with mock.patch.object(sd_lib, "repo_declaration", side_effect=unread):
            [plan] = self.plan([(root, remote)])
        self.assertTrue(plan["refused"][0].startswith(f"tracked files: the {sd_fleet.STATUS_DECLARATION} does not read"))
        self.assertEqual({change["where"] for change in plan["changes"]}, {"local"})

    def test_settled_modes_get_no_tracked_file(self) -> None:
        for mode in ("guest", "minimal"):
            local = f"{sd_install.BLOCK_BEGIN}\n    mode: {mode}\n{sd_install.BLOCK_END}\n"
            root, remote = self.repo(mode, local=local)
            [plan] = self.plan([(root, remote)])
            self.assertEqual({change["where"] for change in plan["changes"]}, {"local"}, mode)
            self.assertIn(f"mode {mode}", plan["refused"][0])

    def test_the_pack_itself_names_no_pin_and_gets_no_guard(self) -> None:
        root, _ = self.repo("sd-ai-command-pack")
        [plan] = self.plan([(root, "git@github.com:platypeeps/sd-ai-command-pack.git")])
        paths = [change["path"] for change in plan["changes"]]
        self.assertNotIn(sd_fleet.DEPENDABOT_PATH, paths)
        self.assertIn(f"$/{sd_setup_github.ACTION_SUBPATH}", plan["changes"][0]["diff"])

    def test_the_renamed_pack_gets_no_guard_either(self) -> None:
        """sd:6027: the repository is `platypeeps/sd-workflow` now; its remote must still read as the pack."""
        root, _ = self.repo("sd-workflow")
        [plan] = self.plan([(root, "git@github.com:platypeeps/sd-workflow.git")])
        paths = [change["path"] for change in plan["changes"]]
        self.assertNotIn(sd_fleet.DEPENDABOT_PATH, paths)

    def test_local_block_keeps_the_operators_answers(self) -> None:
        local = f"mine\n\n{sd_install.BLOCK_BEGIN}\n    test: make unit\n{sd_install.BLOCK_END}\n"
        root, remote = self.repo("answers", local=local)
        [plan] = self.plan([(root, remote)])
        [change] = [c for c in plan["changes"] if c["path"] == "CLAUDE.local.md"]
        self.assertIn(" mine\n", change["diff"])
        self.assertIn(" " * 5 + "test: make unit", change["diff"])
        self.assertIn("+# Parallel work follows", change["diff"])

    def test_local_block_refresh_drops_no_operator_line(self) -> None:
        # The example-website shape: an older template block, the operator's
        # comment lines inside it, and notes outside it.
        block = "".join(line for line in sd_install.local_block_text("")[0].splitlines(keepends=True)
                        if "Parallel work" not in line)
        block = block.replace("    # test:", "    # `test` is declared because `npm run test` is the e2e suite.\n"
                                            "    # `npm run test:unit` is the local gate.\n"
                                            "    test: npm run test:unit\n    # test:", 1)
        local = f"# operator note above\n\n{block}\n# operator note below\n"
        root, remote = self.repo("example-website", local=local)
        [plan] = self.plan([(root, remote)])
        [change] = [c for c in plan["changes"] if c["path"] == "CLAUDE.local.md"]
        removed = [line for line in change["diff"].splitlines() if line.startswith("-") and not line.startswith("---")]
        self.assertEqual(removed, [])
        after, _ = sd_fleet.additive_block(local, sd_install.local_block_text(local)[0])
        self.assertIn("+# Parallel work follows", change["diff"])
        self.assertTrue(after.startswith("# operator note above\n\n" + sd_install.BLOCK_BEGIN))
        self.assertTrue(after.endswith(sd_install.BLOCK_END + "\n\n# operator note below\n"))
        rendered = sd_install.local_block_text(after)[0]
        self.assertEqual(sd_fleet.additive_block(after, rendered)[0], after)

    def test_block_merge_takes_nothing_outside_the_markers(self) -> None:
        begin, end = sd_install.BLOCK_BEGIN, sd_install.BLOCK_END
        current = f"outside\n{begin}\n    mine: 1\n{end}\n"
        rendered = f"new outside\noutside\n{begin}\n    template: 2\n    mine: 1\n{end}\ntrailer\n"
        merged, kept = sd_fleet.additive_block(current, rendered)
        self.assertEqual(merged, f"outside\n{begin}\n    template: 2\n    mine: 1\n{end}\n")
        self.assertEqual(kept, 0)

    def test_only_selects_by_name_and_refuses_a_repository_outside_the_rows(self) -> None:
        one, remote_one = self.repo("one")
        two, remote_two = self.repo("two")
        [plan] = self.plan([(one, remote_one), (two, remote_two)], only=["example-org/two"])
        self.assertEqual(plan["repo"], str(two))
        with self.assertRaises(sd_fleet.FleetRefusal):
            self.run_stamp([(one, remote_one)], only=["example-org/manual"])

    def test_template_block_names_parallel_work_and_the_dashboard(self) -> None:
        self.assertIn('"Parallel work" section: one writer per checkout', sd_install.DEFAULT_BLOCK_BODY)
        self.assertIn("docs/dashboard/", sd_install.DEFAULT_BLOCK_BODY)


class SettingsBaseline(Fleet):
    """sd:1661, ruling #6991: one `.claude/settings.json` baseline per repository class.

    Owned and co-owned repositories carry it tracked; a guest repository
    carries none of the framework's files, so it goes into the untracked
    `.claude/settings.local.json` there. The rules are the same everywhere.
    """

    def changes(self, plan: dict) -> dict[str, dict]:
        return {change["path"]: change for change in plan["changes"]}

    def test_owned_and_co_owned_repositories_get_the_tracked_file(self) -> None:
        for name, ask in (("owned", remote()), ("co-owned", remote(others=("colleague",)))):
            with self.subTest(name):
                root, remote_url = self.repo(name)
                [plan] = self.plan([(root, remote_url)], ask=ask)
                changes = self.changes(plan)
                self.assertEqual(changes[sd_fleet.SETTINGS_PATH]["where"], "tracked")
                self.assertEqual(changes[sd_fleet.SETTINGS_PATH]["action"], "create")
                self.assertNotIn(sd_fleet.LOCAL_SETTINGS_PATH, changes)

    def test_a_guest_repository_gets_the_untracked_file_only(self) -> None:
        local = f"{sd_install.BLOCK_BEGIN}\n    mode: guest\n{sd_install.BLOCK_END}\n"
        shapes = (("guest", remote(), local), ("fork", remote(fork=True), None),
                  ("visitor", remote(admin=False), None))
        for name, ask, block in shapes:
            with self.subTest(name):
                root, remote_url = self.repo(name, local=block)
                [plan] = self.plan([(root, remote_url)], ask=ask)
                changes = self.changes(plan)
                self.assertEqual(changes[sd_fleet.LOCAL_SETTINGS_PATH]["where"], "local")
                self.assertNotIn(sd_fleet.SETTINGS_PATH, changes)

    def test_the_baseline_denies_reading_secrets_and_grants_nothing(self) -> None:
        written = json.loads(sd_fleet.settings_text(None))
        self.assertEqual(written, {"permissions": {"deny": list(sd_fleet.SECRET_READ_DENY)}})
        for rule in ("Read(//**/.env)", "Read(//**/.env.*.local)", "Read(//**/secrets/**)", "Read(~/.ssh/**)"):
            self.assertIn(rule, sd_fleet.SECRET_READ_DENY)
        self.assertTrue(all(rule.startswith("Read(") for rule in sd_fleet.SECRET_READ_DENY))
        # A committed example file is documentation an agent has to read.
        self.assertNotIn("Read(//**/.env.*)", sd_fleet.SECRET_READ_DENY)

    def test_home_secrets_are_denied_outside_the_project(self) -> None:
        """sd:2982: `Read(/**/.netrc)` anchors at the project, so it never
        matched `~/.netrc`. `//` anchors at the filesystem root, which holds
        the project too, so one rule covers both."""
        for name in (".netrc", ".pypirc", ".env"):
            with self.subTest(name=name):
                self.assertIn(f"Read(//**/{name})", sd_fleet.SECRET_READ_DENY)
                self.assertNotIn(f"Read(/**/{name})", sd_fleet.SECRET_READ_DENY)

    def test_every_rule_is_anchored_away_from_the_current_directory(self) -> None:
        """Review round 1: `Read(**/.env)` binds at and under the session's
        current directory, so a session started in a subdirectory could read
        the root `.env`. `//` anchors at the filesystem root, `~/` at home;
        a single `/` anchors at the project and misses home (sd:2982)."""
        for rule in sd_fleet.SECRET_READ_DENY:
            with self.subTest(rule=rule):
                self.assertRegex(rule, r"^Read\((//|~/)")

    def test_a_settings_file_that_does_not_decode_refuses_that_repository_only(self) -> None:
        """Review round 1: a non-UTF-8 file aborted the whole dry run."""
        root, remote_url = self.repo("bytes")
        (root / ".claude").mkdir()
        (root / sd_fleet.SETTINGS_PATH).write_bytes(b'{"permissions": "\xff"}\n')
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "bytes")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        local = f"{sd_install.BLOCK_BEGIN}\n    mode: guest\n{sd_install.BLOCK_END}\n"
        guest, guest_url = self.repo("guest-bytes", local=local)
        (guest / ".claude").mkdir()
        (guest / sd_fleet.LOCAL_SETTINGS_PATH).write_bytes(b"\xff\n")
        other, other_url = self.repo("fine")
        plans = self.plan([(root, remote_url), (guest, guest_url), (other, other_url)])
        for plan, path in zip(plans, (sd_fleet.SETTINGS_PATH, sd_fleet.LOCAL_SETTINGS_PATH, None), strict=True):
            with self.subTest(repo=plan["repo"]):
                refused = [line for line in plan["refused"] if path and line.startswith(f"{path}: unreadable")]
                self.assertEqual(len(refused), 1 if path else 0, plan["refused"])
                self.assertNotIn(path, self.changes(plan))

    def test_an_existing_file_keeps_its_rules_and_gains_the_missing_ones(self) -> None:
        current = json.dumps({"env": {"A": "1"}, "permissions": {
            "allow": ["Bash(make check)"], "deny": ["Bash(gh issue create:*)", "Read(//**/.env)"]}}, indent=4) + "\n"
        after = json.loads(sd_fleet.settings_text(current))
        self.assertEqual(after["env"], {"A": "1"})
        self.assertEqual(after["permissions"]["allow"], ["Bash(make check)"])
        deny = after["permissions"]["deny"]
        self.assertEqual(deny[:2], ["Bash(gh issue create:*)", "Read(//**/.env)"])
        self.assertEqual(sorted(deny[2:] + ["Read(//**/.env)"]), sorted(sd_fleet.SECRET_READ_DENY))

    def test_a_file_that_already_carries_the_rules_is_left_byte_for_byte(self) -> None:
        current = json.dumps({"permissions": {"deny": list(reversed(sd_fleet.SECRET_READ_DENY))}}, indent=8) + "\n"
        self.assertEqual(sd_fleet.settings_text(current), current)
        root, remote_url = self.repo("settled", {sd_fleet.SETTINGS_PATH: current})
        [plan] = self.plan([(root, remote_url)])
        self.assertNotIn(sd_fleet.SETTINGS_PATH, self.changes(plan))

    def test_an_unreadable_file_is_refused_not_rewritten(self) -> None:
        for name, text in (("not-json", "{nope"), ("a-list", "[]\n"), ("deny-not-list", '{"permissions": {"deny": "x"}}')):
            with self.subTest(name):
                root, remote_url = self.repo(name, {sd_fleet.SETTINGS_PATH: text})
                [plan] = self.plan([(root, remote_url)])
                self.assertNotIn(sd_fleet.SETTINGS_PATH, self.changes(plan))
                self.assertTrue(any(line.startswith(f"{sd_fleet.SETTINGS_PATH}: unreadable") for line in plan["refused"]),
                                plan["refused"])

    def test_a_tracked_local_settings_file_in_a_guest_repository_is_refused(self) -> None:
        local = f"{sd_install.BLOCK_BEGIN}\n    mode: guest\n{sd_install.BLOCK_END}\n"
        root, remote_url = self.repo("tracked-local", local=local)
        (root / sd_fleet.LOCAL_SETTINGS_PATH).parent.mkdir()
        (root / sd_fleet.LOCAL_SETTINGS_PATH).write_text("{}\n", encoding="utf-8")
        git(root, "add", "--force", sd_fleet.LOCAL_SETTINGS_PATH)  # a global excludes file may ignore it
        git(root, "commit", "-q", "-m", "track it")
        [plan] = self.plan([(root, remote_url)])
        self.assertNotIn(sd_fleet.LOCAL_SETTINGS_PATH, self.changes(plan))
        self.assertTrue(any(line.startswith(f"{sd_fleet.LOCAL_SETTINGS_PATH}: tracked") for line in plan["refused"]))

    def test_a_repository_may_exempt_the_file(self) -> None:
        exempt = json.dumps({"exempt": [sd_fleet.SETTINGS_PATH]}) + "\n"
        root, remote_url = self.repo("declines", {sd_fleet.FLEET_PATH: exempt})
        [plan] = self.plan([(root, remote_url)])
        self.assertNotIn(sd_fleet.SETTINGS_PATH, self.changes(plan))
        self.assertIn(f"{sd_fleet.SETTINGS_PATH}: exempt by {sd_fleet.FLEET_PATH}; not proposed", plan["adapted"])


class Write(Fleet):
    def worktree(self, root: pathlib.Path, branch: str) -> pathlib.Path:
        into = self.tmp / f"{root.name}-wt"
        git(root, "worktree", "add", "-q", "-b", branch, str(into), "origin/main")
        return into

    def test_write_then_rerun_changes_nothing(self) -> None:
        root, remote = self.repo("stamped")
        into = self.worktree(root, "chore/stamp")
        code, _ = self.run_stamp([(root, remote)], cwd=into, dry_run=False)
        self.assertEqual(code, sd_fleet.EXIT_OK)
        self.assertTrue((into / sd_fleet.CHECK_PATH).is_file())
        self.assertEqual(json.loads((into / sd_fleet.SETTINGS_PATH).read_text(encoding="utf-8")),
                         {"permissions": {"deny": list(sd_fleet.SECRET_READ_DENY)}})
        self.assertTrue((into / "docs" / "dashboard").is_dir())
        self.assertIn(sd_install.BLOCK_BEGIN, (into / "CLAUDE.local.md").read_text(encoding="utf-8"))
        self.assertFalse((root / sd_fleet.CHECK_PATH).exists())  # only the checkout the caller stands in
        [again] = self.plan([(root, remote)], cwd=into, dry_run=False)
        self.assertEqual(again["changes"], [])

    def test_default_branch_gets_the_untracked_files_only(self) -> None:
        root, remote = self.repo("main-only")
        before = git(root, "status", "--porcelain", "--untracked-files=no")
        [plan] = self.plan([(root, remote)], cwd=root, dry_run=False)
        self.assertEqual({change["where"] for change in plan["changes"]}, {"local"})
        self.assertTrue(any("default branch" in line for line in plan["adapted"]))
        self.assertFalse((root / sd_fleet.CHECK_PATH).exists())
        self.assertTrue((root / "CLAUDE.local.md").is_file())
        self.assertEqual(git(root, "status", "--porcelain", "--untracked-files=no"), before)

    def test_a_guest_or_minimal_checkout_gets_its_local_files_and_no_tracked_one(self) -> None:
        """sd:16280: the class refusal is about tracked files, so it must not hold back the untracked ones."""
        def old(mode: str) -> str:
            return f"mine\n\n{sd_install.BLOCK_BEGIN}\n    mode: {mode}\n{sd_install.BLOCK_END}\n"

        shapes = (("guest", remote(), old("guest")), ("minimal", remote(), old("minimal")),
                  ("fork", remote(fork=True), None), ("visitor", remote(admin=False), None))
        for name, ask, local in shapes:
            with self.subTest(name):
                root, url = self.repo(name, local=local)
                into = self.worktree(root, "chore/stamp")
                if local:
                    (into / "CLAUDE.local.md").write_text(local, encoding="utf-8")
                code, _ = self.run_stamp([(root, url)], cwd=into, ask=ask, dry_run=False)
                self.assertEqual(code, sd_fleet.EXIT_REFUSED)  # the tracked files are still refused, and said so
                block = (into / "CLAUDE.local.md").read_text(encoding="utf-8")
                self.assertIn("# Parallel work follows", block)
                self.assertEqual(block.startswith("mine\n"), bool(local))
                self.assertEqual(set(snapshot(into)) - {".git"},
                                 {"README.md", "CLAUDE.local.md", sd_fleet.LOCAL_SETTINGS_PATH})
                [again] = self.plan([(root, url)], cwd=into, ask=ask, dry_run=False)
                self.assertEqual(again["changes"], [])

    def test_any_other_refusal_still_writes_nothing(self) -> None:
        """A remote that did not answer names no class, and a half-open block or a bad exemption file is a fault."""
        guest = f"{sd_install.BLOCK_BEGIN}\n    mode: guest\n"
        shapes = (("silent", lambda endpoint, root: (None, "gh: no network"), None, {}),
                  ("half-open", remote(), guest, {}),
                  ("bad-exempt", remote(), f"{guest}{sd_install.BLOCK_END}\n", {sd_fleet.FLEET_PATH: "{nope"}))
        for name, ask, local, files in shapes:
            with self.subTest(name):
                root, url = self.repo(name, files, local=local)
                before = snapshot(root)
                code, _ = self.run_stamp([(root, url)], cwd=root, ask=ask, dry_run=False)
                self.assertEqual((code, snapshot(root)), (sd_fleet.EXIT_REFUSED, before))

    def test_local_settings_with_a_duplicate_key_are_refused_and_left_whole(self) -> None:
        """sd:16280 lane review: the parser keeps the last of two equal keys, so a rewrite dropped the first."""
        block = f"{sd_install.BLOCK_BEGIN}\n    mode: guest\n{sd_install.BLOCK_END}\n"
        for name, text in (("top", '{"env": {"A": "1"}, "env": {"B": "2"}}\n'),
                           ("nested", '{"permissions": {"allow": ["Bash(a)"], "allow": ["Bash(b)"]}}\n')):
            with self.subTest(name):
                root, url = self.repo(name, local=block)
                settings = root / sd_fleet.LOCAL_SETTINGS_PATH
                settings.parent.mkdir()
                settings.write_text(text, encoding="utf-8")
                before = snapshot(root)
                code, out = self.run_stamp([(root, url)], cwd=root, dry_run=False)
                self.assertEqual(settings.read_text(encoding="utf-8"), text)
                self.assertEqual((code, snapshot(root)), (sd_fleet.EXIT_REFUSED, before))
                self.assertIn(f"{sd_fleet.LOCAL_SETTINGS_PATH}: unreadable (duplicate JSON object key)", out)

    def old_block(self, body: str) -> str:
        """A file whose block carries the markers the installer wrote until 2026-09-06, which no reader finds."""
        begin, end = (old for old, _ in sd_install.LEGACY_BLOCK_MARKERS)
        return f"above\n\n{begin}\n{body}{end}\nbelow\n"

    def test_a_legacy_block_keeps_the_operators_notes_and_reads(self) -> None:
        """sd:16280 review: the refresh of an old-marker block rebuilt it from the template, comments gone."""
        prose = [line for line in sd_install.LEGACY_BLOCK_PROSE if "WORKFLOW.md" not in line]
        local = self.old_block("\n".join(prose) + "\n\n    mode: full\n    mode: guest\n"
                               "    # the unit suite: the default runs e2e\n    test: make old\n    test: make unit\n"
                               "    check: <the command that verifies this repo, e.g. `make check`>\n    # last note\n")
        root, url = self.repo("legacy", local=local)
        code, _ = self.run_stamp([(root, url)], cwd=root, ask=remote(fork=True), dry_run=False)
        self.assertEqual(code, sd_fleet.EXIT_REFUSED)  # the tracked files only
        text = (root / "CLAUDE.local.md").read_text(encoding="utf-8")
        for note in ("    # the unit suite: the default runs e2e\n", "    # test: make old\n", "    # last note\n"):
            self.assertIn(note, text)
        self.assertEqual((text.startswith("above\n\n"), text.endswith("\nbelow\n")), (True, True))
        self.assertIn("# Parallel work follows", text)
        # The old prose and the placeholder stay out: live, one stops the reader and the other is an answer.
        self.assertEqual(sd_lib.parse_local_block(text), {"mode": "guest", "test": "make unit"})
        [again] = self.plan([(root, url)], cwd=root, ask=remote(fork=True), dry_run=False)
        self.assertEqual(again["changes"], [])

    def test_a_legacy_block_line_the_reader_refuses_is_refused_and_left_whole(self) -> None:
        """A mistyped denial must neither vanish nor turn into a comment, so the operator fixes it."""
        root, url = self.repo("mistyped", local=self.old_block('    mode: guest\n    reviewers ""\n'))
        before = snapshot(root)
        code, out = self.run_stamp([(root, url)], cwd=root, ask=remote(fork=True), dry_run=False)
        self.assertEqual((code, snapshot(root)), (sd_fleet.EXIT_REFUSED, before))
        self.assertIn("CLAUDE.local.md: the old block has a line that is neither", out)

    def test_master_without_origin_head_is_a_default_branch(self) -> None:
        root, remote_url = self.repo("old")
        git(root, "branch", "-m", "main", "master")
        git(root, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        [plan] = self.plan([(root, remote_url)], cwd=root, dry_run=False)
        self.assertEqual({change["where"] for change in plan["changes"]}, {"local"})

    def test_write_refuses_a_checkout_outside_the_auto_rows(self) -> None:
        root, remote = self.repo("one")
        other, _ = self.repo("two")
        with self.assertRaisesRegex(sd_fleet.FleetRefusal, "not a checkout of a runner_merge=auto"):
            self.run_stamp([(root, remote)], cwd=other, dry_run=False)

    def test_write_takes_no_selection(self) -> None:
        root, remote = self.repo("unnamed")
        with self.assertRaisesRegex(sd_fleet.FleetRefusal, "--only"):
            self.run_stamp([(root, remote)], cwd=root, dry_run=False, only=["example-org/unnamed"])


class LiveProtection(Fleet):
    """The `unprotected` declaration goes only where GitHub positively says so (sd:1655)."""

    def declared(self, ask) -> tuple[dict, list[str]]:
        root, remote_url = self.repo(f"r{len(list(self.tmp.iterdir()))}")
        [plan] = self.plan([(root, remote_url)], ask=ask)
        return plan, [change["path"] for change in plan["changes"]]

    def test_unprotected_remote_gets_the_declaration(self) -> None:
        plan, paths = self.declared(remote())
        self.assertEqual(len(self.declare_lines(plan)), 1)
        self.assertEqual(plan["protection"], "unprotected")

    def test_a_ruleset_that_gates_no_merge_is_still_unprotected(self) -> None:
        deletion = {"type": "deletion", "ruleset_id": 7}
        plan, paths = self.declared(remote(rules=([deletion], ""), rulesets=GATING_RULESET))
        self.assertEqual(len(self.declare_lines(plan)), 1)
        self.assertEqual(plan["protection"], "unprotected")

    def test_classic_protection_gets_no_declaration(self) -> None:
        plan, paths = self.declared(remote(classic=({"enforce_admins": {"enabled": True}}, "")))
        self.assertEqual(self.declare_lines(plan), [])
        self.assertEqual(plan["protection"], "protected")
        self.assertTrue(any(line.startswith(f"{sd_fleet.STATUS_DECLARATION}: not declared; GitHub reports main protected")
                            for line in plan["adapted"]), plan["adapted"])

    def test_ruleset_protection_gets_no_declaration(self) -> None:
        plan, paths = self.declared(remote(rules=([PULL_REQUEST_RULE], ""), rulesets=GATING_RULESET))
        self.assertEqual(self.declare_lines(plan), [])
        self.assertEqual(plan["protection"], "protected")
        self.assertTrue(any("ruleset main (#7)" in line for line in plan["adapted"]), plan["adapted"])

    def test_classic_and_ruleset_together_get_no_declaration(self) -> None:
        plan, paths = self.declared(remote(classic=({"enforce_admins": {"enabled": True}}, ""),
                                           rules=([PULL_REQUEST_RULE], ""), rulesets=GATING_RULESET))
        self.assertEqual(self.declare_lines(plan), [])
        self.assertEqual(plan["protection"], "protected")

    def test_unknown_state_gets_no_declaration(self) -> None:
        cases = {
            "classic forbidden": remote(classic=(None, "gh: Resource not accessible by integration (HTTP 403)")),
            "rate limited": remote(classic=(None, "gh: API rate limit exceeded for user ID 1. (HTTP 403)")),
            "server error": remote(classic=(None, "gh: Server Error (HTTP 502)")),
            "no status at all": remote(classic=(None, "gh could not be run: [Errno 2] No such file")),
            "classic not an object": remote(classic=([], "")),
            "rules forbidden": remote(rules=(None, "gh: Not Found (HTTP 404)")),
            "rules rate limited": remote(rules=(None, "gh: API rate limit exceeded (HTTP 429)")),
            "ruleset unreadable": remote(rules=([PULL_REQUEST_RULE], ""),
                                         rulesets={7: (None, "gh: Not Found (HTTP 404)")}),
        }
        for name, ask in cases.items():
            with self.subTest(name):
                plan, paths = self.declared(ask)
                self.assertEqual(self.declare_lines(plan), [])
                self.assertEqual(plan["protection"], "unknown")
                self.assertTrue(any(line.startswith(f"{sd_fleet.STATUS_DECLARATION}: not declared; protection is unknown")
                                    for line in plan["adapted"]), plan["adapted"])

    def test_the_summary_names_a_repository_whose_protection_is_unknown(self) -> None:
        root, remote_url = self.repo("dark")
        code, text = self.run_stamp([(root, remote_url)], ask=remote(classic=(None, "gh: Bad credentials (HTTP 401)")))
        self.assertEqual(code, sd_fleet.EXIT_OK)
        self.assertIn("1 protection unknown", text)
        self.assertIn("example-org/dark: ", text)
        self.assertIn("protection: unknown", text)


class ProtectionProbe(unittest.TestCase):
    """`branch_protection` on its own, for the answers a stamp never reaches."""

    ROOT = pathlib.Path("/nonexistent")

    def test_no_token_is_unknown(self) -> None:
        answer = sd_fleet.branch_protection(
            self.ROOT, ask=lambda endpoint, root: (None, "gh: To get started with GitHub CLI, please run: gh auth login"))
        self.assertEqual(answer.state, "unknown")
        self.assertIn("gh auth login", answer.reason)

    def test_a_404_to_a_non_admin_is_unknown(self) -> None:
        self.assertEqual(sd_fleet.branch_protection(self.ROOT, ask=remote(admin=False)).state, "unknown")

    def test_a_404_to_a_non_admin_reads_the_rulesets_first(self) -> None:
        # GitHub hides classic protection from a non-admin behind 404 `Not
        # Found`, but answers the rules endpoint; a gating ruleset settles it.
        hidden = (None, "gh: Not Found (HTTP 404)")
        answer = sd_fleet.branch_protection(self.ROOT, ask=remote(
            admin=False, classic=hidden, rules=([PULL_REQUEST_RULE], ""), rulesets=GATING_RULESET))
        self.assertEqual(answer.state, "protected")
        self.assertIn("ruleset main (#7)", answer.reason)
        answer = sd_fleet.branch_protection(self.ROOT, ask=remote(admin=False, classic=hidden))
        self.assertEqual(answer.state, "unknown")
        self.assertIn("without admin", answer.reason)

    def test_a_repository_without_a_default_branch_is_unknown(self) -> None:
        answers = {sd_lib.REPOSITORY_QUERY: ({"permissions": {"admin": True}}, "")}
        answer = sd_fleet.branch_protection(self.ROOT, ask=lambda endpoint, root: answers[endpoint])
        self.assertEqual(answer.state, "unknown")

    def test_a_plan_without_protection_reads_the_rulesets(self) -> None:
        limited = (None, "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)")
        self.assertEqual(sd_fleet.branch_protection(self.ROOT, ask=remote(classic=limited)).state, "unprotected")
        blind = remote(classic=limited, rules=(None, limited[1]))
        self.assertEqual(sd_fleet.branch_protection(self.ROOT, ask=blind).state, "unknown")


class Owners(Fleet):
    """sd:2324: the owner logins come from the machine config, not from the pack."""

    def config(self, body: dict) -> None:
        home = self.tmp / "xdg"
        (home / "sd-ai-command-pack").mkdir(parents=True, exist_ok=True)
        (home / "sd-ai-command-pack" / "config.json").write_text(json.dumps(body), encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_configured_owner_is_owned_and_the_default_is_not(self) -> None:
        self.config({"config": {"sd": {"fleet_owners": "Example-Org"}}})
        mine, mine_url = self.repo("mine", owner="example-org")
        theirs, theirs_url = self.repo("theirs", owner="another-org")
        first, second = self.plan([(mine, mine_url), (theirs, theirs_url)])
        self.assertEqual(len(self.declare_lines(first)), 1)
        self.assertEqual(self.declare_lines(second), [])
        self.assertTrue(any("protection stands" in line for line in second["adapted"]))

    def test_no_setting_reads_the_signed_in_gh_login(self) -> None:
        calls = []

        def ask(endpoint, root):
            calls.append(endpoint)
            return {"login": "Example-User"}, ""

        with (mock.patch.object(sd_fleet.sd_lib, "gh_api", ask),
              mock.patch.object(sd_fleet, "signed_in_owner", SIGNED_IN_OWNER)):
            self.config({"fleet": {}})
            self.assertEqual(sd_fleet.configured_owners(), ("example-user",))
            self.config({})
            self.assertEqual(sd_fleet.configured_owners(), ("example-user",))
        self.assertEqual(calls, ["user", "user"])

    def test_no_setting_and_no_readable_login_refuses(self) -> None:
        """An unknown owner is not "owns nothing": that would leave an owned repository unprotected."""
        self.config({})
        for answer in ((None, "gh: not logged in"), ({"login": "bad login\n"}, ""), ([], ""),
                       ({"login": 7}, ""), ({}, "")):
            with (self.subTest(answer=answer),
                  mock.patch.object(sd_fleet, "signed_in_owner", SIGNED_IN_OWNER),
                  mock.patch.object(sd_fleet.sd_lib, "gh_api", lambda endpoint, root, answer=answer: answer)):
                with self.assertRaisesRegex(sd_fleet.FleetRefusal, "sd.fleet_owners"):
                    sd_fleet.configured_owners()

    def test_the_old_machine_list_is_not_read(self) -> None:
        """sd:11237: `fleet.owners` is drained; a machine config that still
        holds one reads the signed-in login, and a malformed one does not
        refuse."""
        for old in (["other-org"], "other-org", {"owners": 1}):
            with self.subTest(old=old):
                self.config({"fleet": old if isinstance(old, dict) else {"owners": old}})
                said = io.StringIO()
                with contextlib.redirect_stderr(said):
                    self.assertEqual(sd_fleet.configured_owners(), ("example-org",))
                self.assertEqual(said.getvalue(), "")
        self.config({"config": {"sd": {"fleet_owners": "Example-User"}},
                     "fleet": {"owners": ["other-org"]}})
        self.assertEqual(sd_fleet.configured_owners(), ("example-user",))

    def test_a_malformed_core_key_refuses(self) -> None:
        for bad in ("", "example org", "a,,b", ",a", "-a"):
            with self.subTest(bad=bad):
                self.config({"config": {"sd": {"fleet_owners": bad}}})
                with self.assertRaisesRegex(sd_fleet.FleetRefusal, "sd.fleet_owners"):
                    sd_fleet.configured_owners()


class Exemptions(Fleet):
    """sd:1797: a repository declines a stamped file once, in `.github/sd-fleet.json`."""

    def declared(self, body: object) -> str:
        return json.dumps(body, indent=2) + "\n"

    def test_an_exempt_file_is_not_proposed_and_the_plan_says_why(self) -> None:
        root, remote = self.repo("vault", {".github/sd-fleet.json": self.declared(
            {"exempt": [sd_fleet.ROUTE_PATH, sd_fleet.LOCAL_BLOCK_PATH]})})
        [plan] = self.plan([(root, remote)])
        paths = [change["path"] for change in plan["changes"]]
        self.assertNotIn(sd_fleet.ROUTE_PATH, paths)
        self.assertNotIn(sd_fleet.LOCAL_BLOCK_PATH, paths)
        self.assertIn(sd_fleet.DEPENDABOT_PATH, paths)
        self.assertEqual(plan["refused"], [])
        exempt = [line for line in plan["adapted"] if "exempt" in line]
        self.assertEqual(len(exempt), 2, plan["adapted"])
        self.assertTrue(all(sd_fleet.FLEET_PATH in line for line in exempt))

    def test_a_write_honours_the_exemption(self) -> None:
        root, remote = self.repo("vault-write", {".github/sd-fleet.json": self.declared(
            {"exempt": [sd_fleet.ROUTE_PATH]})})
        into = self.tmp / "vault-write-wt"
        git(root, "worktree", "add", "-q", "-b", "chore/stamp", str(into), "origin/main")
        code, _ = self.run_stamp([(root, remote)], cwd=into, dry_run=False)
        self.assertEqual(code, sd_fleet.EXIT_OK)
        self.assertFalse((into / sd_fleet.ROUTE_PATH).exists())
        self.assertTrue((into / sd_fleet.DEPENDABOT_PATH).is_file())

    def test_a_declaration_that_does_not_read_refuses_the_repository(self) -> None:
        for name, text in (("not-json", "{\n"), ("not-object", "[]\n"),
                           ("not-list", self.declared({"exempt": sd_fleet.ROUTE_PATH})),
                           ("unknown-path", self.declared({"exempt": [".github/workflows/ci.yml"]})),
                           ("unknown-key", self.declared({"exempt": [], "skip": []}))):
            with self.subTest(name=name):
                root, remote = self.repo(name, {".github/sd-fleet.json": text})
                [plan] = self.plan([(root, remote)])
                self.assertTrue(any(line.startswith(sd_fleet.FLEET_PATH) for line in plan["refused"]),
                                plan["refused"])


class InstructionFiles(Fleet):
    """sd:11325: the content lives in AGENTS.md and CLAUDE.md is exactly `@AGENTS.md`."""

    def changes(self, plan: dict) -> dict[str, str]:
        return {change["path"]: change["diff"] for change in plan["changes"]
                if change["path"] in (sd_fleet.CLAUDE_PATH, sd_fleet.AGENTS_PATH)}

    def test_a_claude_md_with_content_moves_whole_into_agents_md(self) -> None:
        root, remote = self.repo("moves", {"CLAUDE.md": "# moves\n\n- Rule one, with <b> and é.\n"})
        [plan] = self.plan([(root, remote)])
        found = self.changes(plan)
        self.assertEqual(sorted(found), ["AGENTS.md", "CLAUDE.md"])
        self.assertIn("+- Rule one, with <b> and é.", found["AGENTS.md"])
        self.assertIn("+@AGENTS.md", found["CLAUDE.md"])
        self.assertIn("-- Rule one", found["CLAUDE.md"])
        self.assertEqual(plan["refused"], [])

    def test_a_repository_with_neither_gets_both(self) -> None:
        root, remote = self.repo("neither")
        found = self.changes(self.plan([(root, remote)])[0])
        self.assertIn("+# neither", found["AGENTS.md"])
        self.assertIn("+@AGENTS.md", found["CLAUDE.md"])

    def test_a_claude_md_with_content_beside_agents_md_fails_the_audit(self) -> None:
        root, remote = self.repo("both", {"CLAUDE.md": "# own rules\n", "AGENTS.md": "# both\n"})
        code, _ = self.run_stamp([(root, remote)])
        self.assertEqual(code, sd_fleet.EXIT_REFUSED)
        [plan] = self.plan([(root, remote)])
        self.assertEqual(self.changes(plan), {})
        [line] = [line for line in plan["refused"] if line.startswith("CLAUDE.md:")]
        self.assertIn("merge it into AGENTS.md", line)

    def test_an_import_without_agents_md_fails_the_audit(self) -> None:
        root, remote = self.repo("dangling", {"CLAUDE.md": "@AGENTS.md\n"})
        [plan] = self.plan([(root, remote)])
        self.assertTrue(any(line.startswith("CLAUDE.md: imports AGENTS.md") for line in plan["refused"]))

    def test_a_repository_that_follows_the_convention_gets_nothing(self) -> None:
        for name, claude in (("follows", "@AGENTS.md\n"), ("no-newline", "@AGENTS.md")):
            with self.subTest(name=name):
                root, remote = self.repo(name, {"CLAUDE.md": claude, "AGENTS.md": "# rules\n"})
                [plan] = self.plan([(root, remote)])
                self.assertEqual(self.changes(plan), {})
                self.assertEqual(plan["refused"], [])

    def test_an_import_with_local_lines_is_the_shim(self) -> None:
        """sd:11964: `@AGENTS.md` then a line of the shim's own (a research repo's `Mirror:` URL, which
        sd-research-kit accepts) was refused beside AGENTS.md, and with no AGENTS.md the planner moved the
        import itself into AGENTS.md. The first line decides: beside AGENTS.md nothing changes, and with
        none the import is refused, never moved."""
        shim = "@AGENTS.md\nMirror: https://example.test/mirror\n"
        root, remote = self.repo("shim", {"CLAUDE.md": shim, "AGENTS.md": "# rules\n"})
        [plan] = self.plan([(root, remote)])
        self.assertEqual((self.changes(plan), plan["refused"]), ({}, []))
        root, remote = self.repo("shim-dangling", {"CLAUDE.md": shim})
        [plan] = self.plan([(root, remote)])
        self.assertEqual(self.changes(plan), {})
        self.assertTrue(any(line.startswith("CLAUDE.md: imports AGENTS.md") for line in plan["refused"]),
                        plan["refused"])

    def test_a_no_ci_rule_in_agents_md_lays_no_workflow(self) -> None:
        """The rule the move carries into AGENTS.md still forbids CI."""
        root, remote = self.repo("moved-rule", {"CLAUDE.md": "@AGENTS.md\n", "AGENTS.md":
                                                "# rules\n\n- No CI on this repo. Don't add workflows.\n"})
        [plan] = self.plan([(root, remote)])
        paths = [change["path"] for change in plan["changes"]]
        for workflow in (sd_fleet.ROUTE_PATH, sd_fleet.DEPENDABOT_PATH, sd_fleet.CHECK_PATH):
            self.assertNotIn(workflow, paths)
        self.assertIn("workflows: none laid", " ".join(plan["adapted"]))

    def test_a_second_stamp_after_the_move_lays_no_workflow(self) -> None:
        root, remote = self.repo("restamp", {"CLAUDE.md": "# rules\n\n- No CI. Don't add workflows.\n"})
        into = self.tmp / "restamp-wt"
        git(root, "worktree", "add", "-q", "-b", "chore/stamp", str(into), "origin/main")
        code, _ = self.run_stamp([(root, remote)], cwd=into, dry_run=False)
        self.assertEqual(code, sd_fleet.EXIT_OK)
        self.assertEqual((into / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")
        [again] = self.plan([(root, remote)], cwd=into, dry_run=False)
        self.assertFalse((into / sd_fleet.CHECK_PATH).exists())
        self.assertNotIn(sd_fleet.ROUTE_PATH, [change["path"] for change in again["changes"]])

    def test_a_symlinked_instruction_file_is_refused_and_never_written(self) -> None:
        """A link may point at a shared rules file: the stamp writes neither through it nor beside it."""
        shared = self.tmp / "shared-rules.md"
        for name, link in (("claude-link", "CLAUDE.md"), ("agents-link", "AGENTS.md"),
                           ("dangling", "AGENTS.md")):
            with self.subTest(name=name):
                shared.write_text("# shared\n", encoding="utf-8")
                root, remote = self.repo(name, {"CLAUDE.md": "# own\n"} if link == "AGENTS.md" else None)
                target = self.tmp / f"{name}-missing.md" if name == "dangling" else shared
                (root / link).symlink_to(target)
                git(root, "add", "-A")
                git(root, "commit", "-q", "-m", "link")
                git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
                [plan] = self.plan([(root, remote)])
                self.assertEqual(self.changes(plan), {}, name)
                self.assertTrue(any(line.startswith(f"{link}: a symbolic link") for line in plan["refused"]), name)
                into = self.tmp / f"{name}-wt"
                git(root, "worktree", "add", "-q", "-b", "chore/stamp", str(into), "origin/main")
                code, _ = self.run_stamp([(root, remote)], cwd=into, dry_run=False)
                self.assertEqual(code, sd_fleet.EXIT_REFUSED, name)
                self.assertEqual(shared.read_text(encoding="utf-8"), "# shared\n", name)
                self.assertFalse((self.tmp / f"{name}-missing.md").exists(), name)

    def stamp_into(self, name: str, files: dict) -> pathlib.Path:
        root, remote = self.repo(name, files)
        into = self.tmp / f"{name}-wt"
        git(root, "worktree", "add", "-q", "-b", "chore/stamp", str(into), "origin/main")
        self.rows = [(root, remote)]
        return into

    def test_a_cut_before_claude_md_is_replaced_keeps_its_text(self) -> None:
        """sd:11731 lead review: CLAUDE.md was truncated in place; a cut there lost the operator's text."""
        into = self.stamp_into("cut", {"CLAUDE.md": "# cut\n\n- Keep me.\n"})
        real = os.replace

        def cut(src, dst, *rest, **kw):
            if str(dst).endswith("/CLAUDE.md"):
                raise OSError("cut before CLAUDE.md lands")
            return real(src, dst, *rest, **kw)

        with mock.patch.object(os, "replace", side_effect=cut):
            with contextlib.suppress(OSError):
                self.run_stamp(self.rows, cwd=into, dry_run=False)
        self.assertEqual((into / "CLAUDE.md").read_text(encoding="utf-8"), "# cut\n\n- Keep me.\n")
        self.assertEqual((into / "AGENTS.md").read_text(encoding="utf-8"), "# cut\n\n- Keep me.\n")
        self.assertEqual([path.name for path in into.iterdir() if path.name.startswith(".sd-")], [])
        code, _ = self.run_stamp(self.rows, cwd=into, dry_run=False)
        self.assertEqual(code, sd_fleet.EXIT_OK, "the next stamp finishes the move")
        self.assertEqual((into / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.assertEqual((into / "AGENTS.md").read_text(encoding="utf-8"), "# cut\n\n- Keep me.\n")

    def test_the_move_keeps_claude_md_bytes(self) -> None:
        """sd:11731 lead review: CRLF lines move into AGENTS.md byte for byte."""
        into = self.stamp_into("crlf", {"CLAUDE.md": b"# crlf\r\n\r\n- Rule.\r\n"})
        code, _ = self.run_stamp(self.rows, cwd=into, dry_run=False)
        self.assertEqual(code, sd_fleet.EXIT_OK)
        self.assertEqual((into / "AGENTS.md").read_bytes(), b"# crlf\r\n\r\n- Rule.\r\n")
        self.assertEqual((into / "CLAUDE.md").read_bytes(), b"@AGENTS.md\n")

    def test_the_stamp_keeps_file_modes_under_the_umask(self) -> None:
        """sd:11731 lead review: a 0600 CLAUDE.md moved into AGENTS.md stayed private; new files follow the umask."""
        self.assert_umask_modes()

    def test_an_untracked_instruction_file_is_never_read_out(self) -> None:
        """sd:11731 lead review: a git-ignored CLAUDE.md is the operator's private note, not the repository's.

        The stamp copied it into AGENTS.md, which `git add -A` stages, and printed it in the diff and the JSON.
        Every file the stamp reads goes through one guard, so an ignored AGENTS.md or settings file is kept too."""
        note = '{"note": "MARKER-7f3a secret"}\n'
        cases = (("ignored-text", "CLAUDE.md", {}, {}),
                 ("ignored-json", "CLAUDE.md", {}, {"json": True}),
                 ("ignored-agents", "AGENTS.md", {"CLAUDE.md": "# kept\n\n- Tracked rule.\n"}, {"json": True}),
                 ("ignored-settings", ".claude/settings.json", {}, {"json": True}))
        for name, loose, tracked, flags in cases:
            with self.subTest(name=name):
                into = self.stamp_into(name, {".gitignore": f"{loose}\n", **tracked})
                (into / loose).parent.mkdir(parents=True, exist_ok=True)
                (into / loose).write_text(note, encoding="utf-8")
                code, out = self.run_stamp(self.rows, cwd=into, dry_run=False, **flags)
                self.assertNotIn("MARKER-7f3a", out)
                for written in into.rglob("*"):
                    if written.is_file() and ".git" not in written.parts and written != into / loose:
                        self.assertNotIn("MARKER-7f3a", written.read_text(encoding="utf-8", errors="replace"), written)
                self.assertEqual((into / loose).read_text(encoding="utf-8"), note)
                self.assertEqual(code, sd_fleet.EXIT_REFUSED)
                self.assertIn(f"{loose}: ignored and not tracked by git", out)

    def test_an_ignored_local_settings_file_keeps_its_allow_list(self) -> None:
        """sd:11731 lead review at 7cf4686bf: the ignore guard read an ignored settings.local.json as absent.

        The guest baseline is a local edit in place: it reads the file as it is and merges into it."""
        block = f"{sd_install.BLOCK_BEGIN}\n    mode: guest\n{sd_install.BLOCK_END}\n"
        root, url = self.repo("guest-local", {".gitignore": ".claude/settings.local.json\n"}, local=block)
        (root / ".claude").mkdir()
        (root / sd_fleet.LOCAL_SETTINGS_PATH).write_text(
            '{"permissions": {"allow": ["Bash(make test)"], "deny": []}}\n', encoding="utf-8")
        [plan] = self.plan([(root, url)])
        [change] = [c for c in plan["changes"] if c["path"] == sd_fleet.LOCAL_SETTINGS_PATH]
        self.assertEqual(change["action"], "update", change["diff"])
        added = "".join(line for line in change["diff"].splitlines(True) if line.startswith("+"))
        self.assertIn('"Bash(make test)"', added)

    def test_a_move_into_an_ignored_agents_md_is_refused(self) -> None:
        """sd:11731 lead review at 7cf4686bf: with AGENTS.md ignored and absent, the move wrote the rules there.

        CLAUDE.md became the import and the commit, which skips AGENTS.md, lost the rules."""
        into = self.stamp_into("ignored-dest", {".gitignore": "/AGENTS.md\n", "CLAUDE.md": "# rules\n\n- Keep me.\n"})
        code, out = self.run_stamp(self.rows, cwd=into, dry_run=False)
        self.assertEqual((into / "CLAUDE.md").read_text(encoding="utf-8"), "# rules\n\n- Keep me.\n")
        self.assertFalse((into / "AGENTS.md").exists())
        self.assertEqual(code, sd_fleet.EXIT_REFUSED)
        self.assertIn("AGENTS.md: ignored and not tracked by git", out)

    def test_an_untracked_claude_md_is_never_moved(self) -> None:
        """sd:11731 lead review at 2553e031a: a move takes a tracked CLAUDE.md only.

        An untracked one that no rule ignores, mode 0600, was moved into AGENTS.md and printed."""
        for name, flags in (("loose-text", {}), ("loose-json", {"json": True})):
            with self.subTest(name=name):
                into = self.stamp_into(name, {})
                claude = into / "CLAUDE.md"
                claude.write_text("# private\n\nMARKER-7f3a secret note\n", encoding="utf-8")
                claude.chmod(0o600)
                code, out = self.run_stamp(self.rows, cwd=into, dry_run=False, **flags)
                self.assertNotIn("MARKER-7f3a", out)
                self.assertFalse((into / "AGENTS.md").exists())
                self.assertEqual(claude.read_text(encoding="utf-8"), "# private\n\nMARKER-7f3a secret note\n")
                self.assertEqual(code, sd_fleet.EXIT_REFUSED)
                self.assertIn("CLAUDE.md: not tracked by git", out)

    def test_an_import_needs_a_committed_agents_md(self) -> None:
        """sd:11731 lane review at 92928b1d9: an import whose target is untracked dangles in a clean checkout.

        The target must be in the index or written by this stamp; on disk and not ignored is not enough."""
        cases = (("no-claude", {}), ("shim", {"CLAUDE.md": "@AGENTS.md\n"}))
        for name, tracked in cases:
            with self.subTest(name=name):
                into = self.stamp_into(f"dangle-{name}", tracked)
                (into / "AGENTS.md").write_text("# local\n\nMARKER-7f3a\n", encoding="utf-8")
                code, out = self.run_stamp(self.rows, cwd=into, dry_run=False, json=True)
                self.assertNotIn("MARKER-7f3a", out)
                self.assertEqual(code, sd_fleet.EXIT_REFUSED, out[-400:])
                self.assertIn("AGENTS.md: not tracked by git", out)
                self.assertEqual((into / "CLAUDE.md").exists(), name == "shim")

    def test_the_cut_recovery_commits_agents_md(self) -> None:
        """A cut move left AGENTS.md untracked: finishing it lists AGENTS.md among the stamp's own paths."""
        into = self.stamp_into("cut-commit", {"CLAUDE.md": "# cut\n\n- Keep me.\n"})
        (into / "AGENTS.md").write_text("# cut\n\n- Keep me.\n", encoding="utf-8")
        [plan] = self.plan(self.rows, cwd=into, dry_run=False)
        paths = {change["path"]: change["action"] for change in plan["changes"]}
        self.assertEqual(plan["refused"], [])
        self.assertEqual(paths.get("AGENTS.md"), "create")
        self.assertEqual(paths.get("CLAUDE.md"), "update")

    def test_a_move_takes_only_committed_claude_md_text(self) -> None:
        """sd:11731 lead review at e085a8b2d: a tracked CLAUDE.md with an uncommitted private edit was moved
        and printed. The source is the committed text: an edit, staged or not, refuses the repository."""
        for name, stage, flags in (("dirty-text", False, {}), ("dirty-json", False, {"json": True}),
                                   ("staged-json", True, {"json": True})):
            with self.subTest(name=name):
                into = self.stamp_into(name, {"CLAUDE.md": "# rules\n\n- Keep me.\n"})
                (into / "CLAUDE.md").write_text("# rules\n\n- Keep me.\n- MARKER-7f3a secret\n", encoding="utf-8")
                if stage:
                    git(into, "add", "CLAUDE.md")
                code, out = self.run_stamp(self.rows, cwd=into, dry_run=False, **flags)
                self.assertNotIn("MARKER-7f3a", out)
                self.assertFalse((into / "AGENTS.md").exists())
                self.assertEqual(code, sd_fleet.EXIT_REFUSED)
                self.assertIn("CLAUDE.md: has uncommitted changes; commit or discard them, then stamp", out)

    def test_a_move_refuses_an_edit_the_index_hides(self) -> None:
        """sd:11964 review: `git diff HEAD` trusts the index, so a skip-worktree or assume-unchanged
        CLAUDE.md hid a private local edit, and the stamp moved it into a tracked AGENTS.md."""
        for flag in ("--skip-worktree", "--assume-unchanged"):
            with self.subTest(flag=flag):
                into = self.stamp_into(f"hidden{flag}", {"CLAUDE.md": "# rules\n\n- Keep me.\n"})
                git(into, "update-index", flag, "CLAUDE.md")
                (into / "CLAUDE.md").write_text("# rules\n\n- Keep me.\n- MARKER-7f3a secret\n", encoding="utf-8")
                code, out = self.run_stamp(self.rows, cwd=into, dry_run=False, json=True)
                self.assertNotIn("MARKER-7f3a", out)
                self.assertFalse((into / "AGENTS.md").exists())
                self.assertIn("MARKER-7f3a", (into / "CLAUDE.md").read_text(encoding="utf-8"))
                self.assertEqual(code, sd_fleet.EXIT_REFUSED)
                self.assertIn("CLAUDE.md: has uncommitted changes; commit or discard them, then stamp", out)

    def test_a_failed_ignore_probe_reads_nothing(self) -> None:
        """A git that cannot say whether a file is ignored is no answer: the read is Unread, not a local file."""
        into = self.stamp_into("probe", {".gitignore": "CLAUDE.md\n"})
        (into / "CLAUDE.md").write_text("MARKER-7f3a\n", encoding="utf-8")
        def no_answer(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 128, "", "fatal: no answer")

        with mock.patch.object(sd_fleet.subprocess, "run", no_answer):
            with self.assertRaises(sd_fleet.Unread):
                sd_fleet.Tree(into, None).text_at("CLAUDE.md")

    def test_a_linked_settings_file_stays_a_link(self) -> None:
        """sd:11731 lead review: the stamp writes through a link, as it did before; the tracked path stays a link.

        Replacing the link with a regular file put the target's `env` values into a tracked file."""
        shared = self.tmp / "shared-settings.json"
        shared.write_text('{"env": {"TOKEN": "secret-xyz"}}\n', encoding="utf-8")
        root, remote = self.repo("linked-settings")
        (root / ".claude").mkdir()
        (root / sd_fleet.SETTINGS_PATH).symlink_to(shared)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "link")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        into = self.tmp / "linked-settings-wt"
        git(root, "worktree", "add", "-q", "-b", "chore/stamp", str(into), "origin/main")
        code, _ = self.run_stamp([(root, remote)], cwd=into, dry_run=False)
        self.assertEqual(code, sd_fleet.EXIT_OK)
        self.assertTrue((into / sd_fleet.SETTINGS_PATH).is_symlink())
        self.assertEqual(os.readlink(into / sd_fleet.SETTINGS_PATH), str(shared))
        self.assertIn('"TOKEN": "secret-xyz"', shared.read_text(encoding="utf-8"))
        self.assertIn("deny", shared.read_text(encoding="utf-8"), "written through the link, as before")

    def assert_umask_modes(self) -> None:
        into = self.stamp_into("private", {"CLAUDE.md": "# private\n"})
        (into / "CLAUDE.md").chmod(0o600)
        old = os.umask(0o077)
        try:
            code, _ = self.run_stamp(self.rows, cwd=into, dry_run=False)
        finally:
            os.umask(old)
        self.assertEqual(code, sd_fleet.EXIT_OK)
        for name in ("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md", ".gitignore"):
            self.assertEqual(oct((into / name).stat().st_mode & 0o777), oct(0o600), name)

    def test_an_exemption_of_either_file_leaves_both(self) -> None:
        root, remote = self.repo("exempt", {"CLAUDE.md": "# own\n", ".github/sd-fleet.json":
                                            json.dumps({"exempt": ["AGENTS.md"]}) + "\n"})
        [plan] = self.plan([(root, remote)])
        self.assertEqual(self.changes(plan), {})
        self.assertEqual(plan["refused"], [])


class OldSlug(unittest.TestCase):
    """A route workflow pinned before sd:7633 names the old action slug."""

    def test_an_old_slug_route_workflow_is_the_route_template(self) -> None:
        pin = "0" * 40
        text = sd_setup_github.workflow_text(sd_setup_github.action_reference(pin))
        old = text.replace("platypeeps/sd-workflow/", "platypeeps/sd-ai-command-pack/")
        self.assertNotEqual(old, text)
        self.assertTrue(sd_fleet.is_route_template(old, self_install=False))
        self.assertTrue(sd_fleet.is_route_template(old.replace(sd_setup_guard.HEAD_CHECK_STEP, "", 1),
                                                   self_install=False))


class OldSlugGuard(Fleet):
    """sd:7633 class pass: the stamp keeps a guard any workflow still pins."""

    OLD = "platypeeps/sd-ai-command-pack"

    def old(self, text: str) -> str:
        return text.replace("platypeeps/sd-workflow/", f"{self.OLD}/").replace(
            "# The sd-workflow pin", "# The sd-ai-command-pack pin")

    def route(self) -> str:
        return self.old(sd_setup_github.workflow_text(sd_setup_github.action_reference(PIN)))

    def test_a_refused_route_rewrite_keeps_the_old_guard(self) -> None:
        root, remote = self.repo("kept", {sd_fleet.ROUTE_PATH: self.route() + "# a local edit\n",
                                          sd_fleet.DEPENDABOT_PATH: self.old(sd_setup_guard.minimal_file())})
        [plan] = self.plan([(root, remote)])
        self.assertTrue(any(line.startswith(sd_fleet.ROUTE_PATH) for line in plan["refused"]))
        self.assertNotIn(sd_fleet.DEPENDABOT_PATH, [change["path"] for change in plan["changes"]])

    def test_a_moved_route_takes_the_new_guard_in_place_of_the_old(self) -> None:
        root, remote = self.repo("moved", {sd_fleet.ROUTE_PATH: self.route(),
                                           sd_fleet.DEPENDABOT_PATH: self.old(sd_setup_guard.minimal_file())})
        [plan] = self.plan([(root, remote)])
        [change] = [c for c in plan["changes"] if c["path"] == sd_fleet.DEPENDABOT_PATH]
        self.assertIn(f'-      - dependency-name: "{self.OLD}/actions/review-route"', change["diff"])
        self.assertIn('+      - dependency-name: "platypeeps/sd-workflow/actions/review-route"', change["diff"])

    #: An old-slug guard a consumer reworded by hand, at the minimal file's item indent.
    CUSTOM_OLD = ("      # Kept by hand while the old pin lives on.\n"
                  f'      - dependency-name: "{OLD}/actions/review-route"\n')

    def guard_refused(self, plan: dict) -> bool:
        return (any(line.startswith(sd_fleet.DEPENDABOT_PATH) and "--force" in line for line in plan["refused"])
                and sd_fleet.DEPENDABOT_PATH not in [change["path"] for change in plan["changes"]])

    def test_the_stamp_refuses_to_drop_a_customised_old_guard(self) -> None:
        dependabot = sd_setup_guard.minimal_file() + self.CUSTOM_OLD
        root, remote = self.repo("custom", {sd_fleet.ROUTE_PATH: self.route(), sd_fleet.DEPENDABOT_PATH: dependabot})
        [plan] = self.plan([(root, remote)])
        self.assertTrue(self.guard_refused(plan), plan["refused"])

    def test_the_stamp_refuses_to_reword_a_customised_new_guard(self) -> None:
        dependabot = sd_setup_guard.minimal_file().replace("# The sd-workflow pin", "# Our pin")
        root, remote = self.repo("reworded", {sd_fleet.ROUTE_PATH: self.route(),
                                              sd_fleet.DEPENDABOT_PATH: dependabot})
        [plan] = self.plan([(root, remote)])
        self.assertTrue(self.guard_refused(plan), plan["refused"])

    def test_an_unread_workflow_refuses_the_repository_rather_than_dropping_the_guard(self) -> None:
        """sd:7633, pack sd:7850: a workflow git could not read raises Unread, which refuses the repository whole;
        text_at no longer answers None for it, so no guard-only refusal reads a None."""
        other = ".github/workflows/other.yml"
        root, remote = self.repo("unread", {
            sd_fleet.ROUTE_PATH: self.route(), other: f"      - uses: {self.OLD}/actions/review-route@{PIN}\n",
            sd_fleet.DEPENDABOT_PATH: self.old(sd_setup_guard.minimal_file())})
        show = sd_fleet._git_show
        with mock.patch.object(sd_fleet, "_git_show",
                               lambda root, spec: None if spec.endswith(":" + other) else show(root, spec)):
            [plan] = self.plan([(root, remote)])
        self.assertTrue(any(line.startswith(f"{other}: could not read") for line in plan["refused"]), plan["refused"])
        self.assertEqual([], plan["changes"])

    def test_a_submodule_at_a_read_path_is_no_file_not_a_failed_read(self) -> None:
        """pack sd:7850: a gitlink at a path the stamp reads made `cat-file -t` fail while `ls-tree` listed it, so
        the repository was refused as unread. A tree entry that is no blob is no file there."""
        vendored = ".github/workflows/vendored.yml"
        root, remote = self.repo("gitlink", {sd_fleet.ROUTE_PATH: self.route(),
                                             sd_fleet.DEPENDABOT_PATH: self.old(sd_setup_guard.minimal_file())})
        git(root, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},{vendored}")
        git(root, "commit", "-q", "-m", "a submodule at a workflow path")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertIsNone(sd_fleet.Tree(root, git(root, "rev-parse", "HEAD").strip()).text_at(vendored))
        [plan] = self.plan([(root, remote)])
        self.assertEqual([], plan["refused"])
        self.assertIn(sd_fleet.DEPENDABOT_PATH, [change["path"] for change in plan["changes"]])

    def test_a_file_git_could_not_read_refuses_its_repository_not_a_template(self) -> None:
        """pack sd:7812, sd:7837: text_at gave None for a failed git read as
        for a missing file, so the plan proposed the template over the
        repository's own route, check or guard file. Both ways a read fails:
        `git show` fails, or `cat-file` and `ls-tree` both fail."""
        own = "# the repository's own\njobs: {}\n"
        git_output = sd_fleet.sd_lib.git_output
        failures = {
            "show": lambda rel: mock.patch.object(
                sd_fleet, "_git_show", lambda root, spec, show=sd_fleet._git_show:
                None if spec.endswith(":" + rel) else show(root, spec)),
            "listing": lambda rel: mock.patch.object(
                sd_fleet.sd_lib, "git_output", lambda args, root:
                None if args[0] in ("cat-file", "ls-tree") and rel in args[-1] else git_output(args, root)),
        }
        for rel in (sd_fleet.ROUTE_PATH, sd_fleet.CHECK_PATH, sd_fleet.DEPENDABOT_PATH, "CLAUDE.md",
                    sd_fleet.GITIGNORE_PATH):
            for how, failing in failures.items():
                with self.subTest(rel=rel, how=how):
                    files = {sd_fleet.ROUTE_PATH: self.route(), sd_fleet.DEPENDABOT_PATH: sd_setup_guard.minimal_file()}
                    files[rel] = own
                    root, remote = self.repo(f"unread-{how}-" + rel.replace("/", "-"), files)
                    with failing(rel):
                        [plan] = self.plan([(root, remote)])
                    self.assertTrue(any(line.startswith(f"{rel}: could not read") for line in plan["refused"]),
                                    plan["refused"])
                    self.assertEqual([], plan["changes"])

    def test_a_non_utf8_file_refuses_its_repository_by_name_not_a_traceback(self) -> None:
        """pack sd:7812 review: every file the stamp reads, tracked or the
        untracked local block; a traceback stopped the run for every repo
        after it. The repository is refused whole and nothing is proposed."""
        bad = b"jobs: \xff\xfe\n"
        for rel in (sd_fleet.DEPENDABOT_PATH, ".github/workflows/other.yml", sd_fleet.ROUTE_PATH,
                    sd_fleet.CHECK_PATH, "CLAUDE.md", sd_fleet.GITIGNORE_PATH, sd_fleet.LOCAL_BLOCK_PATH):
            with self.subTest(rel=rel):
                files = {sd_fleet.ROUTE_PATH: self.route(), sd_fleet.DEPENDABOT_PATH: sd_setup_guard.minimal_file()}
                if rel != sd_fleet.LOCAL_BLOCK_PATH:
                    files[rel] = bad
                root, remote = self.repo("bytes-" + rel.replace("/", "-"), files)
                if rel == sd_fleet.LOCAL_BLOCK_PATH:
                    (root / rel).write_bytes(bad)
                [plan] = self.plan([(root, remote)])
                self.assertTrue(any(line.startswith(f"{rel}: not UTF-8") for line in plan["refused"]),
                                plan["refused"])
                self.assertEqual([], plan["changes"])

    def test_an_unlisted_workflow_folder_refuses_the_repository_and_lays_no_check(self) -> None:
        """pack sd:7850: a failed listing refused the guard alone, then read as no workflows, so the plan laid the
        check workflow where one of the unlisted workflows may already validate a pull request."""
        git_output = sd_fleet.sd_lib.git_output
        unlisted = mock.patch.object(sd_fleet.sd_lib, "git_output", lambda args, root: None if args[0] == "ls-tree"
                                     and args[-1] == ".github/workflows/" else git_output(args, root))
        # The pack's own repository stamps no guard, so only the check read the failed listing there.
        for owner, name in (("example-org", "unlisted"), *(slug.split("/") for slug in sorted(sd_fleet.PACK_SLUGS))):
            with self.subTest(slug=f"{owner}/{name}"):
                root, remote = self.repo(name, {sd_fleet.ROUTE_PATH: self.route(),
                                                sd_fleet.DEPENDABOT_PATH: self.old(sd_setup_guard.minimal_file())},
                                         owner=owner)
                with unlisted:
                    [plan] = self.plan([(root, remote)])
                self.assertTrue(any(line.startswith(".github/workflows/: could not read") for line in plan["refused"]),
                                plan["refused"])
                self.assertEqual([], plan["changes"])


class Wiring(unittest.TestCase):
    def test_sd_exposes_the_verb(self) -> None:
        done = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "sd"), "fleet", "stamp", "--help"],
                              capture_output=True, text=True, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("--dry-run", done.stdout)


if __name__ == "__main__":
    unittest.main()
