---
name: sd-ship
description: Take committed work from a verified branch to a merged pull request, committing only enumerated paths; `/sd-ship open-prs` sweeps every open pull request. Invoke it as /sd-ship, never Claude Code's own /ship, which pushes outside the lane. Not for uncommitted or unreviewed work (sd-review first).
disable-model-invocation: true
---

# sd-ship

Take committed work from a verified branch to a merged pull request. The CLI and the references hold the procedure.

1. Run `sd-ship --help`, and `sd-ship <verb> --help`, for the verbs and flags.
2. Read `skills/sd-ship/references/procedure.md` in the sd-workflow checkout and follow it.
3. Read a reference below when the procedure names it.

- `skills/sd-ship/references/adjudication.md` in the sd-workflow checkout
- `skills/sd-ship/references/delivery.md` in the sd-workflow checkout
- `skills/sd-ship/references/interface.md` in the sd-workflow checkout
- `skills/sd-ship/references/lane-rules.md` in the sd-workflow checkout: before you pick, build, review, enqueue or merge lane work
- `skills/sd-ship/references/open-prs.md` in the sd-workflow checkout: on `/sd-ship open-prs` or "check open PRs" routed from sd-next
- `skills/sd-ship/references/post-merge-closeout.md` in the sd-workflow checkout
- `skills/sd-ship/references/recovery.md` in the sd-workflow checkout
- `skills/_shared/references/decide-ask-record.md` in the sd-workflow checkout: how open-prs decides, asks and records
