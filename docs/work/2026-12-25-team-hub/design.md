---
title: Team ownership: the tracker stays the shared store, and a shared database waits for a named trigger
created: 2026-12-25
item: sd:15875
---

# Design: team-hub

The operator asked where the team's information lives, and whether it needs a deployed database.
It needs none now. The team's shared state stays where the team already works:

- the tracker holds who owns a ticket;
- the forge holds reviews and merges;
- the team's wiki holds decisions and the wall;
- the chat tool holds messages.

Each person keeps their own hub. This page adds one guard to it: work on a ticket that another person holds is refused.
A shared database is a later option. This page says what it buys, what it costs, and which trigger would justify it.

This is the fifth of ten team features the operator asked for on 2026-12-25, all opt-in.
The other nine are the Team plugin (sd-plugins sd:15870).

A review of 2026-12-26 (sd-plugins sd:15930) holds this page against one rule: build on the team's existing tools first.
Its rows for owner and claim, and the reason of each change to this page, are in "Existing infrastructure first".

## Problem

The pack already knows who holds a ticket. It does not act on it.

- The `shadow` table keeps one row per ticket: its tracker, url, title, state, status, author and `assignee`, and when it was last seen.
  The table is in `lib/sd_db/schema/050_baseline.sql`.
  Its `reason` is `assigned` when the ticket is the operator's (`source:lib/sd_db/shadow_sync.py::REASONS`).
- Jira's assignee is a name, empty for nobody, and null when it did not read (`source:lib/sd_db/shadow_jira.py::normalize`).
  GitHub's is the logins, joined (`source:lib/sd_db/shadow_sync.py::assignees`).
- Tasks shows a ticket item's owner from that row (`source:lib/sd_db/tickets.py::shadow_people`).
  Until slice 1 that read was the Tasks screen's `_issue_people`.
- The Jira move job assigns an unassigned ticket to its own account before a transition (`source:lib/sd_db/jira_moves.py::_assign`).
  It never replaces an assignee.
- That job asks only whether an assignee exists (`source:lib/sd_db/jira_moves.py::_assigned`).
  So `source:lib/sd_db/jira_moves.py::move` also moves a ticket that another person holds.
- No path that takes work reads an assignee. There are three:
  - `source:lib/sd_db/writes.py::transition`, the one function that writes an item's status;
  - `source:lib/sd_db/build_queue.py::_item`, which decides whether a build may take an item, for a press and for auto-pickup;
  - `source:lib/sd_db/teammate.py::start`, which registers an in-session builder.
- The forge provider has no assign call: it reads the viewer and an issue, comments and closes (`source:lib/sd_db/forge.py::GitHub`).

So a build or a session can start work on a colleague's ticket. The hourly job then moves that ticket.
The operator's standing rule covers this by hand: assign an unassigned ticket to yourself first, and never replace an assignee.

What the shadow can tell differs by tracker:

- **An intake repository on GitHub.** That is a repository whose `policy.issues` is `read`, `ask` or `file`.
  The sync stores every open issue there, whoever holds it (`docs/sd-db-reference.md:297`).
  It reads a stored issue that left the open list, and closes its row (`source:lib/sd_db/shadow_sync.py::confirm_absent`).
- **Any other GitHub repository.** It stores only what a search for the operator returns (`source:lib/sd_db/shadow_sync.py::BUCKETS`).
  Those are the rows assigned to the operator, written by them, or naming them.
- **Jira.** By default it stores the tickets that involve the operator, open or closed (`source:lib/sd_db/shadow_jira.py::DEFAULT_JQL`).
  The owner of any other ticket reads unknown.
- A closed row stays while an item names it (`source:lib/sd_db/retention.py::age_rows`).
- A GitHub issue and a pull request share one number series. With no row, nothing says which of them a ref names.
- A GitHub row that only the open sweep found has no reason, or keeps an old one (`source:lib/sd_db/writes.py::upsert_shadow`).
- Each row is as old as the last sync, which runs hourly (the docstring of `lib/sd_db/jira_moves.py`).

