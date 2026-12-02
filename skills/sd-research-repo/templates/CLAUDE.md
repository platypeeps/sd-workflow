# Research repo conventions

Applies to this repo. Full standard: run `sd-research-kit conventions` for its path,
or read it in the pack at `skills/sd-research-repo/references/conventions.md`.

This file was laid once by `sd-research-kit init-claude-md` and is never re-laid.
`sd-research-kit review` reports where it has fallen behind the pack's template; a
section this repo states differently on purpose goes under `## Local overrides of the
shared template`, with the reason.

## Main document — START HERE

Choose exactly one main document titled `START HERE — <descriptive project or decision title>`.
Apply this during setup and the next update to an existing project.
Match its Markdown H1 to the `research.conf.py` `title` and `h1`.

Follow the full standard's **Main document — START HERE** section.

## Adversarial review before publishing

```bash
sd-research-kit review
```

It checks provenance blocks, Status sections and build freshness, then prints the checklist
for the half no script can do. Exit 1 means fix it first.

The second reader is `sd-review --lens research-brief`, as the checklist prints it. It takes
the reviewer from the provider registry's reviewer order, not from one named CLI, and moves to
the next enabled reviewer when one fails. The lens keeps the brief attacked as an argument.

Record the outcome in the Status section: what was verified and how, what was not, what was
cut, and the second reader's pass — which reader, date, what it raised, what changed, what
was rejected and why. A review that found nothing says what it checked.

## Parallel work

Reading fans out to read-only subagents; writing stays in one lane, one writer per
checkout. Give each subagent a budget and a deadline, and treat no report by the
deadline as a failure. The rules are the pack's `WORKFLOW.md` section **Parallel work**
and `skills/_shared/references/subagent-dispatch.md`.

Subagents return findings as text. Inside a subagent, Claude Code's `Write` tool refuses
a basename matching `/^(REPORT|SUMMARY|FINDINGS|ANALYSIS).*\.md$/i`. Name scratch files
for their subject, such as `source-notes.md`. The main thread writes `30-brief/SUMMARY-*`.

## Style

- Absolute paths when pointing at a local file: `file:///Users/...`, not a bare path.
- Prefer a number with its validation status over an adjective.
- One claim, one source. If it came from Jira, cite the ticket; from code, cite `file:line`.
