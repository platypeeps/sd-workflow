"""HOA's Phone line view (sd:9763): the Twilio line's rosters, this week's ring order, edit, redeploy and recent calls.

The line's setup is the hoa checkout's `board/phone-line/README.md`. Its one config is the env file `ENV`
(`~/.config/hoa/twilio.env`, mode 600, never in git): `<GROUP>_ROSTER` lines of E.164 numbers, the Twilio API key that
`deploy.py` signs in with, and the service's other variables. A hand-kept file may hold bare US numbers: the view
shows them as stored, and a save writes each as E.164 (sd:11131). This module never copies the key, and the page never sees
it nor any variable but the rosters.

- **Names.** A roster holds numbers only, since `phone-line.js` dials each entry. A member's name is a comment line in
  the same file, `# name <number> <name>`: `deploy.py` skips comments, so a name never reaches Twilio, and no second
  file holds the numbers.
- **Ring order.** `phone-line.js`'s rotation, read here: weeks since the epoch roll over Monday 00:00 UTC, and the
  roster turns by one each week (`week`, `rotate`).
- **Edit**, `POST /api/hoa/phone/roster {"group", "members", "revision"}`: one roster's numbers and names, written
  at once (a temporary file renamed over the env file, mode 600). `revision` is the file's digest the page read; a file
  that changed since is refused as stale (409), nothing written. A save, a plan and a redeploy each hold `LOCK` from
  their revision check to their write or run, so none lands inside another (409 `BUSY`). An edit changes nothing live until a redeploy.
- **Redeploy** is two steps, as live calls read Twilio's variables at once. `POST /api/hoa/phone/plan {}` runs
  `deploy.py --dry-run`, which lists the variable changes by key name. `POST /api/hoa/phone/redeploy {"revision",
  "confirm": true}` then runs `deploy.py`, only while the file is still at the revision the plan was shown at; one
  redeploy runs at a time (`LOCK`, a 409 otherwise). A run past `DEPLOY_SECONDS` answers 504: it may have landed.
  The plan's revision is recorded on the server (`_planned`): Redeploy refuses (409) any other revision, such as the
  roster read's, a save voids the plan, and each plan takes one Redeploy (lane review at a9f4b4338).
- **Calls**, `GET /api/hoa/phone/calls`: Twilio's newest `CALL_ROWS` call records, read with the env file's key,
  bounded by `CALL_SECONDS`. A reply that does not have the expected shape is not read, never a partial list.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sd_db import workflow

__all__ = ["CALL_ROWS", "CALL_SECONDS", "DEPLOY", "DEPLOY_SECONDS", "ENV", "GROUPS", "PLAN_SECONDS", "calls", "document",
           "e164", "parse", "plan", "redeploy", "rotate", "week", "write_roster"]

ENV = Path("~/.config/hoa/twilio.env").expanduser()
#: The hoa checkout's deploy script, run from the checkout.
DEPLOY = "board/phone-line/deploy.py"
#: Each roster's key prefix, the page's label, and whether it rings at any hour (`phone-line.js` GROUPS).
GROUPS = (("LEAK", "Water leak", True), ("BOARD", "Board", False), ("ARC", "Architectural review", False))
CREDENTIALS = ("TWILIO_ACCOUNT_SID", "TWILIO_API_KEY", "TWILIO_API_SECRET")
NUMBER = re.compile(r"\+[1-9][0-9]{6,14}")
#: A US number as people type it: ten digits, or eleven with the leading 1, with spaces, dashes, dots or parentheses.
US_NUMBER = re.compile(r"[0-9 ().-]+")
#: A name line's number is E.164 or bare digits: a hand-kept file holds bare US numbers (sd:11131).
NAME_LINE = re.compile(r"#\s*name\s+(\+?[0-9]+)\s+(.+)")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MAX_NAME = 60
MAX_MEMBERS = 20
#: Twilio's Variable value limit (`deploy.py` MAX_VALUE_BYTES).
MAX_VALUE_BYTES = 450
PLAN_SECONDS = 60
DEPLOY_SECONDS = 600
CALL_SECONDS = 10
CALL_ROWS = 20
LOCK = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "system" / "hoa-phone" / "lock"
CALL_FIELDS = ("start_time", "direction", "from", "to", "status", "duration")
#: Fields every call record fills: a record without them would show as a blank row (sd:11083).
CALL_NEEDS = ("direction", "from", "to", "status")


def week(now: datetime) -> int:
    """`phone-line.js` weekNumber: weeks since the epoch, rolling over Monday 00:00 UTC (the epoch was a Thursday)."""
    return int((now.timestamp() / 86400 + 3) // 7)


def rotate(roster: list, number: int) -> list:
    """`phone-line.js` rotate: the roster turned by one each week."""
    if not roster:
        return roster
    k = number % len(roster)
    return roster[k:] + roster[:k]


def parse(text: str) -> tuple[dict, dict]:
    """The env file as `deploy.py` reads it, `{key: value}`, and the name lines, `{number: name}`."""
    values, names = {}, {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            if found := NAME_LINE.fullmatch(line):
                names[found.group(1)] = found.group(2).strip()
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"line {n} of the env file is not KEY=VALUE")
        values[key.strip()] = value.strip()
    return values, names


def e164(number: str) -> str | None:
    """`number` as E.164, or None: an E.164 number as it is, a US number as +1 and its ten digits (sd:11131)."""
    if NUMBER.fullmatch(number):
        return number
    if not US_NUMBER.fullmatch(number):
        return None
    digits = re.sub(r"[^0-9]", "", number)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return f"+1{digits}" if len(digits) == 10 else None


def _same(number: str) -> str:
    """The form numbers are matched in: E.164 where `number` is one in either spelling, else as written."""
    return e164(number) or number


def _namer(names: dict):
    """A number's name: its own name line's, else the line of the same number written the other way (bare or +1)."""
    same = {}
    for number, name in names.items():
        same.setdefault(_same(number), name)
    return lambda number: names.get(number) or same.get(_same(number), "")


def _roster(values: dict, key: str) -> list[str]:
    return [part.strip() for part in values.get(f"{key}_ROSTER", "").split(",") if part.strip()]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _text(path: Path) -> str:
    """The env file for a write or a run: a file not there, or not text, refuses (400) with nothing written."""
    try:
        return _read(path)
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"{path} did not read: {error}") from None


def document(connection, *, now: datetime | None = None, path: Path | None = None) -> dict:
    """`GET /api/hoa/phone`: each group's members with names and this week's ring order; no other variable's value."""
    from .hoa_screen import checkout

    path = path or ENV
    now = now or datetime.now(timezone.utc)
    repo = checkout(connection)[1]
    out = {"state": "unknown", "env": str(path), "repo": str(repo or ""), "groups": [], "reason": ""}
    try:
        text = _read(path)
        values, names = parse(text)
    except FileNotFoundError:
        return {**out, "reason": f"{path} is not there: the line's setup (the hoa checkout's {DEPLOY.rsplit('/', 1)[0]}/README.md) writes it"}
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return {**out, "reason": f"{path} did not read: {error}"}
    turn = week(now)
    name = _namer(names)
    member = lambda number: {"number": number, "name": name(number)}  # noqa: E731
    # A roster line the file lacks is not "no one": `deploy.py` never deletes a variable only Twilio holds, so the
    # live line keeps ringing Twilio's roster for it; `order` is None, not known (sd:11083).
    groups = [{"key": key, "label": label, "always_open": always, "in_file": f"{key}_ROSTER" in values,
               "members": [member(x) for x in _roster(values, key)],
               "order": [member(x) for x in rotate(_roster(values, key), turn)] if f"{key}_ROSTER" in values else None}
              for key, label, always in GROUPS]
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return {**out, "state": "read", "revision": _digest(text), "groups": groups, "rows": groups, "week": turn,
            "next_turn": (monday.astimezone(timezone.utc) + timedelta(days=7)).isoformat(),
            "voicemail": all(values.get(k) for k in ("VOICEMAIL_EMAIL", "GMAIL_USER", "GMAIL_APP_PASSWORD")),
            "deploy": f"python3 {DEPLOY}"}