Between the operator's own sessions a claim already holds.
A `claimed:` note refuses another session for 24 hours (`source:lib/sd_db/status_notes.py::held_claim`).
On 2026-12-25 the hub's `note` table held 325 such notes on 282 items. How many items name a ticket is not checked.

## Approach

Four options, the recommended first:

1. **The tracker is the shared store.** No shared database. An item's owner is its ticket's assignee, and a claim is "assign yourself on the ticket".
   Cost: no claim for an item without a ticket, and a window of one sync.
2. **A team hub: a second database for the team's areas.** Atomic claims, with a ticket or without.
   Cost: a host, a network path, a person at the listener, backups and an owner.
3. **One hub with a permission per person.** One file for all.
   Cost: the wire carries SQL, so a row rule needs a new wire of verbs. One missed read shows a personal row.
4. **Views only.** The Team plugin shows who holds what. Cost: nothing refuses.

Chosen: option 1. The code supports it: the read exists, the assign exists, and only the refusal is missing.

**Owner.** For an item whose ref names a ticket, the owner is the shadow row's `assignee`.
`jira:<KEY-N>` and `github:<owner>/<repo>#N` are such refs.
So the database needs no person, no new field and no schema change.
"Mine" is read per tracker:

- Jira: the row's `reason` is `assigned`. Each read restates it from the ticket's own fields.
- GitHub: the operator's login is among the row's assignees. The reason does not serve there, since it can be absent or old.
  The login is the author of the `filed` rows, as `source:lib/sd_db/repos.py::intake_issues` reads it.

`_issue_people` moves from the Tasks screen into `sd_db.reads`, beside `issue_shadows`. The guard and Tasks then read one function.
Built: the code is in `lib/sd_db/tickets.py`, and `sd_db.reads` names it, since `reads.py` is at its line ceiling.
`_issue_people` is `shadow_people` there, and both it and the guard read `source:lib/sd_db/tickets.py::issue_rows`.

**The guard.** One function, `sd_db.reads.ticket_hold(connection, item)`, answers nothing or a refusal.
`writes` already imports `reads`, so each of the three call sites can reach it.
In slice 1 it refuses on one thing: a row that shows an open ticket held by other people only.
Every other case passes, and the guard says nothing.

| The item's ref | What the shadow can tell | Answer in slice 1 |
| --- | --- | --- |
| No ticket ref | Nothing to read | Pass |
| A row: open, and unassigned or the operator's | The ticket is free, or mine | Pass |
| A row: open, assigned to other people only | Another person holds it | Refuse; name the ticket and the assignee |
| A row: closed or done | Nobody holds a closed ticket | Pass |
| `github:`, a repository outside intake | At most a row that involves the operator. The operator cannot assign there, so no claim exists | Pass, whatever a row says |
| `github:`, an intake repository, no issue row | Every open issue there has a row. So the ref names a closed issue, a pull request, or an issue newer than the last sync | Pass |
| `jira:`, no row, or an assignee that did not read | Nothing: another person's ticket, a closed one, or one the operator took since the last sync | Pass; slice 2 reads the ticket |
| Two rows for one ref | Neither is known to be the ticket | Pass |
| `github:`, while no `filed` row names the operator's login | Not which login is the operator's | Pass |

So the guard never refuses a ticket that the sync cannot read. Three cases follow from the table:

- **A repository outside intake.** The guard has no say there, and never will.
  To put a repository in reach, the operator turns its intake on (`sd db repo github-issues PATH read`).
- **A closed ticket.** A closed row passes. An intake repository's closed issue with no row passes too.
- **A pull request.** `_issue_people` already reads a ref that only pull request rows name as a pull request.
  With no row, a pull request and an issue need no telling apart: both pass.

Only one case cannot be told without a tracker call: a Jira ref with no row.
It may be another person's ticket, which is the case the guard is for. Slice 1 passes it, and the unknown rule moves to slice 2.

Three places call the guard, where work is taken:

- `transition` into `in_progress`;
- `_item`, whose refusal stops a press and leaves the item out of auto-pickup;
- `teammate.start`.

