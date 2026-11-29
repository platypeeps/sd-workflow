# Deep analysis

Run as `/sd-status deep`: a deep analysis of the repo in the current directory.
Review only: change no code.
Budget: about 120 minutes. Threat model: the threat-model line in the repo's `CLAUDE.local.md`.
Follow `references/decide-ask-record.md` to decide, ask, record and report; this run's base tag is `deep-review` and its tag `deep-review:<repo>`.
`<repo>` is the primary repo's short name in lowercase ASCII letters, digits and hyphens.

## 0. Scope

- Primary: the repo in the working directory, at origin/main.
- Connected repos: each one this repo calls, is called by, ships to or reads data from.
  Name the API, data format, executable, deployment step or user workflow that links them.
  Mark any you could not read.
- Previous runs: report what their items became, as that file says, by the base tag.
  A `deep-review:<other repo>:<date>:<slug>` ref is another repo's run: count it in the place that file gives another host's.
  Note which of this repo's findings shipped and which are still open.
- Baseline: read the last run's date and origin/main commit from the `Reviewed:` line of the newest `docs/dashboard/deep-review-*.md`, or say none was found.
  Review the changes since it and the whole current design: a problem older than the baseline still counts.

## 1. Fan out

Fan out read-only agents, one per lens, 30 minutes each.
Each returns findings as: repo, file:line, trigger, consequence, evidence, smallest fix, label (reproduced | code-supported risk | design judgment).

a. Architecture: what the system does, who uses it, which component owns each decision and piece of state.
   Trace one representative workflow from the first user action to its result, and one failure through retry or recovery.
b. Implementation and operations: correctness, data integrity, reliability, security, performance, tests, deployment, observability.
   Look for duplicated rules and steps operators repeat by hand.
   For new or unneeded mechanisms, read the newest item of `sd store items --grep 'KISS audit and grill' --json`, the weekly audit, and cite its rows for this repo instead of recounting them.
c. Planned work: open sd items, decision notes, open PRs (and issues where `sd-db repo list` shows them on).
   Check each claimed fix against shipped code.
   Group proposals by the problem they solve; mark each keep, simplify, defer or drop, with the reason.
d. User experience: walk the same workflow through the real interface.
   Can a first-time user start, see progress, recognize success, and recover from a failure?
   For a web UI, use rendered screens (dark and light, desktop and phone).
   For a CLI or API, run the documented entry point and read the real output and errors.
e. Cross-repo agreement: for each link from step 0, check that both sides agree on names, formats, versions and failure handling.
f. State drift: find recorded state that no longer matches what happened, such as an item status, parked flag, followup, lane entry or build row a manual step left behind.
   Name the step that leaves it and the reader that shows it wrong.

## 2. Verify

- Send each candidate top-40 finding to a verifier that defaults to refuting it.
  Keep only findings that survive with a reachable trigger.
- A design judgment needs a named cost (time, failures, lines) to rank.
- Rate each finding under the threat model: one that needs an odd setup or rare timing, and loses no data and leaks no secret, is advisory and ranks below every defect on a normal path.
- Class pass: group the surviving findings by class, not by symptom.
  For each class, enumerate every instance from the code, not only the ones the lenses found, and name the rule, test or shared function that would stop the class coming back.
  Send each instance the lenses did not find to the same verifier before filing: a refuted instance leaves the class, and only survivors count toward its fix.
  File a class as one finding only when one fix covers every instance; an instance that needs its own fix stays its own finding, and the class names it.

## 3. Rank

- Order by user impact times how often it hits, over the cost to fix.
- Prefer delete, reuse or simplify over a new mechanism; a fix that adds a mechanism names what it replaces.
- Forty is a cap, not a quota: when fewer findings merit action, rank only those and say so.

## 4. File

- Dedupe each surviving finding against open items; note the existing item instead of filing a copy.
- File the top 40 as items in their own repo with that file's filing command and `--ref deep-review:<repo>:<date>:<slug>`: `--priority` 2 for a reproduced defect, 3 for the rest.
  After the ref line, the body gives file:line, trigger, consequence, smallest fix and done test.
  Leave them planning, so they show in Suggested.
- Past the top 40, also file every finding that is high priority or high value: a reproduced defect, a data-loss, security or wrong-result risk, or a fix that removes a recurring manual step.
  The cap of 40 never drops one of these.
- Put the remaining findings in the report only.

## 5. Report

Write `docs/dashboard/deep-review-<date>-<HHMM>.md` in the primary repo, the local start time, so a same-day rerun keeps the earlier report.
Start with one line, `Reviewed: <repo> origin/main <commit>, <date>`, the commit this run read: the next run's baseline.
Then the top 40 table: rank, repo, finding, label, fix, item.
Then: the scope table; what shipped since the last run; the workflow trace; planned-work rulings (keep, simplify, defer, drop); what works well enough to keep; what could not be verified, and what evidence would settle it.

## 6. Rule the top 40, in rank order

- Rule and ask as that file says. The options: build now, keep planned, defer to a date or item, or drop with a reason.
- A routine ruling never builds: it keeps the item planned, defers it or drops it. Build now is the operator's answer alone, since a build spends a builder and a lane round.
- The press, not this run, picks what a build queues: a Retry takes a whole bundle, and a claim bundles a new item with the other queued items of its repository. So this run presses only for an item this run filed in step 4, which has no earlier build to retry.
  Before that press, read the open question notes of every planning, ready, blocked or parked item of the item's repository: one open question on any of them holds every press in that repository until the operator answers it, and a repository whose read failed is held too.
  For a finding noted on an older item, a build-now answer is recorded as the ruling and the item is left as it is: its build is a triage run's, which reads its whole repository first.
- On a build-now answer, in this order:
  1. Read the hold now, not from an earlier read. The question note this answer answers, named by its note id, does not count: it is answered, and only its record waits. File each question as you ask it, never ahead: one filed ahead would hold the builds ruled before it.
  2. Held: record the answer as the ruling and leave the item planned; never set it ready, since a ready item builds without a press. Its build is a triage run's.
  3. Not held: `sd task status N ready --if-revision <revision>`, then `sd assignments build N`, then the decision note.
  Write the status before the decision note: the note moves the item's revision.
  `<revision>` is the `revision:` line of the `sd task show N` read when you asked: a refusal means the item changed while the question waited, so read it again.
  Filter on no list of builds first: the press refuses an item it cannot build, such as one already building, and writes nothing; report that as its state, and note the refusal on the item, so a ready item with no build says why.

End with the report path, a table (rank, item, ruling, state), the veto table and the line `RESULT: filed <n>, built <n>, asked <n>`.
