#!/usr/bin/env python3
"""`sd-review setup-github`: install the opt-in routing lane in this repository.

This is the one surface in the review lane that writes. `bin/sd-review` reviews
and never posts -- `tests/test_sd_review_boundary.py` proves it structurally, by
reading that file's imports and call sites -- so the installer lives here, in its
own module, and the proof stays about the file it is a proof of.

What gets installed is a workflow that *reports*. It resolves the pull request's
diff, runs `route()` over the repository's policy, and prints the plan. It
requests no reviewer, posts no comment, and holds `contents: read`, so a pull
request cannot be made worse by it -- which is the whole reason a repository is
allowed to opt in at all.

Since sd:435 it writes a second file: the Dependabot `ignore:` guard for the
pin, into `.github/dependabot.yml`, from the one template in
`lib/sd_pack/sd_setup_guard.py`. The guard is text the consumer's file gains or has
replaced; the rest of that file stays the consumer's.

Two refusals, each with a decision behind it:

  * A `guest` repository, whose control was never established, cannot install
    it (R10-D5); `minimal`, the operator's own quiet repository, may (sd:1292).
  * A pack checkout with uncommitted changes refuses to pin itself, because a
    pin is a promise that the bytes a consumer runs are the bytes reviewed here.
`--remove` deletes the workflow and its guard: how a `repo.ci = local`
repository (sd:1843), where the workflow never runs, sheds the lane.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Callable, Iterable, Mapping, TextIO

_BIN = str(pathlib.Path(__file__).resolve().parent)
if _BIN not in sys.path:
    sys.path.insert(0, _BIN)

import sd_lib  # noqa: E402
import sd_setup_guard  # noqa: E402

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_REFUSED = 3

ACTION_REPOSITORY = sd_setup_guard.ACTION_SLUGS[0]
ACTION_SUBPATH = "actions/review-route"
# Pinned by digest with the tag beside it, because that is what this
# repository's own workflow security audit requires -- and a consumer inherits
# the file this writes.
CHECKOUT_ACTION = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
CHECKOUT_VERSION = "v7.0.1"
WORKFLOW_RELATIVE_PATH = pathlib.Path(".github") / "workflows" / "sd-review-route.yml"


class Refusal(Exception):
    """A precondition said no. Exit 3, and the message names what was wrong."""


class UsageError(Exception):
    """An invocation fault: exit 2, one sentence, no traceback."""


def pack_root() -> pathlib.Path:
    """The checkout this file is being run from."""

    return pathlib.Path(__file__).resolve().parents[2]


def resolve_pin(pack: pathlib.Path, given: str | None) -> str:
    """The commit a consumer's workflow will name, or a refusal.

    `git rev-parse HEAD` in a dirty checkout returns a commit that exists and a
    working tree that does not, which is a pin that lies. `--pin` is the escape
    hatch for naming a different commit, and is not second-guessed.
    """

    if given:
        return given
    head = sd_lib.git_output(["rev-parse", "HEAD"], pack)
    if not head:
        raise Refusal(f"cannot read the pack's HEAD commit in {pack}; pass --pin <sha>")
    if sd_lib.git_output(["status", "--porcelain"], pack):
        raise Refusal(
            f"the pack checkout at {pack} has uncommitted changes, so {head[:12]} does not "
            "describe what a consumer would run; commit them or pass --pin <sha>"
        )
    return head


def action_reference(pin: str | None) -> str:
    """How the workflow names the action.

    In the pack's own repository a digest cannot close its bootstrap: it names
    a commit that exists only once the pull request merges. `$/` needs none;
    `./` reads the action out of the head checkout above (`self-repository`).
    Everywhere else the digest is the point -- which is also why the pin is
    resolved only when it will be written, so a dirty pack checkout cannot block
    a self-install that never names a commit.
    """

    if pin is None:
        return f"$/{ACTION_SUBPATH}"
    return f"{ACTION_REPOSITORY}/{ACTION_SUBPATH}@{pin}"


def workflow_text(action_ref: str) -> str:
    """The workflow a consumer gets: one job, one action, read permission only."""

    return f"""\
