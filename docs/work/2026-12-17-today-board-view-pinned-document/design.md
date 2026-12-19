---
title: "Dashboard Today: a Board view embeds a pinned served document (the ponytail board)"
created: 2026-12-17
item: sd:14637
branch: build/sd-4332
---

# Design — today-board-view-pinned-document

## Problem

The operator wants to see one served document, the ponytail board, on Today without leaving the page. Today has 4 views: Needs you, Queue, Since yesterday and Timeline (`dashboard/sd_dashboard/v2/static/today.js:23`). Every response refuses framing in two places: `frame-ancestors 'none'` in its CSP and `X-Frame-Options: DENY` (`server.py:59-72`, `documents.py:127`, `documents.py:444`). As a result, no dashboard page can embed a served document.

## Requirements

1. R1: `documents.conf` accepts one new line kind, `pin|<key>|<file>|<label>`. The line pins a served document to Today. Core names no repository and no document.
2. R2: Today adds one view per valid pin, after its 4 views. The view frames `/documents/<key>/<file>` in a sandboxed iframe.
3. R3: Only a pinned `*.app.html` response gets `frame-ancestors 'self'` and `X-Frame-Options: SAMEORIGIN`. Every other response keeps `'none'` and `DENY`.
4. R4: With no valid pin, Today has exactly 4 views. It shows no empty slot and no error.
5. R5: Fail-first tests cover the work: a DOM test for the view, header tests for a pinned and an unpinned document, and a property test for the pin line.
6. R6: Help (`dashboard/sd_dashboard/v2/help.md`) names the pinned view in the same PR. AGENTS.md requires this for a new view.

## Assumptions

- A1: The ponytail board is a `*.app.html` in some checkout's `docs/dashboard`. It carries its data inline because its policy has `connect-src 'none'`. Making its rows draw is the board's job, not core's.
- A2: Only a `*.app.html` can be pinned. A plain document carries `POLICY` with no sandbox, and framing it same-origin gains nothing over a link.
- A3: Browsers check `frame-ancestors 'self'` against the response URL's origin, even when the CSP `sandbox` gives the document an opaque origin. Chrome, Firefox and Safari behave this way. Acceptance check AC1 confirms it in the operator's browser.
- A4: The design source `ui-design products/system/designs/v2/today.html` has no Board view yet. This session could not read that file. The view uses the foundation's panel grammar: a heading, then a full-width frame.

## Approach

**Pin line (documents.py).** `_configured` reads `pin|<key>|<file>|<label>` into `Config.pins`, a list of `(key, file, label)` in file order. The line is valid only when all four conditions hold:

- It has exactly 4 fields.
- `key` passes the existing root-key rule, `NAME.fullmatch(key + ".html")`.
- `file` passes `NAME.fullmatch` and ends with `APP_SUFFIX`.
- `label` is non-empty and at most 60 characters.

The parser refuses any other `pin|` line silently, as it refuses other malformed lines today. The first line for a `(key, file)` pair wins.

`roots()` copies each root's pinned file names into a new field, `Root.pins: frozenset[str]`. The pattern matches `skip` and `images`.

One new function, `documents.framed(root, name) -> bool`, returns `name in root.pins and name.endswith(APP_SUFFIX)`. It is the one rule that the policy and the server both call.

**Guard.**