The Unpark of an item that was parked from `in_progress` is a take too, so the task controls ask the guard before it.
The claim of a queued build moves its item into `in_progress` too, and it is no new take: an item that an open build owns passes.
So a ticket that changes hands after the press stops no build.

It replaces the hand check of the operator's standing rule, and adds no verb.

**The Jira job (slice 2).** `move` already reads a ticket's status and assignee from the tracker before a transition. With the setting on:

- it leaves a ticket whose assignee is not the sync's own account, and writes one note on the item;
- it assigns an unassigned ticket as today, then reads the assignee back.
  When the read names another person, the item gets a note that starts `ticket-taken:`;
- it makes the same read for each item whose Jira ticket has no row, and stores the row.
  The reads are capped per run, as `REVISIT_LIMIT` caps the GitHub revisits;
- a ticket the tracker will not give gets one note that starts `ticket-unread:`.
  A move that fails for good gets one note today, in the same way.

The first of these narrows the ruling of sd:8117, which has the job move every linked ticket.
The operator ruled for it (ruling 1). With the setting off, the job moves every linked ticket, as before.

**The unknown rule (slice 2).** With those reads, the guard also refuses a Jira ref that has no row yet.
The refusal is bounded: the next sync reads the ticket, and `sd shadow sync` on the hub shortens that.
A ticket with a `ticket-unread:` note passes, since the sync cannot read it.
The rule covers Jira alone. On GitHub, a missing row already says enough.

**Assign yourself.** The job assigns at the item's next status move, so a colleague sees the take within one sync.
Rejected: assign at the take, by a tracker call from the status writer.
The operator ruled on 2026-11-08 for a hub job, not a hook in every status writer (the docstring of `lib/sd_db/jira_moves.py`).
The tracker login is that job's.

**GitHub issues (slice 3).** The provider gains `assign`, with the same two rules, for a repository whose `policy.issues` is `file`.

**What only a shared database buys.**

1. A claim on an item that has no ticket.
2. An atomic claim between agents of different people. The tracker's assign is last writer wins, and the window is one sync.
3. A team view that does not depend on each person's hub.

**What it costs.**

- An always-on host that every teammate reaches, and an owner for that host.
- A network path to it.
- A person at the listener. `serve` admits a session by its TCP peer, or by a local token.
  It knows no person (the docstring of `lib/sd_db/serve.py`).
- A file of its own. An admitted session sends SQL and may take the whole file (`source:lib/sd_db/serve.py::_serve`).
  So teammates cannot share the operator's database.
- Backups of that file.

**The trigger.** That design starts when one of these holds:

- a second person runs `sd` on each working day for two weeks;
- three items get a `ticket-taken:` note within 30 days.

The operator reads both on 2027-03-31. Until one holds, nothing of option 2 is built.

**The shape, if the trigger fires.** The code already settles this much:

- A second file, served by a second `serve --database PATH --port N`. The operator's hub stays personal.
- Admission by a members file beside the database. A row would not do: a session can write every row.
- A person from the peer's verified login, and an owner in `item.fields.owner`, as `area` is kept.
  The `claimed:` note stays the claim.
- Only items of the team's areas move, and their notes stay behind.

That design brings its own questions: the host, the network, a second writer, and the operator's two databases.

## Existing infrastructure first

The operator asked on 2026-12-26 (sd-plugins sd:15930) that the team features rest on the tools the team already has.
A colleague should gain from them whether or not anyone else uses this framework.
The review's table is in the Team plugin's record (sd-plugins sd:15870), in the section of this name.
This section holds its two rows for this page, and it is the one place that says why this page changed with the review.

**The rule.** For each feature, tried in order:

1. The output lands in a tool the team already uses, so a colleague who installs nothing sees it there.
2. The tool holds the shared state, and the framework is one person's better view and faster hands on it.
3. Only where neither works, the feature serves the people who run the framework.

This page took the second tier from its first day: option 1 of the Approach. So the review changes no mechanism here.

