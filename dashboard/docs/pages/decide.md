# Decide

Decide is at `/decide` (sd:5781), in two views. `/review`, the Review page's
old address, is a 404 since sd:11307.

It is a built-in plugin (sd:16357), in the pack's `plugins/decide/`. Turned
off in Settings, under Plugins, the page, its reads, its writes and its files
answer 404 after a restart. Tasks then lists and counts the ideas and
followups its queues held (`tasks_screen.decide_queue`, `shell.js`'s
`onDecide`). Today and an area page draw no link to it, and an overdue
followup you owe is a work row on Today. A question waits on its item, where
`sd task note N "<ruling>" --kind decision --answers <note>` answers it.
`/api/decisions/answer` stays in the core, on the Tasks page, as a plugin
outside this repository posts it. So do the modules `decisions.py`,
`review_screen.py`, `review_suggest.py` and `triage.py`, which Today, Briefs
and such plugins read.

Decisions lists the decisions that wait on the operator (sd:3012; Today's
view until sd:5781): each open `question` note with its `Option:` lines.
`GET /api/decide/decisions` (`decisions.document`) reads them, and `decisions.js`
draws them: the recommendation in words, a filled button that takes it, then
each option as written. A choice posts `/api/decisions/answer`, which writes
the ruling and resolves the question, as
`sd task note N "<ruling>" --kind decision --answers <note>` does. A review
batch's questions are not rows here; one line counts them and opens Scoring.

Scoring is the labelling queue (sd:3709; the Review page until sd:5781). A
batch is a task filed by `sd db review file`; its questions are question
notes, and a label is the Decisions ruling. `GET /api/decide/review`
(`review_screen.document`) lists the open batches, nightly suggestions first,
then by age, with each open question. A blind or sealed batch sends only the
question and its options. The rows band by batch, one fold each. Each open row
shows its recommendation (the `Proposed label:` evidence line), one button per
option and a checkbox. The bar over the table selects all or clears, and
labels every selected row with an option they all offer, or each with its own
recommendation. A label posts `/api/decide/review/rule` under the batch revision the
page read, one per question, so a batch that changed is refused (409) and gets
no more writes that run; the toast and each row name what did not land. Its
Undo posts `/api/decide/review/withdraw`. `GET /api/decide/review/<item>/export` downloads a
batch's labels, the lines `sd db review export` writes. The digits and j / k
act on Scoring only.

Each tab counts what waits there. The rail badge is their sum: the
`/api/decide/decisions` read carries it (`pages/decide.py`), and the page keeps it
current as rulings and labels land. Every read and write is `sd_db`'s, the
code the CLI verbs run, so the page adds no store and no second writer. The
queue's design is the system checkout's `system/docs/work/2026-10-12-review-queue/design.md`.

## In Help (30)

- Decide, at `/decide`, built in, off on a new install, and turned on or off in Settings, under Plugins: the questions and rulings that wait on you, Scoring, and the Ideas and Followups queues; the Area pick narrows all but Scoring and the News leads. Off, Tasks lists the ideas and followups, and `sd task note` answers a question.
  On Scoring, Suggest labels asks the `fallback` provider role (`sd providers configure`) to pick an option for each selected row, up to 25 a press; it shows the pick and a reason under the provider's name and never labels: its digit or a click on it labels as before.
