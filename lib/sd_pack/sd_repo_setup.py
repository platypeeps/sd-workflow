"""What `sd_install.py --repo` does once the consent block is written (sd:15151).

It makes the workflow database when there is none, registers the checkout,
starts the privacy-pattern file, offers branch protection, and ends with one
list of what review and ship still lack, each with its fix. Every step reads
before it writes, so a second run changes nothing and a run cut short is
finished by the next one.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import re
import shlex
import shutil
import sys
from collections.abc import Callable, Iterator, Mapping
from typing import Any, NamedTuple, TextIO

import sd_lib

#: Whether this machine has the macOS sandbox to offer.
MACOS = sys.platform == "darwin"


class SetupError(Exception):
    """A step that could not finish; the message names why."""


class Gap(NamedTuple):
    """One thing `need` (review or ship) still lacks, and what supplies it."""

    need: str
    what: str
    fix: str


Issues = Mapping[str, list[dict[str, Any]]]  # what stops each reviewer on the order, by name; none is ready


@contextlib.contextmanager
def process_environment(environ: Mapping[str, str]) -> Iterator[None]:
    """Run under `environ`: the database, `gh` and Codex readers all resolve `HOME` from the process."""
    kept = dict(os.environ)
    os.environ.clear()
    os.environ.update(environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(kept)


# --- the machine's files --------------------------------------------------------


def enclosing_checkout(start: pathlib.Path) -> pathlib.Path:
    """The checkout `start` is in, which a folder inside one is not."""
    root = sd_lib.repo_root(start)
    if root is None:
        raise SetupError(f"{start} is not inside a git checkout, so nothing was registered; run `git init` there first")
    return root


def register_checkout(repo: pathlib.Path, out: TextIO, dry_run: bool) -> None:
    """Make the database when there is none, and the checkout's row, or bring the row to the live origin.

    An existing database is opened, never migrated: `connect` refuses an older one and names the command.
    """
    imported = sd_lib.import_sd_db()
    if imported.module is None:
        raise SetupError(imported.problem)
    from sd_db import paths, repos  # noqa: PLC0415 - the copy the gateway resolved
    from sd_db.database import connect, default_path  # noqa: PLC0415
    from sd_db.migrate import initialise  # noqa: PLC0415

    path = default_path()
    if not path.exists():
        if dry_run:
            print(f"would create the workflow database at {path} and register {repo}", file=out)
            return
        print(f"created the workflow database at {initialise().path}", file=out)
    connection = connect(path, write=not dry_run)
    try:
        row = repos.row_for(connection, repo)
        remote, mode = repos.detect(repo)
        remote = remote and without_credentials(remote)  # the row's remote is listed as it is stored
        held = row["remote"] and without_credentials(row["remote"]) if row is not None else None
        if held and remote and remote != held and not repos.same_remote(remote, held):
            # the row's declarations, merge permission included, were set for the repository it names
            raise SetupError(
                f"origin {shown_remote(repos, remote)} names another repository than the row for {row['path']} "
                f"({shown_remote(repos, held)}), "
                f"so the row is kept as it is; to register the new one on purpose, run "
                f"`{shlex.quote(paths.sd_command())} db repo remove {shlex.quote(str(repo))} --who NAME --reason 'origin moved'`, which previews "
                f"what goes, then run this again")
        if row is not None and remote in (None, row["remote"]) and mode in (None, row["mode"]):
            print(f"{row['path']} is already registered", file=out)
        elif dry_run:
            print(f"would register {repo}", file=out)
        else:
            print(f"registered {repos.add(connection, repo, remote=remote)}", file=out)
    finally:
        connection.close()


def without_credentials(remote: str) -> str:
    """A remote URL less its credentials: an http(s) one loses its whole user part, any other its password alone."""
    bare = re.sub(r"^(https?://)[^/?#]*@", r"\1", remote, flags=re.IGNORECASE)
    return re.sub(r"^([a-zA-Z][\w+.-]*://[^/?#:@]*):[^/?#]*@", r"\1@", bare)


def shown_remote(repos: Any, remote: str) -> str:
    """The repository `remote`, which holds no credentials, names in a message."""
    return repos.remote_identity(remote) or remote


def privacy_file() -> pathlib.Path:
    """The privacy-pattern file `sd-docs-lint` and `local-leak-guard` read.

    `sd.privacy_patterns` names it; unset reads `privacy-patterns` in
    `$SYSTEM_TOOLS_CONFIG`, else in `${XDG_CONFIG_HOME:-~/.config}/system`.
    """
    configured = sd_lib.core_setting("privacy_patterns")
    if configured:
        return pathlib.Path(configured).expanduser()
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return pathlib.Path(os.environ.get("SYSTEM_TOOLS_CONFIG") or os.path.join(config, "system")) / "privacy-patterns"


def privacy_patterns(text: str) -> list[str]:
    """The rules in a pattern file's `text`: every line that is neither blank nor a comment."""
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def start_privacy(out: TextIO, dry_run: bool) -> None:
    """Add the home directory, escaped for `grep -E`, to a pattern file that is absent or holds no pattern."""
    path = privacy_file()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    if privacy_patterns(text):
        print(f"privacy patterns at {path}, left as they are", file=out)
        return
    if dry_run:
        print(f"would start the privacy patterns at {path} with your home directory", file=out)
        return
    rule = re.sub(r"([][\\.*^$+?(){}|])", r"\\\1", str(pathlib.Path.home()))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:  # append: a comment already there stays
        handle.write(("\n" if text and not text.endswith("\n") else "") + rule + "\n")
    print(f"started the privacy patterns at {path} with your home directory; add one extended regular "
          "expression per line for each other private host, name or address", file=out)


