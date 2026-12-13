"""The post-commit hook `init-hook` installs, and every hook text it replaces (pack sd:11310)."""

from __future__ import annotations

import sys
from pathlib import Path

from sd_lib import git_output

#: The git triggers the re-render hook installs under. A commit is not the only
#: way a document changes: a pull rewrites the working tree, a branch switch
#: replaces it outright, and `git checkout <rev> -- doc.md` rewrites one
#: document in place without moving HEAD at all. A `docs/dashboard/` left from
#: the old tree is the stale render this hook exists to prevent. One source under three
#: names, because three copies of one script drift; the script reads its own
#: `argv[0]` to know which trigger fired and how to ask git what moved.
HOOK_TRIGGERS = ("post-commit", "post-merge", "post-checkout")

#: The hook that keeps `docs/dashboard/` current, as text rather than a file beside
#: the skill. Two rules put it here, both pinned by
#: `tests/test_no_shipped_shell.py`: `skills/` is the render surface and is
#: markdown only, because a file there is payload copied onto a platform home;
#: and the pack ships no shell outside `.github/scripts/`. So the hook is
#: Python, stdlib only, and it lives in the module that installs it. It carries
#: `#` comments rather than docstrings because it is itself a string literal
#: here, and a `"""` inside one would end it.
HOOK = '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull, a branch switch and a
# checkout of one path change the documents as surely as a commit does, and
# a `docs/dashboard/` left from the old tree is the stale render this exists
# to prevent. Post-commit and not pre-commit: `docs/dashboard/` is generated
# and not committed, so there is nothing to stage, and the commit is the
# revision a queued mirror should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.
#
# A render executes research.conf.py, and after a pull or a checkout it can
# be one nobody here has read. A commit does not vouch for it either: after a
# declined pull, a commit of doc.md alone leaves the incoming config in the
# tree. So all three render only a config a render by hand has executed here,
# and otherwise say how to render once it is read. The render they run is told
# it is automatic, checks the bytes it executes again, and records nothing
# (sd:1376). Whether a repository may instruct this tool at all is sd:1375.
#
# A branch checkout that lands behind its upstream renders and queues no
# mirror (sd:1991). Checking out a stale `main` and pulling it is the usual
# way to update, and the checkout's render queued the stale text for the
# shared mirror a moment before the pull's render replaced it: a drain in
# between published it. The render is told why in `SD_SKIP_MIRROR`. Only
# the local tracking ref is read, so nothing here fetches, and a branch with
# no upstream renders and queues as before.

import hashlib
import os
import shutil
import subprocess
import sys

# What `diff_argv` answers for a trigger that renders without asking git
# anything. Not an empty list: "git named nothing" is a statement about the
# tree, and this is the refusal to make one.
ALWAYS = "always"


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved; ALWAYS to render
    # without asking; None for an invocation that renders nothing. Three
    # answers and not two, because "ask git nothing" and "git answered
    # nothing" are different, and only the second is a statement about the
    # tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout.
        #
        # All zeros for the previous HEAD is a fresh clone or a
        # `git worktree add`: nothing is rendered there yet and nothing
        # has been committed to it, so a render would publish a checkout
        # nobody has worked in. Said here rather than left to the `git
        # diff 0000000 <new>` below failing into the caller's error arm:
        # that arm returns 0 for any failure of that command, so the day
        # something else throws in it a fresh clone stops rendering and
        # the test that pins this goes on passing.
        if len(argv) >= 2 and argv[1] and set(argv[1]) <= {"0"}:
            return None
        # A branch checkout has a range, and the range is the only thing
        # that names what it moved.
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2]]
        # Everything else this trigger fires for moved no branch, so its two
        # revisions are equal and there is no range -- and it renders anyway,
        # without a question, because there is no question worth asking here.
        #
        # Do not reintroduce `diff --name-only HEAD` as an optimisation. It
        # looks like the right guard and it is the wrong one: it asks whether
        # the tree differs from HEAD, and what a mirror needs to know is
        # whether the tree differs from what was published. Those agree only
        # while the published copy tracks HEAD, and a file checkout is exactly
        # what breaks that. `git checkout <rev> -- doc.md` publishes the older
        # text; `git checkout HEAD -- doc.md` then restores a clean tree, the
        # guard sees no diff, and the published copy keeps the reverted text
        # for good. Comparing against what was published instead would be a
        # second record of the same fact, which is the failure this contract
        # exists to close.
        #
        # So it renders on an unchanged tree too. That is the price, and it is
        # small: a render that finds nothing changed is cheap, and a mirror
        # holding text nobody can see is not.
        return ALWAYS
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


# Where `sd-research-kit render`, run by hand, records the sha256 of the
# research.conf.py it executed: under the git directory, per checkout, never
# in the tree.
TRUSTED = "sd-research-conf.sha256"

# What this sets, to the trigger's name, for the render it runs. The render
# then executes only a recorded config and records nothing itself.
TRIGGER_ENV = "SD_RESEARCH_TRIGGER"

# What this sets, to a reason, for a render that must queue no mirror.
SKIP_MIRROR = "SD_SKIP_MIRROR"


