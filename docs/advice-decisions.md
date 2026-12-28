---
title: One place for decisions and handoffs
---

# One place for decisions and handoffs

A session ends, and what you decided in it is gone unless somebody wrote it down.
The next agent asks again, or decides the other way.
This page keeps decisions, open questions and handoffs on the task they belong to.

## Pick one store

Notes spread over a chat, a `TODO.md`, an issue and a handoff file disagree within a week, and an agent believes the first one it finds.
Choose one place that every session can read and write, and that survives a deleted branch. An issue tracker works.

`sd` uses its workflow database. File a task, then attach what you learn to it. `add` prints the number of the new task; the examples use 12, so put yours in its place:

```bash
sd task add "Parser drops the last line of a file without a newline" --priority 2
sd task note 12 "Cause: read_lines() splits on newline and discards the rest."
sd task show 12
```

Tell your agents about it in one line of the instruction file: "Record decisions and status with `sd task note`, not in new files: one store cannot disagree with itself."

## Record a decision with its reason

A note that says "use SQLite" does not tell anybody when to change it. Write four things:

- What you decided.
- Why, with the evidence.
- What you turned down.
- What it costs if it is wrong, or what would change your mind.

```bash
sd task note 12 "Keep SQLite. Reason: one writer, 40 MB of data. Turned down: Postgres, \
a server to run for no gain. Revisit when a second machine has to write." --kind decision
```

Two or three sentences are enough. Link the evidence and leave the text where it is.

## File a question so it can wait

An agent that needs you should not stop everything. It files the question, with its own recommendation first, and goes on with work that does not depend on the answer.

```bash
sd task note 12 'Keep the old file format readable?
Option: Yes, for one release (Recommended)
Option: No, convert files once' --kind question
```

The question then waits on Decide in the dashboard. `sd task show 12` prints its note number, here 57, and the answer closes it:

```bash
sd task note 12 "Yes, for one release" --kind decision --answers 57
```

Say in advance what an agent may settle alone. A useful line runs between steps that one revert undoes and steps that delete, publish, spend money or reach another person. The second group always asks.

## Hand over work in five lines

Write the handoff for a reader who saw nothing of the session:

1. **State.** What works now, and how you know: the command and its result.
2. **Where.** Repository, branch, worktree and commit.
3. **Left.** What is not done, and what was not checked.
4. **Traps.** What you tried that failed, so nobody tries it again.
5. **Next.** One command or one step.

```bash
sd task note 12 "State: fix committed, 14 parser tests pass.
Where: branch fix/parser at 3f2a91c, worktree ~/worktrees/example-repo-parser.
Left: Windows line endings, not checked.
Trap: splitlines() also splits on form feeds; do not use it.
Next: run make check, then sd-review --scope branch."
```

Write it when you stop, also when you plan to be back in an hour.

**Check:** open a new session, give it only the task number, and ask what it would do next. If it asks you something the note should answer, add that to the note.

## Keep the record honest

- Correct a wrong note with a new one that names it. An edited decision leaves nobody a trace of why the code looks as it does.
- Mark what you did not verify as not verified.
- Keep secrets out. Notes get copied into prompts, logs and backups.
- Close the task when the change is on main and its check passes, and name the commit; see [tasks](tasks.md). An open task that is done costs every later reader a look.

## What remains

A record helps only when it is read. Start a session with `sd today`, and have the agent read the task before it writes code.

## Reference

- In `sd`: [tasks and contributions](tasks.md), [the workflow database](sd-db.md), [the dashboard](dashboard-tour.md)
- [Instruction files that agents follow](advice-instruction-files.md)