def hide_local_file(repo: pathlib.Path, dry_run: bool) -> None:
    """Keep the pack's own file out of the reader's change: `--user` excludes it globally, `--repo` alone does not."""
    held = sd_lib.git_dirs(repo)
    if dry_run or held is None or sd_lib.git_output(["check-ignore", sd_lib.LOCAL_FILE_NAME], repo):
        return
    path = held[0] / "info" / "exclude"  # the common directory's, which every worktree reads
    text = path.read_bytes() if path.exists() else b""  # the reader's file, in any encoding
    path.parent.mkdir(exist_ok=True)
    with path.open("ab") as handle:
        handle.write((b"\n" if text and not text.endswith(b"\n") else b"") + f"/{sd_lib.LOCAL_FILE_NAME}\n".encode())


# --- what review lacks -----------------------------------------------------------


def consent_gap(repo: pathlib.Path, line: str | None, refusal: str, registry: Any, issues: Issues,
                **eligibility: Any) -> Gap:
    """No reviewer on the order may see this code: which entries review passes over and why, or that none was allowed.

    The fix offers to allow the first on the order that runs, else the first."""
    import sd_registry  # noqa: PLC0415

    name = next((name for name, found in issues.items() if not found), next(iter(issues), "NAME"))

    def passed_over(name: str) -> str:
        try:
            sd_registry.pick(registry, name, **eligibility)
        except sd_registry.RegistryError as error:
            return str(error)
        return f"{name} is not in the reviewer order"

    what, again = "a reviewer allowed to see this code", f"python3 bin/sd_install.py --repo {shlex.quote(str(repo))}"
    drop = f"delete the `reviewers` line in {sd_lib.LOCAL_FILE_NAME}, then run `{again}"
    if line == "":
        return Gap("review", what, f"{drop} --reviewers {name}`")
    if line is None and refusal:
        return Gap("review", what, f"run `{again} --reviewers {name}`")
    why = "; ".join(map(passed_over, eligibility["consent"])) or refusal or "the registry enables none"
    return Gap("review", f"{what} ({why})", f"correct {registry.path}" + (f", or {drop}`" if line else ""))


