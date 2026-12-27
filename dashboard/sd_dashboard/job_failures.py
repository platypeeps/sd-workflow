"""Why a scheduled job failed, by rule, and Jev's shadow opinion (sd:1166, sd:2095).

**Rules first.** `classify` places one failed job on four levels, from
`transient` (the next scheduled run will likely pass) to `needs a person`.
It reads launchd's record -- the signal, else the exit code -- and then the
last run's section of `<cron_root>/logs/<job>.log` for a few known
signatures. The first rule that matches wins; no rule matching is `unclear`.
The answer names the rule, never the log text that matched it.

**Nothing acts on it.** The class is a label on the Now row and the
Operations card. It does not retry, disable, reorder or change a
notification; the retry stays the operator's.

**Jev is a shadow, second.** `shadow` asks `jev score` the same question on
the same four levels and passes the rule's answer as `--shadow`, so `jev`
prints the rule's answer back whatever it judged, and records both as one
pair in the judgment ledger. What Jev sees is the job name, its state, the
outcome and the rule's class and reason: no log line leaves the machine.
The call runs in a background thread, once per failed run per server, so a
page load never waits on it. `jev enabled JEV_JOB_TRIAGE --record` gates it:
switched off, unkeyed or absent, nothing is asked and the page is the same.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

__all__ = ["LEVELS", "classify", "login", "shadow"]

#: Jev's levels and the rule's, in order: the score is the index.
LEVELS = ("transient", "probably transient", "unclear", "needs a person")

#: The caller's deadline on one `jev` call, in seconds (sd:3530). Past `jev`'s own bound (30 s an attempt, three
#: retries with backoff), so it ends only a call that hangs; a call ended here writes no ledger row.
JEV_DEADLINE = 180

#: Who this is in the judgment ledger, and which decision.
JEV_CALLER = "local-project-dashboard"
JEV_STAGE = "JEV_JOB_TRIAGE"

QUESTION = ("A scheduled job on a workstation failed. The state holds its name, the outcome "
            "launchd recorded, and the class a fixed rule gave it. Will the next scheduled "
            "run likely pass on its own, or does a person need to look?")

#: A process that crashed rather than being stopped.
CRASH_SIGNALS = {int(signal.SIGILL), int(signal.SIGABRT), int(signal.SIGFPE),
                 int(signal.SIGBUS), int(signal.SIGSEGV)}

#: Exit codes that say what happened on their own.
EXIT_RULES = {
    124: (1, "timed out (exit 124)"),
    126: (3, "command not executable (exit 126)"),
    127: (3, "command not found (exit 127)"),
    77: (3, "permission refused (exit 77)"),
    78: (3, "configuration error (exit 78)"),
}

#: Log signatures, a person's first: a run that met both needs a look. The fourth field names an expired login's
#: Health Credentials probe family, the row whose Sign in fixes it (sd:6964); `login` reads it. The login rows sit
#: before the generic authentication rule, so a login's run names the login. Each pattern is a line a tool printed:
#: claude's, workspace-mcp's and botocore's from job logs, and the one sdm's own binary holds for a signed-out user.
LOG_RULES = [(score, why, re.compile(pattern, re.IGNORECASE), family) for score, why, pattern, family in (
    (3, "disk full", r"no space left on device", None),
    (3, "an expired Claude login", r"not logged in · please run /login|oauth refresh token is no longer valid"
                                   r"|oauth session expired and could not be refreshed", "claude"),
    (3, "an expired Google login", r"google authentication needed"
                                   r"|workspace[-_]mcp\b[^\n]{0,40}\b(?:auth|oauth)\b[^\n]{0,20}\bexpired", "google"),
    (3, "an expired AWS login", r"please reauthenticate using 'aws login'|token has expired and refresh failed"
                                r"|createoauth2token operation: the refresh token has expired", "aws"),
    (3, "an expired StrongDM login", r"listener did not load its internal state yet or the user is not logged in", "sdm"),
    (3, "an authentication failure", r"unauthori[sz]ed|authentication (?:failed|required)|invalid (?:x-)?api[ -]key"
                                      r"|token (?:has )?expired|expired token|please run /login|bad credentials"
                                      r"|(?:HTTP|status)\D{0,12}\b40[13]\b", None),
    (3, "a missing command", r"command not found", None),
    (3, "permission denied", r"permission denied|operation not permitted", None),
    (0, "a DNS failure", r"could not resolve host|temporary failure in name resolution|name or service not known"
                         r"|nodename nor servname", None),
    (0, "a network failure", r"connection (?:refused|reset|timed out)|network is unreachable|operation timed out",
     None),
    (0, "an upstream service failure", r"too many requests|rate.?limit|overloaded|service unavailable|bad gateway"
                                       r"|gateway time-?out|(?:HTTP|status)\D{0,12}\b(?:429|5\d\d)\b", None),
)]

#: The account a login line names: the Google address workspace-mcp quotes, or the profile an aws login line passes.
#: A profile is the probe id's own spelling (sd:7153): its case kept, the whole quoted name, or an unquoted one up to
#: a blank, quote or backtick, less a sentence's closing punctuation.
ACCOUNTS = {"google": re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
            "aws": re.compile(r"\baws (?:sso )?login\b[^\n]*?--profile[ =]"
                              r"(?:'([^'\n]+)'|\"([^\"\n]+)\"|([^\s'\"`]+?)(?=[.,;:)]*(?:[\s'\"`]|$)))")}
#: Health's text filter for a family's rows when the output names no account: each row's kind holds it.
FAMILY_NAMES = {"google": "Google login", "aws": "AWS profile"}

#: How much of the log's end is read; a run's own section is far shorter.
TAIL_BYTES = 64 * 1024


def last_run(log: Path | None, name: str) -> str:
    """The log's text from this job's last `starting` line, or "" when unreadable."""
    if log is None:
        return ""
    try:
        with log.open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - TAIL_BYTES))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    starts = [match.start() for match in
              re.finditer(rf"^\[{re.escape(name)}\] \S+ starting", text, re.MULTILINE)]
    return text[starts[-1]:] if starts else text


def classify(job: dict, log: Path | None) -> dict:
    """`{"score", "class", "why"}` for one failed job; the first rule that matches wins."""
    killed, code = job.get("last_signal"), job.get("last_exit")
    found = None
    if killed is not None:
        found = ((3, f"crashed with signal {killed}") if killed in CRASH_SIGNALS
                 else (1, f"stopped by signal {killed}"))
    elif code in EXIT_RULES:
        found = EXIT_RULES[code]
    else:
        text = last_run(log, job["name"])
        found = next(((score, f"{why} in the last run's log") for score, why, pattern, _family in LOG_RULES
                      if pattern.search(text)), None)
    score, why = found or (2, "no rule matched" + (f" exit {code}" if code is not None else ""))
    return {"score": score, "class": LEVELS[score], "why": why}


def login(text: str) -> dict | None:
    """The expired login a job's output shows, as Health's Credentials row that signs it in again, or None (sd:6964).

    The first `LOG_RULES` row that matches decides, so a run that failed on disk or on its own login first names that.
    The row is `cred:<probe id>`, the id `sd_db.credentials` gives: `cred:claude` and `cred:sdm` are one row each; a
    Google row needs the account and an AWS row the profile, read from a line the rule matched. With none, `row` is
    None and `href` filters Credentials to the family's rows. `why` names the rule, never the log text.
    """
    for _score, why, pattern, family in LOG_RULES:
        found = list(pattern.finditer(text or ""))
        if not found:
            continue
        if family is None:
            return None
        account = None
        if family in ACCOUNTS:
            for match in found:
                # The account after the match on its line first, then anywhere on that line.
                start, end = text.rfind("\n", 0, match.start()) + 1, text.find("\n", match.end())
                line = text[start:end if end >= 0 else len(text)]
                named = ACCOUNTS[family].search(line, match.start() - start) or ACCOUNTS[family].search(line)
                if named:
                    # An address is one account in any case; a profile is case-sensitive in `~/.aws/config`.
                    account = next(filter(None, named.groups())) if named.groups() else named.group(0).lower()
                    break
        row = f"cred:{family}" if family not in ACCOUNTS else f"cred:{family}:{account}" if account else None
        query = {"area": "cred", **({"row": row} if row else {"q": FAMILY_NAMES[family]})}
        return {"family": family, "account": account, "row": row, "why": why, "href": f"/jobs?{urlencode(query)}#view=jobs"}
    return None


_asked: set[tuple] = set()
_lock = threading.Lock()


def _run(row: dict) -> tuple:
    """The memo key: the row's outcome and launchd's run, which is a list."""
    return row["id"], json.dumps(row.get("run"))


def subject(row: dict) -> str:
    """The ledger's name for one row's triage: `job-triage:<16 hex>` (sd:2953).

    No job name leaves in it. The key is the first 16 hex of the sha256 of
    the row's id, `job:<name>:<exit code or signalN>`, followed by a newline;
    an outcome -- did the next run pass -- recomputes it from the same id as
    `printf '%s\\n' ID | shasum -a 256 | cut -c1-16`.
    """
    key = f"{row['id']}\n".encode()
    return f"job-triage:{hashlib.sha256(key).hexdigest()[:16]}"


def _ask(jev: list[str], rows: list[dict]) -> None:
    """The gate once, then one shadow `score` per row; every failure is swallowed.

    One pass is one run: its calls share a `JEV_RUN` of
    `job-triage-<UTC yyyymmddThhmmss>-<4 hex>` (sd:2953). It is made here and
    never inherited, because the server outlives every pass it makes.
    """
    run = f"job-triage-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
    env = {**os.environ, "JEV_RUN": run}
    try:
        gate = subprocess.run(jev + ["enabled", JEV_STAGE, "--record",
                                     "--caller", JEV_CALLER, "--stage", JEV_STAGE],
                              capture_output=True, text=True, env=env, timeout=JEV_DEADLINE)
        if gate.returncode != 0:
            return
        for row in rows:
            state = {"job": row["job"], "state": "failed", "outcome": row["what"],
                     "rule_class": row["triage"]["class"], "rule_reason": row["triage"]["why"]}
            # `jev` bounds its own request (JEV_TIMEOUT) and writes its rows only if it is left to
            # finish; JEV_DEADLINE ends one that hangs, so the thread does not wait for the server's life.
            subprocess.run(jev + ["score", QUESTION, "--levels", ",".join(LEVELS),
                                  "--state", "-", "--state-format", "json",
                                  "--shadow", str(row["triage"]["score"]),
                                  "--caller", JEV_CALLER, "--stage", JEV_STAGE,
                                  "--subject", subject(row)],
                           input=json.dumps(state), capture_output=True, text=True, env=env,
                           timeout=JEV_DEADLINE)
    except (OSError, subprocess.SubprocessError):
        pass  # A shadow may never fail the page.


def shadow(rows: list[dict], jev: list[str] | None) -> threading.Thread | None:
    """Ask Jev, in the background, about each failed-job row not asked before.

    `jev` is the command, or None for no Jev at all: the default everywhere
    but the server's `main`, so no test reaches the real one. Returns the
    thread, for a test to join, or None when there was nothing to ask.
    """
    if not jev:
        return None
    with _lock:
        # Keyed on the run, not the row id: the id names the outcome, and a
        # later run that fails the same way is a new question (sd:2904).
        fresh = [row for row in rows if "triage" in row and _run(row) not in _asked]
        _asked.update(_run(row) for row in fresh)
    if not fresh:
        return None
    worker = threading.Thread(target=_ask, args=(jev, fresh), daemon=True)
    worker.start()
    return worker