def behind_upstream(root):
    # How many commits this branch's upstream has that HEAD lacks, read off
    # the local tracking ref; 0 when there is no upstream to be behind. No
    # fetch: a hook that reached the network would make every checkout wait
    # on it, and the ref a pull is about to fast-forward to is already local
    # whenever the pull is `--ff-only` after a fetch.
    counted = subprocess.run(
        ["git", "rev-list", "--count", "HEAD..@{u}"],
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    if counted.returncode != 0:
        return 0
    try:
        return int(counted.stdout.strip() or 0)
    except ValueError:
        return 0


def conf_trusted(root):
    # Whether the tree's research.conf.py is one a render by hand executed
    # here, after the operator read it. Asking git whether this operation
    # changed the config is not enough, and neither is a commit: a declined
    # pull leaves the incoming config in the tree, and the next file checkout
    # or commit of doc.md alone would execute it. No record means no render
    # has vouched for it, which declines too.
    path = subprocess.run(
        ["git", "rev-parse", "--git-path", TRUSTED],
        cwd=root, capture_output=True, text=True, timeout=30, check=True,
    ).stdout.strip()
    try:
        with open(os.path.join(root, path), encoding="utf-8") as handle:
            recorded = handle.read().strip()
        with open(os.path.join(root, "research.conf.py"), "rb") as handle:
            current = hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return False
    return recorded == current


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        if query != ALWAYS:
            changed = subprocess.run(
                ["git"] + query,
                cwd=root, capture_output=True, text=True, timeout=30, check=True,
            ).stdout.split()
            if not any(name.endswith((".md", ".py")) for name in changed):
                return 0
        env = dict(os.environ, **{TRIGGER_ENV: trigger})
        # A branch checkout is the only trigger with a range and no pull of
        # its own; post-merge is the pull, and renders the tree it brought.
        behind = behind_upstream(root) if (
            trigger == "post-checkout" and query != ALWAYS) else 0
        if behind:
            env[SKIP_MIRROR] = ("%s: HEAD is %d commit%s behind its upstream; "
                                "pull, and that render queues the mirrors"
                                % (trigger, behind, "" if behind == 1 else "s"))
        if not conf_trusted(root):
            print("%s: no render by hand has executed this research.conf.py, and "
                  "a render executes it; read it, then run `sd-research-kit "
                  "render`. docs/dashboard/ is stale until then" % trigger,
                  file=sys.stderr)
            return 0
    except (OSError, subprocess.SubprocessError):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; docs/dashboard/ is now stale"
              % trigger, file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True,
                       env=env)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; docs/dashboard/ is now stale" % trigger,
              file=sys.stderr)
    # A renamed document leaves every link to it pointing nowhere, and the
    # render does not notice (sd:1840). Reported, never fatal, like the render.
    try:
        checked = subprocess.run([kit, "checklinks"], cwd=root, timeout=600,
                                 env=env).returncode
    except (OSError, subprocess.SubprocessError):
        checked = None
    if checked:
        print("%s: checklinks found broken links; fix them before publishing"
              % trigger, file=sys.stderr)
    elif checked is None:
        print("%s: checklinks could not run" % trigger, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''

#: Every earlier body this module released, byte for byte, so that an
#: installation made by one of them can be recognised and replaced rather than
#: refused. Without this the fix above reaches nobody: every repository that
#: has the hook has one of these, `init-hook` would read it as somebody else's
#: file, and the only installations that could ever get three triggers are the
#: ones that do not exist yet.
#:
#: Exact bodies and not a "looks like ours" test, because the whole value of
#: refusing a foreign file is that the refusal cannot be talked out of. A
#: single byte that this pack did not write is still foreign and still refused.
#:
#: The list is the whole population, read out of this file's own history --
#: `git rev-list --all --full-history -- lib/sd_pack/sd_research_publish.py`, every
#: blob parsed for its `HOOK` value. Two bodies were released: the one
#: `05d4b9d3` shipped, and the one `fa5f5576` replaced it with and `47d4d147`
#: still carried. They differ in one comment word.
#:
#: The other two are this branch's own. A branch owns the predecessors it
#: creates: each of its commits is a revision somebody can check out and run
#: `init-hook` from, and each is history the moment the branch lands, so a
#: body left off here is an installation this verb refuses for the rest of its
#: life. "Released as of today" is the wrong reading and does not survive its
#: own criterion -- it is the reading that left `4d20574b`'s body off, and the
#: review that caught it ran the installer against the body of the very
#: revision it was reviewing. A body from a branch that has not landed belongs
#: to that branch, which adds it when it does -- and the fifth body below is
#: sd:1352's, added by the merge that brought that branch in. The rule is the
#: same one read from the other side: a merge inherits the predecessors of
#: what it merges, because those revisions are checkouts here too. The sixth
#: is this branch's merge commit's own body, superseded by the commit that
#: gave the hook `docs/dashboard/` and an explicit all-zeros guard.
#:
#: Measured rather than assumed, because "released" is the tempting reading
#: and it is not this one: `4d20574b` and `dd14d501` are in here and neither
#: ever reached `main`. What puts a body on a machine is a checkout, and an
#: ancestor commit is a checkout.
#:
#: Downward only in one direction: a body leaves this tuple when no machine can
#: still be carrying it, which is not a thing this repository can know. Assume
#: it never happens, and add to it whenever `HOOK` changes.
SUPERSEDED_HOOKS = (
    # `05d4b9d3`, the body the hook shipped with.
    '''#!/usr/bin/env python3
# Re-render this research repo after a commit that touched a document.
#
# Installed by `sd-research-kit init-hook`. Post-commit and not pre-commit:
# `build/` is generated and not committed, so there is nothing to stage, and
# the commit is the revision a queued Notion sync should name.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the commit. The commit is already made when this runs, so exiting
# non-zero would report a failure for work that succeeded. A render that cannot
# run says so and leaves the commit alone.
#
# `SD_SKIP_RENDER=1 git commit` skips it.

import os
import shutil
import subprocess
import sys


def main():
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        changed = subprocess.run(
            ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
            cwd=root, capture_output=True, text=True, timeout=30, check=True,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return 0
    if not any(name.endswith((".md", ".py")) for name in changed):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("post-commit: sd-research-kit not on PATH; build/ is now stale",
              file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("post-commit: render failed; build/ is now stale", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
''',
    # `fa5f5576`, one comment word later: the queue stopped being Notion's.
    '''#!/usr/bin/env python3
# Re-render this research repo after a commit that touched a document.
#
# Installed by `sd-research-kit init-hook`. Post-commit and not pre-commit:
# `build/` is generated and not committed, so there is nothing to stage, and
# the commit is the revision a queued mirror should name.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the commit. The commit is already made when this runs, so exiting
# non-zero would report a failure for work that succeeded. A render that cannot
# run says so and leaves the commit alone.
#
# `SD_SKIP_RENDER=1 git commit` skips it.

import os
import shutil
import subprocess
import sys


def main():
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        changed = subprocess.run(
            ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
            cwd=root, capture_output=True, text=True, timeout=30, check=True,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return 0
    if not any(name.endswith((".md", ".py")) for name in changed):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("post-commit: sd-research-kit not on PATH; build/ is now stale",
              file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("post-commit: render failed; build/ is now stale", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
''',
    # `4d20574b`, this branch: one source under three names, with the
    # trigger read from `argv[0]`.
    '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull and a branch switch change
# the documents as surely as a commit does, and a `build/` left from the old
# tree is the stale render this exists to prevent. Post-commit and not
# pre-commit: `build/` is generated and not committed, so there is nothing to
# stage, and the commit is the revision a queued mirror should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.

import os
import shutil
import subprocess
import sys


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved, or None for an
    # invocation that renders nothing. None rather than an empty list: "ask
    # git nothing" and "git answered nothing" are different, and only the
    # second is a statement about the tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout. A file checkout restores paths
        # inside one tree and moves no branch, and `git checkout <current>`
        # moves nothing at all; neither can have changed a document.
        if len(argv) < 4 or argv[3] != "1" or argv[1] == argv[2]:
            return None
        return ["diff", "--name-only", argv[1], argv[2]]
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        changed = subprocess.run(
            ["git"] + query,
            cwd=root, capture_output=True, text=True, timeout=30, check=True,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return 0
    if not any(name.endswith((".md", ".py")) for name in changed):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; build/ is now stale" % trigger,
              file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; build/ is now stale" % trigger, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
    # `dd14d501`, this branch: a file checkout measured against the
    # working tree, which `8b575695` replaced with an unconditional
    # render.
    '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull, a branch switch and a
# checkout of one path change the documents as surely as a commit does, and a
# `build/` left from the old tree is the stale render this exists to prevent.
# Post-commit and not pre-commit: `build/` is generated and not committed, so
# there is nothing to stage, and the commit is the revision a queued mirror
# should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.

import os
import shutil
import subprocess
import sys


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved, or None for an
    # invocation that renders nothing. None rather than an empty list: "ask
    # git nothing" and "git answered nothing" are different, and only the
    # second is a statement about the tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout. A branch checkout has a range,
        # and the range is the only thing that names what it moved.
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2]]
        # Everything else this trigger fires for moved no branch, so its two
        # revisions are equal and there is no range to ask about --  but
        # `git checkout <rev> -- doc.md` replaces a document's contents all
        # the same, which is exactly the render this hook exists for. The
        # honest question is then the working tree against HEAD, which names
        # what the checkout just wrote. It also names unrelated uncommitted
        # edits, so this renders slightly more often than it must; a render
        # that finds nothing changed is cheap, and a mirror that silently
        # keeps the superseded text is not.
        return ["diff", "--name-only", "HEAD"]
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        changed = subprocess.run(
            ["git"] + query,
            cwd=root, capture_output=True, text=True, timeout=30, check=True,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return 0
    if not any(name.endswith((".md", ".py")) for name in changed):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; build/ is now stale" % trigger,
              file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; build/ is now stale" % trigger, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
    # `e65d1ec4`, sd:1352's `rewrite/research-publish-loop`, which this
    # branch merges: the same three triggers reached independently, with
    # `HOOK_NAMES` for the tuple and an upgrade keyed on a marker line.
    # Its resolution of a file checkout -- render nothing -- is the one
    # this branch replaces, and its shape is gone from the merged tree;
    # the body stays, because those revisions are now ancestors here and
    # a checkout of any of them can install it. A branch owns the
    # predecessors it creates, and a merge inherits the other branch's.
    '''#!/usr/bin/env python3
# Re-render this research repo after git changes a document in it.
#
# Installed by `sd-research-kit init-hook` as post-commit, post-merge and
# post-checkout: one file under three names, and the name git called it by
# says what to compare. A commit is compared with its parent; a merge -- and
# so a pull, which is a fetch and a merge -- compares ORIG_HEAD with HEAD; a
# branch checkout compares the two revisions git hands it. Post-commit alone
# missed every pulled change, and the page then went stale while looking
# current, until a review demanded a render nobody had been told to run.
#
# After the fact and not before: `docs/dashboard/` is generated and not
# committed, so there is nothing to stage, and the new HEAD is the revision a
# queued mirror should name.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. It is already done when this runs, so exiting
# non-zero would report a failure for work that succeeded. A render that cannot
# run says so and leaves the repository alone.
#
# `SD_SKIP_RENDER=1 git commit` (or pull, or checkout) skips it.

import os
import shutil
import subprocess
import sys


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True,
        timeout=30, check=True,
    ).stdout.split()


def changed(root, hook, args):
    # The paths this git command changed. Every branch here compares two
    # revisions, so an uncommitted edit is never what triggers a render.
    if hook == "post-commit":
        return git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
    if hook == "post-merge":
        return git(root, "diff", "--name-only", "ORIG_HEAD", "HEAD")
    if hook == "post-checkout":
        # <previous HEAD> <new HEAD> <1 for a branch checkout, 0 for a file>.
        # A file checkout moves no ref, so there is nothing to compare; and a
        # previous HEAD of all zeros is a fresh clone or `git worktree add`,
        # which has nothing rendered yet and nothing committed to it, so a
        # render there would publish a checkout nobody has worked in.
        if len(args) < 3 or args[2] != "1" or args[0] == args[1]:
            return []
        if set(args[0]) <= {"0"}:
            return []
        return git(root, "diff", "--name-only", args[0], args[1])
    return []


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    hook = os.path.basename(argv[0]) if argv else "post-commit"
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        # Only when a document moved. A change touching nothing but the
        # config or a script still renders: both change the output.
        paths = changed(root, hook, argv[1:])
    except (OSError, subprocess.SubprocessError):
        return 0
    if not any(name.endswith((".md", ".py")) for name in paths):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; docs/dashboard/ is now stale"
              % hook, file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; docs/dashboard/ is now stale" % hook,
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
    # This branch's merge of sd:1352, as it stood before the commit that
    # added the body above: `build/` still in its comments and its two
    # stderr lines, and an all-zeros previous HEAD left to the error arm.
    # One commit changed both, so one body is superseded rather than two.
    '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull, a branch switch and a
# checkout of one path change the documents as surely as a commit does, and a
# `build/` left from the old tree is the stale render this exists to prevent.
# Post-commit and not pre-commit: `build/` is generated and not committed, so
# there is nothing to stage, and the commit is the revision a queued mirror
# should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.

import os
import shutil
import subprocess
import sys

# What `diff_argv` answers for a trigger that renders without asking git
# anything. Not an empty list: "git named nothing" is a statement about the
# tree, and this is the refusal to make one.
ALWAYS = "always"


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved; ALWAYS to render
    # without asking; None for an invocation that renders nothing. Three
    # answers and not two, because "ask git nothing" and "git answered
    # nothing" are different, and only the second is a statement about the
    # tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout. A branch checkout has a range,
        # and the range is the only thing that names what it moved.
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2]]
        # Everything else this trigger fires for moved no branch, so its two
        # revisions are equal and there is no range -- and it renders anyway,
        # without a question, because there is no question worth asking here.
        #
        # Do not reintroduce `diff --name-only HEAD` as an optimisation. It
        # looks like the right guard and it is the wrong one: it asks whether
        # the tree differs from HEAD, and what a mirror needs to know is
        # whether the tree differs from what was published. Those agree only
        # while the published copy tracks HEAD, and a file checkout is exactly
        # what breaks that. `git checkout <rev> -- doc.md` publishes the older
        # text; `git checkout HEAD -- doc.md` then restores a clean tree, the
        # guard sees no diff, and the published copy keeps the reverted text
        # for good. Comparing against what was published instead would be a
        # second record of the same fact, which is the failure this contract
        # exists to close.
        #
        # So it renders on an unchanged tree too. That is the price, and it is
        # small: a render that finds nothing changed is cheap, and a mirror
        # holding text nobody can see is not.
        return ALWAYS
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        if query != ALWAYS:
            changed = subprocess.run(
                ["git"] + query,
                cwd=root, capture_output=True, text=True, timeout=30, check=True,
            ).stdout.split()
            if not any(name.endswith((".md", ".py")) for name in changed):
                return 0
    except (OSError, subprocess.SubprocessError):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; build/ is now stale" % trigger,
              file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; build/ is now stale" % trigger, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
    # `91d26285`, sd:1353's three triggers with `docs/dashboard/`, replaced by
    # sd:1376: the post-merge and post-checkout arms then rendered a
    # research.conf.py the operation had just brought in.
    '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull, a branch switch and a
# checkout of one path change the documents as surely as a commit does, and
# a `docs/dashboard/` left from the old tree is the stale render this exists
# to prevent. Post-commit and not pre-commit: `docs/dashboard/` is generated
# and not committed, so there is nothing to stage, and the commit is the
# revision a queued mirror should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.

import os
import shutil
import subprocess
import sys

# What `diff_argv` answers for a trigger that renders without asking git
# anything. Not an empty list: "git named nothing" is a statement about the
# tree, and this is the refusal to make one.
ALWAYS = "always"


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved; ALWAYS to render
    # without asking; None for an invocation that renders nothing. Three
    # answers and not two, because "ask git nothing" and "git answered
    # nothing" are different, and only the second is a statement about the
    # tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout.
        #
        # All zeros for the previous HEAD is a fresh clone or a
        # `git worktree add`: nothing is rendered there yet and nothing
        # has been committed to it, so a render would publish a checkout
        # nobody has worked in. Said here rather than left to the `git
        # diff 0000000 <new>` below failing into the caller's error arm:
        # that arm returns 0 for any failure of that command, so the day
        # something else throws in it a fresh clone stops rendering and
        # the test that pins this goes on passing.
        if len(argv) >= 2 and argv[1] and set(argv[1]) <= {"0"}:
            return None
        # A branch checkout has a range, and the range is the only thing
        # that names what it moved.
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2]]
        # Everything else this trigger fires for moved no branch, so its two
        # revisions are equal and there is no range -- and it renders anyway,
        # without a question, because there is no question worth asking here.
        #
        # Do not reintroduce `diff --name-only HEAD` as an optimisation. It
        # looks like the right guard and it is the wrong one: it asks whether
        # the tree differs from HEAD, and what a mirror needs to know is
        # whether the tree differs from what was published. Those agree only
        # while the published copy tracks HEAD, and a file checkout is exactly
        # what breaks that. `git checkout <rev> -- doc.md` publishes the older
        # text; `git checkout HEAD -- doc.md` then restores a clean tree, the
        # guard sees no diff, and the published copy keeps the reverted text
        # for good. Comparing against what was published instead would be a
        # second record of the same fact, which is the failure this contract
        # exists to close.
        #
        # So it renders on an unchanged tree too. That is the price, and it is
        # small: a render that finds nothing changed is cheap, and a mirror
        # holding text nobody can see is not.
        return ALWAYS
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        if query != ALWAYS:
            changed = subprocess.run(
                ["git"] + query,
                cwd=root, capture_output=True, text=True, timeout=30, check=True,
            ).stdout.split()
            if not any(name.endswith((".md", ".py")) for name in changed):
                return 0
    except (OSError, subprocess.SubprocessError):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; docs/dashboard/ is now stale"
              % trigger, file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; docs/dashboard/ is now stale" % trigger,
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
    # `fbd69cd5`, sd:1376's first body: it asked git whether the pull or
    # checkout changed research.conf.py, and the next file checkout then
    # executed the config a declined pull had left in the tree.
    '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull, a branch switch and a
# checkout of one path change the documents as surely as a commit does, and
# a `docs/dashboard/` left from the old tree is the stale render this exists
# to prevent. Post-commit and not pre-commit: `docs/dashboard/` is generated
# and not committed, so there is nothing to stage, and the commit is the
# revision a queued mirror should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.
#
# A render executes research.conf.py. After a commit that is the operator's
# own config; after a pull or a checkout it can be one nobody here has read.
# So the post-merge and post-checkout arms decline to render when the
# operation changed research.conf.py, and say how to render once it is read
# (sd:1376). Whether a repository may instruct this tool at all is sd:1375.

import os
import shutil
import subprocess
import sys

# What `diff_argv` answers for a trigger that renders without asking git
# anything. Not an empty list: "git named nothing" is a statement about the
# tree, and this is the refusal to make one.
ALWAYS = "always"


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved; ALWAYS to render
    # without asking; None for an invocation that renders nothing. Three
    # answers and not two, because "ask git nothing" and "git answered
    # nothing" are different, and only the second is a statement about the
    # tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout.
        #
        # All zeros for the previous HEAD is a fresh clone or a
        # `git worktree add`: nothing is rendered there yet and nothing
        # has been committed to it, so a render would publish a checkout
        # nobody has worked in. Said here rather than left to the `git
        # diff 0000000 <new>` below failing into the caller's error arm:
        # that arm returns 0 for any failure of that command, so the day
        # something else throws in it a fresh clone stops rendering and
        # the test that pins this goes on passing.
        if len(argv) >= 2 and argv[1] and set(argv[1]) <= {"0"}:
            return None
        # A branch checkout has a range, and the range is the only thing
        # that names what it moved.
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2]]
        # Everything else this trigger fires for moved no branch, so its two
        # revisions are equal and there is no range -- and it renders anyway,
        # without a question, because there is no question worth asking here.
        #
        # Do not reintroduce `diff --name-only HEAD` as an optimisation. It
        # looks like the right guard and it is the wrong one: it asks whether
        # the tree differs from HEAD, and what a mirror needs to know is
        # whether the tree differs from what was published. Those agree only
        # while the published copy tracks HEAD, and a file checkout is exactly
        # what breaks that. `git checkout <rev> -- doc.md` publishes the older
        # text; `git checkout HEAD -- doc.md` then restores a clean tree, the
        # guard sees no diff, and the published copy keeps the reverted text
        # for good. Comparing against what was published instead would be a
        # second record of the same fact, which is the failure this contract
        # exists to close.
        #
        # So it renders on an unchanged tree too. That is the price, and it is
        # small: a render that finds nothing changed is cheap, and a mirror
        # holding text nobody can see is not.
        return ALWAYS
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


def conf_argv(trigger, argv):
    # The git command that names research.conf.py when this operation changed
    # it, or None for the post-commit arm, whose commit the operator made. A
    # file checkout has no range, so its question is whether the tree's config
    # is still HEAD's; an uncommitted edit of one's own is declined with it,
    # which costs one command typed by hand.
    if trigger == "post-merge":
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD", "--", "research.conf.py"]
    if trigger == "post-checkout":
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2], "--", "research.conf.py"]
        return ["diff", "--name-only", "HEAD", "--", "research.conf.py"]
    return None


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        if query != ALWAYS:
            changed = subprocess.run(
                ["git"] + query,
                cwd=root, capture_output=True, text=True, timeout=30, check=True,
            ).stdout.split()
            if not any(name.endswith((".md", ".py")) for name in changed):
                return 0
        conf = conf_argv(trigger, argv)
        if conf is not None and subprocess.run(
                ["git"] + conf,
                cwd=root, capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip():
            print("%s: this changed research.conf.py, which a render executes; "
                  "read it, then run `sd-research-kit render`. docs/dashboard/ "
                  "is stale until then" % trigger, file=sys.stderr)
            return 0
    except (OSError, subprocess.SubprocessError):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; docs/dashboard/ is now stale"
              % trigger, file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; docs/dashboard/ is now stale" % trigger,
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
    # `c2b10b20`, sd:1376's second body: it read the render record after a
    # pull or a checkout and exempted post-commit, so an unrelated commit
    # after a declined pull executed the incoming config.
    '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull, a branch switch and a
# checkout of one path change the documents as surely as a commit does, and
# a `docs/dashboard/` left from the old tree is the stale render this exists
# to prevent. Post-commit and not pre-commit: `docs/dashboard/` is generated
# and not committed, so there is nothing to stage, and the commit is the
# revision a queued mirror should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.
#
# A render executes research.conf.py. After a commit that is the operator's
# own config; after a pull or a checkout it can be one nobody here has read.
# So the post-merge and post-checkout arms render only a config that a render
# here has executed before, and otherwise say how to render once it is read
# (sd:1376). Whether a repository may instruct this tool at all is sd:1375.

import hashlib
import os
import shutil
import subprocess
import sys

# What `diff_argv` answers for a trigger that renders without asking git
# anything. Not an empty list: "git named nothing" is a statement about the
# tree, and this is the refusal to make one.
ALWAYS = "always"


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved; ALWAYS to render
    # without asking; None for an invocation that renders nothing. Three
    # answers and not two, because "ask git nothing" and "git answered
    # nothing" are different, and only the second is a statement about the
    # tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout.
        #
        # All zeros for the previous HEAD is a fresh clone or a
        # `git worktree add`: nothing is rendered there yet and nothing
        # has been committed to it, so a render would publish a checkout
        # nobody has worked in. Said here rather than left to the `git
        # diff 0000000 <new>` below failing into the caller's error arm:
        # that arm returns 0 for any failure of that command, so the day
        # something else throws in it a fresh clone stops rendering and
        # the test that pins this goes on passing.
        if len(argv) >= 2 and argv[1] and set(argv[1]) <= {"0"}:
            return None
        # A branch checkout has a range, and the range is the only thing
        # that names what it moved.
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2]]
        # Everything else this trigger fires for moved no branch, so its two
        # revisions are equal and there is no range -- and it renders anyway,
        # without a question, because there is no question worth asking here.
        #
        # Do not reintroduce `diff --name-only HEAD` as an optimisation. It
        # looks like the right guard and it is the wrong one: it asks whether
        # the tree differs from HEAD, and what a mirror needs to know is
        # whether the tree differs from what was published. Those agree only
        # while the published copy tracks HEAD, and a file checkout is exactly
        # what breaks that. `git checkout <rev> -- doc.md` publishes the older
        # text; `git checkout HEAD -- doc.md` then restores a clean tree, the
        # guard sees no diff, and the published copy keeps the reverted text
        # for good. Comparing against what was published instead would be a
        # second record of the same fact, which is the failure this contract
        # exists to close.
        #
        # So it renders on an unchanged tree too. That is the price, and it is
        # small: a render that finds nothing changed is cheap, and a mirror
        # holding text nobody can see is not.
        return ALWAYS
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


# Where `sd-research-kit render` records the sha256 of the research.conf.py
# it executed: under the git directory, per checkout, never in the tree.
TRUSTED = "sd-research-conf.sha256"


def conf_trusted(root):
    # Whether the tree's research.conf.py is one a render executed here
    # before: by hand, after the operator read it, or after the operator's own
    # commit. Asking git whether this operation changed the config is not
    # enough. A declined pull leaves the incoming config in the tree, and the
    # next file checkout finds it equal to HEAD and would execute it. No
    # record means no render has vouched for it, which declines too.
    path = subprocess.run(
        ["git", "rev-parse", "--git-path", TRUSTED],
        cwd=root, capture_output=True, text=True, timeout=30, check=True,
    ).stdout.strip()
    try:
        with open(os.path.join(root, path), encoding="utf-8") as handle:
            recorded = handle.read().strip()
        with open(os.path.join(root, "research.conf.py"), "rb") as handle:
            current = hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return False
    return recorded == current


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        if query != ALWAYS:
            changed = subprocess.run(
                ["git"] + query,
                cwd=root, capture_output=True, text=True, timeout=30, check=True,
            ).stdout.split()
            if not any(name.endswith((".md", ".py")) for name in changed):
                return 0
        if trigger != "post-commit" and not conf_trusted(root):
            print("%s: no render here has executed this research.conf.py, and "
                  "a render executes it; read it, then run `sd-research-kit "
                  "render`. docs/dashboard/ is stale until then" % trigger,
                  file=sys.stderr)
            return 0
    except (OSError, subprocess.SubprocessError):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; docs/dashboard/ is now stale"
              % trigger, file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; docs/dashboard/ is now stale" % trigger,
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
    # `e81f7fc0`, sd:1376's third body, replaced by sd:1991's: a branch
    # checkout behind its upstream rendered and queued the stale tree.
    '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull, a branch switch and a
# checkout of one path change the documents as surely as a commit does, and
# a `docs/dashboard/` left from the old tree is the stale render this exists
# to prevent. Post-commit and not pre-commit: `docs/dashboard/` is generated
# and not committed, so there is nothing to stage, and the commit is the
# revision a queued mirror should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.
#
# A render executes research.conf.py, and after a pull or a checkout it can
# be one nobody here has read. A commit does not vouch for it either: after a
# declined pull, a commit of doc.md alone leaves the incoming config in the
# tree. So all three render only a config a render by hand has executed here,
# and otherwise say how to render once it is read. The render they run is told
# it is automatic, checks the bytes it executes again, and records nothing
# (sd:1376). Whether a repository may instruct this tool at all is sd:1375.

import hashlib
import os
import shutil
import subprocess
import sys

# What `diff_argv` answers for a trigger that renders without asking git
# anything. Not an empty list: "git named nothing" is a statement about the
# tree, and this is the refusal to make one.
ALWAYS = "always"


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved; ALWAYS to render
    # without asking; None for an invocation that renders nothing. Three
    # answers and not two, because "ask git nothing" and "git answered
    # nothing" are different, and only the second is a statement about the
    # tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout.
        #
        # All zeros for the previous HEAD is a fresh clone or a
        # `git worktree add`: nothing is rendered there yet and nothing
        # has been committed to it, so a render would publish a checkout
        # nobody has worked in. Said here rather than left to the `git
        # diff 0000000 <new>` below failing into the caller's error arm:
        # that arm returns 0 for any failure of that command, so the day
        # something else throws in it a fresh clone stops rendering and
        # the test that pins this goes on passing.
        if len(argv) >= 2 and argv[1] and set(argv[1]) <= {"0"}:
            return None
        # A branch checkout has a range, and the range is the only thing
        # that names what it moved.
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2]]
        # Everything else this trigger fires for moved no branch, so its two
        # revisions are equal and there is no range -- and it renders anyway,
        # without a question, because there is no question worth asking here.
        #
        # Do not reintroduce `diff --name-only HEAD` as an optimisation. It
        # looks like the right guard and it is the wrong one: it asks whether
        # the tree differs from HEAD, and what a mirror needs to know is
        # whether the tree differs from what was published. Those agree only
        # while the published copy tracks HEAD, and a file checkout is exactly
        # what breaks that. `git checkout <rev> -- doc.md` publishes the older
        # text; `git checkout HEAD -- doc.md` then restores a clean tree, the
        # guard sees no diff, and the published copy keeps the reverted text
        # for good. Comparing against what was published instead would be a
        # second record of the same fact, which is the failure this contract
        # exists to close.
        #
        # So it renders on an unchanged tree too. That is the price, and it is
        # small: a render that finds nothing changed is cheap, and a mirror
        # holding text nobody can see is not.
        return ALWAYS
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


# Where `sd-research-kit render`, run by hand, records the sha256 of the
# research.conf.py it executed: under the git directory, per checkout, never
# in the tree.
TRUSTED = "sd-research-conf.sha256"

# What this sets, to the trigger's name, for the render it runs. The render
# then executes only a recorded config and records nothing itself.
TRIGGER_ENV = "SD_RESEARCH_TRIGGER"


def conf_trusted(root):
    # Whether the tree's research.conf.py is one a render by hand executed
    # here, after the operator read it. Asking git whether this operation
    # changed the config is not enough, and neither is a commit: a declined
    # pull leaves the incoming config in the tree, and the next file checkout
    # or commit of doc.md alone would execute it. No record means no render
    # has vouched for it, which declines too.
    path = subprocess.run(
        ["git", "rev-parse", "--git-path", TRUSTED],
        cwd=root, capture_output=True, text=True, timeout=30, check=True,
    ).stdout.strip()
    try:
        with open(os.path.join(root, path), encoding="utf-8") as handle:
            recorded = handle.read().strip()
        with open(os.path.join(root, "research.conf.py"), "rb") as handle:
            current = hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return False
    return recorded == current


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        if query != ALWAYS:
            changed = subprocess.run(
                ["git"] + query,
                cwd=root, capture_output=True, text=True, timeout=30, check=True,
            ).stdout.split()
            if not any(name.endswith((".md", ".py")) for name in changed):
                return 0
        if not conf_trusted(root):
            print("%s: no render by hand has executed this research.conf.py, and "
                  "a render executes it; read it, then run `sd-research-kit "
                  "render`. docs/dashboard/ is stale until then" % trigger,
                  file=sys.stderr)
            return 0
    except (OSError, subprocess.SubprocessError):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; docs/dashboard/ is now stale"
              % trigger, file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True,
                       env=dict(os.environ, **{TRIGGER_ENV: trigger}))
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; docs/dashboard/ is now stale" % trigger,
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
    # `8b2b4f07`, sd:1991's body, replaced by sd:1840's: it rendered and
    # checked no links.
    '''#!/usr/bin/env python3
# Re-render this research repo when git changes a document.
#
# Installed by `sd-research-kit init-hook` under three names at once:
# post-commit, post-merge and post-checkout. A pull, a branch switch and a
# checkout of one path change the documents as surely as a commit does, and
# a `docs/dashboard/` left from the old tree is the stale render this exists
# to prevent. Post-commit and not pre-commit: `docs/dashboard/` is generated
# and not committed, so there is nothing to stage, and the commit is the
# revision a queued mirror should name.
#
# One source, three names, and the trigger is read from `argv[0]`, because each
# one has to ask git a different question. `diff-tree ... HEAD` is
# commit-shaped: it prints nothing at all for a merge commit, and a checkout's
# HEAD says nothing about what the checkout moved. So a copy of the
# post-commit body under the other two names would never render.
#
# Rendered output goes stale the moment its source changes, and a stale page is
# worse than a missing one because it looks current. This is what keeps the
# dashboard's Documents tab a statement about the render rather than about who
# remembered to run it.
#
# Never fails the git command. The commit, the merge or the checkout is already
# made when this runs, so exiting non-zero would report a failure for work that
# succeeded. A render that cannot run says so and leaves git alone.
#
# `SD_SKIP_RENDER=1` skips it, for all three.
#
# A render executes research.conf.py, and after a pull or a checkout it can
# be one nobody here has read. A commit does not vouch for it either: after a
# declined pull, a commit of doc.md alone leaves the incoming config in the
# tree. So all three render only a config a render by hand has executed here,
# and otherwise say how to render once it is read. The render they run is told
# it is automatic, checks the bytes it executes again, and records nothing
# (sd:1376). Whether a repository may instruct this tool at all is sd:1375.
#
# A branch checkout that lands behind its upstream renders and queues no
# mirror (sd:1991). Checking out a stale `main` and pulling it is the usual
# way to update, and the checkout's render queued the stale text for the
# shared mirror a moment before the pull's render replaced it: a drain in
# between published it. The render is told why in `SD_SKIP_MIRROR`. Only
# the local tracking ref is read, so nothing here fetches, and a branch with
# no upstream renders and queues as before.

import hashlib
import os
import shutil
import subprocess
import sys

# What `diff_argv` answers for a trigger that renders without asking git
# anything. Not an empty list: "git named nothing" is a statement about the
# tree, and this is the refusal to make one.
ALWAYS = "always"


def diff_argv(trigger, argv):
    # The git command that names what this trigger moved; ALWAYS to render
    # without asking; None for an invocation that renders nothing. Three
    # answers and not two, because "ask git nothing" and "git answered
    # nothing" are different, and only the second is a statement about the
    # tree.
    if trigger == "post-commit":
        # Only when the commit carried a document. A commit touching nothing
        # but the config or a script still renders: both change the output.
        return ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]
    if trigger == "post-merge":
        # HEAD is the merge commit and `diff-tree` prints nothing for one, so
        # the post-commit question is unusable here. ORIG_HEAD is where this
        # branch stood before the merge, which is what the pull changed from.
        return ["diff", "--name-only", "ORIG_HEAD", "HEAD"]
    if trigger == "post-checkout":
        # git passes the previous HEAD, the new HEAD, and 1 for a branch
        # checkout or 0 for a file checkout.
        #
        # All zeros for the previous HEAD is a fresh clone or a
        # `git worktree add`: nothing is rendered there yet and nothing
        # has been committed to it, so a render would publish a checkout
        # nobody has worked in. Said here rather than left to the `git
        # diff 0000000 <new>` below failing into the caller's error arm:
        # that arm returns 0 for any failure of that command, so the day
        # something else throws in it a fresh clone stops rendering and
        # the test that pins this goes on passing.
        if len(argv) >= 2 and argv[1] and set(argv[1]) <= {"0"}:
            return None
        # A branch checkout has a range, and the range is the only thing
        # that names what it moved.
        if len(argv) >= 4 and argv[3] == "1" and argv[1] != argv[2]:
            return ["diff", "--name-only", argv[1], argv[2]]
        # Everything else this trigger fires for moved no branch, so its two
        # revisions are equal and there is no range -- and it renders anyway,
        # without a question, because there is no question worth asking here.
        #
        # Do not reintroduce `diff --name-only HEAD` as an optimisation. It
        # looks like the right guard and it is the wrong one: it asks whether
        # the tree differs from HEAD, and what a mirror needs to know is
        # whether the tree differs from what was published. Those agree only
        # while the published copy tracks HEAD, and a file checkout is exactly
        # what breaks that. `git checkout <rev> -- doc.md` publishes the older
        # text; `git checkout HEAD -- doc.md` then restores a clean tree, the
        # guard sees no diff, and the published copy keeps the reverted text
        # for good. Comparing against what was published instead would be a
        # second record of the same fact, which is the failure this contract
        # exists to close.
        #
        # So it renders on an unchanged tree too. That is the price, and it is
        # small: a render that finds nothing changed is cheap, and a mirror
        # holding text nobody can see is not.
        return ALWAYS
    # An unrecognised name is not this hook's trigger. Guessing would run a
    # render on a git event nobody installed it for.
    return None


# Where `sd-research-kit render`, run by hand, records the sha256 of the
# research.conf.py it executed: under the git directory, per checkout, never
# in the tree.
TRUSTED = "sd-research-conf.sha256"

# What this sets, to the trigger's name, for the render it runs. The render
# then executes only a recorded config and records nothing itself.
TRIGGER_ENV = "SD_RESEARCH_TRIGGER"

# What this sets, to a reason, for a render that must queue no mirror.
SKIP_MIRROR = "SD_SKIP_MIRROR"


def behind_upstream(root):
    # How many commits this branch's upstream has that HEAD lacks, read off
    # the local tracking ref; 0 when there is no upstream to be behind. No
    # fetch: a hook that reached the network would make every checkout wait
    # on it, and the ref a pull is about to fast-forward to is already local
    # whenever the pull is `--ff-only` after a fetch.
    counted = subprocess.run(
        ["git", "rev-list", "--count", "HEAD..@{u}"],
        cwd=root, capture_output=True, text=True, timeout=30,
    )
    if counted.returncode != 0:
        return 0
    try:
        return int(counted.stdout.strip() or 0)
    except ValueError:
        return 0


def conf_trusted(root):
    # Whether the tree's research.conf.py is one a render by hand executed
    # here, after the operator read it. Asking git whether this operation
    # changed the config is not enough, and neither is a commit: a declined
    # pull leaves the incoming config in the tree, and the next file checkout
    # or commit of doc.md alone would execute it. No record means no render
    # has vouched for it, which declines too.
    path = subprocess.run(
        ["git", "rev-parse", "--git-path", TRUSTED],
        cwd=root, capture_output=True, text=True, timeout=30, check=True,
    ).stdout.strip()
    try:
        with open(os.path.join(root, path), encoding="utf-8") as handle:
            recorded = handle.read().strip()
        with open(os.path.join(root, "research.conf.py"), "rb") as handle:
            current = hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return False
    return recorded == current


def main(argv):
    if os.environ.get("SD_SKIP_RENDER"):
        return 0
    trigger = os.path.basename(argv[0]) if argv else ""
    query = diff_argv(trigger, argv)
    if query is None:
        return 0
    try:
        root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        if not os.path.isfile(os.path.join(root, "research.conf.py")):
            return 0
        if query != ALWAYS:
            changed = subprocess.run(
                ["git"] + query,
                cwd=root, capture_output=True, text=True, timeout=30, check=True,
            ).stdout.split()
            if not any(name.endswith((".md", ".py")) for name in changed):
                return 0
        env = dict(os.environ, **{TRIGGER_ENV: trigger})
        # A branch checkout is the only trigger with a range and no pull of
        # its own; post-merge is the pull, and renders the tree it brought.
        behind = behind_upstream(root) if (
            trigger == "post-checkout" and query != ALWAYS) else 0
        if behind:
            env[SKIP_MIRROR] = ("%s: HEAD is %d commit%s behind its upstream; "
                                "pull, and that render queues the mirrors"
                                % (trigger, behind, "" if behind == 1 else "s"))
        if not conf_trusted(root):
            print("%s: no render by hand has executed this research.conf.py, and "
                  "a render executes it; read it, then run `sd-research-kit "
                  "render`. docs/dashboard/ is stale until then" % trigger,
                  file=sys.stderr)
            return 0
    except (OSError, subprocess.SubprocessError):
        return 0

    kit = shutil.which("sd-research-kit")
    if kit is None:
        print("%s: sd-research-kit not on PATH; docs/dashboard/ is now stale"
              % trigger, file=sys.stderr)
        return 0
    try:
        subprocess.run([kit, "render"], cwd=root, timeout=600, check=True,
                       env=env)
    except (OSError, subprocess.SubprocessError):
        print("%s: render failed; docs/dashboard/ is now stale" % trigger,
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
''',
)


def init_hook_main() -> int:
    """Install the re-render hook in this repo, under every trigger at once.

    Written and not symlinked: a research repo is not a worktree of the pack,
    and a symlink into a checkout the repo does not own breaks the moment the
    pack moves. A file already at one of the paths is refused by name and left
    alone -- the same rule `make hooks` follows for the pack's own hook --
    unless it is byte-for-byte a body this pack released, in which case it is
    this hook and is replaced. Every existing installation is an older body on
    `post-commit` alone; without that reading, the one verb that upgrades them
    would refuse every repository that already has the hook and serve only the
    ones that do not exist yet.

    All or nothing. Every target is inspected before any is written, so a
    refusal leaves the repository exactly as it found it. A repo installed on
    one trigger and not the others renders on a commit and silently not on a
    pull, which is worse than no hook at all: `docs/dashboard/` then looks
    maintained.
    A partial install from an earlier run is completed rather than refused.
    """
    repo = Path.cwd()
    if not (repo / "research.conf.py").is_file():
        print("no research.conf.py in %s" % repo, file=sys.stderr)
        return 2
    # The common directory, not `.git`: a linked worktree's hooks live in the
    # main checkout's, and installing into the worktree's own would give one
    # branch a hook every other branch does not have.
    common = git_output(["rev-parse", "--path-format=absolute", "--git-common-dir"], repo)
    if not common:
        print("not a git repository: %s" % repo, file=sys.stderr)
        return 1

    targets = [Path(common) / "hooks" / name for name in HOOK_TRIGGERS]
    held = {t: t.read_text(encoding="utf-8", errors="replace")
            for t in targets if t.exists()}
    ours = (HOOK,) + SUPERSEDED_HOOKS
    foreign = [t for t, text in held.items() if text not in ours]
    if foreign:
        for target in foreign:
            print("error: %s exists and is not this hook; move it aside first"
                  % target, file=sys.stderr)
        return 1
    write = [t for t in targets if held.get(t) != HOOK]
    if not write:
        print("hook: already installed at %s"
              % ", ".join(str(t) for t in targets))
        return 0
    for target in write:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(HOOK, encoding="utf-8")
        target.chmod(0o755)
        print("hook: %s %s"
              % ("upgraded" if target in held else "installed", target))
    return 0
