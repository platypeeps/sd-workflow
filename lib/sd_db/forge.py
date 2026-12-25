"""The forge issue loop (pack sd:15778): an issue a stranger files becomes one item, and closing the item closes it.

A forge is where a repository's issues live. One `Provider` per forge holds every call the loop makes; `PROVIDERS`
maps a remote's kind (`repos.parse_remote`) to its provider, and GitHub is the one entry. A second forge is one more
class here, one more `PROVIDERS` entry, and a remote kind `parse_remote` names: nothing below `PROVIDERS` names GitHub.

`run` is what `sd shadow sync` calls after its syncs. `shadow_sync.sync` still closes nothing: the collector reads,
this module writes, and only for a repository whose `policy.issues` is `file` at the moment of each write.

Listing is the collector's: `sd shadow sync` stores every open issue of a `file` repository in `shadow`, and
`repos.intake_issues` names the ones no item carries. The provider is asked for one issue's text, a comment, and a close.

    step          state moved                              a failure there                next run
    intake read   nothing                                  the issue is not read          reads it again
    intake file   the item, its outside-text note and      the transaction rolls back     files it; the unique ref
                  `fields.forge.intake`, one transaction                                  index refuses a second item
    close intent  `fields.forge.close` = commenting, with  nothing left the machine       posts under the same token
                  the comment's token
    comment       the forge's comment, marked with the     unknown: posted or not         looks for the token in the
                  token                                                                   issue's comments first
    commented     `close.state` = commented                the comment is there, unrecorded  finds the token, posts none
    close         the forge's issue state                  unknown: closed or not         closes again, which is the
                                                                                          same state
    closed        `close.state` = closed, and a note       the issue is closed, unrecorded  closes again, then records

A failed call is unknown, never a negative answer: nothing is recorded closed until the forge answered the close.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import subprocess
import unicodedata
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from urllib.parse import quote

from . import reads, repos, untrusted
from .database import transaction
from .errors import SdDbError
from .review import REF_SOURCE
from .shadow_sync import GH_TIMEOUT_SECONDS, parse_iso, sync_lock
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
#: The mark a comment carries, so a run that cannot tell whether its comment was posted can look for it.
MARK = "<!-- close-back: {token} -->"
#: How far before the recorded attempt the comment search starts: the two clocks differ.
SKEW = timedelta(minutes=10)
#: One page of comments; a full page without the mark is unknown, not absent.
COMMENTS_PAGE = 100

_SLUG = r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"
_REF = re.compile(rf"([a-z]+):({_SLUG})#([1-9][0-9]{{0,17}})")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
#: What `workflow.change_status` appends to a hand-written close reason: the machine's bookkeeping, not the reason.
_MACHINE_SUFFIX = re.compile(r"; (?:resolved open |kept open notes |waived: )")


class ForgeError(SdDbError):
    """A forge call that failed or answered what the loop cannot read: its result is unknown."""


def parse_ref(value) -> tuple[str, str, int] | None:
    """`(tracker, owner/name, number)` of an item ref such as `github:owner/name#12`; None for anything else."""
    found = _REF.fullmatch(value) if isinstance(value, str) else None
    if found is None or any(part in (".", "..") for part in found[2].split("/")):
        return None  # a dot segment would walk out of the repository's API path
    return found[1], found[2], int(found[3])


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
    Every method raises `ForgeError` for a call that failed or an answer that does not read.
    """

    kind = "github"
    tracker = "github"
    name = "GitHub"

    def __init__(self, runner=None, *, timeout: float = GH_TIMEOUT_SECONDS):
        self.runner, self.timeout = runner, timeout

    def _api(self, path: str, *, method: str = "GET", body: dict | None = None):
        argv = ["gh", "api", path] if method == "GET" else ["gh", "api", "--method", method, path, "--input", "-"]
        code, out, err = _run(argv, self.runner, stdin=None if body is None else json.dumps(body), timeout=self.timeout)
        if code != 0:
            said = [line for line in err.splitlines() if line.strip()]
            raise ForgeError(said[-1].strip()[:300] if said else f"gh exited {code}")
        try:
            return json.loads(out)
        except (ValueError, RecursionError):
            raise ForgeError("gh answered no JSON") from None

    def issue(self, slug: str, number: int) -> dict:
        """`{title, body, state, pull}` of one issue. A read that answers another number is unknown."""
        found = self._api(f"repos/{slug}/issues/{number}")
        if (not isinstance(found, dict) or type(found.get("number")) is not int or found["number"] != number
                or not isinstance(found.get("title"), str) or not isinstance(found.get("body"), (str, type(None)))
                or found.get("state") not in ("open", "closed")):
            raise ForgeError("the issue read is not the issue asked for")
        return {"title": found["title"], "body": found["body"] or "", "state": found["state"],
                "pull": "pull_request" in found}

    def comment(self, slug: str, number: int, body: str) -> None:
        if not isinstance(self._api(f"repos/{slug}/issues/{number}/comments", method="POST", body={"body": body}), dict):
            raise ForgeError("the comment's answer is not an object")

    def has_comment(self, slug: str, number: int, mark: str, since: str | None) -> bool:
        """Whether a comment written at or after `since` carries `mark`. A full page without it is unknown."""
        query = f"?per_page={COMMENTS_PAGE}" + (f"&since={quote(since, safe='')}" if since else "")
        found = self._api(f"repos/{slug}/issues/{number}/comments{query}")
        if not isinstance(found, list) or not all(isinstance(each, dict) for each in found):
            raise ForgeError("the comment list is not a list of objects")
        if any(isinstance(each.get("body"), str) and mark in each["body"] for each in found):
            return True
        if len(found) >= COMMENTS_PAGE:
            raise ForgeError(f"{COMMENTS_PAGE} or more comments since the attempt; the mark was not found in the first page")
        return False

    def close(self, slug: str, number: int, reason: str) -> None:
        found = self._api(f"repos/{slug}/issues/{number}", method="PATCH", body={"state": "closed", "state_reason": reason})
        if not isinstance(found, dict) or found.get("state") != "closed":
            raise ForgeError("the close's answer does not say closed")

    def issue_url(self, slug: str, number: int) -> str:
        return f"https://github.com/{slug}/issues/{number}"

    def commit_url(self, slug: str, commit: str) -> str:
        return f"https://github.com/{slug}/commit/{commit}"


