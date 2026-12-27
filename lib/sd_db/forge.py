"""The forge issue loop (pack sd:15778): an issue a stranger files becomes one item, and closing the item closes it.

A forge is where a repository's issues live. One `Provider` per forge holds its every call and address; `PROVIDERS`
maps a remote's kind (`repos.parse_remote`) to its provider, and GitHub is the one entry. A second forge is one more
class here, one more `PROVIDERS` entry, and a remote kind `parse_remote` names: nothing below `PROVIDERS` names GitHub.

`run` is what `sd shadow sync` calls after its syncs. `shadow_sync.sync` still closes nothing: the collector reads,
this module writes, and only for a repository whose `policy.issues` is `file` at the moment of each write.

Listing is the collector's: `sd shadow sync` stores every open issue of a `file` repository in `shadow`, and
`repos.intake_issues` names the ones no item carries. The provider is asked who is signed in, for one issue's text,
a comment, and a close.

    step          state moved                              a failure there                next run
    intake read   nothing                                  the issue is not read          reads it again
    intake skip   the row's `filed`, `state` or `kind`     intake stops, close-back runs  reads the row again
    intake file   the item, its outside-text note and      the transaction rolls back     files it; the unique ref
                  `fields.forge.intake`, one transaction                                  index refuses a second item
    intake viewer nothing                                  who is signed in is not read   files nothing; reads it again
    close read    nothing; `close.state` = moved for an    the issue is not read          reads it again, posts nothing
                  issue that left the repository, pull
                  for a pull request
    close wait    nothing: a delivery's pull request is    the item's rows are not read   reads them again
                  not stored as merged yet
    close intent  `fields.forge.close` = commenting, with  nothing left the machine       posts under the same token
                  the comment's token, outcome and hold
    comment       the forge's comment, marked with the     unknown: posted or not         looks for the token in the
                  token                                                                   issue's comments first
    commented     `close.state` = commented                the comment is there, unrecorded  finds the token, posts none
    close         the forge's issue state                  unknown: closed or not         closes again, which is the
                                                                                          same state
    closed        `close.state` = closed, and a note       the issue is closed, unrecorded  closes again, then records

With the setting row `sd.ticket_guard` on, a third step runs beside the two (pack sd:15875, slice 3 of
docs/work/2026-12-25-team-hub/design.md): the issue of an item in progress is assigned to the signed-in user, so a
colleague sees the take on the issue itself. An issue another person holds is not assigned; the item gets one
`ticket-taken:` note. Close-back does not ask who holds an issue.

    assign read   nothing                                  the issue is not read          reads it again
    assign        the issue's assignees; GitHub adds       unknown: assigned or not       the sync's row or the read
                  one, never replaces one                                                 names the user, so no write
    taken note    the item's note                          no note                        reads who holds it, notes once

A failed call is unknown, never a negative answer: nothing is recorded closed until the forge answered the close.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import subprocess
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from . import reads, repos, tickets, untrusted
from .database import transaction
from .errors import SdDbError
from .review import REF_SOURCE
from .shadow_sync import (
    GH_TIMEOUT_SECONDS,
    MAX_REQUESTS,
    MAX_SECONDS,
    _SearchBudget,
    parse_iso,
    sync_lock,
)
from .workflow import CODE_DELIVERY
from .writes import add_note, create_item, now, set_item_fields

#: The `policy.issues` word that turns the loop on for a repository.
FILE = "file"
#: The session of every note and item the loop writes.
SESSION = "forge-issue-loop"
#: New issues one run reads and files at most: a flood of issues enters the queue over hours, not at once, and the
#: rest wait for the next run, counted in the report.
INTAKE_LIMIT = 20
TITLE_MAX = 200
#: The issue text a note keeps; a longer body is cut and says so.
BODY_MAX = 20000
#: Pull request and commit links one comment names at most, each.
LINKS_MAX = 5
#: What a close says to the forge, by the item's outcome.
COMPLETED, NOT_PLANNED = "completed", "not_planned"
HEADLINE = {COMPLETED: "Closed as completed.", NOT_PLANNED: "Closed as not planned."}
#: What a comment says when its text did not pass the public-safety check, or no check was given: no item text at all.
NEUTRAL = "This issue is closed. The maintainers tracked it to its end outside this tracker."
#: The longest reason a comment carries; a longer one is shortened once the check passed it whole.
REASON_MAX = 1000
#: The mark a comment carries, so a run that cannot tell whether its comment was posted can look for it.
MARK = "<!-- close-back: {token} -->"
#: How far before the recorded attempt the comment search starts: the two clocks differ.
SKEW = timedelta(minutes=10)
#: One page of comments; a full page without the mark is unknown, not absent.
COMMENTS_PAGE = 100

_SLUG = r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"
_REF = re.compile(rf"([a-z]+):({_SLUG})#([1-9][0-9]{{0,17}})")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
#: An issue's or a pull request's own url, as the forge answers it: the repository, then the number.
_PLACE = re.compile(rf"https://github\.com/({_SLUG})/(?:issues|pull)/([0-9]+)")
#: The clauses `workflow.change_status`, `progress.cancel_work` and a delivery end a close reason with, or write as
#: the whole reason when the operator gave none: the machine's bookkeeping, with note and decision numbers.
_GENERATED = re.compile(r"(?:(?:\A|; )(?:resolved open (?:notes?|questions?) \d+(?:, \d+)*|kept open notes \d+(?:, \d+)*"
                        r"|waived: \d+ criteria \(decision #\d+(?:, decision #\d+)*\)))+\Z")


class ForgeError(SdDbError):
    """A forge call or a read that failed, or an answer the loop cannot read: its result is unknown."""


class OverBudget(Exception):
    """The pass spent its requests or its time, so a call was not made. No `ForgeError`: it ends the pass, no one issue."""


def _logins(found) -> list[str] | None:
    """The logins an issue's answer names as its assignees; None when it does not say."""
    held = found.get("assignees") if isinstance(found, dict) else None
    if not isinstance(held, list):
        return None
    logins = [each["login"] for each in held if isinstance(each, dict) and isinstance(each.get("login"), str) and each["login"]]
    return logins if len(logins) == len(held) else None