# Installed by `sd-review setup-github`. Opt-in: nothing installs this file, and
# deleting it removes the lane.
#
# What it does: resolves this pull request's diff, runs `route()` over this
# repository's review policy -- the repo row's review declaration where a workflow
# database answers, the built-in default where none does, as on a GitHub runner --
# and prints the resulting plan.
#
# What it does not do: it requests no reviewer, posts no comment, sets no label,
# and holds `contents: read` and nothing else, so it cannot affect this pull
# request's outcome. Asking a remote reviewer for a review is a separate change
# with its own decision record.
name: sd-review route

on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]

permissions:
  contents: read

# A superseded plan is a stale plan: when a pull request is pushed to twice in
# quick succession, the older run is describing a diff that no longer exists.
concurrency:
  group: sd-review-route-${{{{ github.event.pull_request.number }}}}
  cancel-in-progress: true

jobs:
  route:
    name: route
    runs-on: ubuntu-latest
    # The work is a diff and a pure function over it, measured in seconds. This
    # ceiling is not a budget, it is the point at which a hung runner stops
    # costing a repository capacity for a job that reports and nothing more.
    timeout-minutes: 10
    steps:
      - name: Check out the pull request
        uses: {CHECKOUT_ACTION} # {CHECKOUT_VERSION}
        with:
          # The pull request's head ref, not the default `refs/pull/N/merge`
          # and not the bare head SHA.
          #
          # Not `/merge`: GitHub does not create that ref for a pull request
          # with conflicts. Measured on one (#966, sd:878), GitHub starts no
          # `pull_request` run at all in that state, so this job never reaches
          # checkout there. What the merge ref would lose is the window between
          # the two -- mergeable when the event fires, conflicted by the time
          # the runner checks out -- and that window has not been produced. An
          # advisory lane must never be the thing that makes one look worse.
          #
          # Not the bare SHA: with `fetch-depth: 0`, `actions/checkout` fetches
          # `+refs/heads/*` and tags, and adds a pull refspec only when the ref
          # *is* one. A fork's head commit is on no branch of this repository,
          # so a SHA checkout resolves for same-repo pull requests and fails
          # for forks.
          #
          # And not `repository: <fork>`, which would make `origin` the fork --
          # `origin/${{{{ github.base_ref }}}}` would then name the fork's base
          # branch, and `route()` would measure the diff against the wrong
          # thing while looking like it worked.
          #
          # `refs/pull/N/head` is the head commit either way, exists whether or
          # not the pull request merges cleanly, and leaves `origin` pointing
          # at this repository.
          ref: refs/pull/${{{{ github.event.pull_request.number }}}}/head
          # `route()` measures the branch against its merge base, which a
          # shallow clone does not contain.
          fetch-depth: 0
          persist-credentials: false
{sd_setup_guard.HEAD_CHECK_STEP}      - name: Report the routing plan
        uses: {action_ref}