| Feature | Tier | The team tool that carries it | A colleague who runs nothing sees, and where | Only a person who runs the framework gets | Read about a colleague who runs nothing | Amendment |
| --- | --- | --- | --- | --- | --- | --- |
| Owner | 2 | The tracker: the ticket's assignee | The assignee on the ticket, as today | The owner on Tasks, and a refusal before a take of a ticket that another person holds | The assignee of a ticket that an item names. Allowed: a ticket | What slice 2 and slice 3 read, below. Ruling 2 |
| Claim | 2, and 1 for its result | The tracker: assign yourself | The operator as the assignee within one sync of the take, and the ticket's status as the item moves. From slice 2, with the key on, the job moves no ticket that they hold | A `ticket-taken:` note when a take was lost | The assignee, read back after the assign. Allowed | The same. Ruling 1 |

Nothing here needs a store, a server or an account that the team lacks. A shared database stays behind its trigger.

**Read shared data.** The operator ruled on 2026-12-26: a team feature may read the work data of a teammate who has not joined,
where the team's own tools already show it to everyone, to improve shared outputs. The ruling names tickets.
To show a person on a page, to score them or to message them still needs that person's agreement.
This page has no roster, so no agreement is recorded here. What each slice reads about a colleague who runs nothing:

- **Slice 1** reads the `shadow` alone. It already holds each open issue of an intake repository, whoever holds it.
- **Slice 2** reads, with the job's own login, each ticket that an item names: its status and its assignee, whoever that is.
  It stores that row in `shadow`, as the sync stores an intake repository's issues today.
  It reads no ticket that no item names, and no list of one person's tickets.
- **Slice 3** reads back the assignees of the one issue it assigned.
- No slice counts, orders or scores by assignee. The one number here, lost takes, counts items.
- No slice sends anything to an assignee: no comment, no mention and no reassignment. A ticket that the job leaves gets no write at all.
  The note about it is on the operator's own item.
- The assignee's name is the tracker's own field. It is repeated to the operator in two places: on Tasks, which showed it before this design,
  and in the guard's refusal. No shared page holds it. The refusal keeps it (ruling 2).

**What changed with the review, and why.**

- The two rows above, and this section. Why: the review asks each feature for its tier and for what a colleague sees.
- Privacy and security names what slice 2 reads about a person who runs nothing. Why: the page said "tickets that items already name",
  and not that such a ticket may be held by a person who agreed to nothing. The ruling of 2026-12-26 is what allows that read.
- One row more in the failure table, one line more in slice 2, and one risk. Why: the stored row is new state about another person.
- Question 1 is ruled by the operator, and slice 2 may be built. Question 2, the name in a refusal, is new and ruled by the lead.
  Both are under "Open questions", each with what was not taken.

## Opt-in and off switch

- `sd config set sd.ticket_guard on` turns the guard on. The key is a shared row, unset by default.
- Unset: `ticket_hold` reads the key and returns. It reads no shadow row, and the job behaves as today.
- Off again: `sd config unset sd.ticket_guard`. The guard stores nothing. The notes and rows that slice 2 wrote stay.
- So slice 1 may join the large merge. With the key unset, it is one read of one setting.

## Privacy and security

- Slice 1 sends nothing. It reads the shadow, which this hub already holds.
- Slice 2 reads tickets that items already name, with the job's own login. It writes what the job writes today.
  Such a ticket may be held by a colleague who runs nothing of this. The read is allowed as shared work data.
  The stored row holds what the tracker shows each member, and it leaves this hub in no message.
- Nothing is counted, ordered or scored by assignee, and nothing is sent to one.
- Slice 3 adds one write: the operator as the assignee of an issue in a `file` repository.
- No personal row can reach the tracker. The guard and the job act only on an item whose ref names a ticket.
- No teammate reaches any hub. The listener still admits the operator's own nodes alone (`source:lib/sd_db/serve.py::refusal`).
- A refusal names the assignee to the operator, as Tasks already does. That stands (ruling 2).
- The threat model stays: one operator on their own machines.

## Non-goals