def parse_ref(value) -> tuple[str, str, int] | None:
    """`(tracker, owner/name, number)` of an item ref such as `github:owner/name#12`; None for anything else."""
    found = _REF.fullmatch(value) if isinstance(value, str) else None
    if found is None or any(part in (".", "..") for part in found[2].split("/")):
        return None  # a dot segment would walk out of the repository's API path
    return found[1], found[2], int(found[3])


def own_reason(text) -> str:
    """A close reason without the clauses the machine wrote: what the operator said, `""` when they said nothing."""
    return _GENERATED.sub("", text) if isinstance(text, str) else ""


def _run(argv: list[str], runner=None, *, stdin: str | None = None, timeout=GH_TIMEOUT_SECONDS) -> tuple[int, str, str]:
    """Fixed-argv subprocess with the request body on stdin, or the runner a test injects as `runner(argv, stdin)`."""
    if runner is not None:
        return runner(argv, stdin)
    try:
        done = subprocess.run(  # nosec B603 - fixed argv, shell=False
            argv, input=stdin, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} timed out after {timeout:g}s"
    except OSError as error:
        return 127, "", f"cannot run {argv[0]}: {error}"
    return done.returncode, done.stdout, done.stderr


class GitHub:
    """GitHub's issues through `gh api`: the one provider, and the shape a second one copies.

    `kind` is the remote kind it serves and `tracker` the collector's name for it, which is the ref's prefix too.
    Every method raises `ForgeError` for a call that failed or an answer that does not read. `viewer` and `issue`
    raise `OverBudget` past `budget`, the pass's one `_SearchBudget`, but never before the first issue is read: one
    provider is one pass, and each pass gets one issue whole. The other calls finish an issue whose read it allowed.
    Refused, any of these would stop each retry of a small budget at the same call (sd:15827).
    """

    kind = "github"
    tracker = "github"
    name = "GitHub"

    def __init__(self, runner=None, *, budget: _SearchBudget | None = None):
        self.runner, self.budget = runner, budget or _SearchBudget(MAX_REQUESTS, time.monotonic() + MAX_SECONDS)
        self.begun = False  # whether this pass read an issue

    def _api(self, path: str, *, method: str = "GET", body: dict | None = None, started: bool = False):
        argv = ["gh", "api", path] if method == "GET" else ["gh", "api", "--method", method, path, "--input", "-"]
        timeout, spent = self.budget.take(started=started)
        if spent:
            raise OverBudget(spent)
        code, out, err = _run(argv, self.runner, stdin=None if body is None else json.dumps(body), timeout=timeout)
        if code != 0:
            said = [line for line in err.splitlines() if line.strip()]
            raise ForgeError(said[-1].strip()[:300] if said else f"gh exited {code}")
        try:
            return json.loads(out)
        except (ValueError, RecursionError):
            raise ForgeError("gh answered no JSON") from None

    def viewer(self) -> str:
        """The login the calls are signed in as: the operator's, whose own issues intake leaves alone."""
        found = self._api("user", started=not self.begun)
        if not isinstance(found, dict) or not isinstance(found.get("login"), str) or not found["login"]:
            raise ForgeError("the read of the signed-in user names no login")
        return found["login"]

    def issue(self, slug: str, number: int) -> dict:
        """`{title, body, state, pull, author}` of one issue; `author` is `""` for one the forge no longer names.

        `state` is `open`, `closed` or `moved`. Where the answer lives is decided first, from its own `html_url`:
        GitHub answers a transferred issue's read from the repository it lives in now, under the old number or a
        new one. An issue or pull-request url of another repository is `moved`, whatever else the answer says, and
        nothing of that answer is returned. A url that is no such url, or this repository's with another number,
        is unknown, as every other answer that does not read.
        """
        first, self.begun = not self.begun, True
        found = self._api(f"repos/{slug}/issues/{number}", started=first)
        place = _PLACE.fullmatch(found["html_url"]) if isinstance(found, dict) and isinstance(found.get("html_url"), str) else None
        if place is None:
            raise ForgeError("the issue read does not say where the issue lives")
        if place[1].lower() != slug.lower():
            return {"title": "", "body": "", "state": "moved", "pull": False, "author": ""}
        if (place[2] != str(number) or type(found.get("number")) is not int or found["number"] != number
                or not isinstance(found.get("title"), str) or not isinstance(found.get("body"), (str, type(None)))
                or found.get("state") not in ("open", "closed")):
            raise ForgeError("the issue read is not the issue asked for")
        user = found.get("user")
        return {"title": found["title"], "body": found.get("body") or "", "state": found["state"],
                "pull": "pull_request" in found,
                "author": user["login"] if isinstance(user, dict) and isinstance(user.get("login"), str) else ""}

    def assignees(self, slug: str, number: int) -> list[str] | None:
        """Who holds the open issue; None for one that is closed, moved to another repository or a pull request."""
        first, self.begun = not self.begun, True
        found = self._api(f"repos/{slug}/issues/{number}", started=first)
        place = _PLACE.fullmatch(found["html_url"]) if isinstance(found, dict) and isinstance(found.get("html_url"), str) else None
        if place is None or found.get("state") not in ("open", "closed"):
            raise ForgeError("the issue read does not say where the issue lives and whether it is open")
        if place[1].lower() != slug.lower() or "pull_request" in found or found["state"] == "closed":
            return None
        held = _logins(found)
        if place[2] != str(number) or held is None:
            raise ForgeError("the issue read does not say who holds the issue asked for")
        return held

    def assign(self, slug: str, number: int, login: str) -> list[str]:
        """Add `login` to the issue's assignees; who holds it then. GitHub leaves out, with no error, a login that
        may not hold the issue, so an answer without `login` is a failed assign."""
        held = _logins(self._api(f"repos/{slug}/issues/{number}/assignees", method="POST", body={"assignees": [login]},
                                 started=True))
        if held is None or login.lower() not in {each.lower() for each in held}:
            raise ForgeError(f"the assign's answer does not name {login} as an assignee")
        return held

    def comment(self, slug: str, number: int, body: str) -> None:
        if not isinstance(self._api(f"repos/{slug}/issues/{number}/comments", method="POST", body={"body": body},
                                    started=True), dict):
            raise ForgeError("the comment's answer is not an object")

    def has_comment(self, slug: str, number: int, mark: str, since: str | None) -> bool:
        """Whether a comment written at or after `since` carries `mark`. A full page without it is unknown."""
        query = f"?per_page={COMMENTS_PAGE}" + (f"&since={quote(since, safe='')}" if since else "")
        found = self._api(f"repos/{slug}/issues/{number}/comments{query}", started=True)
        if not isinstance(found, list) or not all(isinstance(each, dict) for each in found):
            raise ForgeError("the comment list is not a list of objects")
        if any(isinstance(each.get("body"), str) and mark in each["body"] for each in found):
            return True
        if not all(isinstance(each.get("body"), str) for each in found):
            raise ForgeError("a comment since the attempt has no text; it may be the one looked for")
        if len(found) >= COMMENTS_PAGE:
            raise ForgeError(f"{COMMENTS_PAGE} or more comments since the attempt; the mark was not found in the first page")
        return False

    def close(self, slug: str, number: int, reason: str) -> None:
        found = self._api(f"repos/{slug}/issues/{number}", method="PATCH", started=True,
                          body={"state": "closed", "state_reason": reason})
        if not isinstance(found, dict) or found.get("state") != "closed":
            raise ForgeError("the close's answer does not say closed")

    def issue_url(self, slug: str, number: int) -> str:
        return f"https://github.com/{slug}/issues/{number}"

    def new_issue_url(self, slug: str, body: str) -> str:
        """The page that opens a new issue, with `body` prefilled: where the dashboard's Feedback link goes."""
        return f"https://github.com/{slug}/issues/new?body={quote(body)}"

    def pull_url(self, slug: str, number: int) -> str:
        return f"https://github.com/{slug}/pull/{number}"

    def commit_url(self, slug: str, commit: str) -> str:
        return f"https://github.com/{slug}/commit/{commit}"