def _members(value) -> list[tuple[str, str]]:
    if not isinstance(value, list) or len(value) > MAX_MEMBERS:
        raise ValueError(f"Send members as a list of at most {MAX_MEMBERS} {{name, number}}.")
    out, seen = [], set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {"name", "number"} or not all(isinstance(row[k], str) for k in row):
            raise ValueError("Each member is {name, number}, both text.")
        typed, name = row["number"].strip(), " ".join(row["name"].split())
        number = e164(typed)
        if number is None:
            raise ValueError(f"{typed!r} is not an E.164 number, such as +13035550100, nor ten US digits.")
        if len(name) > MAX_NAME or CONTROL.search(row["name"].replace("\t", " ")):
            raise ValueError(f"{number}'s name is over {MAX_NAME} characters or not on one line.")
        if number in seen:
            raise ValueError(f"{number} is on the roster twice.")
        seen.add(number)
        out.append((number, name))
    if len(",".join(n for n, _ in out).encode()) > MAX_VALUE_BYTES:
        raise ValueError(f"The roster is over Twilio's {MAX_VALUE_BYTES}-byte variable limit.")
    return out


def _one_name_each(text: str, numbers) -> None:
    """Refuse (400) a save when one of `numbers` has two different names across its name lines, in either spelling.
    Keeping one would rename the other roster's member or lose a name (lead review of sd:11131 at d8fe73cfd), so
    the operator picks: nothing is written."""
    found: dict[str, list[str]] = {}
    for raw in text.splitlines():
        if (match := NAME_LINE.fullmatch(raw.strip())) and (number := _same(match.group(1))) in numbers:
            names = found.setdefault(number, [])
            if (name := match.group(2).strip()) not in names:
                names.append(name)
    for number, names in found.items():
        if len(names) > 1:
            raise ValueError(f"{number} has two names in twilio.env ({', '.join(names)}); keep one name line for "
                             "it and try again.")