#: Remote kind to provider. A kind with no entry has no forge the loop can write to, and its repository is skipped.
PROVIDERS = {GitHub.kind: GitHub}


@dataclass
class Looped:
    """What one run did, in the lines `sd shadow sync` prints. `ok` is false when a forge call or a write failed."""

    filed: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    #: Repositories set to `file` the loop cannot serve, each with its reason.
    skipped: list[str] = field(default_factory=list)
    #: What failed, each retried by the next run.
    problems: list[str] = field(default_factory=list)
    #: New issues past `INTAKE_LIMIT`, left for the next run.
    waiting: int = 0
    #: Comments whose text was replaced by `NEUTRAL`.
    neutral: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def report(self) -> list[str]:
        lines = [f"filed {len(self.filed)} item(s), closed {len(self.closed)} issue(s)"]
        if self.filed:
            lines.append(f"filed: {', '.join(self.filed)}")
        if self.closed:
            lines.append(f"closed: {', '.join(self.closed)}")
        if self.waiting:
            lines.append(f"{self.waiting} new issue(s) wait for the next run")
        if self.neutral:
            lines.append(f"neutral comment, the text did not pass the public-safety check: {', '.join(self.neutral)}")
        lines += [f"skipped: {line}" for line in self.skipped]
        lines += [f"not done, retried next run: {line}" for line in self.problems]
        return lines


