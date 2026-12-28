---
title: Instruction files that agents follow
---

# Instruction files that agents follow

`CLAUDE.md` and `AGENTS.md` are read at the start of a session, and they compete with everything else in it.
Short, checkable rules get followed more often. This page shows how to write them, where to put them and what not to ask of them.

## Write one rule per line, with its reason

| Instead of | Write |
| --- | --- |
| Be careful with the database. | Run migrations only through `make migrate`: a direct run skips the backup. |
| Write good tests. | A bug fix comes with a test that fails without it. |
| Keep the code clean. | Run `make lint` before each commit; CI refuses what it reports. |
| Don't touch the old API. | Leave `api/v1/` as it is: two customers still call it. |

The reason does two jobs. The agent can judge a case the rule did not foresee, and you can see when the reason is gone and delete the line.

Name the command, the path or the number. If you cannot tell from a diff whether a rule was followed, the agent cannot either.

## Put in what the code does not say

Good candidates are the test command, a convention that differs from the usual one, a trap that cost you an hour, and what needs your permission.
Leave out what the agent can read for itself, such as the folder tree or the list of dependencies. That text goes stale, and then it misleads.

Keep these out as well:

- **Status and to-dos.** They change daily. Put them in your task list; see [One place for decisions and handoffs](advice-decisions.md).
- **History.** "We used to do X" belongs in the commit message.
- **Secrets.** The file is committed, and it is sent to the model in every session.

## Put each rule where it applies

| Scope | Claude Code | Codex |
| --- | --- | --- |
| You, in every repository | `~/.claude/CLAUDE.md` | `~/.codex/AGENTS.md` |
| One repository | `CLAUDE.md` or `AGENTS.md` | `AGENTS.md` |
| Some files | `.claude/rules/*.md` with `paths:` | `AGENTS.md` in the subfolder |

If you use both tools, keep the text in `AGENTS.md` and make `CLAUDE.md` this one line, so there is one copy. Move rules that only `CLAUDE.md` holds over first, or they are lost:

```text
@AGENTS.md
```

A rule for some files loads only when Claude Code works with a matching file:

```markdown
---
paths:
  - "migrations/**/*.sql"
---

- Add a new migration; never edit one that has run: other machines have applied it.
```

A procedure with many steps, such as a release, fits better in a skill, which loads when it is used.

## Keep it short

Anthropic's documentation suggests fewer than 200 lines per `CLAUDE.md`. Codex stops adding files at 32 KiB in total by default.
Go through the file each month and ask of each line: would the agent get this wrong without it? If not, delete the line.
Look for two rules that contradict each other too, for example one in your own file and one in the repository.

When an agent makes the same mistake twice, add one line. After a single mistake, correct it in the session and wait.

## Enforce what must not happen

An instruction is a request. Even a well-written one is missed now and then, so do not let it guard anything you cannot undo.

| It must | Use |
| --- | --- |
| Never read a secret file or run a command | A deny rule in the permission settings, and a separate user account or container when it has to hold: a rule matches the tool call, and a script can get past it |
| Never push to main | Branch protection on the server |
| Always pass lint and tests | A required check |
| Be refused with a message that names the right way | A `PreToolUse` hook |

Keep the line in the file as well. It tells the agent why, and saves it a refused attempt.

## Test the file

1. In a new session, ask: "Which instruction files did you load, and which rules apply to a database change?"
2. Give it a small task that a rule should change.
3. Read the diff for that rule.

**Check:** the file you edited is among those the agent names, and the diff follows the rule. If the file is missing from the list, the rule is in the wrong place.

`sd fleet stamp --dry-run` shows which repositories with automatic merges lack the `AGENTS.md` and `CLAUDE.md` pair on their default branch; see [Advanced](advanced.md#the-fleet-stamp).

## Reference

- Claude Code: [memory and instruction files](https://code.claude.com/docs/en/memory), [hooks](https://code.claude.com/docs/en/hooks), [permissions](https://code.claude.com/docs/en/permissions), [skills](https://code.claude.com/docs/en/skills)
- Codex: [AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md)
- [agents.md](https://agents.md), the shared format