#: Remote kind to provider. A kind with no entry has no forge the loop can write to, and its repository is skipped.
PROVIDERS = {GitHub.kind: GitHub}


@dataclass
class Looped:
    """What one run did, in the lines `sd shadow sync` prints. `ok` is false when a forge call or a write failed."""

    filed: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    #: Issues of items in progress the run assigned to the signed-in user (`sd.ticket_guard`).
    assigned: list[str] = field(default_factory=list)
    #: Issues of items in progress another person holds, each with their login.
    taken: list[str] = field(default_factory=list)
    #: Repositories set to `file` the loop cannot serve, and issues it does not close, each with its reason.
    skipped: list[str] = field(default_factory=list)
    #: What failed, each retried by the next run.
    problems: list[str] = field(default_factory=list)
    #: New issues past `INTAKE_LIMIT`, left for the next run.
    waiting: int = 0
    #: Closes whose comment left the item's reason out, or is `NEUTRAL`, each with what held it: never the text.
    #: The same sentence is in the item's closing note and its `fields.forge.close.held`, where the operator reads it.
    held: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def report(self) -> list[str]:
        lines = [f"filed {len(self.filed)} item(s), closed {len(self.closed)} issue(s)"]
        if self.filed:
            lines.append(f"filed: {', '.join(self.filed)}")
        if self.closed:
            lines.append(f"closed: {', '.join(self.closed)}")
        if self.assigned:
            lines.append(f"assigned: {', '.join(self.assigned)}")
        lines += [f"taken: {line}" for line in self.taken]
        if self.waiting:
            lines.append(f"{self.waiting} new issue(s) wait for the next run")
        lines += [f"held: {line}" for line in self.held]
        lines += [f"skipped: {line}" for line in self.skipped]
        lines += [f"not done, retried next run: {line}" for line in self.problems]
        return lines