- `policy(root, name, body)` ends with `frame-ancestors 'self'` when `framed(root, name)` is true, and `'none'` otherwise.
- `Handler._document` (`server.py:1452`) passes `overrides={"X-Frame-Options": "SAMEORIGIN"}` when `framed(...)` is true. `end_headers` already applies overrides by name (`server.py:862-874`), so `SECURITY_HEADERS` stays unchanged.
- An error response, a 404 for a pin whose file is gone, and every other route keep `DENY`.
- Ruling (note #140218): a framed response also sends `Last-Modified`, the file's modified time, so the view can show it after each reload.

**Reaching Today.** `/ui/sections.js` is already generated per request and loads parser-blocking before `today.js` (`today.html:123-128`). It gains one global: `window.TODAY_PINS = [{id, label, href}]`, built only from pins whose `documents.located(key, file)` resolves.

- `id` is `pin-` plus the slug of `<key>-<file stem>`, the stem being the file name without `.app.html`. The slug is lowercased, with every run outside `[a-z0-9]` turned into `-`. It is unique per pin, and a second pin with the same id is dropped.
- `href` is `/documents/<key>/<file>`.

This adds no new route and no inline script. A new route was rejected because the page would need an async read before `shell.js` reads `PAGE_VIEWS` synchronously. Server-filled HTML was rejected because v2 pages are static files.

**View (today.js).** After its 4 views, `today.js` appends one `{id, label, key}` per `TODAY_PINS` entry. It creates `<section id="view-<id>" hidden>` in `<main>` before `shell.js` loads. The section holds an `h2` with the label and a link "Open in its own tab" to the `href`.

On the view's first `shell:view` event (detail `first`), `today.js` inserts the iframe. Its attributes are:

- `src=href`
- `sandbox="allow-scripts allow-downloads"`, the same flags as the document's own CSP sandbox and no `allow-same-origin`
- `title=label`
- `referrerpolicy="no-referrer"`
- `loading="lazy"`

A hidden view loads nothing. Each pin's key is the first unused letter of its label, the rule `tasks.js:29-30` uses. Text goes in through `markup.html`, so a label is escaped. CSS goes in `today.css` with foundation tokens: the frame fills the panel width, its height is `calc(100vh - <header>)`, and it has the panel border. The dashboard CSP `default-src 'self'` already allows a same-origin frame.

Ruling (note #140218, with note #140212): once inserted, the frame reloads when Today reads again (Read again, the Read Today again command). Each load reads the document's `Last-Modified` with a `HEAD` request, and the view shows that modified time next to its link.

## Non-goals

- Embedding a plain `*.html` document, or a document from another origin.
- Pins on any page other than Today.
- Editing pins from the dashboard. The pin lives in the file, like `skip|` and `img|`.
- Building or changing the ponytail board itself.
- `postMessage` between the frame and Today, or resizing the frame to its content.

## Failure table

The guard and the line parser change a trust boundary: same-origin framing of served files.

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Parse `pin\|` line | `Config.pins` | Malformed line, such as 3 or 5 fields, empty label, `../x.app.html`, `/` in file, a non-`.app.html` file, uppercase or odd key, or a NUL | Parser drops the line; no pin, no view, `DENY` stays | Property test over generated lines: every accepted pin satisfies `NAME`, the `APP_SUFFIX` rule and the label bounds; every other line yields no pin |
| Parse duplicate pin | `Config.pins` | The same `(key, file)` twice with different labels | First wins | Unit test: 2 lines, 1 pin, first label |
| Pin and `skip\|` on one file | `Root.pins`, `Root.skip` | A pinned file is skipped | `located` returns None: 404, `DENY`, and no `TODAY_PINS` entry | Test: skip plus pin gives 404 with `DENY`, and `TODAY_PINS` is `[]` |
| Build `Root.pins` | `Root` | Pin names a contested or unknown key | No root, so no pin and no view | Test: a pin for an unknown key leaves `TODAY_PINS` empty |
| Serve pinned app | Response headers | `framed` true but override missed, or CSP and XFO disagree | Header test fails; the browser still refuses on either `DENY` (fails closed) | Socket test: pinned `*.app.html` sends `frame-ancestors 'self'` and `SAMEORIGIN` |
| Serve unpinned file | Response headers | Pin logic leaks to another file of the same root, to a plain `.html` of the same name stem, or to an error page | `framed` checks an exact name and the suffix | Socket tests: unpinned app gets `'none'`/`DENY`; plain `.html` in the pinned root gets `'none'`/`DENY`; 404 under the pinned key gets `DENY`; criterion 12's sweep still passes |
| `sections.js` emit | `TODAY_PINS` | Config unreadable, or `roots()` raises | `_configured` already returns empty on `OSError`; the emit catches `OSError` and writes `[]` | Test: unreadable `documents.conf` gives `TODAY_PINS = []`, and the page still has 4 views |
| `today.js` add view | DOM panels, `PAGE_VIEWS` | `TODAY_PINS` missing or not an array; id outside `[a-z0-9-]+` | `today.js` treats it as `[]`, and the shell already filters bad ids (`shell.js:232`) | DOM test: no global gives 4 views; one pin gives 5 views and `#view=<id>` shows an iframe with the exact `sandbox` and `src` |
| Frame reload on Read again (ruling) | Iframe, shown modified time | `HEAD` fails or the file is gone | The view says the time was not read; the frame still reloads and shows the refused 404 | DOM test: Read again replaces the frame and shows the new time; a failed `HEAD` names the failure |
| Frame load | Iframe navigation | Document removed after page load | Frame shows the 404, which is refused (`DENY`) as a blank frame; the "Open in its own tab" link shows the 404 text | Manual check, AC4 |

## Slices

One PR. Its commit includes `documents.py`, `server.py`, `v2/__init__.py`, `today.js`, `today.css`, `documents.conf.example` (the `pin|` line documented), `dashboard/README.md:46` (the frame sentence names the exception), `dashboard/docs/pages/documents.md`, `help.md`, and the tests.

## Acceptance criteria

- [ ] AC1: With `pin|<key>|<board>.app.html|Board` in `documents.conf`, `/today#view=pin-<slug>` shows the frame in the operator's browser, and the framed board draws its rows. Check: open the page, and the console shows no `frame-ancestors` or `X-Frame-Options` refusal.
- [ ] AC2: With no `pin|` line, Today has 4 views. Check: the DOM test asserts `PAGE_VIEWS.length === 4` and no `iframe` in `<main>`.
- [ ] AC3: `curl -sI /documents/<key>/<unpinned>.html` and `curl -sI /documents/<key>/<other>.app.html` each show `X-Frame-Options: DENY` and `frame-ancestors 'none'`. The pinned one shows `SAMEORIGIN` and `frame-ancestors 'self'`.
- [ ] AC4: For a pinned file that is deleted, `TODAY_PINS` on the next load is `[]`, and the 404 still sends `DENY`.
- [ ] AC5: The new tests fail on `main` and pass on the branch. Run them as the gate does: `make test SUITE=<dashboard suite>` against `.ci/pack`. The PR Test plan quotes the failing and passing lines for the DOM test, both header tests and the property test.
- [ ] AC6: `test_criterion_12.py` and the existing `test_documents.py` frame assertions pass unchanged.
- [ ] AC7: `help.md` names the pinned Today view and the `pin|` line. Check: `grep -n "pin|" dashboard/sd_dashboard/v2/help.md` returns at least one line.

## Risks

- **Same-origin framing of script.** A pinned app runs its own script inside a dashboard frame. It stays sandboxed with no `allow-same-origin`, so it has an opaque origin, no cookie and no storage. The server already refuses its `Origin: null` on `/api/`. Accepted risk: a hostile pinned document can draw a convincing fake control inside the frame. The pin is the operator's own consent line, and this matches the threat model.
- **Browser semantics of `'self'` under a sandbox (A3).** If a browser matches `'self'` against the opaque origin, the frame stays refused. This fails closed, and AC1 catches it.
- **Cost of `sections.js`.** Resolving pins calls `roots()`, a glob under `REPO_ROOT`, on every page load. Accepted for one operator. Measure the request time before and after, and record the numbers in the item note.
- **Evidence tie.** The header tests bind to the response bytes on a live socket at the PR head. The DOM test binds to `today.js` as served. Neither depends on the operator's real config.

## Rulings

- Note #140218 (hoa session, routine design choice, operator may veto): load on the view's first show (Recommended). Reason: a hidden board costs nothing, and the bytes are as new as the moment the view opens. With it, from note #140212: the frame reloads when Today reads again, and the view shows the file's modified time.