"""


def setup_github(
    root: pathlib.Path,
    args: argparse.Namespace,
    *,
    load_policy: Callable[[pathlib.Path], tuple[Mapping[str, Any], str]],
) -> dict[str, Any]:
    """Install the routing lane in this repository, or refuse and say why.

    `load_policy` is the whole seam `bin/sd-review` names: the installer reads
    the policy through the same validator a review does, so a policy this
    refuses to install against is one no review would have run against either.
    The lane used to be handed the backend table as well, to name the providers
    it was not going to ask. It names none now -- a provider list belongs to the
    registry, and this lane reads the registry for the same reason it posts a
    review: it does not.
    """

    # R10-D5 is a registry row now, cited here and not in the message: an id in
    # a string reads as a copy of the table, and no check can tell the two apart.
    repo_mode = sd_lib.mode(root)
    if repo_mode not in sd_setup_guard.LANE_MODES:
        raise Refusal(f"this repository is in {repo_mode} mode; only a full- or minimal-mode "
                      "repository installs the routing lane")

    policy, policy_source = load_policy(root)
    pack = pack_root()
    self_install = root == pack
    pin = None if self_install else resolve_pin(pack, args.pin)
    target = root / WORKFLOW_RELATIVE_PATH
    text = workflow_text(action_reference(pin))
    existing = _read(target)
    dependabot = root / sd_setup_guard.DEPENDABOT_RELATIVE_PATH
    current = _read(dependabot)
    found = sd_setup_guard.guard_state(current, sd_setup_guard.DEFAULT_ACTION)

    result: dict[str, Any] = {
        "repo": str(root),
        "mode": repo_mode,
        "policy_source": policy_source,
        "workflow": str(WORKFLOW_RELATIVE_PATH),
        "action": action_reference(pin),
        "pin": pin,
        "dependabot": str(sd_setup_guard.DEPENDABOT_RELATIVE_PATH),
        "guard": found,
        "dry_run": bool(args.dry_run),
        "status": "installed",
    }

    if existing is not None and existing != text and not args.force:
        raise Refusal(
            f"{WORKFLOW_RELATIVE_PATH} exists and differs from what this build writes; "
            "rerun with --force to replace it"
        )
    guard_text = guard_after(current, found, self_install=self_install, force=args.force,
                             slugs=sd_setup_guard.workflow_slugs(root, WORKFLOW_RELATIVE_PATH, text))
    if existing == text and guard_text == current:
        result["status"] = "unchanged"

    if args.dry_run:
        result["status"] = "dry_run"
        result["would_write"] = text
        result["would_write_dependabot"] = guard_text
        return result

    # `guard_text` is None only for a self-install with no `dependabot.yml`: no file, none written.
    _apply(((target, text), (dependabot, guard_text)))
    return result


def _apply(changes: Iterable[tuple[pathlib.Path, str | None]]) -> None:
    """The one write site in the lane; `tests/test_sd_review_boundary.py` counts it. None deletes."""

    for path, content in changes:
        if content is None:
            path.unlink(missing_ok=True)
        elif _read(path) != content:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")


def remove(root: pathlib.Path, args: argparse.Namespace, stream: TextIO) -> int:
    """`--remove`, in any mode (sd:1843). The plan is `sd_setup_guard.removal`'s; `--dry-run` writes nothing."""

    plan = sd_setup_guard.removal(root, WORKFLOW_RELATIVE_PATH,
                                  lambda pin: sd_setup_guard.known_texts(workflow_text(action_reference(pin))),
                                  self_install=root == pack_root(), force=args.force)
    if not args.dry_run:
        _apply((path, content) for path, content, _line in plan)
    stream.write("".join(f"{line}\n" for *_, line in plan) + ("dry run: nothing written\n" if args.dry_run else ""))
    return EXIT_OK


