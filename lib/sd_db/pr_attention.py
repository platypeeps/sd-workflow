"""Open pull requests that need the operator, as one report alert per pull and state (sd:6712).

After a GitHub shadow sync, three unwindowed searches read every open pull the
operator authored, every one with a review requested of them by name
(`user-review-requested`, so a team request is not theirs), and every other
one that @mentions them (sd:8142). Each pull's attention states:

| state             | whose pull | read from                                  |
| ----------------- | ---------- | ------------------------------------------ |
| review requested  | another's  | the `user-review-requested:@me` search     |
| mentioned         | another's  | `mentions:@me`, not asked, not reviewed    |
| waiting on review | yours      | no review 24 h in, and a review can block  |
| changes requested | yours      | `reviewDecision` CHANGES_REQUESTED         |
| checks failing    | yours      | red rollup unless every red is optional    |
| merge conflict    | yours      | `mergeable` CONFLICTING                    |
| ready to merge    | yours      | approved, mergeable, checks green or none  |

Only a required check blocks the merge, so a red optional one (a Snyk scan)
is no alert (sd:7862). The search cannot say which checks are required:
`isRequired` takes the pull's number, and `mergeStateStatus` reads BLOCKED
for a missing review too. So a pull whose whole rollup is red costs one
batched `CHECKS` query, all such pulls in one call, which reads its head's
required checks; a pull with no red rollup costs none.

A red rollup is never ready to merge: `isRequired` covers only the checks
that reported, so green ones cannot prove a required check is not missing.
When the answer cannot say for one pull (more than 100 checks, a malformed
or missing entry, a failed call), that pull keeps the whole rollup's rule,
as before sd:7862, and the read stays complete: one pull's unread checks
must not stop every alert from clearing.

A state new since the last read files one `reporting.ingest` report, job
`JOB`, basis `<state> <url>`: the reports path the operator already triages,
no new store. The states read are kept under `SEEN_KEY`, so a state that
persists files once, even after the operator acknowledged its alert. A state
that cleared acknowledges its open alert. A read that failed or was cut files
what it read and clears nothing: absence from it is unknown.

| step            | state moved            | failure            | recovery                         |
| --------------- | ---------------------- | ------------------ | -------------------------------- |
| budget check    | none                   | the sync spent it  | named; read and clear nothing    |
| search          | none                   | gh fails or cut    | file what was read, clear none   |
| search shape    | none                   | malformed answer   | cut read: file valid, clear none |
| required checks | none                   | gh fails, partial  | that pull: whole rollup; complete|
| file one alert  | one report row         | ingest refuses     | left out of seen: next run files |
| clear one alert | one report to done     | acknowledge fails  | named; next run clears again     |
| record seen     | the `SEEN_KEY` row     | write fails        | next run files again; ingest folds |
| lane retry      | a new lane entry       | refused, timed out | named; a refusal is not asked again |
| record requeued | the `REQUEUED_KEY` row | write fails, crash | next run asks; the lane refuses it |
| draft approval  | one pending review     | gh fails           | named; not retried, operator reviews by hand |

An approved pull of the operator's whose lane merge refused for want of approval
(`approval_required`) is queued again with `sd-ship lane retry`, once per head
(`requeue_approved`, sd:11357): the lane runs prepare then merge, and the
merge reads the approvals again.

A Dependabot review request new to this read gets a drafted approval (sd:11358): when
every changed file is a lockfile, by exact name, and every `from X to Y` in the title
and body is a patch or minor bump (a 0.x minor counts as major), `draft_approval`
leaves a pending review on the head it read, with the one-line reason. It never
submits: the operator clicks Approve. Lockfiles alone mean the manifest's ranges,
unchanged, already admit the new versions. A drafting runs once per new state, as
the alert files once; GitHub also holds one pending review per person per pull.

The whole step is a side observation of the sync: `shadow_sync` catches its
failure and names it; the watermark never waits on it.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import reporting, workflow
from .database import transaction
from .writes import record_state, resolve_note

PACK = Path(__file__).resolve().parents[2]

JOB = "pr-attention"
SEEN_KEY = "pr-attention:seen"
#: The heads `requeue_approved` asked the lane to retry (sd:11357), and the merge refusal it retries.
REQUEUED_KEY = "pr-attention:requeued"
APPROVAL_REFUSED = "approval_required"
#: One page per search: more open pulls than this is a cut read.
PAGE = 100
QUERY = """query($q: String!, $n: Int!) { search(query: $q, type: ISSUE, first: $n) { issueCount nodes {
  ... on PullRequest { url number title author { login } repository { nameWithOwner } reviewDecision mergeable
    mergeStateStatus isDraft createdAt headRefName headRefOid
    reviews(first: 1) { totalCount }
    commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } } } } }"""
#: One red rollup's head contexts and which are required, per pull: aliased `p<i>` in one query.
CHECKS = """p{i}: repository(owner: {owner}, name: {name}) {{ pullRequest(number: {n}) {{ commits(last: 1) {{ nodes {{
  commit {{ statusCheckRollup {{ contexts(first: 100) {{ pageInfo {{ hasNextPage }} nodes {{
    ... on CheckRun {{ conclusion isRequired(pullRequestNumber: {n}) }}
    ... on StatusContext {{ state isRequired(pullRequestNumber: {n}) }} }} }} }} }} }} }} }} }}"""
#: A check run's conclusion or a status's state that fails the check.
RED = frozenset({"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"})
#: `requested` reads before `mentioned`, so a pull that asks the operator's review alerts once, as that (sd:8142).
SEARCHES = (("author", "is:pr is:open archived:false author:@me"),
            ("requested", "is:pr is:open archived:false user-review-requested:@me"),
            ("mentioned", "is:pr is:open archived:false mentions:@me -author:@me -reviewed-by:@me"))
LABELS = {"review_requested": "review requested of you", "changes_requested": "changes requested",
          "checks_failing": "checks failing", "conflict": "merge conflict", "ready": "approved, ready to merge",
          "mentioned": "you are mentioned", "waiting_on_reviewers": "waiting on reviewers, no review in 24 h"}
#: How long the operator's open pull may go without a review before it is an alert (sd:8142).
REVIEW_WAIT = timedelta(hours=24)


def _rollup(pull: dict) -> str | None:
    nodes = ((pull.get("commits") or {}).get("nodes") or [{}])
    return (((nodes[-1] or {}).get("commit") or {}).get("statusCheckRollup") or {}).get("state")


def states(pull: dict, why: str, optional_red: bool = False, now: datetime | None = None) -> list[str]:
    """The attention states of one search node, from `LABELS`.

    `optional_red`, from `_optional_red`: every red check on the head is optional, so the red rollup blocks nothing.
    `now` dates the review wait; without it no pull waits on reviewers.
    """
    if why == "requested":
        return ["review_requested"]
    if why == "mentioned":
        return ["mentioned"]
    rollup = _rollup(pull)
    decision, mergeable = pull.get("reviewDecision"), pull.get("mergeable")
    found = []
    if decision == "CHANGES_REQUESTED":
        found.append("changes_requested")
    if rollup in ("FAILURE", "ERROR") and not optional_red:
        found.append("checks_failing")
    if mergeable == "CONFLICTING":
        found.append("conflict")
    if decision == "APPROVED" and mergeable == "MERGEABLE" and rollup in ("SUCCESS", None):
        found.append("ready")
    # sd:15449: held with no review decision is a branch that needs no approval held by something else, as a required
    # status that never posted: it waits on no reviewer. GitHub says BEHIND over BLOCKED once the base moved on.
    unasked = decision is None and pull.get("mergeStateStatus") in ("BLOCKED", "BEHIND")
    if now is not None and pull.get("isDraft") is False and (pull.get("reviews") or {}).get("totalCount") == 0 \
            and not unasked and now - datetime.fromisoformat(pull["createdAt"].replace("Z", "+00:00")) >= REVIEW_WAIT:
        found.append("waiting_on_reviewers")
    return found


def _has(block, key, kind, *, null: bool = False) -> bool:
    """Whether `block` holds `key` as a `kind`; absent is never null, and null passes only where GitHub allows it."""
    return isinstance(block, dict) and key in block and (
        isinstance(block[key], kind) and type(block[key]) is not bool or null and block[key] is None)


def _well_formed(node) -> bool:
    """Whether a search node holds every field `QUERY` asks for, null only where GitHub's schema allows.

    A node short of a field is no evidence its state cleared: `read` names it and the read stays incomplete.
    The head commit must be there; its `statusCheckRollup` may be null, meaning no checks.
    """
    if not (_has(node, "url", str) and node["url"] and _has(node, "number", int) and _has(node, "title", str)
            and _has(node, "reviewDecision", str, null=True) and _has(node, "mergeable", str)
            and _has(node, "mergeStateStatus", str)
            and _has(node, "repository", dict) and _has(node["repository"], "nameWithOwner", str)
            and isinstance(node.get("isDraft"), bool) and _has(node, "createdAt", str) and _moment(node["createdAt"])
            and _has(node, "reviews", dict) and _has(node["reviews"], "totalCount", int)
            and _has(node, "commits", dict) and _has(node["commits"], "nodes", list) and node["commits"]["nodes"]):
        return False
    tip = node["commits"]["nodes"][-1]
    if not (_has(tip, "commit", dict) and _has(tip["commit"], "statusCheckRollup", dict, null=True)):
        return False
    rollup = tip["commit"]["statusCheckRollup"]
    return rollup is None or _has(rollup, "state", str)


def _moment(value: str) -> bool:
    """Whether `value` is an ISO instant with a zone, as GitHub's `createdAt` is."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _verdict(answer) -> bool | None:
    """Whether a required check on one pull's head is red; None when the answer does not say."""
    try:
        block = answer["pullRequest"]["commits"]["nodes"][-1]["commit"]["statusCheckRollup"]["contexts"]
        if block["pageInfo"]["hasNextPage"] is not False or not isinstance(block["nodes"], list):
            return None
        red = False
        for node in block["nodes"]:
            key = "conclusion" if "conclusion" in node else "state"
            if type(node.get("isRequired")) is not bool or key not in node or not (
                    node[key] is None or isinstance(node[key], str)):
                return None
            red = red or node["isRequired"] and node[key] in RED
    except (KeyError, IndexError, TypeError, AttributeError):
        return None
    return red