- No shared database, no members list, no person in the database, no `fields.owner`.
- No claim for an item without a ticket. The `claimed:` note still orders the operator's own sessions.
- No reassignment: the guard never replaces an assignee, and offers no way to.
- No atomic claim across people.
- No tracker call from a build or a session. The guard reads the shadow alone, and only the hub job calls the tracker.
- No guard for a GitHub repository outside intake.
- No fix here for the dashboard's note route, which skipped the `claimed:` check (`source:dashboard/sd_dashboard/routes.py::_post_item`).
  That was a separate fix: sd:15882.

## Failure table

| Case | Today | With this | Test |
| --- | --- | --- | --- |
| The setting is unset | No take path reads an assignee | The same: `ticket_hold` returns after one read, the setting's | `test_with_the_key_unset_the_guard_reads_the_setting_alone` |
| The ticket is assigned to another person | The take passes, and the hourly job moves their ticket | The take refuses and names the ticket and the assignee; from slice 2 the job leaves the ticket | `test_a_take_of_another_persons_ticket_refuses_and_names_them` |
| The ticket is unassigned | The take passes; the job assigns it at the next move | The same; slice 2 reads the assignee back | `test_an_unassigned_ticket_passes_and_its_assign_is_read_back` |
| Two claims at once: two people take one unassigned ticket within one sync | Both pass, and neither learns of it | Both pass; the tracker keeps the last assignee; the other hub's next sync writes `ticket-taken:` and leaves the ticket | `test_a_lost_assign_writes_one_ticket_taken_note_and_moves_nothing` |
| A claim by a second session of the owner | The `claimed:` note refuses it for 24 hours | Unchanged: the ticket is the operator's, so the guard passes and the note rule decides | `test_the_operators_own_ticket_leaves_the_claim_note_rule_alone` |
| A `github:` ref to a repository outside intake, such as one where the operator only reported the issue | The take passes | The same, whatever a row says: the guard says nothing | `test_a_ref_outside_the_intake_repositories_passes_whatever_its_row_says` |
| The ticket is closed or done | The take passes | The same: a closed row passes, and so does an intake repository's ref with no row | `test_a_closed_row_and_an_intake_ref_with_no_row_pass` |
| A `github:` ref to a pull request | Tasks reads it as a pull request when rows exist | The take passes, with rows and with none | `test_a_pull_request_ref_passes_with_rows_and_with_none` |
| A Jira ref with no row | Tasks shows "unknown", and the take passes | Slice 1: the same. From slice 2 the take refuses until the job read the ticket | `test_a_jira_ref_with_no_row_passes_until_the_job_reads_tickets` |
| Slice 2 reads a ticket that a colleague holds, who runs nothing of this | The shadow holds a Jira ticket only when it involves the operator | The row is stored with the tracker's own fields; the guard and Tasks read it; nothing is counted by assignee; the tracker gets no comment, mention or assign for it | `test_a_read_of_another_persons_ticket_stores_its_row_and_writes_nothing_to_the_tracker` |
| A Jira ticket that the tracker will not give | The same | From slice 2: one `ticket-unread:` note, and the take passes | `test_an_unreadable_jira_ticket_gets_one_note_and_passes` |
| The operator's own old GitHub issue, whose row has no reason | Tasks shows its assignee | The take passes: the login decides, not the reason | `test_my_login_among_the_assignees_passes_with_no_reason` |
| The operator's GitHub issue went to another person | The row keeps `reason = assigned` | The take refuses: the login decides, not the reason | `test_a_reassigned_row_is_not_mine` |
| An item without a ticket | The take passes | The same: the guard has no say | `test_an_item_with_no_ticket_ref_passes` |
| A teammate asks for a personal row | Their login is refused at the listener | Unchanged: no teammate is admitted, and nothing personal goes to the tracker | `test_the_guard_writes_nothing_and_calls_no_tracker` |
| The hub is unreachable | `HubUnreachable`; nothing is created (`docs/sd-db-reference.md:103`) | The same: the take fails, since the guard reads the hub's shadow | none new |
| The tracker is unreachable | The sync fails and says so; the shadow keeps its rows | The guard decides from the last row, and a refusal names the row's age; the job holds its cursor, as today | `test_a_stale_row_decides_and_the_refusal_names_its_age` |
| A person removed from the team | Their tickets keep them as assignee | The guard refuses those tickets until the tracker names another assignee, or none | `test_a_ticket_reassigned_in_the_tracker_passes_after_the_next_sync` |
| Unpark of an item parked from `in_progress`, whose ticket went to another person | The item comes back in progress | Unpark refuses with the take's words, and the item stays parked | `test_an_unpark_into_in_progress_of_another_persons_ticket_refuses` |
| Undo of the close of an item that was parked from `in_progress` | The park comes back | The same: the item ends parked, so no ticket is asked; its Unpark then refuses | `test_an_undo_of_a_close_restores_the_park_and_the_unpark_then_refuses` |
| A `Park it` ruling on an item whose park, from `in_progress`, was not made by hand | The ruling is recorded and the park becomes one by hand | The same: the item ends parked, so no ticket is asked; its Unpark then refuses | `test_a_park_it_ruling_replaces_a_park_and_takes_nothing` |
| The ticket changes hands between the press and the claim | The claim passes | The same: an open build owns the item, so the tick claims it and does not raise | `test_a_queued_builds_claim_passes_after_the_ticket_changed_hands` |
| The ticket changes hands while a build runs | The job moves it | From slice 2 the job leaves it and writes the note; the build is not stopped | `test_a_ticket_taken_mid_build_stops_the_moves_and_keeps_the_build` |