def _rewritten(text: str, key: str, members: list[tuple[str, str]]) -> str:
    """`text` with `key`'s roster line set to `members`. Only the name lines of numbers this roster held or now holds
    change; every other line stays where it is. A sent name replaces the number's name; an empty one, or a member
    removed, drops it unless another roster still holds the number (review of build/sd-2373: a save erased names
    outside its roster). A number whose name lines disagree is refused, not merged (`_one_name_each`)."""
    values = parse(text)[0]
    roster, line = f"{key}_ROSTER", f"{key}_ROSTER={','.join(n for n, _ in members)}"
    # Numbers match in either spelling, bare or E.164 (lead review of sd:11131): a name line and a roster entry
    # are the same number when their E.164 forms are. `members` is E.164 already (`_members`).
    held = {n for k, _, _ in GROUPS if k != key for n in _roster(values, k)}
    others = {_same(n) for n in held}
    owned = dict.fromkeys([n for n, _ in members] + [_same(n) for n in _roster(values, key)])
    sent = {n: name for n, name in members if name}
    _one_name_each(text, owned)
    # A number another roster holds keeps its lines as they are unless a name was sent for it; every other owned
    # number's lines go, and a sent name is written once, E.164, over a line in that spelling. A line in another
    # spelling stays when another roster holds that exact spelling: that roster reads it first (`_namer`), so
    # dropping it would rename that roster's member (lane review of sd:11131 at ed914ac9d).
    rewritten = {n for n in owned if n in sent or n not in others}
    kept, placed = [], False
    for raw in text.splitlines():
        stripped = raw.strip()
        if ((found := NAME_LINE.fullmatch(stripped)) and _same(found.group(1)) in rewritten
                and (found.group(1) in sent or found.group(1) not in held)):
            continue
        if not stripped.startswith("#") and stripped.partition("=")[0].strip() == roster:
            if not placed:
                kept.append(line)
            placed = True
            continue
        kept.append(raw)
    if not placed:
        kept.append(line)
    kept += [f"# name {n} {sent[n]}" for n in owned if n in sent]
    return "\n".join(kept) + "\n"