def file_repos(connection: sqlite3.Connection, providers: dict, skipped: list[str]) -> dict[str, tuple[str, object]]:
    """Each `file` repository the loop serves: its lower-cased `owner/name` to `(path, provider)`.

    A `file` repository whose remote kind has no provider, or whose remote names no repository, goes to `skipped`
    with that reason; so does one whose policy does not read, since a policy that cannot be read grants no write.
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


def _line(text: str, limit: int) -> str:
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
    new = [(path, row) for path, rows in repos.intake_issues(connection).items() if path in paths for row in rows]
    result.waiting = max(0, len(new) - limit)
    for path, row in new[:limit]:
        provider, slug, number = paths[path], row["repo"], row["number"]
        ref = f"{provider.tracker}:{slug}#{number}"
        if parse_ref(ref) is None:
            result.problems.append(f"{row['url']}: its repository and number make no ref")
            continue
        try:
            issue = provider.issue(slug, number)
        except ForgeError as error:
            result.problems.append(f"{ref}: not read, so not filed: {error}")
            continue
        if issue["pull"] or issue["state"] != "open":
            continue  # a pull request is no issue, and a closed one is the collector's to settle
        body = issue["body"] if len(issue["body"]) <= BODY_MAX else issue["body"][:BODY_MAX] + "\n[cut: the issue is longer]"
        title = _line(issue["title"], TITLE_MAX) or f"{provider.name} issue {slug}#{number}"
        text = untrusted.wrap(f"{provider.name} issue {slug}#{number}", f"{issue['title']}\n\n{body}")
        try:
            with transaction(connection):
                # Under the write lock: another writer may have mapped the issue since `intake_issues` read.
                if connection.execute("SELECT 1 FROM item WHERE source = ? AND external_id = ? COLLATE NOCASE",
                                      (REF_SOURCE, ref)).fetchone():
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


def _outcome(row, notes: list) -> tuple[str, str]:
    """`(close reason for the forge, the item's own reason in words)` of a done item."""
    from .progress import completion_record

    receipt = completion_record(row)
    if receipt is not None and receipt.get("outcome") == "cancelled":
        return NOT_PLANNED, str(receipt.get("reason") or "")
    for note in reversed(notes):
        body = str(note["body"] or "")
        if note["kind"] == "status_change" and body.partition(" by ")[0].endswith(" -> done"):
            if reads.done_delivered_at(body):
                return COMPLETED, ""  # the links say it
            return COMPLETED, _MACHINE_SUFFIX.split(body.partition(": ")[2], maxsplit=1)[0]
    return COMPLETED, ""


def _links(connection: sqlite3.Connection, provider, slug: str, number: int, item: int, notes: list) -> list[str]:
    """The merged pull requests and delivery commits the item holds in the issue's own repository, as lines."""
    issue = provider.issue_url(slug, number).lower()
    merged = [entry for _key, _first, entry in reads.item_lane_entries(connection, item) if entry.get("status") == "merged"]
    branches = {entry["branch"] for entry in merged if isinstance(entry.get("branch"), str) and entry["branch"]}
    pulls = []
    for row in connection.execute(
            "SELECT url, branch, linked_issues FROM shadow WHERE tracker = ? AND kind = 'pull' AND merged_at IS NOT NULL "
            "AND repo = ? COLLATE NOCASE ORDER BY merged_at, id", (provider.tracker, slug)):
        try:
            linked = json.loads(row["linked_issues"]) if row["linked_issues"] else []
        except ValueError:
            linked = []
        if row["branch"] in branches or any(isinstance(url, str) and url.lower() == issue for url in linked):
            pulls.append(row["url"])
    commits = [commit for commit in dict.fromkeys(
        [*reads.deliveries(notes), *(entry.get("merge_commit") for entry in merged)])
        if isinstance(commit, str) and _SHA.fullmatch(commit)]
    return ([f"Pull request: {url}" for url in pulls[-LINKS_MAX:]]
            + [f"Commit: {provider.commit_url(slug, commit)}" for commit in commits[:LINKS_MAX]])


def comment_text(outcome: str, reason: str, links: list[str], check, slug: str) -> tuple[str, bool]:
    """`(text, neutral)`: the comment a close posts, and whether `NEUTRAL` replaced it.

    `check(slug, text)` names what makes a text unsafe to publish, empty for none. The whole comment is checked, then
    the comment without the item's reason, and what still fails, or raises, is `NEUTRAL`: a text is posted only as
    the check read it. No `check` is no proof, so it is `NEUTRAL` too.
    """
    if check is None:
        return NEUTRAL, True
    reason = _line(reason, 1000)
    head = [HEADLINE[outcome]]
    for parts in ([*head, f"Reason: {reason}", *links] if reason else None, [*head, *links]):
        if parts is None:
            continue
        text = "\n\n".join(parts)
        try:
            if not check(slug, text):
                return text, False
        except Exception:  # noqa: BLE001 - a check that fails proves nothing safe
            break
    return NEUTRAL, True


def _since(stamp) -> str | None:
    moment = parse_iso(stamp) if isinstance(stamp, str) else None
    return None if moment is None else (moment - SKEW).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _record(connection: sqlite3.Connection, item: int, close: dict, /, **change) -> None:
    """Write one step of an item's close into `fields.forge.close`, over the fields as they are stored now."""
    close.update(change)
    fresh = _fields(connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone())
    held = fresh.get("forge")
    fresh["forge"] = {**(held if isinstance(held, dict) else {}), "close": dict(close)}
    set_item_fields(connection, item, fields=fresh)


