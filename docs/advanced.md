# Advanced: many repositories, a serving tree

A single machine with one repository needs nothing on this page.
The [quick start](https://github.com/platypeeps/sd-workflow/blob/main/README.md#quick-start-one-machine) covers it.
Read on when you manage many repositories, or want the commands served
from a checkout nobody works in.

## The fleet stamp

`sd fleet stamp` writes into the checkout you stand in, which
must be a checkout of a managed `runner_merge=auto` repository: the routing lane and
its Dependabot guard as `setup-github` writes them,
`.github/workflows/sd-check.yml` where no other workflow runs on
`pull_request` (created only: an existing one is kept as written), and a `docs/dashboard/` line in
`.gitignore`. **Tracked**, and written only on a feature branch.
Where the remote says nobody else may push, GitHub reports the default branch unprotected by both
classic protection and rulesets, and the repo row's `status` declaration accepts no `unprotected` gap,
the plan prints the `sd db repo declare` command that adds it; the stamp writes no row.
A protection read that fails is reported `unknown` and prints nothing.
A repository whose `status` declaration or `CLAUDE.md` rule forbids CI gets no workflow.
A repository whose `repo.ci` row says `local` gets no workflow either, from
the stamp or from `setup-github`; see [WORKFLOW.md § No-CI mode](configuration.md#no-ci-mode).
It keeps one instruction-file convention (sd:11325): the content in
`AGENTS.md`, and `CLAUDE.md` exactly `@AGENTS.md`. A `CLAUDE.md` with
content and no `AGENTS.md` moves whole into `AGENTS.md`; a repository with
neither gets both. A `CLAUDE.md` with content beside an `AGENTS.md`, or an
import with no `AGENTS.md`, is refused, so the dry-run audit fails it until
someone merges the two by hand.
A repository declines any of these files once, in a tracked
`.github/sd-fleet.json` holding `{"exempt": ["<path>", ...]}`; the stamp
names each exempt path and never proposes it, and a file that does not read
refuses the repository.
It lays the Claude Code settings baseline too: `permissions.deny`
rules that stop Claude Code's file tools reading secret files, listed in
`SECRET_READ_DENY` in `lib/sd_pack/sd_fleet.py`. An owned or co-owned repository
carries them in a tracked `.claude/settings.json`. A guest repository takes
no tracked file of ours, so it gets the untracked
`.claude/settings.local.json` instead. A write in a guest or minimal
repository lays the untracked files, names the tracked ones as refused and
exits 3. Any other refusal, or a remote that does not answer, writes nothing.
A settings file that is not valid JSON, or that repeats a key, is refused.
The file-name rules start `Read(//**/`, anchored at the filesystem root, so
they cover the project and secrets outside it such as `~/.netrc`; a single
`/` would anchor at the project only.
Missing rules are added. None is removed, except that a project-anchored
rule an older stamp laid becomes its `//` replacement in place.
A settings file that does not read refuses.
It also adds the template's new lines to that checkout's `CLAUDE.local.md`
block, removing none, and creates its untracked `docs/dashboard/`. `--dry-run` prints every auto repository's diff against
its `origin/HEAD` and writes nothing. A repository is the operator's own
when its owner is in `sd.fleet_owners`, comma-separated GitHub logins
(unset: the login `gh` is signed in as); any other owner's protection stands.

## A dedicated serving tree

Work in one checkout and serve from another. The serving tree is a
plain clone on a detached `HEAD` that nobody works in, at
`${XDG_DATA_HOME:-~/.local/share}/sd-ai-command-pack/serving`.

- **Update:** `make setup` in your working checkout. The tree serves that
  checkout's `HEAD`, so a pinned checkout pins the commands too.
  Its last step, `bin/sd_install.py --serve`, clones `origin` into the tree
  the first time. It then fetches the working checkout's `HEAD` into the tree,
  which reaches a commit `origin` lacks, detaches the tree there and runs the
  tree's `make setup`. That builds the tree's own `.venv` and renders from it.
- **A linked worktree:** `make setup` there builds the worktree's `.venv` and
  serves nothing, since its `HEAD` is unmerged work. It says so on
  stderr. `SERVE=yes` serves it anyway; a checkout where git cannot tell is
  treated the same way.
- **A running lane:** a lane runs `sd-ship` from the tree, so `--serve` holds
  every lane's runner lock while it moves the tree. When a lane is
  running, it leaves the tree where it is, says so and exits 0; run
  `make setup` again once the lane is idle. repo-sync's refresh and follow
  hold the locks themselves and set `REPO_SYNC_LANES_HELD=1`, so their
  `make setup` moves the tree.
- **Roll back:** in the tree, `git checkout --detach <commit> && make setup
  SERVE=no && .venv/bin/python bin/sd_install.py --user`. It works for any
  commit: `SERVE=no` skips the `--serve` step, which an older commit
  refuses in the tree or does not have.
  `git reflog` there lists the commits it served. `make setup` in the working
  checkout brings the tree back to that checkout's `HEAD`.
- **A failure** stops where it happened and says so. A failed fetch or
  checkout moves nothing. A failed build leaves the tree at its new commit
  with `.venv` marked mid-provision, so served commands load no `sd_db` from
  it; a failed render puts its files back. Fix the cause and run the same
  command again.
- **From links into the working checkout:** an install from the older layout
  linked the commands in `~/.local/bin` to the working checkout's `bin/`.
  The tree's render moves each link the receipt records to the tree's `bin/`.
  It still refuses a regular file, or a link the receipt does not
  record. `--user` in any other checkout moves no link.
- **Verify:** `--verify --json` is as strict as in any checkout. Planning
  drafts or a `HEAD` moved without a render fail the source check, which is why
  nobody works in the serving tree.