def _replace(path: Path, text: str) -> None:
    """Write `text` over `path` at once: a mode-600 temporary file beside it, renamed over it."""
    path = path.resolve()  # a symlinked env file is written through, never replaced by a plain file
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _revision(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Send the revision the page read.")
    return value


#: Answered while another save, plan or redeploy holds `LOCK`.
BUSY = (409, {"error": "Another save, plan or redeploy of the phone line is running; wait for it, then read again."})


@contextlib.contextmanager
def _held(lock: Path):
    """True while this caller holds `lock`, False when another save, plan or redeploy does. Every step that checks
    the env file's revision and then writes it or runs `deploy.py` on it holds the lock across both, so no second
    writer lands between the check and the use (review of build/sd-2373)."""
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _planned(lock: Path) -> Path:
    """The file holding the revision the last good dry run was shown at, beside `lock`; read and written under it."""
    return lock.with_name("planned")


def _void(lock: Path) -> None:
    _planned(lock).unlink(missing_ok=True)


def write_roster(payload: dict, *, path: Path | None = None, lock: Path | None = None):
    """`POST /api/hoa/phone/roster`: the write as `action_route` returns one; a file changed since the read is a 409."""
    group = payload.get("group")
    if set(payload) != {"group", "members", "revision"} or group not in [key for key, _, _ in GROUPS]:
        raise ValueError("Send group (LEAK, BOARD or ARC), members and the revision read.")
    members, revision = _members(payload["members"]), _revision(payload["revision"])

    def write(connection):
        place = path or ENV
        with _held(lock or LOCK) as held:
            if not held:
                return BUSY
            text = _text(place)
            if _digest(text) != revision:
                raise workflow.StaleItem(f"{place} changed since the page read it; nothing written. Read it again.")
            after = _rewritten(text, group, members)
            _void(lock or LOCK)  # before the write: a cut between the two leaves no plan, never a stale one
            _replace(place, after)
        return {"group": group, "revision": _digest(after),
                "said": f"{group} roster saved; it rings no one new until the line is redeployed"}

    return write


def _deploy(connection, extra: list[str], seconds: float, place: Path) -> subprocess.CompletedProcess:
    from .hoa_screen import checkout

    repo = checkout(connection)[1]
    if repo is None or not (repo / DEPLOY).is_file():
        raise ValueError(f"No hoa checkout with {DEPLOY} is registered.")
    return subprocess.run([sys.executable, str(repo / DEPLOY), "--env", str(place), *extra], cwd=repo,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=seconds, check=False)


def _said(done: subprocess.CompletedProcess) -> str:
    return (done.stdout + done.stderr).strip()[-4000:]


def plan(payload: dict, *, path: Path | None = None, lock: Path | None = None):
    """`POST /api/hoa/phone/plan {}`: `deploy.py --dry-run`, the variable changes a redeploy would write, by key name."""
    if payload:
        raise ValueError("Plan takes no fields.")

    def run(connection):
        place = path or ENV
        with _held(lock or LOCK) as held:
            if not held:
                return BUSY
            revision = _digest(_text(place))
            _void(lock or LOCK)  # a failed dry run leaves no plan to redeploy
            try:
                done = _deploy(connection, ["--dry-run"], PLAN_SECONDS, place)
            except subprocess.TimeoutExpired:
                return 504, {"error": f"{DEPLOY} --dry-run ran past {PLAN_SECONDS} s; nothing was written"}
            if done.returncode != 0:
                return 502, {"error": f"{DEPLOY} --dry-run exited {done.returncode}: {_said(done)}"}
            _planned(lock or LOCK).write_text(revision, encoding="utf-8")
        return {"revision": revision, "output": _said(done)}

    return run


def redeploy(payload: dict, *, path: Path | None = None, lock: Path | None = None):
    """`POST /api/hoa/phone/redeploy {"revision", "confirm": true}`: `deploy.py`, at the revision its plan was shown at."""
    if set(payload) != {"revision", "confirm"} or payload.get("confirm") is not True:
        raise ValueError("Redeploy needs confirm true and the revision its plan was shown at; run Plan first.")
    revision = _revision(payload["revision"])

    def run(connection):
        place = path or ENV
        with _held(lock or LOCK) as held:
            if not held:
                return BUSY
            if _digest(_text(place)) != revision:
                raise workflow.StaleItem(f"{place} changed since the plan was shown; nothing deployed. Plan again.")
            try:
                planned = _planned(lock or LOCK).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):  # none, or unreadable: no plan
                planned = ""
            if planned != revision:
                raise workflow.StaleItem("No plan was shown at this revision; nothing deployed. Run Plan redeploy first.")
            _void(lock or LOCK)  # one Redeploy per plan: a retry after an unclear answer plans again
            try:
                done = _deploy(connection, [], DEPLOY_SECONDS, place)
            except subprocess.TimeoutExpired:
                return 504, {"error": f"{DEPLOY} ran past {DEPLOY_SECONDS} s; it may have deployed. Read Twilio's "
                                      "build list before redeploying."}
        if done.returncode != 0:
            return 502, {"error": f"{DEPLOY} exited {done.returncode}: {_said(done)}"}
        return {"output": _said(done), "said": "Phone line redeployed"}

    return run


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies the Authorization header onto a redirect's request: refuse every redirect instead (an HTTPError)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(url: str, key: str, secret: str) -> bytes:
    token = base64.b64encode(f"{key}:{secret}".encode()).decode()
    request = urllib.request.Request(url, headers={"Authorization": f"Basic {token}", "Accept": "application/json"})
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=CALL_SECONDS) as reply:  # noqa: S310 - fixed URL
        return reply.read(2_000_000)