def reader_gaps(issues: Issues, eligible: list[Any], allowed: dict[str, Any], login: dict[str, Any]) -> list[Gap]:
    """What keeps every reviewer that review would use from running: one that runs is enough."""
    # with none allowed yet, any on the order would do; an allowed one that is not on it is `consent_gap`'s to name
    readers = [entry.name for entry in eligible] or [name for name in issues if not allowed or name in allowed]
    stopped = {name: issues[name] for name in readers}
    if not stopped or not all(stopped.values()):
        return []
    if list(stopped) == ["codex"]:
        if shutil.which("codex") is None:
            return [Gap("review", "codex login", "install the Codex CLI, then run `codex login`")]
        return [Gap("review", f"codex login ({login['reason']})", "run `codex login` with a ChatGPT plan")]
    said = " ".join(issue["next_action"] for issues in stopped.values() for issue in issues)
    return [Gap("review", f"a reviewer that can run ({said})", "supply what one of them names")]


def review_gaps(repo: pathlib.Path, consent: str | None) -> list[Gap]:
    """A reviewer that can run, one allowed to see the code, and a check entrypoint; no credential is printed."""
    import sd_registry  # noqa: PLC0415
    import sd_review_readiness  # noqa: PLC0415
    import sd_status_cli  # noqa: PLC0415

    gaps = []
    review = sys.modules.get("sd_review") or sd_status_cli._sibling("sd-review", "sd_review")
    registry, unread = sd_registry.read_or_report(sd_registry.machine_or_shipped(), with_database=True)  # as `sd-review` reads it
    if unread:
        gaps.append(Gap("review", f"a provider registry ({unread})", "repair what that error names; "
                        f"with no {sd_registry.registry_path()}, review reads the one the pack ships"))
    policy = sd_lib.core_setting("external_reviews")
    allowed: dict[str, Any] = {}
    refusal = ""
    try:  # a machine's `deny` has its own entry below, so the line is judged as it stands once that is lifted
        allowed, _ = sd_registry.resolve_consent(registry, consent, "configured" if policy == "deny" else policy)
    except sd_registry.ConsentRefusal as error:
        refusal = str(error)
    eligibility = {"consent": allowed, "readers": review.READERS}
    eligible = sd_registry.select_reviewers(registry, **eligibility)
    login = review.codex_preflight_state()
    issues = {entry.name: sd_review_readiness.provider_issues(entry, login, os.environ, str(repo), {})
              for entry in registry.order("reviewer")}
    gaps += reader_gaps(issues, eligible, allowed, login)
    if policy == "deny":  # `sd-review` reads it before any `reviewers` line, so no consent here lifts it
        gaps.append(Gap("review", "a reviewer allowed to see this code (this machine's sd.external_reviews denies every one)",
                        "run `sd config set sd.external_reviews configured`, which allows every enabled reviewer in each "
                        "repository without a `reviewers` line"))
    if not eligible and (consent == "" or refusal or not unread):
        gaps.append(consent_gap(repo, consent, refusal, registry, issues, **eligibility))
    try:
        unchecked = "" if sd_lib.detect_entrypoints(repo).commands else "none found"
    except sd_lib.ConfigError as error:
        unchecked = str(error)
    if unchecked:
        gaps.append(Gap("review", f"a check entrypoint ({unchecked})",
                        f"add a `check` target to the Makefile, or a `check:` line to {sd_lib.LOCAL_FILE_NAME}"))
    return gaps


# --- what ship lacks -------------------------------------------------------------