def file_repos(connection: sqlite3.Connection, providers: dict, skipped: list[str]) -> dict[str, tuple[str, object]]:
    """Each `file` repository the loop serves: its lower-cased `owner/name` to `(path, provider)`.

    A `file` repository whose remote kind has no provider, or whose remote names no repository, goes to `skipped`
    with that reason; so does one whose policy does not read, since a policy that cannot be read grants no write.
    Of two `file` checkouts of one repository the last by path is the one named: intake files each issue there, once.
    """
    found: dict[str, tuple[str, object]] = {}
    for row in connection.execute("SELECT path, remote FROM repo ORDER BY path").fetchall():
        try:
            policy = repos.issues_policy(connection, row["path"])
        except (SdDbError, ValueError) as error:
            skipped.append(f"{row['path']}: its policy does not read ({error})")
            continue
        if policy != FILE:
            continue
        remote = repos.parse_remote(row["remote"])
        provider = providers.get(remote.kind)
        if provider is None:
            skipped.append(f"{row['path']}: no forge provider for {_a(remote.kind)} remote")
            continue
        found[f"{remote.owner}/{remote.name}".lower()] = (row["path"], provider)
    return found


def _a(kind: str) -> str:
    return f"an {kind}" if kind[:1] in "aeiou" else f"a {kind}"


def _drawn(work: list) -> list:
    """`work` from a random entry on, round to the one before it. A pass its budget cuts short, or `INTAKE_LIMIT`,
    reads the first entries only, and one that fails each time would else keep the rest waiting for ever (sd:15827)."""
    at = secrets.randbelow(len(work)) if work else 0
    return work[at:] + work[:at]


def _on(connection: sqlite3.Connection, path: str) -> bool:
    """Whether `path` is set to `file` now. Read before each issue's writes: a run is long, and the switch is live."""
    try:
        return repos.issues_policy(connection, path) == FILE
    except (SdDbError, ValueError):
        return False


def _governing(connection: sqlite3.Connection, item, slug: str, provider, path: str) -> str:
    """The checkout whose policy decides a write to `item`'s issue in `slug` (sd:15825): the item's own when it is a
    checkout of that repository, set to `file` or not; `path`, the one `file_repos` names, for any other item."""
    own = connection.execute("SELECT path, remote FROM repo WHERE path = ?", (item["repo"],)).fetchone()
    remote = repos.parse_remote(own["remote"] if own else None)
    return own["path"] if own and (remote.kind, f"{remote.owner}/{remote.name}".lower()) == (
        provider.kind, slug.lower()) else path


def _line(text: str, limit: int | None = None) -> str:
    """One line a reader sees as written: no control or format character, whitespace collapsed, cut at `limit`."""
    kept = "".join(" " if unicodedata.category(char) in ("Cc", "Zl", "Zp") else char for char in text
                   if unicodedata.category(char) not in ("Cf", "Co", "Cs"))
    return " ".join(kept.split())[:limit].rstrip()