def _close_one(connection: sqlite3.Connection, row, ref: tuple[str, str, int], provider, path: str, state: dict,
               result: Looped, check) -> None:
    """One item's comment and close, from the step `state` names. Raises at the step that failed."""
    _tracker, slug, number = ref
    item = row["id"]
    notes = connection.execute("SELECT kind, body, session FROM note WHERE item = ? ORDER BY timestamp, id",
                               (item,)).fetchall()
    outcome, reason = _outcome(row, notes)
    if state.get("state") != "commented":
        token = state.get("token") if isinstance(state.get("token"), str) and state.get("token") else None
        # A token is an earlier attempt: its comment may be there, so look before posting a second one.
        if token is None or not provider.has_comment(slug, number, MARK.format(token=token), _since(state.get("at"))):
            links = _links(connection, provider, slug, number, item, notes) if row["repo"] == path else []
            text, neutral = comment_text(outcome, reason, links, check, slug)
            if token is None:
                token = secrets.token_hex(16)
                _record(connection, item, state, state="commenting", token=token, reason=outcome, at=now())
            provider.comment(slug, number, f"{text}\n\n{MARK.format(token=token)}")
            if neutral:
                result.neutral.append(row["external_id"])
        _record(connection, item, state, state="commented")
    said = state.get("reason") if state.get("reason") in HEADLINE else outcome
    provider.close(slug, number, said)
    with transaction(connection):
        _record(connection, item, state, state="closed", reason=said, closed_at=now())
        add_note(connection, item, "comment",
                 f"Closed {provider.name} issue {slug}#{number} as {'not planned' if said == NOT_PLANNED else 'completed'}: "
                 f"{provider.issue_url(slug, number)}", session=SESSION)


def _close_back(connection: sqlite3.Connection, served: dict, result: Looped, check) -> None:
    """Comment on and close the issue of each done item intake filed, resuming a close a run left part-way."""
    for row in connection.execute("SELECT * FROM item WHERE source = ? AND status = 'done' AND external_id IS NOT NULL "
                                  "AND fields LIKE '%\"forge\"%' ORDER BY id", (REF_SOURCE,)).fetchall():
        forge = _fields(row).get("forge")
        ref = parse_ref(row["external_id"])
        if not isinstance(forge, dict) or not forge.get("intake") or ref is None:
            continue
        held = forge.get("close")
        state: dict = dict(held) if isinstance(held, dict) else {}
        path, provider = served.get(ref[1].lower(), (None, None))
        if state.get("state") == "closed" or provider is None or provider.tracker != ref[0]:
            continue  # closed, or its repository is not `file` now: the policy gates each write when it is made
        name = f"{row['external_id']} (sd:{row['id']})"
        try:
            _close_one(connection, row, ref, provider, path, state, result, check)
        except ForgeError as error:
            result.problems.append(f"{name}: {_step(state)} failed, the issue is not recorded closed: {error}")
        except (SdDbError, sqlite3.Error) as error:
            result.problems.append(f"{name}: its close state was not written: {error}")
        else:
            result.closed.append(name)


def _step(state: dict) -> str:
    return "the close" if state.get("state") == "commented" else "the comment"


def run(connection: sqlite3.Connection, *, runner=None, check=None, providers: dict | None = None,
        limit: int = INTAKE_LIMIT) -> Looped:
    """One pass of the loop under the shadow-sync lock: intake, then close-back. Raises `SyncBusy` when it is held.

    `check(slug, text)` is the public-safety check of each comment (`comment_text`); the pack's verb passes the
    dashboard's `issue_filing` rules and the leak guard's scan. `runner` is the test seam of the default providers,
    `providers` replaces them.
    """
    made = {kind: each(runner) for kind, each in PROVIDERS.items()} if providers is None else providers
    result = Looped()
    with sync_lock(connection):
        served = file_repos(connection, made, result.skipped)
        if served:
            _intake(connection, served, result, limit)
            _close_back(connection, served, result, check)
    return result


__all__ = ["FILE", "NEUTRAL", "PROVIDERS", "ForgeError", "GitHub", "Looped", "comment_text", "file_repos", "parse_ref", "run"]