def _call(row) -> dict:
    if not isinstance(row, dict) or not all(isinstance(row.get(k), (str, type(None))) for k in CALL_FIELDS):
        raise ValueError("a call record has fields that are not text")
    if not all(row.get(k) for k in CALL_NEEDS):
        raise ValueError(f"a call record lacks one of {', '.join(CALL_NEEDS)}")
    return {k: row.get(k) or "" for k in CALL_FIELDS}


def calls(read=None, *, path: Path | None = None) -> dict:
    """`GET /api/hoa/phone/calls`: Twilio's newest calls, each number named where a roster's name line names it."""
    place = path or ENV
    try:
        values, names = parse(_read(place))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return {"state": "unknown", "rows": [], "reason": f"{place} did not read: {error}"}
    sid, key, secret = (values.get(name, "") for name in CREDENTIALS)
    if not (re.fullmatch(r"AC[0-9a-f]{32}", sid) and key and secret):
        return {"state": "unknown", "rows": [], "reason": f"{place} holds no Twilio account and key"}
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json?" + urllib.parse.urlencode({"PageSize": CALL_ROWS})
    try:
        reply = json.loads(_fetch(url, key, secret))
        if not isinstance(reply, dict) or not isinstance(reply.get("calls"), list):
            raise ValueError("the reply has no calls list")
        rows = [_call(row) for row in reply["calls"][:CALL_ROWS]]
    except urllib.error.HTTPError as error:
        return {"state": "unknown", "rows": [], "reason": f"Twilio answered HTTP {error.code}"}
    except (OSError, ValueError, http.client.HTTPException) as error:  # HTTPException: a reply cut short (sd:11083)
        return {"state": "unknown", "rows": [], "reason": f"Twilio's call list did not read: {error}"}
    name = _namer(names)
    for row in rows:
        row["from_name"], row["to_name"] = name(row["from"]), name(row["to"])
    return {"state": "read", "rows": rows, "reason": ""}
