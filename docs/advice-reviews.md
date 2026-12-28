---
title: Reviews that find real bugs
---

# Reviews that find real bugs

An agent that wrote a change is a poor judge of it: it reads the code with the same assumptions it wrote it with.
This page covers a second reader, tests that prove a fix, and a rule for which findings stop a change.
The first two work with plain Git and any two agents. `sd` runs the same steps as commands.

## Run your own checks first

Run the build, the linter and the tests before you ask a model.
A change that does not build needs no reviewer, and a reviewer that comments on a broken build costs money and teaches you nothing.

`sd-review --scope branch` asks the reviewer and leaves the checks to you, so run them yourself first. The merge lane runs them again before it merges.

## Ask a reader that did not write it

Use another vendor's model where you can. If you have only one, start a new session, so the reader has not seen the author's reasoning.
Give the reader the exact change, read-only access and a request for failing cases:

```bash
git fetch origin
codex exec --sandbox read-only "Review the change 'git diff origin/main...HEAD'. \
Report only defects this change causes. For each one give the file and line, \
the input or command that fails, and what happens. If you find none, say so." </dev/null
```

The same request to Claude Code, for a change that Codex wrote:

```bash
git diff origin/main...HEAD >/tmp/change.diff
less /tmp/change.diff          # not empty, and no secret in it
claude -p "Review the diff on stdin. \
Report only defects this change causes. For each one give the file and line, \
the input or command that fails, and what happens. If you find none, say so." \
  --restricted --tools "Read,Grep,Glob" --strict-mcp-config --max-turns 30 </tmp/change.diff
```

Both requests were tried on a small fix for this page: a parser that dropped the last line of a file with no final newline.
The fix had a test, and the test passed. Both readers reported that it now returned an extra empty line for every file that does end in a newline.

The diff goes to that vendor, and so does every other file the reader opens. Start it in a worktree that holds no secret files, and only for code you may send.

With `sd`, commit the change, then:

```bash
sd-review --scope branch --explain   # who would review, and why; no review runs
sd-review --scope branch             # the review; it posts nothing
```

`sd` starts from the order in the [provider registry](providers.md), and another reviewer steps in when one fails or reached its rate limit.
That one can be the vendor that wrote the change, so read which reviewer answered.

**Check:** the review names the commit or the range it read, and that is the one you plan to merge.

## Make the test fail first

A test written after the fix can pass for the wrong reason. Run it against the code without the fix.
This example uses a branch `fix/parser` with the test file `tests/test_parser.py`:

```bash
git worktree add --detach ../proof-parser origin/main &&
git -C ../proof-parser checkout fix/parser -- tests/test_parser.py &&
(cd ../proof-parser && python3 -m unittest tests.test_parser)   # must fail
```

If Git says that `../proof-parser` already exists, choose another name. Afterwards remove the folder you made; `--force` deletes everything in it:

```bash
git worktree remove --force ../proof-parser
```

Read the failure. An import error or a missing fixture is no proof; the message has to describe the bug.
Then run the same test on your branch, where it must pass, and put both results in the pull request.

An agent that says "I added a test" has told you nothing about this step. Ask for the failing line.

## Decide what blocks

A reviewer that is asked for problems finds some. If each one stops the change, the agent adds code for cases that never happen, and that code needs a review too.

| Finding | What to do |
| --- | --- |
| Names an input, command or interruption that real use reaches, and this change causes it | Fix it, with a test that failed first |
| Loses data or leaks a secret | Fix it, even when the case is rare |
| Real, but older than this change | File a task; do not grow the change |
| Needs input that nobody sends | Note it in one line |
| Style or taste | Leave it to the formatter |

Some findings are wrong. Reject one with a reason that another person can check, such as a test that passes, or the same steps run on the old and the new code.
"The author disagrees" is no such reason.

## Review the fix, then stop

A fix is a new change, and it can bring its own bug. Review it again, limited to what changed since the last round.
After three rounds, fix what still blocks, file the rest as tasks and ship.
If round after round finds real defects, the change is too large. Split it.

## What remains

Two models can miss the same bug, and a reviewer cannot tell you that you built the wrong thing.
Use the feature once yourself before you call it done.

## Reference

- In `sd`: [providers](providers.md), [reviews](current-architecture.md#reviews), [the lane and gates](current-architecture.md#the-lane-and-gates)
- Claude Code: [best practices](https://code.claude.com/docs/en/best-practices), [non-interactive runs](https://code.claude.com/docs/en/headless)
- Codex: [code review](https://learn.chatgpt.com/docs/code-review), [non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)
