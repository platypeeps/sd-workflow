# KISS audit and grill seed

A weekly scheduled run follows this file: one read-only pass over what one week added to the managed repositories.
It seeds the grill that `sd-next` walks when the operator says "grill".
The machine's job scheduler starts it, as an agent run with this file as the prompt, read-only tools and `sd task add`, `sd task note`, `sd task status`.
Budget: about 30 minutes.

## Quoting

Every value this run puts in a command is text others wrote: a path, a commit subject, a skill name, a question built from them.
Write each value in single quotes, and each `'` in it as `'\''`; never double quotes, which expand `$(...)` and backticks.
Pass a body as `--body='<text>'`, so a value that starts with `-` is not read as a flag.

## Open with what earlier runs left

A run can stop halfway and run again, the same day or a week later.
What a rerun resumes comes from the items earlier runs filed, never from what this run finds: a finding ages out, and a question is worded anew.

`<YYYY-MM-DD>` is the Monday that starts this week, in local time, whatever day the run starts; `<from>` is the day 7 days before it.
The audit's window is those 7 days, so every run this week reads the same commits.

1. Run `sd store items --grep 'KISS audit and grill' --open --json` and take each row whose `ref` field starts `grill:`, of any week.
   For each, run `sd note list <id>` with its numeric id. A comment note whose text is exactly `grill seeded` means its questions are all filed: when no question note on it is open, close it as step 5's last line says, since a run that stopped after the mark left it open; else leave it. The walk closes no grill without the mark, so an unfinished one stays open for this lookup.
   Without that note the item is unfinished: seed it as step 5 says, before anything else.
   A question note that does not start `[<n>] ` means an older procedure seeded the item and filed no end mark: it is unfinished too.
2. Run `sd store items --ref grill:<YYYY-MM-DD> --json`. When it lists an item, this week's audit is filed: skip steps 1, 3, 3a and 4.
   When that item is not done and holds no `grill seeded` note, seed it as step 5 says, as the lookup above may hide it; when it holds the note and no open question, close it as step 5's last line says; a done one: leave it.
3. Run `sd store items --ref skill-retire:<YYYY-MM-DD> --json`. When it lists an item, this week's is filed: skip step 2.

## 1. New mechanisms

Run `sd db repo list` and take the rows whose third field is `yes`: the managed repositories.
`<path>` below is that row's path with a leading tilde written out as the home folder's absolute path: inside single quotes a tilde stays a literal character.
For each, read `git -C '<path>' log origin/HEAD --since='<from> 00:00' --until='<YYYY-MM-DD> 00:00'` and its diffs.
List each new command or subcommand, flag, config key, state store, gate or check, file kind and document, with its commit.
A command is an executable a user runs, such as an extensionless `bin/` file; a library module is not one.
Count net lines per repository.

## 2. Unused skills

Run `sd skill list --usage --json`.
If it refuses and names the skills plugin, report that refusal under this heading and go to the next section.
Take each skill whose last use is more than 60 days before that Monday, or never used and in `contrib/` for longer than that.
Drop each skill a ruling kept, on whatever item it was ruled: for each skill, run `sd store items --grep '<name>' --json` and `sd store items --grep '<name>' --parked --json`, and read the notes of each row with `sd task show <id> --json`.
Drop the skill when a note of `kind` decision there keeps it, naming it by its exact full name, not as part of a longer name.
If any remain, run exactly one `sd task add 'Retire skills unused 60 days: week to <date>' --priority 3 --no-repo --ref skill-retire:<YYYY-MM-DD> --body='<lines>'`, one line each: retire skill `<name>`, last `<date or never>`.
That one call is the whole write: a refusal that names an item already carrying the ref means it is filed.

## 3. Drift

For each managed repository, run `git -C '<path>' ls-tree --name-only origin/HEAD README.md CLAUDE.md .claude/rules`.
List each missing one as `<repo> misses <file>`; list a missing `.claude/rules` only when CLAUDE.md has more than 100 lines.
Then run `git -C '<path>' log origin/HEAD --since='<from> 00:00' --until='<YYYY-MM-DD> 00:00' --diff-filter=A --name-only --format= -- docs/work/`.
List each added `prd.md` as `<repo> starts new work in prd.md: <path>`.

