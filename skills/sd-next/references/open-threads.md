# Open threads

Run when the operator says "open threads" or "collect followups".
List every open thread from this session: followups, recommendations not acted on, bugs or suggestions found but not filed, review advisories, and questions no sd note holds yet.
Budget: about 15 minutes. Follow `references/decide-ask-record.md` to decide, ask, record and report; this run's tag is `open-threads`.

0. Report what the previous run's items became, as that file says.
1. File each unfiled one as an sd item in its repo, with that file's filing command and `--ref open-threads:<date>:<slug>`, or as a note on an existing item.
   File work a builder can do (code, docs, tests) as `--kind task`, and use `--kind followup` only for a step a person or a session does.
   A followup says who does the step, and has a due date or a waits-on item.
   Triage reads every open followup: one a builder can do becomes a task (`sd task edit N --kind task`), and one with neither a date nor a wait gets one or is closed.
2. Rule the routine ones and ask the rest, as that file says. A question goes on the item step 1 filed or noted, so its answer has a note to answer.

End with a table: item, what it is, ruling or answer, next step; then the veto table and the line `RESULT: filed <n>, built <n>, asked <n>`.

## Unprompted

The Stop hook `bin/sd-session-threads` starts this run when a session that did work stops, while `sd.auto` names `threads`. The operator typed nothing, so the run is shorter:

- Skip step 0.
- Do step 1 for every thread. A thread filed before is safe: the same ref refuses and names the item.
- Rule the routine ones, as that file says; file each other question and do not ask it. It waits on the dashboard.
- Budget: about 5 minutes. End with the table and the `RESULT:` line above, then stop.
