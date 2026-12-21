#!/usr/bin/env python3
"""`make hooks`: link the pack's git hooks into the clone (sd:431, sd:1931, sd:13616).

Each hook is one relative symlink, `<common .git>/hooks/<hook> ->
../../hooks/<hook>`, in the clone's common git directory: one per clone, read
from the main checkout's tracked file and shared by every linked worktree,
whichever worktree ran `make hooks`. Not `.githooks/` and not
`core.hooksPath`: those are the retired gate stack's signatures, so a clone
that still sets `core.hooksPath` is refused first.

Both hooks are checked before either is linked. A clone whose common git
directory is not `<main checkout>/.git`, such as a `--separate-git-dir` clone,
is refused: the relative link would dangle there (sd:3136). A file at the
link's path that is not this link is refused by name and left alone; a
dangling link is replaced, as 19 clones linked a retired pack path and git
skipped the hook silently (pack sd:10212). `SD_SKIP_HOOKS=1 git commit` skips
the hooks with a notice.
"""

from __future__ import annotations

import os
import subprocess
import sys

HOOKS = ("pre-commit", "commit-msg")


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def install() -> str | None:
    """Link both hooks; the refusal's sentence, or None when linked."""
    configured = git("config", "--get", "core.hooksPath")
    if configured.returncode == 0:
        return (f"core.hooksPath is set to {configured.stdout.strip()}; the pack's hook lives in .git/hooks "
                "-- run 'git config --unset core.hooksPath' and retry")
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode != 0:
        return f"{os.getcwd()} is not a git checkout; run 'make hooks' from the pack's clone"
    common_dir = common.stdout.strip()
    top = git("rev-parse", "--show-toplevel").stdout.strip()
    gitdir = git("rev-parse", "--path-format=absolute", "--git-dir").stdout.strip()
    folder = os.path.join(common_dir, "hooks")
    for hook in HOOKS:
        link = os.path.join(folder, hook)
        target = f"../../hooks/{hook}"
        tracked = os.path.join(common_dir, "..", "hooks", hook)
        if not os.path.isfile(tracked) or (gitdir == common_dir and not same(os.path.join(top, "hooks", hook), tracked)):
            return (f"the git directory {common_dir} is not <checkout>/.git (a --separate-git-dir clone?), "
                    f"so {link} -> {target} would not reach the checkout's hooks/{hook}; link it by hand")
        if os.path.exists(link) and (not os.path.islink(link) or os.readlink(link) != target):
            return f"{link} exists and is not the link to hooks/{hook}; move it aside first"
    os.makedirs(folder, exist_ok=True)
    for hook in HOOKS:
        link = os.path.join(folder, hook)
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(f"../../hooks/{hook}", link)
        print(f"git hooks: {link} -> {os.readlink(link)}")
    return None


def same(first: str, second: str) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def main() -> int:
    try:
        refusal = install()
    except OSError as error:
        refusal = str(error)
    if refusal is not None:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