def merge_right_gaps(repo: pathlib.Path, slug: str, found: dict[str, Any]) -> list[Gap]:
    """What stops this login merging into `slug`, whose repository object is `found`, as `sd-ship merge` decides it."""
    import sd_lane_train  # noqa: PLC0415
    import sd_ship_remote  # noqa: PLC0415
    from sd_lane_base import LaneError  # noqa: PLC0415

    gaps = []
    if sd_lib.written_mode(repo) == "guest":
        gaps.append(Gap("ship", "a mode that may merge, which guest is not", f"delete `mode: guest` in {sd_lib.LOCAL_FILE_NAME}"))
    if found.get("fork") is not False:  # as `GitHub.owned` reads it: merge refuses a fork, whoever administers it
        gaps.append(Gap("ship", f"an origin that is not a fork, which {slug} is",
                        "point origin at a repository of your own that is not a fork; `sd-ship merge` refuses a fork"))
    rights = found.get("permissions") or {}
    if rights.get("admin") is not True and rights.get("push") is not True:
        gaps.append(Gap("ship", f"admin rights on {slug}", "ask an owner for the admin role, or ship from a repository you own"))
    if gaps:
        return gaps
    github = sd_ship_remote.GitHub(repo, slug)
    try:
        github.owned()
        return []
    except sd_ship_remote.Refusal as error:
        fix = error.workflow["next_action"]
        pushes = sd_lib.push_only(github.answer)
        if (pushes or sd_lib.coownership_only(github.answer)) and github.metadata is not None:
            try:
                if sd_lane_train.default_runner_merge(repo) == "auto":
                    return []
            except LaneError:  # no row of this origin: the command below, which goes by path, could grant another repository
                return [Gap("ship", f"merge rights on {slug} ({error}; no row of this origin reads)",
                            "run this again once the workflow database holds a row of this origin"
                            + (", or ask an owner for the admin role" if pushes else ""))]
            row = f"run `sd db repo runner-merge {shlex.quote(str(repo))} auto`"
            if pushes:
                return [Gap("ship", f"admin rights on {slug}, or a row that merges with your push right",
                            f"{row}, or ask an owner for the admin role")]
            fix = f"if you expect those pushers, {row}"
        elif (named := str(found.get("full_name") or slug)).lower() != slug:
            fix = f"run `git remote set-url origin {shlex.quote(f'https://github.com/{named}.git')}`, then run this again"
        return [Gap("ship", f"merge rights on {slug} ({error})", fix)]


