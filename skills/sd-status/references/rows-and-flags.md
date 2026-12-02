# sd-status row ids, picking, accepted states and flags

## Ids: `<letter><4 hex digits, 8 on collision>`, from the data alone

Every actionable row carries an id like `w0a35` — short enough to type, and a
pure function of the data, so "do `w0a35`" in a later session still names the
same row. Nothing reads a clock, a sequence number or a ledger, and **no id
ledger is written anywhere**; the same data yields the same ids every run.

**The hash is over `(check name, natural key)`, never over the class letter.**
Two checks in one class routinely fire on one object — a pull request that is
both `pr-check-failing` and `dirty-tree-with-open-pr`, an item that is both
`branch-already-merged` and `idle-planning`. Keyed on the letter, each such
pair hashes identically at four digits *and* at eight, so widening could never
separate them and one id would name two actions. The letter is a display
prefix; identity is `(check, key)`.

**Colliding ids widen to eight hex digits, both of them, and record that they
did.** The widened rows carry `"widened": true` in `--json`; the text report
shows the wider id and names the widened ids in a line under the rows, so
the change is visible rather than silent. So a consumer matching ids wants
`^[a-z][0-9a-f]{4,}$` — `{4}` is wrong, and this checkout already
carries two eight-digit ids that a fixed-width pattern misses.


## Picking a row through `AskUserQuestion`, or a numbered text question without it

The harness component allows **at most four options per question and at most
four questions**. Ten pending rows do not fit, and spreading them over three
questions abuses a control meant for distinct dimensions — the user would
answer three questions to express one choice.

**The resolution: ids are the primary interface and the component is a
shortcut.** Render exactly **one** question, `multiSelect: true`, whose four
options are pending rows 1 to 4, each labelled by its id. Rows 5 to 10 are
addressable by typing the id, which the component's own free-text answer
already supports, and `--actions` lists every row, the ones `pending` leaves
out included. Take the options from the text report's `pending`, not from
`actions` in `--json`: `pending` is the first ten of it.

Four rules on that question:

- **Never renumber the options.** The label is the id the report printed.
- **Never substitute your own ordering.** The order is `pending`'s, which is
  the ranking table's, which the user can predict.
- **Never invent an option that is not an inventory row.** An option the report
  did not produce has no id, and nothing acts on it.
- **Never offer a waiting question.** `sd-status` walks no questions: `sd-next`
  walks the Decisions rows, and review questions wait on the dashboard's
  Review page.


## Accepted states are not silenced states

A repository can record, in its repo row's `status` declaration
(`sd-db repo declare PATH status`), a protection state it has looked at and decided to keep. Those findings print as
an `accepted` row, `<date>: <reason>`, with `<id> until: <condition>` on a line
under the table, and move from `protection.gaps` to `protection.accepted` in `--json` —
so a consumer counting gaps counts open ones only, and never mistakes an
accepted finding for an absent one.

What makes it an acknowledgement rather than a suppression:

- **Keyed on the observed protection state, never on the gap id.** `reviews`
  is emitted for two opposite states — the review object being absent, so no
  pull request is required at all, and the object existing while asking for
  zero approvals. An entry pins the facts it was accepted under, and stops
  applying the moment any of them changes; the gap then prints as a gap,
  carrying a line saying an acknowledgement exists and no longer matches.
- **`because` and `until` are both required, and both print every run.**
  `until` is the deletion criterion: when it comes true the entry is deleted
  and the gap returns on its own.
- **A malformed declaration accepts nothing and says so** — each fault prints as its
  own gap. It fails closed and loudly, never silently.

`sd-ship merge` reads two kinds of acceptance itself, from the row at merge time:
`bypass`, for a bypass by `DeployKey` actors only, and `strict`. Each must pin
its own fact, and every fact it pins must equal the live state. No other
actor type and no other gap can be accepted that way.

An acceptance nobody re-reads is itself a row: `accepted-gap-standing` at rank
45 surfaces a written acceptance whose `until` condition nothing is watching.
An entry whose `until` is `never` has no condition to watch, so it lists no
row; Protection still prints it as accepted.


## Flags

`--json` (one machine-readable object) · `--actions` (every actionable row,
uncapped, one per line, count first) · `--limit N` (most PRs to list).

**`--json` wins when both `--json` and `--actions` are given.** `pending` caps
at ten because a report is read whole; `--actions` is the list a caller pipes,
so capping it would make the cap the interface.

The `--json` schema is version **3**. Beyond the section keys it carries
`inventory` (`rows` plus the `unchecked` map),
`abnormalities`, `actions` — the uncapped inventory, of which `pending` is the
first ten — and `next`. It
has no top-level `pending` key, and the two nested ones are something else
again: `handoff.packet.pending` is a boolean about the handoff packet, and
`pull_requests.pull_requests[].checks.pending` an integer count of that pull
request's checks that have not finished. `_BUCKETS` in `bin/sd-pr-state` folds
six states into it: `PENDING`, `QUEUED`, `IN_PROGRESS`, `WAITING`, `REQUESTED`
and `EXPECTED`. `QUEUED`, `IN_PROGRESS`, `WAITING` and `REQUESTED` are a check
run's `status`, which `_outcome` reads only while the run has no `conclusion`;
`EXPECTED` is a commit status GitHub expects and has not received; `PENDING`
is either. `rollup_buckets` writes only the buckets it saw, so with no such
check the key is absent, not 0. Neither is this list.
**`next` is an object with `id`, `check` and `suggest`, not a bare string**,
because a caller acting on the suggestion needs the id it belongs to in the
same breath.

