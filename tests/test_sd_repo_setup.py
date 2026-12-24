"""`sd_install.py --repo` finishes a repository's setup and lists what is missing (sd:15151).

Every case runs the installer in a temporary `HOME`, with a `gh` on `PATH` that
answers from a JSON file and logs each write.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

from tests.clean_env import clean_environment

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bin"), str(ROOT / "lib" / "sd_pack")]

import sd_install  # noqa: E402
import sd_lib  # noqa: E402
import sd_repo_setup  # noqa: E402

SLUG = "operator/project"
MISSING = ("a reviewer that can run", "a reviewer allowed to see this code", "a check entrypoint", "gh login", "a github.com origin",
           "admin rights", "branch protection", "a managed repository row")
#: The part of GitHub the setup reads: the login, one repository, each branch's classic protection and no ruleset.
GH = '''#!{python}
import json, pathlib, sys
state_file = pathlib.Path({state!r})
state, argv = json.loads(state_file.read_text()), sys.argv[1:]
if argv[:2] == ["auth", "status"]:
    print("Token: gho_neverprinted"); sys.exit(0 if state["login"] else 1)
if not state["login"]:
    print("gh: not logged in", file=sys.stderr); sys.exit(4)
include = "--include" in argv
flag = "--method" if "--method" in argv else "-X"
method = argv[argv.index(flag) + 1]
path = next(word for word in argv if word.startswith("repos/") or word == "user")
base = "repos/operator/project"
if method != "GET":
    state["writes"].append([method, path])
status, body = 404, {{"message": "Not Found"}}
if path == "user":
    status, body = 200, {{"login": "operator"}}
elif path.startswith(base + "/collaborators"):
    status, body = 200, [{{"login": login, "permissions": {{"push": True}}}} for login in ["operator", *state["others"]]]
elif path == base:
    status, body = 200, {{"full_name": state["full_name"], "default_branch": "main", "fork": state["fork"], "permissions": {{"admin": state["admin"], "push": state["push"]}}}}
elif path.startswith(base + "/branches/") and path.endswith("/protection"):
    branch = path.split("/")[-2]
    if method == "PUT" and (state["put_lands"] or not state["refuse_put"]):
        asked = json.load(sys.stdin)
        state["protection"][branch] = {{"required_status_checks": asked["required_status_checks"],
                               "enforce_admins": {{"enabled": asked["enforce_admins"]}},
                               "required_pull_request_reviews": asked["required_pull_request_reviews"]}}
    if method == "PUT" and state["refuse_put"]:
        status, body = state["refuse_put"], {{"message": "refused by the fixture"}}
    elif state["protection"].get(branch) and state["admin"]:  # hidden from a login that only pushes
        status, body = 200, state["protection"][branch]
    else:
        body = {{"message": "Branch not protected"}}
elif path.startswith(base + "/branches/"):
    ruled = bool(state["protection"].get(path.split("/")[-1]))
    checks = {{"enforcement_level": "everyone" if ruled else "off", "contexts": ["sd/local-gate"] if ruled else []}}
    status, body = 200, {{"protected": ruled, "protection": {{"enabled": ruled, "required_status_checks": checks}}}}
elif path.startswith(base + "/rules/branches/"):
    status, body = 200, []
state_file.write_text(json.dumps(state))
if include:
    print("HTTP/2.0 " + str(status) + " X\\n\\n" + json.dumps(body))
elif status == 200:
    print(json.dumps(body))
if status != 200:
    print("gh: " + body["message"] + " (HTTP " + str(status) + ")", file=sys.stderr); sys.exit(1)
'''


class RepoSetup(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = pathlib.Path(folder.name).resolve()
        self.home, self.bin = self.base / "home", self.base / "bin"
        self.repo = self.home / "repos" / "project"
        self.repo.mkdir(parents=True)
        self.bin.mkdir()
        self.git("init", "-q", "-b", "main")
        self.patterns = self.home / ".config/system/privacy-patterns"
        self.state = self.base / "github.json"
        self.answers: Any = []  # the lines typed, or a function that types one
        self.enterContext(mock.patch.object(sys, "stdin", io.StringIO()))  # a question never waits for a real terminal
        self.on_macos(False)

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, env=clean_environment(), capture_output=True)

    def github(self, protection: object = None, **state: object) -> None:
        """GitHub as `state` says; `protection` is what guards main."""
        self.state.write_text(json.dumps({"login": True, "admin": True, "push": True, "fork": False, "protection": {"main": protection},
                                          "refuse_put": 0, "put_lands": False, "writes": [], "full_name": SLUG, "others": [], **state}))
        shim = self.bin / "gh"
        shim.write_text(GH.format(python=sys.executable, state=str(self.state)))
        shim.chmod(0o755)

    def on_macos(self, value: bool) -> None:
        """Whether the setup reads this machine as macOS, where alone it offers the sandbox."""
        patched = mock.patch.object(sd_repo_setup, "MACOS", value)
        patched.start()
        self.addCleanup(patched.stop)

    def sandbox_setting(self) -> str | None:
        return sd_lib.core_setting("builder_sandbox", {"HOME": str(self.home)})

    def ready(self) -> None:
        """All that review needs, and an origin: what is left is GitHub's."""
        (self.repo / "Makefile").write_text("check:\n\t@true\n")
        self.git("remote", "add", "origin", f"https://github.com/{SLUG}.git")
        (self.bin / "codex").write_text("#!/bin/sh\n")
        (self.bin / "codex").chmod(0o755)
        (self.home / ".codex").mkdir()
        (self.home / ".codex/auth.json").write_text('{"auth_mode": "chatgpt", "tokens": {"id": "neverprinted"}}')

    def run_setup(self, *args: str, terminal: bool = False) -> tuple[int, str]:
        out = io.StringIO()
        stdin = mock.Mock(isatty=mock.Mock(return_value=terminal),
                          readline=mock.Mock(side_effect=self.answers if callable(self.answers) else
                                             [*self.answers, AssertionError("asked again")]))
        env = clean_environment(HOME=str(self.home), PATH=f"{self.bin}:/usr/bin:/bin")
        for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "SYSTEM_TOOLS_CONFIG", "CODEX_HOME"):
            env.pop(name, None)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "stdin", stdin):
            code = sd_install.main(["--repo", str(self.repo), *args], out=out)
            self.assertEqual(os.environ["HOME"], str(self.home), "the run leaves the process environment as it was")
        self.assertNotIn("neverprinted", out.getvalue())
        return code, out.getvalue()

    def rows(self) -> list[tuple]:
        with contextlib.closing(sqlite3.connect(self.home / ".local/share/sd/sd.db")) as store:
            return store.execute("SELECT path, remote, managed, ci, runner_merge, updated_at FROM repo").fetchall()

    def row_settings(self) -> tuple:
        """What the row says of its checks: `declarations` too, where a declared `github` skips the local gate."""
        with contextlib.closing(sqlite3.connect(self.home / ".local/share/sd/sd.db")) as store:
            return store.execute("SELECT managed, ci, runner_merge, declarations FROM repo").fetchone()

    def declare(self, declarations: dict) -> None:
        with contextlib.closing(sqlite3.connect(self.home / ".local/share/sd/sd.db")) as store, store:
            store.execute("UPDATE repo SET declarations = ?", (json.dumps(declarations, separators=(",", ":")),))

    def registry(self, before: str, after: str) -> None:
        """The machine's registry: the shipped one with `before` changed to `after`."""
        shipped = (ROOT / "providers.yaml").read_text()
        self.assertIn(before, shipped)
        path = self.home / sd_install.REGISTRY_RELATIVE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(shipped.replace(before, after, 1))

    def writes(self) -> list:
        return json.loads(self.state.read_text())["writes"]

    def missing(self, output: str) -> list[str]:
        listed = output.split("still missing", 1)[1] if "still missing" in output else ""
        return [what for what in MISSING if f"  {what}" in listed]

    def test_one_run_leaves_the_database_the_row_and_the_privacy_file(self) -> None:
        code, output = self.run_setup()
        self.assertEqual(code, 0, output)
        self.assertEqual([row[0] for row in self.rows()], ["~/repos/project"])
        self.assertEqual(self.patterns.read_text(), f"{self.home}\n".replace(".", "\\."))

    def test_a_second_run_changes_nothing(self) -> None:
        self.run_setup()
        before = self.rows(), self.patterns.read_bytes(), (self.repo / "CLAUDE.local.md").read_bytes()
        code, output = self.run_setup()
        self.assertEqual(code, 0, output)
        self.assertEqual((self.rows(), self.patterns.read_bytes(), (self.repo / "CLAUDE.local.md").read_bytes()), before)

    def test_a_run_after_the_origin_is_added_brings_the_row_up_to_date(self) -> None:
        """The first run lists the missing origin; the row it wrote holds none, and `sd-ship` compares the two."""
        self.run_setup()
        self.assertIsNone(self.rows()[0][1])
        self.git("remote", "add", "origin", f"https://github.com/{SLUG}.git")
        self.run_setup()
        self.assertEqual(self.rows()[0][1], f"https://github.com/{SLUG}.git")

    def test_an_origin_that_names_another_repository_keeps_the_row(self) -> None:
        """Re-registering would carry the row's merge permission to the other repository."""
        self.git("remote", "add", "origin", f"https://github.com/{SLUG}.git")
        self.run_setup()
        self.declare({"policy": {"merge": "auto"}})
        before = self.rows(), self.row_settings()
        self.git("remote", "set-url", "origin", "https://github.com/operator/other.git")
        code, output = self.run_setup()
        self.assertEqual(code, 1, output)
        self.assertEqual((self.rows(), self.row_settings()), before)
        self.assertIn("names another repository", output)
        remove = f"db repo remove {self.repo} --who"
        self.assertIn(f"`{ROOT / 'bin/sd'} {remove}", output, "no `sd` is installed here, so the line names the clone's")
        (self.bin / "sd").symlink_to(ROOT / "bin/sd")
        self.assertIn(f"`sd {remove}", self.run_setup()[1])

    def assert_mismatch_hides_credentials(self, host: str, old: str, new: str) -> None:
        """A remote URL can carry a token; the refusal names each side by host/owner/repo alone."""
        self.git("remote", "add", "origin", f"https://operator:OLDTOKEN@{host}/{old}.git")
        self.run_setup()
        self.git("remote", "set-url", "origin", f"https://operator:NEWTOKEN@{host}/{new}.git")
        code, output = self.run_setup()
        self.assertEqual(code, 1, output)
        self.assertIn("names another repository", output)
        self.assertNotIn("TOKEN", output)
        self.assertIn(f"{host}/{new}", output)
        self.assertIn(f"{host}/{old}", output)

    def test_the_mismatch_on_github_never_prints_credentials(self) -> None:
        self.assert_mismatch_hides_credentials("github.com", SLUG, "operator/other")

    def test_the_mismatch_on_another_host_never_prints_credentials(self) -> None:
        self.assert_mismatch_hides_credentials("git.example.test", "operator/old", "operator/new")

    def test_the_row_never_holds_the_credentials_of_its_origin(self) -> None:
        """`sd db repo list` prints the row's remote as it is stored; an ssh user is no secret, and ssh needs it."""
        self.git("remote", "add", "origin", "unset")
        for origin, kept in (
                (f"https://operator:TOKEN@github.com/{SLUG}.git", f"https://github.com/{SLUG}.git"),
                (f"HTTPS://TOKEN@github.com/{SLUG}", f"HTTPS://github.com/{SLUG}"),
                ("https://a@b:TOKEN@git.example.test:8443/r", "https://git.example.test:8443/r"),
                ("ssh://git:TOKEN@git.example.test/r", "ssh://git@git.example.test/r"),
                ("ssh://git@git.example.test/r", "ssh://git@git.example.test/r"),
                (f"git@github.com:{SLUG}.git", f"git@github.com:{SLUG}.git"),
                ("https://git.example.test/r@1", "https://git.example.test/r@1")):
            with self.subTest(kept=kept):
                (self.home / ".local/share/sd/sd.db").unlink(missing_ok=True)
                self.git("remote", "set-url", "origin", origin)
                code, output = self.run_setup()
                before = self.rows()
                self.assertEqual((code, before[0][1]), (0, kept), output)
                code, output = self.run_setup()
                self.assertEqual((code, self.rows()), (0, before), output)
                self.assertIn("is already registered", output)

    def test_a_row_that_holds_credentials_loses_them_on_the_next_run(self) -> None:
        for host in ("github.com", "git.example.test"):
            with self.subTest(host=host):
                (self.home / ".local/share/sd/sd.db").unlink(missing_ok=True)
                self.run_setup()
                stored = f"https://operator:TOKEN@{host}/{SLUG}.git"
                with contextlib.closing(sqlite3.connect(self.home / ".local/share/sd/sd.db")) as store, store:
                    store.execute("UPDATE repo SET remote = ?", (stored,))
                self.git("config", "remote.origin.url", stored)
                code, output = self.run_setup()
                self.assertEqual((code, self.rows()[0][1]), (0, f"https://{host}/{SLUG}.git"), output)

    def test_another_spelling_of_the_same_origin_is_the_same_repository(self) -> None:
        self.git("remote", "add", "origin", f"https://github.com/{SLUG}.git")
        self.run_setup()
        self.git("remote", "set-url", "origin", f"git@github.com:{SLUG}.git")
        code, output = self.run_setup()
        self.assertNotIn("names another repository", output)
        self.assertEqual(self.rows()[0][1], f"git@github.com:{SLUG}.git")

    def test_a_folder_inside_the_checkout_registers_the_checkout(self) -> None:
        (self.repo / "docs").mkdir()
        checkout, self.repo = self.repo, self.repo / "docs"
        self.run_setup()
        self.repo = checkout
        self.assertEqual([row[0] for row in self.rows()], ["~/repos/project"])

    def test_a_folder_outside_git_fails_and_registers_nothing(self) -> None:
        self.repo = self.home / "plain"
        self.repo.mkdir()
        code, output = self.run_setup()
        self.assertEqual(code, 1)
        self.assertIn("is not inside a git checkout", output)
        self.assertFalse((self.home / ".local/share/sd/sd.db").exists())

    def test_an_existing_database_is_not_migrated(self) -> None:
        store = self.home / ".local/share/sd/sd.db"
        store.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(store)) as old:
            old.execute("CREATE TABLE kept (value TEXT)")
        before = store.read_bytes()
        code, output = self.run_setup()
        self.assertEqual(code, 1)
        self.assertIn("error: the workflow database: ", output)
        self.assertEqual(store.read_bytes(), before)
        self.assertTrue(self.patterns.is_file(), "one step's failure stops no other")

    def test_a_privacy_file_with_a_pattern_is_unchanged(self) -> None:
        self.patterns.parent.mkdir(parents=True)
        self.patterns.write_bytes(b"# mine\nprivate-host")
        self.run_setup()
        self.assertEqual(self.patterns.read_bytes(), b"# mine\nprivate-host")

    def test_a_privacy_file_with_no_pattern_keeps_its_comment_and_gains_the_home(self) -> None:
        self.patterns.parent.mkdir(parents=True)
        self.patterns.write_text("# mine")
        self.run_setup()
        kept, added = self.patterns.read_text().splitlines()
        self.assertEqual(kept, "# mine")
        done = subprocess.run(["grep", "-c", "-E", added], input=f"see {self.home}/repos\n", text=True, capture_output=True)
        self.assertEqual(done.stdout.strip(), "1")

    def test_a_scratch_home_never_writes_the_real_pattern_file(self) -> None:
        """`--home DIR` with the operator's `SYSTEM_TOOLS_CONFIG` set: the file goes under DIR."""
        scratch, real = self.base / "scratch", self.base / "real"
        scratch.mkdir()
        real.mkdir()
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SYSTEM_TOOLS_CONFIG": str(real), "PATH": "/usr/bin:/bin"}):
            sd_install.main(["--repo", str(self.repo), "--home", str(scratch)], out=out)
        self.assertEqual(list(real.iterdir()), [], out.getvalue())
        self.assertTrue((scratch / ".config/system/privacy-patterns").is_file())

    def test_the_file_it_writes_stays_out_of_the_readers_change(self) -> None:
        """sd:15153: `--repo` alone sets no global exclude, so the first review held the pack's own file."""
        exclude = self.repo / ".git/info/exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_bytes(b"caf\xe9.log")  # not UTF-8, no newline at its end, and the reader's own rule stays
        for _ in range(2):
            self.run_setup()
        self.assertEqual(exclude.read_bytes(), b"caf\xe9.log\n/CLAUDE.local.md\n")

    def test_the_list_names_every_missing_item_at_once(self) -> None:
        code, output = self.run_setup()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.missing(output), list(MISSING), output)
        self.assertEqual(output.count("fix: "), len(MISSING), "the eight, and no registry: review reads the shipped one")
        self.assertIn("git remote add origin", output)

    def test_a_registry_that_does_not_read_is_listed_with_a_fix_that_works(self) -> None:
        """`--user` leaves a registry that is there as it is, so it repairs none."""
        self.ready()
        registry = self.home / sd_install.REGISTRY_RELATIVE
        registry.parent.mkdir(parents=True)
        registry.write_text("providers: [\n")
        _, output = self.run_setup()
        self.assertIn("a provider registry (", output)
        self.assertIn(f"fix: repair what that error names; with no {registry}, review reads the one the pack ships", output)

    def test_a_dry_run_writes_nothing(self) -> None:
        code, output = self.run_setup("--dry-run")
        self.assertEqual(code, 0, output)
        self.assertEqual(sorted(path.name for path in self.home.iterdir()), ["repos"])
        self.assertEqual(self.missing(output), list(MISSING[:-1]), "no row exists yet to be unmanaged: " + output)

    def test_no_terminal_changes_no_protection(self) -> None:
        self.ready()
        self.github()
        code, output = self.run_setup("--reviewers", "codex")
        self.assertEqual((code, self.writes()), (0, []), output)
        self.assertEqual(self.missing(output), ["branch protection", "a managed repository row"], output)

    def test_an_empty_answer_changes_no_protection(self) -> None:
        self.ready()
        self.github()
        self.answers = ["\n"]
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertIn(f"turn on branch protection for main of {SLUG}?", output)
        self.assertEqual((code, self.writes(), self.rows()[0][2:4]), (0, [], (0, "github")), output)

    def test_a_yes_turns_protection_on_and_nothing_is_missing(self) -> None:
        self.ready()
        self.github()
        self.answers = ["yes\n"]
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertEqual((code, self.writes()), (0, [["PUT", f"repos/{SLUG}/branches/main/protection"]]), output)
        self.assertIn("nothing is missing for review or for ship", output)
        self.assertEqual(self.rows()[0][2:5], (1, "local", "manual"), "no merge is granted")
        code, output = self.run_setup(terminal=True)
        self.assertEqual((code, len(self.writes())), (0, 1), "a second run asks and writes nothing")

    def test_a_refused_write_fails_the_run_and_stays_listed(self) -> None:
        self.ready()
        self.github(refuse_put=403)
        self.run_setup("--reviewers", "codex")
        for declared in ({}, {"policy": {"ci": {"provider": "github"}}}):
            with self.subTest(declared=declared):
                self.declare(declared)
                before = self.row_settings()
                self.answers = ["y\n"]
                code, output = self.run_setup(terminal=True)
                self.assertEqual(code, 1)
                self.assertIn("refused by the fixture", output)
                self.assertEqual(self.missing(output), ["branch protection", "a managed repository row"], output)
                (managed, ci, merge, held), (*columns, was) = self.row_settings(), before
                self.assertEqual(((managed, ci, merge), json.loads(held or "{}")), (tuple(columns), json.loads(was)))

    def test_a_write_with_no_clear_answer_keeps_local_checks_and_says_so(self) -> None:
        """After a 502 the rule may stand, and it requires the check only `ci` local posts."""
        self.ready()
        self.github(refuse_put=502, put_lands=True)
        self.answers = ["y\n"]
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertEqual((code, self.row_settings()[:2]), (1, (0, "local")), output)
        self.assertIn("GitHub may have made the rule all the same, so `ci` stays local", output)

    def test_a_write_that_made_no_rule_puts_the_checks_back(self) -> None:
        """A 502, or a gh that never sent it: GitHub shows no rule, so the row keeps the provider it had."""
        self.ready()
        self.github(refuse_put=502)
        self.answers = ["y\n"]
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertEqual((code, self.row_settings()[:2]), (1, (0, "github")), output)

    def test_a_refused_registration_offers_no_protection(self) -> None:
        """The row at this path is still the old repository's; a yes would change that one."""
        self.ready()
        self.git("remote", "set-url", "origin", "https://github.com/operator/old.git")
        self.run_setup("--reviewers", "codex")
        self.git("remote", "set-url", "origin", f"https://github.com/{SLUG}.git")
        self.github()
        before = self.row_settings()
        self.answers = ["yes\n"]
        code, output = self.run_setup(terminal=True)
        self.assertIn("names another repository", output)
        self.assertNotIn("turn on branch protection", output)
        self.assertEqual((code, self.writes(), self.row_settings()), (1, [], before), output)
        self.assertIn("branch protection", self.missing(output))

    def test_the_sandbox_is_offered_once_and_a_yes_turns_it_on(self) -> None:
        """sd:15156: asked while the setting is unset; the answer is the setting."""
        self.on_macos(True)
        self.answers = ["y\n"]
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertEqual((code, self.sandbox_setting()), (0, "on"), output)
        self.assertIn("Run unattended builders in the macOS sandbox? [y/N]\n", output)
        self.assertNotIn("sd config set sd.builder_sandbox on`", output)
        self.answers = []
        code, output = self.run_setup(terminal=True)
        self.assertEqual((code, self.sandbox_setting()), (0, "on"), output)
        self.assertNotIn("[y/N]", output)

    def test_any_other_answer_leaves_the_sandbox_off_and_is_not_asked_again(self) -> None:
        self.on_macos(True)
        for typed in ("\n", "n\n", "maybe\n"):
            with self.subTest(typed=typed):
                (self.home / ".config/sd-ai-command-pack/config.json").unlink(missing_ok=True)
                self.answers = [typed]
                code, output = self.run_setup("--reviewers", "codex", terminal=True)
                self.assertEqual((code, self.sandbox_setting()), (0, "off"), output)
                self.assertIn("run `sd config set sd.builder_sandbox on`", output)
                self.answers = []
                self.assertNotIn("[y/N]", self.run_setup(terminal=True)[1])

    def test_no_terminal_and_no_answer_leave_the_sandbox_unset(self) -> None:
        """Unset is off, and the next run on a terminal still asks."""
        self.on_macos(True)
        for terminal, answers in ((False, []), (True, [""])):
            with self.subTest(terminal=terminal):
                self.answers = answers
                code, output = self.run_setup("--reviewers", "codex", terminal=terminal)
                self.assertEqual((code, self.sandbox_setting()), (0, None), output)
                self.assertIn("run `sd config set sd.builder_sandbox on`", output)

    def test_the_sandbox_is_not_offered_off_macos_or_in_a_dry_run(self) -> None:
        for macos, args in ((False, ()), (True, ("--dry-run",))):
            with self.subTest(macos=macos):
                self.on_macos(macos)
                code, output = self.run_setup("--reviewers", "codex", *args, terminal=True)
                self.assertEqual((code, self.sandbox_setting()), (0, None), output)
                self.assertNotIn("[y/N]", output)

    def test_protection_that_exists_is_never_rewritten(self) -> None:
        self.ready()
        self.github(protection={"enforce_admins": {"enabled": False}, "required_pull_request_reviews": {}})
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertEqual((code, self.writes()), (0, []), output)
        self.assertIn("does not enforce administrators", output)

    def test_protection_made_while_the_question_stood_is_kept(self) -> None:
        self.ready()
        self.github()
        ruled = {"enforce_admins": {"enabled": False}, "required_pull_request_reviews": {}}

        def answer() -> str:
            self.github(protection=ruled)
            return "yes\n"
        self.answers = answer
        _, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertIn("turn on branch protection", output)
        self.assertEqual(self.writes(), [], output)

    def test_a_login_without_admin_is_named(self) -> None:
        self.ready()
        self.github(admin=False)
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertEqual((code, self.writes()), (0, []), output)
        self.assertEqual(self.missing(output), ["admin rights", "branch protection", "a managed repository row"], output)

    def test_a_login_that_only_pushes_ships_where_the_row_merges(self) -> None:
        """sd:15539: `sd-ship merge` takes push for admin on an `auto` row (`merge_ownership`), so setup asks no more."""
        self.ready()
        self.github(admin=False, protection={"required_status_checks": {"contexts": ["sd/local-gate"]}})
        _, output = self.run_setup("--reviewers", "codex")
        self.assertEqual(self.missing(output), ["admin rights", "branch protection", "a managed repository row"], output)
        self.assertIn(f"sd db repo runner-merge {self.repo} auto", output)
        self.declare({"policy": {"merge": "auto"}})
        code, output = self.run_setup(terminal=True)
        self.assertEqual((code, self.missing(output)), (0, ["a managed repository row"]), output)

    def test_no_merge_right_is_advised_for_a_row_of_another_repository(self) -> None:
        """sd:15632: the advised command grants by path, so after an origin change it would reach the old repository's row."""
        for ownership in ({"admin": False}, {"others": ["colleague"]}):
            with self.subTest(ownership=ownership):
                self.setUp()
                self.git("remote", "add", "origin", "https://github.com/operator/before.git")
                self.github(**ownership)
                self.run_setup("--reviewers", "codex")
                self.git("remote", "remove", "origin")
                self.ready()
                _, output = self.run_setup()
                self.assertIn("names another repository than the row", output)
                self.assertIn(SLUG, output.split("still missing", 1)[1])
                self.assertNotIn("runner-merge", output)
                self.assertIn("ask an owner for the admin role" if "admin" in ownership else "colleague push too", output)

    def test_a_login_that_only_pushes_is_offered_no_protection_it_cannot_write(self) -> None:
        self.ready()
        self.github(admin=False)
        self.run_setup("--reviewers", "codex")
        self.declare({"policy": {"merge": "auto"}})
        code, output = self.run_setup(terminal=True)  # a question would raise: no answer is typed
        self.assertEqual((code, self.writes()), (0, []), output)
        self.assertEqual(self.missing(output), ["branch protection", "a managed repository row"], output)

    def test_a_login_that_only_reads_needs_admin(self) -> None:
        self.ready()
        self.github(admin=False, push=False)
        self.run_setup("--reviewers", "codex")
        self.declare({"policy": {"merge": "auto"}})
        _, output = self.run_setup()
        self.assertIn("ask an owner for the admin role, or ship from a repository you own", output)
        self.assertNotIn("runner-merge", output)

    def refused_ownership(self, **state: object) -> str:
        """Setup with a yes ready, on a repository `sd-ship merge` refuses: no question, no write, the row as it was."""
        self.ready()
        self.github(**state)
        self.answers = ["yes\n"]
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertEqual((code, self.writes(), self.row_settings()[:2]), (0, [], (0, "github")), output)
        self.assertNotIn("turn on branch protection", output)
        self.assertIn("branch protection (not checked)", output)
        return output

    def test_an_origin_that_was_renamed_is_offered_nothing(self) -> None:
        output = self.refused_ownership(full_name="operator/renamed")
        self.assertIn(f"merge rights on {SLUG} (GitHub ownership did not match origin)", output)
        self.assertIn("git remote set-url origin https://github.com/operator/renamed.git", output)

    def test_a_repository_others_push_to_is_offered_nothing_until_its_row_merges(self) -> None:
        output = self.refused_ownership(others=["colleague"])
        self.assertIn(f"merge rights on {SLUG} ({SLUG} lets colleague push too)", output)
        self.assertIn(f"sd db repo runner-merge {self.repo} auto", output)
        self.declare({"policy": {"merge": "auto"}})
        code, output = self.run_setup(terminal=True)
        self.assertEqual((code, len(self.writes())), (0, 1), output)
        self.assertIn("nothing is missing for review or for ship", output)

    def test_guest_mode_is_offered_nothing(self) -> None:
        with mock.patch("sd_lib.written_mode", return_value="guest"):
            self.assertIn("a mode that may merge", self.refused_ownership())

    def consented(self, before: str, after: str) -> str:
        """A repository ready for review by codex, then the registry changed under its `reviewers` line."""
        self.ready()
        self.github()
        self.answers = ["yes\n"]
        _, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertIn("nothing is missing", output)
        self.registry(before, after)
        code, output = self.run_setup()
        self.assertEqual((code, self.missing(output)), (0, ["a reviewer allowed to see this code"]), output)
        return output

    def test_a_consented_reviewer_the_registry_disabled_is_named(self) -> None:
        output = self.consented("codex:   { ", 'codex:   { enabled: false, reason: "off in the fixture", ')
        self.assertIn("'codex' is disabled: off in the fixture", output)

    def test_a_consented_reviewer_whose_command_changed_is_named(self) -> None:
        self.assertIn("fingerprints as", self.consented('"codex exec"', '"codex exec --other"'))

    def test_a_consented_reviewer_outside_the_order_is_named(self) -> None:
        self.assertIn("codex is not in the reviewer order", self.consented("reviewer: [codex, agy, claude]", "reviewer: [agy, claude]"))

    def without_codex(self) -> None:
        """A machine with claude and no codex."""
        self.ready()
        self.github()
        (self.bin / "codex").rename(self.bin / "claude")
        (self.home / ".codex/auth.json").unlink()

    def test_a_reviewer_that_runs_needs_no_codex_beside_it(self) -> None:
        """sd:15539: one allowed reviewer that runs is enough, so the login of another is not missing."""
        self.without_codex()
        _, output = self.run_setup("--reviewers", "codex claude")
        self.assertNotIn("codex login", output)
        self.assertNotIn("a reviewer that can run", output)

    def test_with_none_allowed_yet_the_fix_names_a_reviewer_that_runs(self) -> None:
        self.without_codex()
        _, output = self.run_setup()
        self.assertNotIn("codex", output.split("still missing", 1)[1])
        self.assertIn(f"--repo {self.repo} --reviewers claude`", output)

    def test_a_consented_reviewer_that_is_not_installed_is_named(self) -> None:
        self.ready()
        self.github()
        _, output = self.run_setup("--reviewers", "claude")
        self.assertIn("a reviewer that can run (Install the configured executable for claude.)", output)

    def test_a_machine_that_denies_every_reviewer_is_named(self) -> None:
        """`sd-review` reads the machine's `deny` before any `reviewers` line, so a consent here changes nothing."""
        self.ready()
        self.github()
        self.answers = ["yes\n"]
        self.run_setup("--reviewers", "codex", terminal=True)
        config = self.home / ".config" / sd_lib.CONFIG_RELATIVE_PATH
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"config": {"sd": {"external_reviews": "deny"}}}))
        code, output = self.run_setup()
        self.assertEqual((code, self.missing(output)), (0, ["a reviewer allowed to see this code"]), output)
        self.assertIn("sd config set sd.external_reviews configured", output)

    def test_the_base_the_row_declares_is_the_branch_checked_and_protected(self) -> None:
        """`sd-ship` merges into `policy.base`; main, GitHub's default, is protected here and `nightly` is not."""
        self.ready()
        self.github()
        self.answers = ["yes\n"]
        self.run_setup("--reviewers", "codex", terminal=True)
        with contextlib.closing(sqlite3.connect(self.home / ".local/share/sd/sd.db")) as store, store:
            store.execute("UPDATE repo SET declarations = ?", (json.dumps({"policy": {"base": "nightly"}}),))
        code, output = self.run_setup()
        self.assertEqual((code, self.missing(output)), (0, ["branch protection"]), output)
        self.assertIn("branch protection on nightly", output)
        code, output = self.run_setup(terminal=True)
        self.assertEqual((code, self.writes()[1:]), (0, [["PUT", f"repos/{SLUG}/branches/nightly/protection"]]), output)
        self.assertIn("nothing is missing for review or for ship", output)

    def test_a_base_that_does_not_read_leaves_protection_unchecked(self) -> None:
        """An unread policy is not "none declared": asking about main could protect a branch nobody ships to."""
        self.ready()
        self.github()
        with mock.patch("sd_lib.policy_base", side_effect=sd_lib.ConfigError("the fixture's store is down")):
            code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertEqual((code, self.writes()), (0, []), output)
        self.assertIn("branch protection (not checked: the fixture's store is down)", output)

    def test_an_administrator_of_a_fork_is_not_told_it_can_ship(self) -> None:
        """`sd-ship merge` refuses a fork whoever administers it, so its protection is neither offered nor enough."""
        self.ready()
        self.github(fork=True)
        self.answers = ["yes\n"]
        code, output = self.run_setup("--reviewers", "codex", terminal=True)
        self.assertNotIn("nothing is missing", output)
        self.assertIn(f"an origin that is not a fork, which {SLUG} is", output)
        self.assertEqual((code, self.writes()), (0, []), output)

    def test_a_folder_inside_the_checkout_reads_and_writes_the_consent_review_reads(self) -> None:
        self.ready()
        self.github()
        self.run_setup("--reviewers", "")
        checkout, self.repo = self.repo, self.repo / "docs"
        self.repo.mkdir()
        code, output = self.run_setup("--reviewers", "codex")
        self.assertIn("a reviewer allowed to see this code", self.missing(output), "the checkout's file denies: " + output)
        self.assertEqual((code, list(self.repo.iterdir())), (0, []), "no second file beside the one review reads")
        self.assertTrue((checkout / "CLAUDE.local.md").is_file())

    def test_a_mistyped_path_does_not_set_the_checkout_around_it_up(self) -> None:
        checkout, self.repo = self.repo, self.repo / "dcos"
        with self.assertRaises(FileNotFoundError):
            self.run_setup("--reviewers", "")
        self.assertFalse((checkout / "CLAUDE.local.md").exists())


if __name__ == "__main__":
    unittest.main()