## 3a. Review friction

Run this step on the hub only, where `sd db fence` exits 0: its database holds every lane's blocker and lane-failure notes.
Elsewhere skip it.
Read only: each command here prints, and none writes.

Gather the window's notes once, then probe them.
Run `sd store items --grep 'Review round blockers:' --json`, `sd store items --grep 'Lane failed in prepare at' --json`, `sd store items --grep 'rejected' --json` and `sd store items --grep '(Recommended)' --json`.
Give these no `--since`: it keeps items by their own created and updated times, and a note moves neither, so it drops a note written this week on an older item.
Run every store items read in this step again with `--parked`, these four and the ones probes 4, 5 and 7 name, and keep the rows of both: the plain read leaves parked items out, and a build stopped at the pass cap is parked.
Each row's `matches` names its notes by id, and its `status` and `status_since` say when a done item closed.
Read an item's notes with `sd task show <id> --json`: each note there carries its `kind`, its `body` and a `timestamp` with time and UTC offset, which the dated list form lacks.
Keep only the notes dated inside the window, each `timestamp` turned to local time first.
Run `sd task show <id>` for an item's `reviews:` line, which counts its rounds; an item no review reached prints none.

Probe, one finding per pattern:

1. Repeats: a rejected finding that returns on the same item, by the same path and summary.
2. Late gate failures: a gate shard or enqueue refusal a builder-side check would have caught first.
3. Reviewer precision: per reviewer, the share of findings rejected, and the runs that gave no answer.
4. Round spend: items whose `reviews:` line counts more than 3 rounds, and items `sd store items --grep 'automatic code review passes are spent' --json` lists, which hit the pass cap.
5. Lane waste: slot waits, `SchemaTooNew` and merge conflicts, from `sd store items --grep 'SchemaTooNew' --json` and `sd store items --grep 'conflict' --json`.
6. Lane time: items with more than 24 hours between an entry's `enqueued_at` in `sd-ship -C <checkout> lane list --json` (every enqueue writes one, by hand or by a build) and the item's next note that starts `Landed:` or `Lane failed`, by `timestamp`.
7. Prechecks: for each item `sd store items --grep 'review prechecks' --json` lists with `status` done, whether its pattern fell after its `status_since`.
8. Builds: build steps that fail or stall the same way, from each row's `status`, `started` and `ended` in `sd builds list --json`, and its item's notes for the cause (a block, a past-budget stall, `fix rounds escalated`); ask whether to add a check or change the builder brief.
9. Decisions: question kinds where the operator took the recommended option every time in the window: compare each note of `kind` question, whose body marks one option `(Recommended)`, with the decision note whose body starts `Ruling on note #<id>:` with that question's `id`, never by order, as answers arrive in any order. A question no such decision names counts as not taken. Ask whether the lead may decide them from now on.

Each finding becomes a line for step 4, worded so its question has a recommended option.
Keep at most 5 lines from probes 1 to 7 and at most 3 each from probes 8 and 9, the costliest first.
These lines count toward the 10 question notes step 5 stops at, like every other finding.

## 4. File the grill

Build the findings, one line each, the ones most worth a question first: the new mechanisms, the drift, the review friction, each lane entry `sd today` shows running or pending for more than a day, and each ruling a commit in the window contradicts.

Check each finding against earlier rulings and existing mechanisms before it enters the body; these lookups only read.
Why: unchecked, one grill proposed a refusal that already existed and reversed operator rulings.
Its terms are its subject, each file it names, each name its fix adds or removes (a command, a flag, a config key, a refusal text), and the item it names, as the term `sd:<n>`.
Why `sd:<n>`: a decision note or a rule line may cite the item and share no other term with the finding.

1. Rulings: for each term, run `sd store items --grep='<term>' --json`, and again with `--parked`, which the plain read leaves out.
   For each row, run `sd task show <id> --json` and read every note on it whose `kind` is decision, with its `id` and `timestamp`, not only the notes its `matches` names.
   A ruling's body may hold only the answer, as `Ruling on note #<id>: keep`: read it with the question it names.