def _fields(row) -> dict:
    try:
        held = json.loads(row["fields"]) if row["fields"] else {}
    except (ValueError, RecursionError):
        return {}
    return held if isinstance(held, dict) else {}


def _intake(connection: sqlite3.Connection, served: dict, result: Looped, limit: int) -> None:
    """File one planning item per open third-party issue of a `file` repository that no item carries."""
    paths = {path: provider for path, provider in served.values()}
    # The operator's own issue is no intake (review of sd:15778): `intake_issues` knows their login only from a
    # `reason = 'filed'` row, and an issue they opened and took is stored `assigned`. Its `filed` mark stops it here;
    # one only the sweep saw has no mark, so the forge says who opened it and who is signed in, below.
    own = {row["url"] for row in connection.execute("SELECT url FROM shadow WHERE filed = 1")}
    # Unscoped: `issues_scope` is what a page lists, and an outside reporter's issue has no reason of the operator's.
    # A policy that does not read is named by `file_repos`, and stops no other repository's intake (sd:15833).
    new = [(path, row) for path, rows in repos.intake_issues(connection, scoped=False, unread=[]).items() if path in paths
           for row in rows if row["url"] not in own]
    result.waiting = max(0, len(new) - limit)
    viewers: dict = {}
    for path, row in _drawn(new)[:limit]:
        provider, slug, number = paths[path], row["repo"], row["number"]
        if provider not in viewers:
            try:
                viewers[provider] = provider.viewer().lower()
            except ForgeError as error:
                result.problems.append(f"who is signed in was not read, so no issue is filed: {error}")
                return
        ref = f"{provider.tracker}:{slug}#{number}"
        if parse_ref(ref) is None:
            result.problems.append(f"{row['url']}: its repository and number make no ref")
            continue
        try:
            issue = provider.issue(slug, number)
        except ForgeError as error:
            result.problems.append(f"{ref}: not read, so not filed: {error}")
            continue
        # A skip is the forge's answer, kept on the row it corrects, so the next run selects rows not yet decided
        # (review round 2 of sd:15778): a pull request is no issue, a closed one is closed, and one the signed-in
        # user opened is `filed`, the column that says the operator filed it; a sweep that names none keeps it.
        skip = ("kind = 'pull'" if issue["pull"] else "state = 'closed'" if issue["state"] != "open"
                else "filed = 1" if issue["author"].lower() == viewers[provider] else "")
        if skip:
            with transaction(connection):
                connection.execute(f"UPDATE shadow SET {skip} WHERE tracker = ? AND url = ?", (row["tracker"], row["url"]))
            continue
        body = issue["body"] if len(issue["body"]) <= BODY_MAX else issue["body"][:BODY_MAX] + "\n[cut: the issue is longer]"
        title = _line(issue["title"], TITLE_MAX) or f"{provider.name} issue {slug}#{number}"
        text = untrusted.wrap(f"{provider.name} issue {slug}#{number}", f"{issue['title']}\n\n{body}")
        try:
            with transaction(connection):
                # Under the write lock: another writer may have mapped the issue since `intake_issues` read.
                if not _on(connection, path) or connection.execute(
                        "SELECT 1 FROM item WHERE source = ? AND external_id = ? COLLATE NOCASE", (REF_SOURCE, ref)).fetchone():
                    continue
                item = create_item(connection, kind="task", title=title, status="planning", repo=path,
                                   source=REF_SOURCE, external_id=ref, session=SESSION,
                                   fields={"forge": {"provider": provider.kind, "ref": ref, "intake": now()}})
                add_note(connection, item, "comment", f"Filed from {provider.issue_url(slug, number)}\n\n{text}",
                         session=SESSION)
        except (SdDbError, sqlite3.Error) as error:
            result.problems.append(f"{ref}: not filed: {error}")
            continue
        result.filed.append(f"sd:{item} {ref}")


def _assign_taken(connection: sqlite3.Connection, served: dict, result: Looped) -> None:
    """Assign the issue of each item in progress to the signed-in user, or note that another person holds it.

    The sync's row says who holds the issue; only one it shows as unassigned is read live, then written. One the
    signed-in user holds, alone or with others, needs neither."""
    if not tickets.guard_on(connection):
        return
    rows = tickets.issue_rows(connection)
    viewers: dict = {}
    for item in _drawn(connection.execute("SELECT id, repo, external_id FROM item WHERE source = ? AND status = 'in_progress' "
                                          "ORDER BY id", (REF_SOURCE,)).fetchall()):
        ref = parse_ref(item["external_id"])
        if ref is None or ref[1].lower() not in served:
            continue
        path, provider = served[ref[1].lower()]
        if provider.tracker != ref[0]:
            continue
        row = rows.get((ref[0], f"{ref[1].lower()}#{ref[2]}"))
        if not isinstance(row, sqlite3.Row) or row["state"] != "open" or not _on(
                connection, _governing(connection, item, ref[1], provider, path)):
            continue
        name = f"{item['external_id']} (sd:{item['id']})"
        try:
            if provider not in viewers:
                viewers[provider] = provider.viewer()
            others = _take(provider, ref, row, viewers[provider], result, name)
            if others:
                tickets.note_once(connection, item["id"], f"{tickets.TAKEN} {item['external_id']} is assigned to "
                                  f"{others} while this item is in progress", who=SESSION)
                result.taken.append(f"{name}: {others}")
        except ForgeError as error:
            result.problems.append(f"{name}: not assigned: {error}")
        except (SdDbError, sqlite3.Error) as error:
            result.problems.append(f"{name}: its ticket-taken note was not written: {error}")