## Slices

1. **The guard (pack sd:15875).** `ticket_hold` and `_issue_people` in `sd_db.reads`, the three call sites, and the key.
   It may join the large merge: unset, it is inert. On, it refuses only on a row that the shadow already holds.
   It depends on no open question.
2. **The Jira job respects the assignee.** With the key on, `move` leaves another person's ticket, and writes one note on the item.
   With the key off, it moves every linked ticket, as before. The leave narrows the ruling of sd:8117, as the operator ruled (ruling 1).
   The job reads each linked ticket that has no row, whoever holds it.
   It reads no ticket that no item names.
   It also reads its own assign back, and writes `ticket-taken:`.
   The guard then gets its unknown rule for Jira.
   Built, with four rules this page did not state:
   - The job also reads again a ticket whose row refuses a take. The collect returns only tickets that involve the operator,
     so a colleague's ticket would refuse for ever after they let it go.
   - `ticket-taken:` is for a take that the last sync did not see yet, or for a lost read back. Any other ticket that the job
     leaves gets a `ticket-held:` note, since a hand-over after the take is no lost take and must not count for the trigger.
   - The job reads a done item's ticket too, after the open items' unread ones. A reopen straight into progress asks the guard,
     and with open items alone its refusal would never end.
   - On a hub whose Jira sync never succeeded, a ref with no row passes. No next sync would end that refusal.
3. **GitHub issues.** `assign` in the forge provider, with the same rules.
   Built: a pass of `source:lib/sd_db/forge.py::run` assigns the unassigned issue of an item in progress, in a `file` repository.
   GitHub adds an assignee and replaces none. An issue that another person holds gets no assign, and the item a `ticket-taken:` note.
   The close of a done item's issue is unchanged: ruling 1 is about the Jira job alone.

Each lands alone on main and leaves every machine working. A shared database is no slice: it waits for the trigger.

## Acceptance criteria

- [ ] `make check` exits 0 on the slice's head.
- [ ] On a fresh database, `sd config get sd.ticket_guard` prints no value.
- [ ] With the key unset, a statement trace of `ticket_hold` holds one statement, the setting's read.
      The existing tests of the three call sites pass with no edit.
- [ ] With the key on and a fixture ticket assigned to another name, `sd task status N in_progress` exits non-zero.
      Its message names the ticket and that name, and the item keeps its status.
