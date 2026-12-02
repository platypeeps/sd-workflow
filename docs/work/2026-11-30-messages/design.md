---
title: Messages, the Slack watchers' feed
created: 2026-11-30
item: sd:11382
branch: build/sd-2560
---

# Design: messages

## Problem

The Slack watchers (`proj-*-watch`) file one brief an hour on Today.
The operator reads a digest of a digest, and Today fills with briefs.
The ruling (note #98474): a new `message` table holds the original
messages, and the watchers stop filing hourly briefs.

## Approach

- Migration 052 adds `message`: source, watcher, source id (unique per
  source), thread, author, own, text, url, at, filed_at.
- `sd reports messages add FILE` files one watcher run: a JSON
  document with the watcher's name, its summary and its messages.
  It lives beside `sd reports brief add`, which it replaces for the
  watchers. One transaction: all of a run or none of it.
- The watch list is the setting row `dashboard.message_watchers`, one
  name per line, edited on Settings. `add` refuses a watcher not on it,
  by exact name.
- The summary is the watcher's: the latest `heartbeat` state row keyed
  `messages:summary:<watcher>`.
- Read state reuses the view store: a `view` row keyed
  `messages:<watcher>` with `read_id`, the newest message row the
  operator marked read. It is the row id, the filing order, never the
  sent time: a late run can file a message sent before the mark.
- The page shows every unread message up to 300, oldest filed first,
  and Mark read posts the newest of those (`mark`), one of the
  watcher's own rows. A mark never clears a message the page did not
  show.
- `/messages` lists one group per watcher on the list: its summary,
  unread count, and its messages grouped by thread, newest first. The
  operator's own messages (`own`) show with the replies after them.
- Retiring the five `proj-*-watch` jobs' brief step is a system item.

## Failure table

```
step            state moved        failure              recovery              test
add, run twice  message rows       same ids again       UNIQUE(source,        test_messages
                                                        source_id) keeps one  TheAdd twice
add, crash      message rows,      killed between       one transaction:      test_messages
 halfway        summary row        rows                 none or all           TheAdd refused
add, bad input  nothing            empty, long, markup, refused whole, names  test_messages
                                   bad time, http url   the message index     TheAdd refuses
add, unlisted   nothing            watcher not on list  refused, names list   test_messages
 watcher                           or near-miss name    (exact match)         TheAdd
mark read       view row           stale page posts an  read_id only moves    test_messages
                                   older mark           forward               TheReadState
mark read       view row           unread past the      mark is the newest    TheReadState
                                   page's 300 cut       unread row shown      clears only shown
mark read       view row           mark is no row of    refused (400)         TheReadState
                                   the watcher                                refused
add, late run   message rows       sent before the      new by row id, not    TheReadState
                                   mark                 sent time             filed after
page draw       nothing            new drawn by time    page draws the        test_v2_messages
                                                        read's new flag       new is the flag
read, list row  nothing            row not readable     page says why, no     test_v2_messages
                                                        empty list
times           nothing            offset times         stored as UTC Z;      test_messages
                                                        page shows the zone   TheAdd times
```

## Acceptance criteria

- `sd reports messages add FILE` files a watcher run whole or not at
  all, and a rerun files no duplicate row (`test_messages` TheAdd).
- `add` refuses a watcher not on `dashboard.message_watchers`.
- `/messages` shows each listed watcher's summary, unread count and
  messages by thread; Mark read clears only the rows it showed
  (`test_messages` TheReadState).
- No watcher files an hourly brief once its system item lands.