def _optional_red(pulls: list[dict], runner, timeout: float) -> set[str]:
    """The URLs of pulls, all with a red rollup, whose head has no red required check: one call for all.

    A pull the answer does not settle is left out, so it keeps the whole rollup's rule. gh exits non-zero
    when one alias errors and still prints the others' data, so that data is read whatever the exit code.
    """
    from .shadow_sync import _run

    if not pulls:
        return set()
    parts = []
    for i, pull in enumerate(pulls):
        owner, _, name = pull["repository"]["nameWithOwner"].partition("/")
        parts.append(CHECKS.format(i=i, owner=json.dumps(owner), name=json.dumps(name), n=int(pull["number"])))
    _code, out, _err = _run(["gh", "api", "graphql", "-f", "query=query { " + " ".join(parts) + " }"],
                            runner, timeout=timeout)
    try:
        data = json.loads(out)["data"]
    except (ValueError, KeyError, TypeError):
        return set()
    if not isinstance(data, dict):
        return set()
    return {pull["url"] for i, pull in enumerate(pulls) if _verdict(data.get(f"p{i}")) is False}


def read(runner=None, *, timeout: float = 60, now: datetime | None = None) -> tuple[dict[str, dict], bool, str]:
    """`({basis: pull}, complete, reason)`: every open pull's states, keyed `<state> <url>`. `now` dates review waits."""
    from .shadow_sync import _run

    now = now or datetime.now(timezone.utc)
    found: dict[str, dict] = {}
    problems = []
    for why, query in SEARCHES:
        code, out, err = _run(["gh", "api", "graphql", "-f", f"query={QUERY}", "-f", f"q={query}", "-F", f"n={PAGE}"],
                              runner, timeout=timeout)
        try:
            block = json.loads(out)["data"]["search"] if code == 0 else None
        except (ValueError, KeyError, TypeError):
            block = None
        if not isinstance(block, dict):
            problems.append(f"{why}: {(err or out).strip().splitlines()[0] if (err or out).strip() else f'gh exited {code}'}")
            continue
        count, listed = block.get("issueCount"), block.get("nodes")
        if type(count) is not int or not isinstance(listed, list):
            problems.append(f"{why}: malformed search, no issueCount or nodes list")
            continue
        nodes = [node for node in listed if _well_formed(node)]
        if len(nodes) < len(listed):
            problems.append(f"{why}: {len(listed) - len(nodes)} malformed pull(s)")
        elif count > len(nodes):
            problems.append(f"{why}: more than {PAGE} open pulls")
        optional = _optional_red([node for node in nodes if _rollup(node) in ("FAILURE", "ERROR")],
                                 runner, timeout) if why == "author" else set()
        for node in nodes:
            if why == "mentioned" and f"review_requested {node['url']}" in found:
                continue  # one alert per pull: the review request says it
            for state in states(node, why, node["url"] in optional, now):
                found[f"{state} {node['url']}"] = {"state": state, "url": node["url"], "number": node.get("number"),
                                                    "title": node.get("title") or "",
                                                    "author": (node.get("author") or {}).get("login") or "",
                                                    "rollup": _rollup(node),
                                                    "repo": (node.get("repository") or {}).get("nameWithOwner") or "",
                                                    **_head(node)}
    return found, not problems, "; ".join(problems)