def _take(provider, ref: tuple[str, str, int], row, me: str, result: Looped, name: str) -> str:
    """Make `me` hold the issue when nobody does; the other people the take was lost to, joined, or ""."""
    held: list[str] | None = [login.strip() for login in (row["assignee"] or "").split(",") if login.strip()]
    assigned = False
    if not held:
        held = provider.assignees(ref[1], ref[2])
        if held == []:
            held, assigned = provider.assign(ref[1], ref[2], me), True
            result.assigned.append(name)
    others = [login for login in held or [] if login.lower() != me.lower()]
    # Beside others the user holds it already, unless this run put them there: then the others took it meanwhile.
    return ", ".join(others) if assigned or len(others) == len(held or []) else ""


def _outcome(row, notes: list) -> tuple[str, str]:
    """`(close reason for the forge, the item's own reason in words)` of a done item."""
    from .progress import completion_record

    receipt = completion_record(row)
    if receipt is not None and receipt.get("outcome") == "cancelled":
        return NOT_PLANNED, own_reason(receipt.get("reason"))
    for note in reversed(notes):
        body = str(note["body"] or "")
        if note["kind"] == "status_change" and body.partition(" by ")[0].endswith(" -> done"):
            if reads.done_delivered_at(body):
                return COMPLETED, ""  # the links say it
            return COMPLETED, own_reason(body.partition(": ")[2])
    return COMPLETED, ""


def _links(connection: sqlite3.Connection, provider, slug: str, notes: list) -> tuple[list[str], list[str]]:
    """`(lines, unstored)`: the pull requests and commits of the item's own delivery record, in the issue's
    repository, and that record's pull requests of this repository the forge's rows do not hold as merged yet. A
    delivery older than `retention.ROW_AGE` is not among them: the prune drops such a row, so no sync brings it.

    The record is the note `ship.note_merge` wrote for each verified merge of the item (`CODE_DELIVERY`: a pull
    request and its merge commit; `sd task show` prints it as "delivered by"), and the commit its move to done names
    (`reads.deliveries`). A pull request is linked when the forge's own rows hold it as a merged one of this
    repository; a commit the record places anywhere else is not linked under this one. No branch name and no closing
    reference is read: a branch name used twice published an unrelated pull request as the item's (review round 9
    of sd:15778). No record links the commit of the close alone, if it names one, else nothing.
    """
    from .retention import ROW_AGE  # noqa: PLC0415 -- it loads the whole prune
    delivered = [(note["timestamp"], found[2], found[1].lower()) for note in notes
                 if note["kind"] == "comment" and (found := CODE_DELIVERY.match(str(note["body"] or "")))]
    record = {commit: url for _stamp, commit, url in delivered}
    here = {row["url"].lower(): row["url"] for row in connection.execute(
        "SELECT url FROM shadow WHERE tracker = ? AND kind = 'pull' AND merged_at IS NOT NULL AND repo = ? "
        "COLLATE NOCASE", (provider.tracker, slug)) if isinstance(row["url"], str)}
    pulls = [here[url] for url in dict.fromkeys(record.values()) if url in here]
    commits = [commit for commit in dict.fromkeys([*reads.deliveries(notes), *reversed(record)])
               if _SHA.fullmatch(commit) and record.get(commit, "") in ("", *here)]
    ours, pruned = provider.pull_url(slug, 0).lower().removesuffix("0"), datetime.now(timezone.utc) - ROW_AGE
    return ([f"Pull request: {url}" for url in pulls[-LINKS_MAX:]]
            + [f"Commit: {provider.commit_url(slug, commit)}" for commit in commits[:LINKS_MAX]],
            [url for stamp, _commit, url in delivered
             if url.startswith(ours) and url not in here and (parse_iso(stamp) or pruned) >= pruned])