2. Mechanisms: for each term and each managed repository, run `git -C '<path>' grep -n -I -F -e '<term>' origin/HEAD --`.
   Exit 1 means no hit. A hit in CLAUDE.md, AGENTS.md or `.claude/rules/` is a repository rule line, cited by its path and line.
   Both searches match `sd:<n>` as text: keep its hit only where it stands as a whole token, as the binding rules below say.

These hits are candidates, never rulings by themselves: a word a hit shares with the finding binds nothing.
A candidate binds the finding only when one of these holds:

- A decision note decides the change the finding proposes: its subject is the mechanism the fix adds, removes or changes, and it states an outcome for it, as `Keep the cap at 4 builders because of memory pressure`.
  This holds for a note recorded with `--kind decision` alone, the way agents record routine rulings, and for one recorded with `--answers`, whose subject is the question its `Ruling on note #<id>` link names.
- A rule line in a repository's committed CLAUDE.md, AGENTS.md or `.claude/rules/*.md` states policy for the mechanism the finding's fix adds, removes or changes, with or without a cite, as `Run at most 4 code-writing builders per machine`.
- A decision note or a rule line cites the finding's item as `sd:<n>`, a whole token with no digit after it (`sd:144550` does not cite `sd:14455`), or the finding's fix edits or deletes that rule line.

A decision or a rule line about another mechanism stays a candidate, even when it shares words with the finding: the term in an item title, in an aside, in the question of another ruling or in a rule on something else.
Why: a shared word on an item title, on the ruling of an unrelated question or on a rule that only mentions it read as a ruling the operator never made.
Drop every other candidate: it enters no `Rulings read` list and blocks no recommendation.

Then, for each finding:

- Its fix already exists in the code: drop the finding, or reword it to the gap the code leaves, naming the file that holds the mechanism.
- Its change reverses a binding ruling: cite the ruling as `#<id>` with its date, or a rule line by its path, and recommend keeping it.
  Recommend the reversal only when a commit or note dated inside the window shows new evidence against the ruling, and name that evidence in the line.
- End its line with `Rulings read: #<id>, #<id>` or `Rulings read: none found`, naming only binding rulings, so its question names each one that binds it.
- A lookup that fails, or exits above 1, is no answer: end the line `Rulings read: lookup failed`, and recommend no change.

With no finding, file nothing and stop.
Otherwise run exactly one `sd task add 'KISS audit and grill: week to <date>' --priority 3 --no-repo --ref grill:<YYYY-MM-DD> --body='<lists>'`.
A refusal that names an item already carrying the ref means another run filed it: seed that item.
The `grill:` ref is what `sd today` reads for its `Grill ready` line; another ref hides the grill.
The body is the record every later step reads: put each finding in it, and nothing that is not one.

## 5. Seed the questions

This step is the same for a new item and for one an earlier run left unfinished.
Run `sd task show <id> --json` for the item's body (the `text` in `item.body`; the plain form prints none) and `sd note list <id>` for its notes; ask from that body, never from a second read of the repositories.
Line `<n>` of the body is finding `<n>`, and its question starts `[<n>] `.
Go down the body from line 1, and stop when the item holds 10 question notes, earlier ones included.
Skip a line when a question note, open or answered, starts with its `[<n>] `; on an item an older procedure seeded, also skip a line one of its untagged questions already asks about, and a line that is no finding.
Else file its question.
File each with one `sd task note N --kind question --body='[<n>] <question>'` call; its body is that line, then a line `Option: <recommended> (Recommended)` and a line `Option: <other>`.
The line's `Rulings read:` part stays in the question; when it cites a ruling, the recommended option keeps that ruling unless the line names new evidence.
If any of these writes is refused, stop the run there: write no mark, so the next run's opening step finishes the item.
After the last one, run `sd task note N --body='grill seeded'`: the mark that tells a finished grill from an interrupted one, and the walk closes the item only once it holds the mark.
A run that stops before the mark leaves the item unfinished, and the next run's opening step finishes it.
Then, when no question note on the item is open, close it: `sd task status N done --reason 'grill answered'`.
The operator answered them all before the mark, and `sd today` names no grill without an open question, so no walk closes it.

Change nothing else: no other status, no edit, no other note.