def ship_gaps(repo: pathlib.Path, offer: Callable[..., str]) -> list[Gap]:
    """The `gh` login, the origin, admin rights and branch protection, which `offer` may turn on."""
    import sd_ci  # noqa: PLC0415
    import sd_pr_state_cli  # noqa: PLC0415
    import sd_ship_remote  # noqa: PLC0415

    gaps, slug = [], ""
    if not sd_pr_state_cli.gh_authenticated(repo):
        gaps.append(Gap("ship", "gh login", "install the GitHub CLI if it is absent, then run `gh auth login`"))
    try:
        slug = sd_ship_remote.origin_slug(repo)
    except sd_ship_remote.Refusal as error:
        gaps.append(Gap("ship", f"a github.com origin ({error})", error.workflow["next_action"]))
    if gaps:
        return [*gaps, *(Gap("ship", f"{what} (not checked)", "supply the ship entries above, then run this again")
                         for what in ("admin rights", "branch protection"))]
    raw = sd_ci.gh_call(repo)

    def origin_call(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        """`gh` fills `{owner}/{repo}` from any remote, an upstream too; this names the origin."""
        return raw(method, path.replace(sd_lib.REPOSITORY_QUERY, f"repos/{slug}"), body)

    status, found = origin_call("GET", sd_lib.REPOSITORY_QUERY)
    default = found.get("default_branch") if status == 200 and isinstance(found, dict) else None
    if not default:
        said = found.get("message") if isinstance(found, dict) else None
        return [Gap("ship", f"{what} (not checked: {said or 'GitHub named no default branch'})",
                    f"check that this login can read {slug}, then run this again")
                for what in ("admin rights", "branch protection")]
    if gaps := merge_right_gaps(repo, slug, found):
        return [*gaps, Gap("ship", "branch protection (not checked)", "supply the ship entries above, then run this again")]
    try:
        branch = sd_lib.policy_base(repo) or default  # the branch `sd-ship` merges into
    except sd_lib.ConfigError as error:
        return [Gap("ship", f"branch protection (not checked: {error})", "resolve that error, then run this again")]

    def unprotected() -> sd_ship_remote.Refusal | None:
        """Why `sd-ship merge` would refuse `branch` as it stands, or None."""
        try:
            sd_ship_remote.GitHub(repo, slug).gate(branch, "")
        except sd_ship_remote.Refusal as error:
            return error
        return None

    refusal = unprotected()
    if refusal is None:
        return []
    fix = refusal.workflow["next_action"]
    if refusal.workflow["blocker"]["code"] == "protection_required" and found["permissions"].get("admin") is True:
        # not a plan without the feature, a failed read, nor a login that may only push, which cannot write the rule
        fix = offer(repo, slug, branch, origin_call)
        refusal = refusal if fix else unprotected()
    return [Gap("ship", f"branch protection on {branch} ({refusal})", fix or refusal.workflow["next_action"])] if refusal else []


def offer_protection(repo: pathlib.Path, slug: str, branch: str, call: Callable[..., tuple[int, Any]], out: TextIO,
                     dry_run: bool) -> str:
    """Ask, then create the fleet standard's classic protection; "" once it stands, else what to do instead.

    Only a branch with no protection at all is offered it: a rule that exists is never rewritten. `sd-ship merge`
    posts the check the rule requires only where `ci` is local and the row is managed, so a yes sets both, in the
    standard's order: `ci` before the rule, `managed` last. A rule GitHub refuses puts the row's own `ci` back.
    It grants no merge: `runner_merge` stays as it is.
    """
    import sd_standard  # noqa: PLC0415

    settings = f"https://github.com/{slug}/settings/branches"

    def creation() -> Any:
        steps, _ = sd_standard.protection_steps(call, branch, settings)
        return next((step for step in steps if step.state == "change" and step.before == "none"), None)

    sd_lib.import_sd_db()
    from sd_db import repos  # noqa: PLC0415
    from sd_db.database import connect, transaction  # noqa: PLC0415
    from sd_db.writes import declared_ci, upsert_repo  # noqa: PLC0415

    by_hand = f"require a pull request, strict named checks and administrators in {settings}"
    if creation() is None:
        return by_hand
    again = f"run `python3 bin/sd_install.py --repo {shlex.quote(str(repo))}` in a terminal and answer yes"
    if dry_run:
        return again
    connection = connect()
    try:
        row = repos.row_for(connection, repo)
        if row is None:
            raise SetupError(f"{repo} is not registered, so its checks cannot go local")
        jenkins = sd_lib.git_output(["ls-tree", "--name-only", "HEAD", "--", "Jenkinsfile"], repo) == "Jenkinsfile"
        if held := sd_standard.ci_kept(row, jenkins):
            return f"{held}; {by_hand}"
        if not sys.stdin.isatty():
            return again
        print(f"turn on branch protection for {branch} of {slug}? It requires a pull request with 0 approvals and the "
              f"`{sd_lib.LOCAL_GATE_CONTEXT}` check, for administrators too. It also marks this repository managed "
              "with `ci` local, so `sd-ship merge` runs the check here and posts it. yes or no; empty is no:", file=out)
        if sys.stdin.readline().strip().lower() not in ("y", "yes"):
            return again
        step = creation()  # again: the answer may have taken minutes, and the write replaces a whole rule
        if step is None:
            return by_hand
        with transaction(connection):  # what the row declares now: the question may have stood for minutes
            declared = declared_ci(repos.row_for(connection, repo)["declarations"])
            repos.set_ci(connection, row["path"], "local")
        try:
            step.write()
        except sd_standard.StandardRefusal as error:
            if not 400 <= error.status < 500 and creation() is None:  # a rule stands, or it cannot tell
                raise SetupError(f"{error}; GitHub may have made the rule all the same, so `ci` stays local") from error
            with transaction(connection):
                if declared_ci(repos.row_for(connection, repo)["declarations"]) == "local":  # not a newer choice
                    upsert_repo(connection, row["path"], ci=declared or "")
            raise
        repos.set_managed(connection, row["path"], "yes", bypass_standard=True)
    finally:
        connection.close()
    print(f"branch protection is on for {branch} of {slug}", file=out)
    return ""


# --- the builder sandbox ---------------------------------------------------------

SANDBOX_QUESTION = """\
Run unattended builders in the macOS sandbox? [y/N]
A builder is an AI agent that writes code while you are away.
On:  its shell commands can change files only in the project, temporary
     folders and sd's own records, and cannot read your SSH or AWS keys.
Off: its shell commands can do anything your account can do.
Cost: a build can fail if it needs a blocked file or program. gh is
      one of them.
Limit: this catches mistakes. It does not stop a determined attacker.
Your own Claude sessions do not change.
Change it later: sd config set sd.builder_sandbox on|off"""


def offer_sandbox(out: TextIO, dry_run: bool) -> bool:
    """Whether `sd.builder_sandbox` is on, asked first while unset: a typed line sets it, only a yes to on (sd:15156)."""
    import sd_main_config  # noqa: PLC0415

    chosen = sd_lib.core_setting("builder_sandbox")
    if chosen is None and not dry_run and sys.stdin.isatty():
        print(SANDBOX_QUESTION, file=out)
        if answer := sys.stdin.readline():  # an ended input typed no answer
            chosen = "on" if answer.strip().lower() in ("y", "yes") else "off"
            sd_main_config.replace_setting("sd.builder_sandbox", chosen)
    return chosen == "on"


# --- the run ---------------------------------------------------------------------


def finish(start: pathlib.Path, consent: str | None, environ: Mapping[str, str], out: TextIO, *,
           dry_run: bool = False) -> int:
    """Run every step and print the one list; 1 when a step failed, whatever is still missing."""
    failed: list[str] = []
    gaps: list[Gap] = []

    def attempt(name: str, action: Callable[[], Any], otherwise: Any = ()) -> Any:
        try:
            return action()
        except Exception as error:  # noqa: BLE001 - one step's failure is its own: it is printed and fails the run
            print(f"error: {name}: {error}", file=out)
            failed.append(name)
            return otherwise

    def offer(repo: pathlib.Path, slug: str, branch: str, call: Callable[..., tuple[int, Any]]) -> str:
        if "the workflow database" in failed:  # the row at this path may be another repository's
            return "resolve the error above, then run this again"
        return attempt("branch protection", lambda: offer_protection(repo, slug, branch, call, out, dry_run),
                       "resolve the error above, then run this again")

    with process_environment(environ):
        repo = attempt("the checkout", lambda: enclosing_checkout(start), None)
        if repo is None:
            return 1
        attempt("the workflow database", lambda: register_checkout(repo, out, dry_run))
        attempt("the local file", lambda: hide_local_file(repo, dry_run))
        attempt("the privacy patterns", lambda: start_privacy(out, dry_run))
        gaps += attempt("the review list", lambda: review_gaps(repo, consent))
        gaps += attempt("the ship list", lambda: ship_gaps(repo, offer))
        if sd_lib.unmanaged(repo, warn=False):  # read last: a yes above marks it managed
            gaps.append(Gap("ship", "a managed repository row, without which `sd-ship prepare` reviews and opens nothing",
                            f"run `sd fleet standard` in {repo}, which previews what it would set"))
        boxed = attempt("the builder sandbox", lambda: offer_sandbox(out, dry_run), None) if MACOS else None
    if gaps:
        print("still missing (ship needs the review entries too):", file=out)
        for gap in gaps:
            print(f"  {gap.need:<6}  {gap.what}\n          fix: {gap.fix}", file=out)
    elif not failed:
        print("nothing is missing for review or for ship", file=out)
    if boxed is False:  # None: not macOS, or the setting did not read
        print("unattended builders run outside the macOS sandbox; to turn it on, run "
              "`sd config set sd.builder_sandbox on`", file=out)
    return 1 if failed else 0