- [ ] A press of that item then refuses with the same words, and `eligible` leaves the item out.
- [ ] Each of these fixture items moves to `in_progress`: one with no ref, one whose ticket is the operator's, and one whose row is closed.
- [ ] So does each of these: a Jira ref with no row, an intake repository's ref with no row, and a ref to a pull request.
- [ ] So does a ref to a repository outside intake, though its row names another assignee.
- [ ] A GitHub row with `reason = assigned` and one other login as its assignee refuses the take.
- [ ] Tasks shows the same owner as before for each fixture row: `_issue_people` moved and did not change.
- [ ] Slice 2: a Jira ref with no row refuses until the test transport's read stores its row.
      One with a `ticket-unread:` note passes.
- [ ] Slice 2: against the test transport and with the key on, `move` posts no transition for a ticket assigned to another account.
      It writes one note on the item. With the key unset, it posts the transition, as before.

## Risks

- Slice 1 passes a Jira ticket that the shadow does not hold. Cost: a colleague's ticket that never involved the operator is not refused.
- A build queued before the key went on passes with no check. Cost: one build of a colleague's ticket. Go back: cancel that build.
  Slice 2 closes this.
- From slice 2, a new Jira item waits up to one sync for its first take. Go back: `sd shadow sync` on the hub, or unset the key.
- The shadow is up to one sync old. Cost: a take passes on a ticket a colleague took minutes ago.
  Slice 2's read back finds it within one sync.
- Accepted: the tracker's assign is last writer wins. Cost: two people start one ticket. The `ticket-taken:` note counts it, and the trigger reads the count.
- Accepted: an item without a ticket has no shared owner.
- Accepted: an issue filed in an intake repository since the last sync has no row, and passes.
- The GitHub rule needs one `filed` row to name the operator's login. Cost: until the operator files an issue, each GitHub ref passes.
- A Jira row that the query no longer returns keeps its last assignee and reason. Whether the Jira sync reads such a row again is not checked.
  Cost: a pass on a ticket that changed hands unseen. Slice 2's `move` reads the live assignee before it moves anything.
- From slice 2, a stored row names a colleague who agreed to nothing. It is the tracker's own field, which each member reads there.
  Cost: a name on this hub that the operator's sync did not hold before. Go back: unset the key, and the job reads no further ticket.
- What ties the pass to its subject: the guard reads the item's ref and that ref's shadow row inside the take's own transaction.

## Measurement

**Lost takes:** the items that got a `ticket-taken:` note, per 30 days. Slice 2 writes the note; before it, no number exists.
Three in 30 days is the trigger for the shared database. The operator reads it on 2027-03-31.
The query:

    SELECT count(DISTINCT item) FROM note
    WHERE kind = 'comment' AND body LIKE 'ticket-taken:%'
      AND timestamp >= strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now', '-30 days');

## Open questions

No question is open. Each is ruled, by the operator or by the lead session. A lead ruling is a default that the operator may veto.

1. **Whether the Jira job may leave a ticket that another person holds.**
   The ruling of sd:8117 has the job bring each linked ticket to its item's status. To leave one narrows that ruling.
   Ruling (the operator, 2026-12-26): "Leave it, note it". With the key on, the job does not move a ticket that another person holds,
   and writes one note on the item. With the key off, it moves every linked ticket, as before. Slice 2 may be built.
   Not taken: the job keeps moving every linked ticket, and only the take is guarded.
2. **Whether a refusal and a note may name the assignee.**
   The ruling of 2026-12-26 asks for a person's agreement before a page shows them, and this page has no roster to hold one.
   Ruling (the lead, 2026-12-26): they name the assignee, as Tasks does. The name is the ticket's own field, repeated to the operator alone.
   Slice 1 stays as built. Not taken: they say "another person", which changes the refusal's text and its test.

The lead session ruled two more questions on 2026-12-25. Each is a default that the operator may veto:

| Question | Ruling | The other options |
| --- | --- | --- |
| The trigger for a shared database | Wait for the trigger as written: a second daily user for two weeks, or three lost takes in 30 days | Design it now, which needs a host, a network path and an answer on the second writer; or never |
| When the ticket is assigned | The hourly job assigns it, and the ruling of 2026-11-08 stands | The take assigns it by a tracker call. That reverses the ruling, and each machine that takes work then needs the tracker login |