def _read(path: pathlib.Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def guard_after(current: str | None, found: str, *, self_install: bool, force: bool, slugs: tuple = ()) -> str | None:
    """What `dependabot.yml` holds after the run; None when there is no file and none is written.

    The guard holds a pin, and the pack's own workflow names none (see
    `action_reference`): nothing for Dependabot to bump, nothing to guard. So
    the self-install leaves the file as it stands, whatever it carries --
    `found` still reads a hand-written guard back for the report, it just
    decides nothing here. Everywhere else the file gains the guard, and a
    guard that differs from the template is a refusal without `force`.
    """

    if self_install:
        return current
    if found == "differs" and not force:
        names = ", ".join(sd_setup_guard.differing(current, sd_setup_guard.DEFAULT_ACTION))
        raise Refusal(f"{sd_setup_guard.DEPENDABOT_RELATIVE_PATH} carries a guard for {names} that differs from "
                      "what this build writes; rerun with --force to replace it")
    return sd_setup_guard.rendered(current, slugs=slugs)


def check_files(root: pathlib.Path, args: argparse.Namespace, stream: TextIO) -> int:
    """`--check`: the files this build would write, against the tracked ones.

    The pin is the repository's own, read from its tracked workflow, so the
    comparison is "does the template still match", not "is the pin current".
    Writes nothing; the mode guard is `setup_github`'s own (sd:1285).
    """

    if (code := sd_setup_guard.report_mode(root, WORKFLOW_RELATIVE_PATH, *sd_lib.mode_answer(root), stream)) is not None:
        return code
    tracked = _read(root / WORKFLOW_RELATIVE_PATH) or ""
    self_install = root == pack_root()
    pin = None if self_install else args.pin or sd_setup_guard.read_pin(tracked)
    if pin is None and not self_install:
        raise Refusal(f"{WORKFLOW_RELATIVE_PATH} names no pin to render at; pass --pin <sha>")
    expected = {WORKFLOW_RELATIVE_PATH: workflow_text(action_reference(pin))}
    if not self_install:
        # The pack's own workflow names no pin, so it has no guard to compare.
        expected[sd_setup_guard.DEPENDABOT_RELATIVE_PATH] = sd_setup_guard.rendered(
            _read(root / sd_setup_guard.DEPENDABOT_RELATIVE_PATH),
            slugs=sd_setup_guard.workflow_slugs(root, WORKFLOW_RELATIVE_PATH, expected[WORKFLOW_RELATIVE_PATH]))
    return sd_setup_guard.report_drift(root, expected, stream)


def render(result: Mapping[str, Any], stream: TextIO) -> None:
    write = stream.write
    write(f"sd-review setup-github: {result['repo']}\n")
    write(f"  mode        {result['mode']}\n")
    write(f"  policy      {result['policy_source']}\n")
    write(f"  workflow    {result['workflow']}\n")
    write(f"  action      {result['action']}\n")
    write(f"  dependabot  {result['dependabot']} (guard {result['guard']})\n")
    write("  not asked   every provider (this lane reports a plan; it requests nobody)\n")
    write(f"\nsd-review setup-github: {result['status']}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sd-review setup-github",
        description=(
            "Install the opt-in routing workflow in this repository. It reports the "
            "routing plan on a pull request and requests no reviewer."
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="print what would be written, write nothing")
    parser.add_argument("--json", action="store_true", help="emit one machine-readable object")
    parser.add_argument("--force", action="store_true", help="replace an existing workflow or guard that differs")
    parser.add_argument(
        "--check",
        action="store_true",
        help="diff both files against what this build writes; exit 1 on DIFFERS or REMOVE, write nothing",
    )
    parser.add_argument("--remove", action="store_true", help="delete the routing workflow and its Dependabot guard")
    parser.add_argument(
        "--pin",
        metavar="SHA",
        default=None,
        help="pin the action to this commit instead of the pack checkout's HEAD",
    )
    return parser


def main(
    argv: list[str],
    *,
    load_policy: Callable[[pathlib.Path], tuple[Mapping[str, Any], str]],
) -> int:
    args = build_parser().parse_args(argv)
    try:
        root = sd_lib.repo_root(None)
        if root is None:
            raise UsageError(f"{pathlib.Path.cwd()} is not inside a git repository")
        if args.remove and args.check:
            raise UsageError("--remove writes and --check never does; pass one")
        if args.remove:
            return remove(root, args, sys.stdout)
        if skipped := sd_setup_guard.ci_local_skip(root, WORKFLOW_RELATIVE_PATH):  # repo.ci = local (sd:1843)
            if args.check:
                return sd_setup_guard.report_unwanted(root, WORKFLOW_RELATIVE_PATH, skipped, skipped, sys.stdout)
            print(json.dumps({"repo": str(root), "status": "skipped", "reason": skipped}) if args.json else skipped)
            return EXIT_OK
        if args.check:
            return check_files(root, args, sys.stdout)
        result = setup_github(root, args, load_policy=load_policy)
    except (UsageError, sd_lib.ConfigError, OSError) as error:
        print(f"sd-review setup-github: error: {error}", file=sys.stderr)
        return EXIT_USAGE
    except (Refusal, sd_setup_guard.GuardError) as error:
        print(f"sd-review setup-github: refused: {error}", file=sys.stderr)
        return EXIT_REFUSED

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        render(result, sys.stdout)
    return EXIT_OK