def _head(node: dict) -> dict:
    """The pull's head branch and commit, when the node carries both as text; a node without them merges nothing."""
    branch, oid = node.get("headRefName"), node.get("headRefOid")
    return {"branch": branch, "head": oid} if isinstance(branch, str) and branch and isinstance(oid, str) and oid else {}


def _blocked_on_approval(connection: sqlite3.Connection, repo: str, branch: str) -> dict | None:
    """The newest lane entry on `branch` in `repo`'s lane, by the order the hub took it, when its merge refused
    `APPROVAL_REFUSED`; None for any other newest entry, or none. A row that is not a JSON object is no entry."""
    from .reads import LANE_KEYS

    prefix = f"{LANE_KEYS[0]}{repo.lower()}:"
    newest = None
    for row in connection.execute(
            "SELECT state.body, keys.first FROM state JOIN (SELECT key, MIN(id) AS first, MAX(id) AS last FROM state "
            "WHERE kind = 'checkpoint' AND key >= ? AND key < ? GROUP BY key) AS keys ON state.id = keys.last",
            (prefix, prefix[:-1] + ";")):
        try:
            entry = json.loads(row["body"])
        except (TypeError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("branch") == branch and (newest is None or row["first"] > newest[0]):
            newest = (row["first"], entry)
    if newest is None:
        return None
    entry = newest[1]
    if (entry.get("status"), entry.get("step"), entry.get("code")) != ("failed", "merge", APPROVAL_REFUSED):
        return None
    if type(entry.get("item")) is not int or not isinstance(entry.get("expected_head"), str):
        return None
    return entry


def _checkout(connection: sqlite3.Connection, repo: str) -> str | None:
    """The registered checkout whose origin is GitHub's `repo`, the first by path that exists on this machine."""
    from .repos import remote_identity

    want = f"github.com/{repo}".lower()
    for row in connection.execute("SELECT path, remote FROM repo ORDER BY path"):
        if remote_identity(row["remote"]) == want and Path(row["path"]).is_dir():
            return row["path"]
    return None


def requeue_approved(connection: sqlite3.Connection, found: dict[str, dict], runner=None, *, now: datetime,
                     timeout: float = 120) -> dict:
    """Queue again, once per head, the lane entry of each of the operator's ready pulls whose merge refused for want
    of approval (sd:11357): the lane's own `sd-ship lane retry`, which runs prepare then merge.

    `REQUEUED_KEY` keeps `<repo>#<number>@<head>` for each head asked. A retry that answered, done or refused, is
    recorded, so a refusal is not asked again every sync; one that timed out or did not start is not, so the next sync
    asks again. A crash after the retry and before the record asks again too: the lane then refuses it, as the newest
    entry is pending, not failed. Returns `{requeued, problems}`.
    """
    from .shadow_sync import _run

    asked = _seen(connection, REQUEUED_KEY)
    requeued, problems, done = [], [], set()
    for pull in sorted(found.values(), key=lambda each: each["url"]):
        if pull["state"] != "ready" or not pull.get("head"):
            continue
        mark = f"{pull['repo'].lower()}#{pull['number']}@{pull['head']}"
        if mark in asked:
            continue
        entry = _blocked_on_approval(connection, pull["repo"], pull["branch"])
        if entry is None:
            continue
        root = _checkout(connection, pull["repo"].lower())
        if root is None:
            problems.append(f"{pull['url']}: no checkout of {pull['repo']} is registered here; not queued again")
            continue
        code, out, err = _run([sys.executable, str(PACK / "bin" / "sd-ship"), "-C", root, "lane", "retry",
                               str(entry["item"]), "--expected-head", entry["expected_head"],
                               "--expected-branch", pull["branch"]], runner, timeout=timeout)
        said = ((err or out).strip().splitlines() or [f"exit {code}"])[-1][:300]
        if code == 0:
            requeued.append(f"sd:{entry['item']}")
        else:
            problems.append(f"{pull['url']}: lane retry of sd:{entry['item']} exited {code}: {said}")
        if code not in (124, 127):  # timed out or did not start: unknown, so ask again next sync
            done.add(mark)
    if done:
        record_state(connection, "heartbeat", key=REQUEUED_KEY, timestamp=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     body={"seen": sorted(asked | done)})
    return {"requeued": requeued, "problems": problems}


#: The pull authors whose review request may get a drafted approval: GraphQL drops REST's `[bot]` (sd:11358).
DEPENDABOT = frozenset({"dependabot", "dependabot[bot]"})
#: The lockfiles a drafted approval may touch, by exact base name: a manifest change is a source change.
LOCKFILES = frozenset({"uv.lock", "poetry.lock", "Pipfile.lock", "pdm.lock", "package-lock.json", "yarn.lock",
                       "pnpm-lock.yaml", "npm-shrinkwrap.json", "bun.lock", "Cargo.lock", "Gemfile.lock",
                       "composer.lock", "mix.lock", "Package.resolved"})
BUMP = re.compile(r"\bfrom `?v?([0-9][^\s`]*)`? to `?v?([0-9][^\s`]*)")
VERSION = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def _level(old: str, new: str) -> str | None:
    """`patch` or `minor` for a forward bump that keeps the API; None for a major, a 0.x minor, a downgrade or a
    version that is not numbered."""
    a, b = VERSION.match(old), VERSION.match(new)
    if not (a and b):
        return None
    x, y = [tuple(int(part or 0) for part in m.groups()) for m in (a, b)]
    if y <= x or x[0] != y[0] or x[0] == 0 and x[1] != y[1]:
        return None
    return "patch" if x[:2] == y[:2] else "minor"


def draft_approval(pull: dict, runner=None, *, timeout: float = 60) -> str:
    """Leave a pending approval on a Dependabot pull that bumps lockfiles alone by patch or minor (sd:11358).

    "" for another author's pull; else one report line, drafted or why not. Never submits: no `event` is sent.
    """
    from .shadow_sync import _run

    if pull.get("author") not in DEPENDABOT:
        return ""
    name, path = f"{pull['repo']}#{pull['number']}", f"repos/{pull['repo']}/pulls/{int(pull['number'])}"

    def skip(why: str) -> str:
        return f"{name}: approval not drafted: {why}"

    if pull.get("rollup") in ("FAILURE", "ERROR"):
        return skip("checks failing")
    code, out, err = _run(["gh", "api", path], runner, timeout=timeout)
    try:
        head = json.loads(out) if code == 0 else {}
        sha, text = head["head"]["sha"], f"{head['title']}\n{head.get('body') or ''}"
        if not (isinstance(sha, str) and sha and isinstance(text, str)):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        return skip(f"pull not read: {(err or out).strip()[:120] or f'gh exited {code}'}")
    code, out, err = _run(["gh", "api", f"{path}/files?per_page=100"], runner, timeout=timeout)
    try:
        files = [entry["filename"] for entry in json.loads(out)] if code == 0 else None
        if not files or len(files) >= 100 or not all(isinstance(file, str) for file in files):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        return skip(f"files not read: {(err or out).strip()[:120] or f'gh exited {code}'}")
    others = [file for file in files if file.rsplit("/", 1)[-1] not in LOCKFILES]
    if others:
        return skip(f"changes {others[0]}, not a lockfile")
    bumps = BUMP.findall(text)
    if not bumps:
        return skip("no from-to versions in its title or body")
    levels = [_level(old, new.rstrip(".,;)")) for old, new in bumps]
    if None in levels:
        return skip("a bump is major, a downgrade or not numbered")
    reason = f"lockfiles only, {' or '.join(sorted({level or '' for level in levels}, reverse=True))} bumps"
    code, out, err = _run(["gh", "api", "-X", "POST", f"{path}/reviews", "-f", f"commit_id={sha}",
                           "-f", f"body=Drafted approval: {reason}; the manifests' ranges admit them."],
                          runner, timeout=timeout)
    if code != 0:
        return skip(f"review not created: {(err or out).strip()[:120] or f'gh exited {code}'}")
    return f"{name}: approval drafted, {reason}"


def _open_alerts(connection: sqlite3.Connection, job: str = JOB) -> dict[str, int]:
    rows = connection.execute("SELECT id, fields FROM item WHERE kind = 'report' AND source = 'cron-report' "
                              "AND status != 'done' AND external_id > ? AND external_id < ?", (job + ":", job + ";"))
    return {json.loads(row["fields"])["report"]["attention_basis"]: row["id"] for row in rows}


def last_read(connection: sqlite3.Connection, key: str = SEEN_KEY) -> dict:
    """The newest read's record, `{seen, complete, unread}` as `alert` writes it; {} before the first."""
    row = connection.execute("SELECT body FROM state WHERE kind = 'heartbeat' AND key = ? ORDER BY id DESC LIMIT 1",
                             (key,)).fetchone()
    return json.loads(row["body"]) if row else {}


def _seen(connection: sqlite3.Connection, key: str = SEEN_KEY) -> set[str]:
    return set(last_read(connection, key).get("seen") or [])


def _clear(connection: sqlite3.Connection, item: int) -> bool:
    """Close the alert's own followup; acknowledge the alert only when no one else's followup stays open.

    A followup a person or a scheduled agent added is work they still owe: a pull whose state cleared does
    not finish it. The alert's own is the one `reporting` rules ingest's: session `INGEST_SESSION` and the text
    derived from the report's fields, since a scheduled agent writes under that session too.
    """
    with transaction(connection):
        state = workflow.item_state(connection, item)
        ingests = reporting._ingest_followup_for(state["item"]["fields"])
        followups = [note for note in state["notes"] if note["kind"] == "action" and not note["resolved_at"]]
        own = [note for note in followups if note["session"] == reporting.INGEST_SESSION and note["body"] == ingests]
        for note in own:
            resolve_note(connection, note["id"])
        if len(own) < len(followups):
            return False
        revision = workflow.item_state(connection, item)["revision"]
        reporting.acknowledge(connection, item, expected_revision=revision, who="shadow sync",
                              resolve_actions=False)
    return True


def alert(connection: sqlite3.Connection, found: dict[str, dict], complete: bool, *, now: datetime, job: str = JOB,
          seen_key: str = SEEN_KEY, labels: dict[str, str] = LABELS, unread=frozenset(), quiet=frozenset()) -> dict:
    """File a report per state new since the last read; acknowledge each open one that cleared (only on a complete read).

    `job`, `seen_key` and `labels` let `issue_attention` run the same flow (sd:8142). A state named in `unread` was
    not read, so its alerts stand as a cut read's do. A basis in `quiet` is recorded as seen and files nothing.
    """
    when = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    seen, filed, cleared, problems, unfiled = _seen(connection, seen_key), [], [], [], []
    held = {basis for basis in seen if basis.split(" ", 1)[0] in unread}
    for basis, pull in sorted(found.items()):
        if basis in seen or basis in quiet:
            continue
        label = labels[pull["state"]]
        name = pull.get("name") or f"{pull['repo']}#{pull['number']}"
        try:
            reporting.ingest(connection, job=job, run_id=f"{when}:{basis}"[:160], started=when, ended=when, exit_code=0,
                             text=f"{name} {pull['title']}: {label}\n{pull['url']}\n",
                             source_path="sd shadow sync", attention=True, attention_basis=basis,
                             grade=f"{name}: {label}")
            filed.append(basis)
        except (workflow.WorkflowError, sqlite3.Error) as error:
            problems.append(f"{basis}: {error}")
            unfiled.append(basis)
    if complete:
        for basis, item in _open_alerts(connection, job).items():
            if basis in found or basis.split(" ", 1)[0] in unread:
                continue
            try:
                if _clear(connection, item):
                    cleared.append(basis)
            except (workflow.WorkflowError, sqlite3.Error) as error:
                problems.append(f"{basis}: {error}")
    # A cut read keeps what it did not see: a pull it missed is not a pull whose state cleared.
    kept = (seen if not complete else held) | {basis for basis in found if basis in seen or basis in filed or basis in quiet}
    # `complete` and `unread` say what absence from `seen` proves: the Needs you sweep clears on it only then. A state
    # found whose report write failed stays out of `seen`, so the next run files it again; it was read all the same,
    # so this read is not complete for the sweep: its absence there is a failed write, not a clear (sd:9759 round 4).
    record_state(connection, "heartbeat", key=seen_key, timestamp=when,
                 body={"seen": sorted(kept), "complete": complete and not unfiled, "unread": sorted(unread)})
    return {"filed": filed, "cleared": cleared, "problems": problems}
