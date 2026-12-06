# Operator defaults

These rules apply to Claude and Codex work in this pack and its companion repositories.
They are the defaults any operator gets from `sd-review` and `sd-ship`, and they grant nothing.
An operator who wants other choices states them in their own instructions, which win, as do
explicit task instructions and stricter execution permissions.

## Reviewers

- Run `sd-review` and let it pick; do not pick a reviewer by hand or call a provider CLI directly.
- `sd-review` follows the reviewer order `sd providers list` shows; `sd providers configure` sets it.
- This file names no provider preference: the registry order is the only one, and `--explain` names its source.
- The registry refuses a file whose first `author` and first `reviewer` are one entry; reorder one list.
- Use a provider outside that order only after an explicit user request naming it for the task (`--provider NAME`).
- Do not select such a provider for fallback, retries, or an additional review slot.
- Availability, configured credentials, and standing transmission consent do not constitute that explicit request.
- If no permitted independent reviewer remains, report that condition once and stop the review.

Before expensive checks or external transmission, inspect `sd-review --explain --json` for the intended scope.
Check the complete fallback chain, required review count, authorship exclusions, and effective authorization.
Stop if the plan includes an unrequested provider from outside the order.
Each reviewing tier runs the first two ready readers on the order at once, best effort: whoever answers is the review (sd:12530); risk classification adds no third.
Complete local review and fix verification before any Copilot request.
`sd.copilot_review` decides automatic requests; otherwise request one only when the operator names the pull request.
An unavailable local reviewer needs an operator decision, not an automatic remote escalation.

The pack's consent and the agent runtime's execution approval are separate boundaries.
Name the rejecting boundary and exact intended recipient when approval is missing.
Do not request blanket approval for unused fallbacks or weaken the runtime's protections.

## Reports

Treat skill report fields as a completeness check, not mandatory headings in every reply.
Include only applicable results, verification evidence, unresolved limits, and required decisions.
Link detailed evidence instead of repeating it in chat.
Do not omit failed checks or incomplete work to shorten a report.

## Enforcement boundary

These are agent instructions, not proof that generated prose or provider dispatch complies.
The executable review gate reads its registry, authorization, and tier policy.
Existing installations retain their configured reviewer order until explicitly migrated.
Report conflicts before execution; do not describe changed defaults as a completed machine migration.