def comment_text(outcome: str, reason: str, links: list[str], check, slug: str) -> tuple[str, str]:
    """`(text, held)`: the comment a close posts, and what was held back from it, `""` for nothing.

    `check(slug, text)` names what makes a text unsafe to publish, empty for none. The whole comment is checked, then
    the comment without the item's reason, and what still fails, or raises, is `NEUTRAL`: a text is posted only as
    the check read it. No `check` is no proof, so it is `NEUTRAL` too. `held` says which and names the findings,
    never the text. An item with no reason of the operator's and no link has nothing to say: `NEUTRAL`, nothing held.

    A reason over `REASON_MAX` is checked complete first, then as shortened, and is said only when both pass: a cut
    can leave the first part of a private name, which the check does not know (review round 8 of sd:15778). The
    text returned is the last string the check read. The caller adds `MARK` and nothing else.
    """
    whole = _line(reason)
    reason = whole[:REASON_MAX].rstrip()
    if not reason and not links:
        return NEUTRAL, ""
    if check is None:
        return NEUTRAL, "the comment is the neutral line: no check was given"
    why = ""
    # The complete reason, the reason as it would be posted, then no reason.
    for said in dict.fromkeys((whole, reason, "")):
        if why and said:
            continue  # the complete reason failed, so no part of it is said
        text = "\n\n".join([HEADLINE[outcome], *([f"Reason: {said}"] if said else []), *links])
        try:
            found = [str(each) for each in check(slug, text)]
        except Exception as error:  # noqa: BLE001 - a check that fails proves nothing safe
            return NEUTRAL, f"the comment is the neutral line: the check did not run ({type(error).__name__})"
        if not found and said == whole != reason:
            continue  # it passed complete: the shortened text is checked next, and only that one is posted
        if not found:
            return text, f"the reason was left out: {why}" if why else ""
        why = why or "the check found " + ", ".join(found)
    return NEUTRAL, f"the comment is the neutral line: {why}"


def _since(stamp) -> str | None:
    moment = parse_iso(stamp) if isinstance(stamp, str) else None
    return None if moment is None else (moment - SKEW).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record(connection: sqlite3.Connection, item: int, close: dict, /, **change) -> None:
    """Write one step of an item's close into `fields.forge.close`, over the fields as they are stored now.

    The read and the write are one write transaction: an edit another writer commits, an area say, lands before
    the read or after the write, never between them, where this write would drop it (review round 7 of sd:15778).
    """
    close.update(change)
    with transaction(connection):
        fresh = _fields(connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone())
        held = fresh.get("forge")
        fresh["forge"] = {**(held if isinstance(held, dict) else {}), "close": dict(close)}
        set_item_fields(connection, item, fields=fresh)


def _close_one(connection: sqlite3.Connection, row, ref: tuple[str, str, int], provider, path: str, state: dict,
               result: Looped, check) -> str:
    """One item's comment and close, from the step `state` names: `""` once closed. Raises at the step that failed.

    Else why it gets no comment and no close. The item records that the issue moved to another repository since
    intake, where this repository's policy says nothing, or that the number is a pull request (sd:15834). It records
    nothing while a delivery's pull request is not stored: the next run decides (sd:15831).
    """
    _tracker, slug, number = ref
    item = row["id"]
    issue = _step("the read of the issue", provider.issue, slug, number)
    if issue["state"] == "moved" or issue["pull"]:
        settled, why = ("moved", "moved to another repository") if issue["state"] == "moved" else ("pull", "is a pull request")
        with transaction(connection):
            _record(connection, item, state, state=settled)
            add_note(connection, item, "comment", f"{provider.name} issue {slug}#{number} {why}: "
                     "it gets no comment and no close from this repository.", session=SESSION)
        return f"the issue {why}, so it gets no comment and no close"
    notes = _step("the read of the item's notes", lambda: connection.execute(
        "SELECT kind, body, session, timestamp FROM note WHERE item = ? ORDER BY timestamp, id", (item,)).fetchall())
    outcome, reason = _outcome(row, notes)
    if state.get("state") != "commented":
        token = state.get("token") if isinstance(state.get("token"), str) and state.get("token") else None
        # A token is an earlier attempt: its comment may be there, so look before posting a second one.
        if token is None or not _step("the search for its earlier comment", provider.has_comment, slug, number,
                                      MARK.format(token=token), _since(state.get("at"))):
            links, unstored = (_step("the read of the item's deliveries", _links, connection, provider, slug, notes)
                               if row["repo"] == path else ([], []))
            if unstored:  # not read yet is not "no delivery": the comment would drop a verified commit (sd:15831)
                return f"its merged pull request {unstored[0]} is not stored yet, so the close waits for the next sync"
            text, held = comment_text(outcome, reason, links, check, slug)
            # Before the post, each time: the outcome and the hold recorded are those of the comment that lands,
            # so the close below says what the comment said (review of sd:15778).
            state.pop("held", None)
            _record(connection, item, state, state="commenting", token=token or secrets.token_hex(16), reason=outcome,
                    at=state.get("at") or now(), **({"held": held} if held else {}))
            _step("the comment", provider.comment, slug, number, f"{text}\n\n{MARK.format(token=state['token'])}")
        _record(connection, item, state, state="commented")
    said = state.get("reason") if state.get("reason") in HEADLINE else outcome
    _step("the close", provider.close, slug, number, said)
    held = str(state.get("held") or "")
    with transaction(connection):
        _record(connection, item, state, state="closed", reason=said, closed_at=now())
        add_note(connection, item, "comment",
                 f"Closed {provider.name} issue {slug}#{number} as {'not planned' if said == NOT_PLANNED else 'completed'}: "
                 f"{provider.issue_url(slug, number)}" + (f"\nHeld back from its comment: {held}" if held else ""),
                 session=SESSION)
    if held:
        result.held.append(f"{row['external_id']} (sd:{item}): {held}")
    return ""


