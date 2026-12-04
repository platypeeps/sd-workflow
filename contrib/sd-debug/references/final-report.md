# sd-debug final report

## Final report

- **Failure** — the symptom as reported, and the error text as it actually
  reads;
- **Reproduction** — the exact command, its environment, how many times it was
  run, and its rate when intermittent, or a plain statement that none was built;
- **What changed** — the diff, bump, or config edit implicated, or why that
  question did not apply;
- **Hypothesis ledger** — each hypothesis, its falsifying prediction, the
  experiment run, the result, and whether it survived. Eliminated hypotheses
  stay in the report; they are what makes the next session cheaper;
- **Evidence classes** — what is `observed`, `inferred`, `assumed`,
  `contradicted` and `untested`, with anything still `assumed` named as an open
  check;
- **Mechanism** — the causal chain from cause to symptom in one sentence, on a
  `fixed` session; absent by definition on the other two;
- **Symptom, proximate cause and condition** — each named separately, with the
  condition recorded as an open question when it was not pursued;
- **Verification** — the reproduction rerun, the run count, the surrounding
  suite, and the decisive output line quoted;
- **Edits in the tree** — every file changed and whether it is a verified fix or
  an experiment awaiting revert;
- **Closing state** — `fixed`, `diagnosed`, or `stalled`, and what ended it; and
- **Handoffs** — proposed `sd task add` or `sd-review` work, each `not run` or
  `unavailable`, plus the statement that
  nothing was committed, branched, or pushed.

