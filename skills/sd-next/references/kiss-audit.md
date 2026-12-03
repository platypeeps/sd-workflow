# KISS audit and grill seed

A weekly scheduled run follows this file: one read-only pass over what the last 7 days added to the managed repositories.
It seeds the grill that `sd-next` walks when the operator says "grill".
The machine's job scheduler starts it, for example `claude -p` with this file as the prompt, read-only tools and `sd task add`, `sd task note`.
Budget: about 30 minutes.

## 1. New mechanisms

Run `sd-db repo list` and take the rows whose third field is `yes`: the managed repositories.
For each, read `git -C <path> log origin/HEAD --since=7.days` and its diffs.
List each new command or subcommand, flag, config key, state store, gate or check, file kind and document, with its commit.
A command is an executable a user runs, such as an extensionless `bin/` file; a library module is not one.
Count net lines per repository.

## 2. Unused skills

Run `sd skill list --usage --json`.
Take each skill whose last use is more than 60 days ago, or never used and in `contrib/` for more than 60 days.
Drop each skill a ruling kept: run `sd store items --grep 'Retire skills unused' --json`, and for each item whose ref starts `skill-retire:`, run `sd note list <id>`.
Drop the skill when a decision note there keeps it, naming it by its exact full name, not as part of a longer name.
If any remain, run exactly one `sd task add 'Retire skills unused 60 days: week to <date>' --priority 3 --no-repo --ref skill-retire:<YYYY-MM-DD> --body '<lines>'`, one line each: retire skill `<name>`, last `<date or never>`.

## 3. Drift

For each managed repository, run `git -C <path> ls-tree --name-only origin/HEAD README.md CLAUDE.md .claude/rules`.
List each missing one as `<repo> misses <file>`; list a missing `.claude/rules` only when CLAUDE.md has more than 100 lines.
Then run `git -C <path> log origin/HEAD --since=7.days --diff-filter=A --name-only --format= -- docs/work/`.
List each added `prd.md` as `<repo> starts new work in prd.md: <path>`.

## 4. File the grill

If steps 1 and 3 found anything, run exactly one `sd task add 'KISS audit and grill: week to <date>' --priority 3 --no-repo --ref grill:<YYYY-MM-DD> --body '<lists>'`, one line per finding.
The `grill:` ref is what `sd today` reads for its `Grill ready` line; another ref hides the grill.
Then file at most 10 seed questions on that item, drawn from the new mechanisms, the drift, lane entries `sd today` shows running or pending for more than a day, and rulings a commit in the window contradicts.
File each with one `sd task note N '<question>' --kind question` call; its body is the question, then a line `Option: <recommended> (Recommended)` and a line `Option: <other>`.
Single-quote each value: a commit subject is text others wrote, and double quotes would expand `$(...)` in it.

Change nothing else: no status, no edit, no other note.