def _close_back(connection: sqlite3.Connection, served: dict, result: Looped, check) -> None:
    """Comment on and close the issue of each done item intake filed, resuming a close a run left part-way."""
    due = []
    for row in connection.execute("SELECT * FROM item WHERE source = ? AND status = 'done' AND external_id IS NOT NULL "
                                  "AND fields LIKE '%\"forge\"%' ORDER BY id", (REF_SOURCE,)).fetchall():
        forge = _fields(row).get("forge")
        ref = parse_ref(row["external_id"])
        if not isinstance(forge, dict) or not forge.get("intake") or ref is None:
            continue
        held = forge.get("close")
        state: dict = dict(held) if isinstance(held, dict) else {}
        path, provider = served.get(ref[1].lower(), (None, None))
        if state.get("state") in ("closed", "moved", "pull") or provider is None or provider.tracker != ref[0]:
            continue  # settled, or no checkout of its repository is `file`
        due.append((row, ref, state, path, provider))
    for row, ref, state, path, provider in _drawn(due):
        name = f"{row['external_id']} (sd:{row['id']})"
        try:
            path = _step("the read of the item's checkout", _governing, connection, row, ref[1], provider, path)
            if not _step("the read of the policy", _on, connection, path):
                continue  # its checkout is not `file` now: the policy is read again before each item
            left = _close_one(connection, row, ref, provider, path, state, result, check)
        except ForgeError as error:
            result.problems.append(f"{name}: {error}")
        except (SdDbError, sqlite3.Error) as error:
            result.problems.append(f"{name}: its close state was not written: {error}")
        else:
            (result.skipped if left else result.closed).append(f"{name}: {left}" if left else name)


def _step(step: str, call, *args):
    """`call(*args)`, its failure named after the step that made it: a failed search is no failed post, and a failed
    database read is no failed write (sd:15828)."""
    try:
        return call(*args)
    except (SdDbError, sqlite3.Error) as error:
        raise ForgeError(f"{step} failed, the issue is not recorded closed: {error}") from error


def run(connection: sqlite3.Connection, *, runner=None, check=None, providers: dict | None = None,
        limit: int = INTAKE_LIMIT, max_requests: int = MAX_REQUESTS, max_seconds: float = MAX_SECONDS) -> Looped:
    """One pass of the loop under the shadow-sync lock: intake, the assigns of `sd.ticket_guard` and close-back.
    Raises `SyncBusy` when it is held.

    `check(slug, text)` is the public-safety check of each comment (`comment_text`); the pack's verb passes the
    dashboard's `issue_filing` rules and the leak guard's scan. `runner` is the test seam of the default providers,
    `providers` replaces them. `max_requests` and `max_seconds` bound the pass's own forge calls, as they bound each
    tracker's sync (sd:15827); a pass that spends them finishes the issue it is on, the first one at least, and reads no other.
    """
    budget = _SearchBudget(max_requests, time.monotonic() + max_seconds)
    made = {kind: each(runner, budget=budget) for kind, each in PROVIDERS.items()} if providers is None else providers
    result = Looped()
    with sync_lock(connection):
        served = file_repos(connection, made, result.skipped)
        for step, work in _drawn([("intake", lambda: _intake(connection, served, result, limit)),
                                  ("the assigns", lambda: _assign_taken(connection, served, result)),
                                  ("close-back", lambda: _close_back(connection, served, result, check))]) if served else ():
            try:
                work()
            except (SdDbError, sqlite3.Error, OSError, ValueError, OverBudget) as error:
                # Raised, it would read as a pass that never ran, over the items it filed (sd:15832).
                result.problems.append(f"{step} stopped: {error}")
    return result


__all__ = ["FILE", "NEUTRAL", "PROVIDERS", "ForgeError", "GitHub", "Looped", "comment_text", "file_repos", "own_reason", "parse_ref", "run"]
