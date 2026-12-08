"""Suggest labels (sd:12212): the `fallback` provider role suggests an option for one Scoring row; it never labels.

`/api/review/suggest` takes `{item, note}`, one open question the page has selected; the page bounds the batch and posts
its rows one at a time. `request` checks the body before the server opens a connection; `suggest` then

1. takes `ASKING` without waiting, so a second press while one runs answers 409 and is never a second charge;
2. reads the batch (`review.read`) and refuses a closed batch, a blind or sealed one (a suggestion shown before the label
   would bias the label the batch exists to collect) and a note that is not an open question in it;
3. asks the first enabled entry of the registry's `fallback` order through `sd_db.call`, the cost ledger's only road to a
   `url` entry, and the next entry when a call fails; each call is one row of the judgment ledger;
4. reads the answer defensively: a provider may ignore `response_format` (MiniMax-M3 does, sd:1827).

Before step 3 sends anything, each entry must pass the consent `sd-review` applies to a diff (`allowances`): the
machine's `sd.external_reviews` and the `reviewers` line of every repository the row's material comes from (`sources`),
through `sd_registry.resolve_consent` and `refuse_allowance`. A row's evidence is private review material; an entry
any of them does not allow is passed over unasked, and with none allowed nothing is sent. A row whose repository is
not known is never sent: the machine's policy alone does not cover private material.

It writes no label and no note: the operator's ruling of 2026-12-04 is "suggest, never answer". The prompt carries only
what the row shows: the question, its subject, its evidence lines and its options. No vendor is named here: the order is
`sd providers configure`'s. The key comes from the server's environment, else from `~/.config/shell/env.sh` by name on a
pipe: the dashboard under launchd has no key of its own.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import threading
import time

__all__ = ["MAX_BATCH", "NO_PROVIDER", "ROLE", "available", "request", "suggest"]

#: The registry role Suggest labels calls.
ROLE = "fallback"
#: The bar's reason when the role holds no enabled entry.
NO_PROVIDER = "no fallback provider enabled"
#: The most rows one press asks about; the page asks one row a post.
MAX_BATCH = 25
#: One field's characters in the prompt, so a long question or evidence line cannot fill the model's window.
FIELD_MAX = 2000
REASON_MAX = 300
#: Seconds one call may take, each entry of the order its own.
TIMEOUT = 120
ASKING = threading.Lock()
MAX_ID = 9223372036854775807
_VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
#: An option given as its number in words of ASCII digits; `str.isdigit` also passes "²", which `int` refuses.
_NUMBER = re.compile(r"[0-9]{1,6}")

PROMPT = ("You suggest a label for one review question. The operator labels it; your suggestion is advice they read "
          "first. Pick exactly one of the numbered options and give a reason of one short sentence. Answer with JSON "
          'alone, no prose and no fence: {"option": <the option\'s number>, "reason": "<one sentence>"}.')


def _id(value) -> bool:
    return type(value) is int and 1 <= value <= MAX_ID


def available(connection) -> dict:
    """`{provider}`, the entry a press asks first, or `{reason}` when none would answer; read with the page."""
    import sd_db
    from sd_db.registry import read as read_registry

    try:
        order = read_registry(connection=connection).order(ROLE)
    except sd_db.SdDbError as problem:
        return {"reason": f"the provider registry did not read: {problem}"}
    return {"provider": order[0].name} if order else {"reason": NO_PROVIDER}


def request(payload: dict):
    """The POST's checks, before the server opens a connection; the suggestion as `action_route` returns one."""
    if not isinstance(payload, dict) or set(payload) != {"item", "note"} or not _id(payload["item"]) \
            or not _id(payload["note"]):
        raise ValueError("Send the batch item and one open question note of it.")
    return lambda connection: suggest(connection, payload["item"], payload["note"])


def _cut(value) -> str:
    text = " ".join(str(value or "").split()) if value is not None else ""
    return text if len(text) <= FIELD_MAX else text[:FIELD_MAX - 1] + "…"


def _prompt(question: dict) -> str:
    # The row hides `Proposed label:` evidence and shows it as the recommendation; the model is not shown either.
    evidence = [_cut(line) for line in question.get("evidence") or [] if not str(line).startswith("Proposed label: ")]
    asked = {"question": _cut(question["text"]), "subject": _cut(question.get("subject")), "evidence": evidence,
             "options": {str(number): option for number, option in enumerate(question["options"], 1)}}
    return "\n\n".join([PROMPT, json.dumps(asked, ensure_ascii=False, indent=1)])


def allowances(registry, repo, environ=None) -> tuple[dict, str]:
    """`({name: Allowance}, '')` the effective external-review authorization grants for batch repository `repo`, or
    `({}, why)` when it grants none: the same reading `sd-review` makes, so Suggest sends a row only where a review
    could send the diff. `environ` names the machine config (`XDG_CONFIG_HOME`, `HOME`); the server's by default."""
    from pathlib import Path

    from . import pack_module

    try:
        lib, consent = pack_module("sd_lib"), pack_module("sd_registry")
    except ImportError as problem:
        return {}, f"the review consent could not be read: {problem}"
    if repo and not Path(repo).expanduser().is_dir():
        # An absent checkout has no readable `reviewers` line: refuse, never fall back to the machine's policy.
        return {}, f"the checkout {repo} is not on this host, so its reviewers line cannot be read"
    try:
        line = lib.local_block(Path(repo).expanduser()).get(lib.CONSENT_KEY) if repo else None
        return consent.resolve_consent(registry, line, lib.core_setting("external_reviews", environ))[0], ""
    except (consent.ConsentRefusal, lib.ConfigError, OSError) as problem:
        return {}, str(problem)


#: A work item a row names, as `sd:12` or `item:12`, in either case. Every one is read: a cap would drop the
#: reference that names the private repository (review, round 4).
_ITEM = re.compile(r"\b(?:sd|item):([0-9]+)", re.I)
#: Item ids one query reads, under SQLite's bound on variables.
ITEMS_A_READ = 500
#: The line `sd task edit --belongs-to` writes when an item's repository moves (`workflow.edit_item`): the note keeps
#: no old path, so a batch that moved after filing has a source no longer known.
_MOVED = re.compile(r"^Updated (?:[\w-]+, )*repo(?:, [\w-]+)* by ", re.M)
#: The priority sweep's evidence line naming the task's repository when the row was filed (`priority_sweep.sweep`).
_FILED_REPO = "Repo: "
#: An adversarial batch's title, naming the item whose body and notes the review read (`adversarial._file_done`).
_REVIEWED = re.compile(r"Adversarial review of (?:task|brief|piece) ([0-9]{1,19}): ")


def _names_path(text: str, path: str) -> bool:
    """`path` written whole in `text`: `<path>-old` or `/x<path>` names another checkout (review at 091e67f2b)."""
    return re.search(r"(?<![\w./~-])" + re.escape(path) + r"(?![\w.~-])", text) is not None


def item_repos(connection, items) -> dict | None:
    """`{id: repository}` for each item in `items`, or None when any of them ever moved repository.

    The one road an item id takes into a row's consent set (review of sd:12222, round 4): the batch, a priority row's
    task, the item an adversarial batch reviewed and every `sd:N` the row's words cite. `sd task edit --belongs-to`
    leaves a note that keeps no old path (`_MOVED`), so text written under the repository an item left has a source
    no longer known. An id past SQLite's integers names no item and is dropped.
    """
    wanted = sorted({item for item in items if type(item) is int and 1 <= item <= MAX_ID})
    found: dict = {}
    for start in range(0, len(wanted), ITEMS_A_READ):
        some = wanted[start:start + ITEMS_A_READ]
        marks = ", ".join("?" for _ in some)
        moves = connection.execute(f"SELECT body FROM note WHERE item IN ({marks}) AND kind = 'comment' "
                                   "AND body LIKE '%repo%'", some)
        if any(_MOVED.search(str(row[0] or "")) for row in moves):
            return None
        found.update((row[0], row[1]) for row in connection.execute(
            f"SELECT id, repo FROM item WHERE id IN ({marks})", some))
    return found


def sources(connection, found: dict, question: dict) -> list[str] | None:
    """Every repository whose `reviewers` line the row must pass, as paths; None when its source is not known, so the
    row is not sent on the machine's policy alone (review at 091e67f2b; class passes of build/sd-3023).

    Where the material is from is what its filer declared, never what the row's words mention: the batch's
    repository, the registered checkout its header's Source names (`name@commit`), and in the priority sweep's queue,
    which files with no repository, the work item its subject is (`sd:N`). With none of those the source is not
    known: a Kev label file, whose documents come from no repository the batch records, stays unsent whatever a
    document says. So does a Source that names a checkout no row registers, and an adversarial batch whose Source
    names none: its evidence was read in that checkout, not the repository it is filed under.

    A mention only adds a line to pass: the checkout a subject names (`name@commit`), each work item named `sd:N` in
    the subject, text or evidence, and each registered path written whole in them. A name two checkouts share is both.

    Text is saved under the repository its item had when filed, which `sd task edit --belongs-to` can change later
    (review of sd:12222): a priority row's task title passes the `Repo:` line the sweep wrote as well as the task's
    repository now, and that line must name a registered checkout or `none`. Any item the row names whose repository
    ever moved -- the batch, a priority row's task, the item an adversarial review read, an `sd:N` the subject, text,
    evidence or options cite -- names no old path, so the source of text written before the move, before or after
    filing, is not known. Every such id passes `item_repos`.
    """
    from pathlib import Path

    from sd_db import repos
    from sd_db.priority_sweep import QUEUE as PRIORITY_QUEUE

    from .adversarial import QUEUE as ADVERSARIAL_QUEUE

    subject = str(question.get("subject") or "")
    # Everything `_prompt` sends: the subject, the text, the evidence and the options.
    shown = [subject, str(question.get("text") or ""), *(str(line) for line in question.get("evidence") or []),
             *(str(option) for option in question.get("options") or [])]
    registered = [row["path"] for row in repos.registered(connection)]
    origin, queue = str(found["header"].get("source") or ""), found["header"].get("queue")
    home = Path(origin.partition("@")[0].strip()).name if "@" in origin else ""
    if (home or queue == ADVERSARIAL_QUEUE) and not any(Path(path).name == home for path in registered):
        return None

    # A longer run of digits is cut to a number past SQLite's integers, which names no item.
    cited = {int(digits[:20]) for text in shown for digits in _ITEM.findall(text)}
    task = int(named[1][:20]) if queue == PRIORITY_QUEUE and (named := _ITEM.fullmatch(subject.strip())) else None
    reviewed = _REVIEWED.match(str(found["item"].get("title") or "")) if queue == ADVERSARIAL_QUEUE else None
    held = item_repos(connection, {found["item"]["id"], *cited, *([task] if task else []),
                                   *([int(reviewed[1])] if reviewed else [])})
    if held is None:
        return None
    declared = {found["item"]["repo"], *(path for path in registered if home and Path(path).name == home)}
    if task is not None:
        filed = [str(line)[len(_FILED_REPO):].strip() for line in question.get("evidence") or []
                 if str(line).startswith(_FILED_REPO)]
        if len(filed) != 1:
            return None
        if filed[0] != "none":
            if not any(filed[0] in {path, str(Path(path).expanduser())} for path in registered):
                return None
            declared.add(filed[0])
        declared.add(held.get(task))
    if not any(declared):
        return None
    mentioned = Path(subject.partition("@")[0].strip()).name if "@" in subject else None
    paths = declared | set(held.values())
    paths.update(path for path in registered if Path(path).name == mentioned
                 or any(_names_path(text, form) for text in shown for form in {path, str(Path(path).expanduser())}))
    return sorted(str(Path(path).expanduser()) for path in paths if path)


def _environ(names) -> dict:
    """The server's environment, with each of `names` it lacks read from env.sh; a value that does not read stays out."""
    found = dict(os.environ)
    missing = [name for name in names if not found.get(name) and _VARIABLE.fullmatch(name)]
    if not missing:
        return found
    line = ('f="$HOME/.config/shell/env.sh"; [ ! -f "$f" ] || . "$f" >/dev/null 2>&1; printf "%s\\0" '
            + " ".join(f'"${{{name}:-}}"' for name in missing))
    try:
        done = subprocess.run(["/bin/sh", "-c", line], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return found
    values = done.stdout.split("\0")
    if done.returncode != 0 or len(values) != len(missing) + 1:
        return found
    found.update({name: value for name, value in zip(missing, values[:-1], strict=True) if value})
    return found


def _unthought(text: str) -> str:
    """`text` without its closed `<think>…</think>` blocks, in one pass; an opener with no close stays (lane review:
    the regex rescanned from every unclosed opener, about 7 s for 20,000 of them)."""
    kept, at = [], 0
    while (start := text.find("<think>", at)) >= 0 and (end := text.find("</think>", start + 7)) >= 0:
        kept.append(text[at:start])
        at = end + 8
    kept.append(text[at:])
    return "".join(kept)


def _outer_object(text: str) -> str | None:
    """From the first `{` to the last `}`, as the greedy match it replaces, without rescanning each `{`."""
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if 0 <= start < end else None


def pick(body: str, options: list[str]) -> tuple[int, str] | str:
    """`(position, reason)` from an OpenAI-shaped reply, counting from 1; else why there is none, in words.

    The JSON may come fenced, after a `<think>` block or inside prose; the option may come as its number or its words.
    """
    try:
        content = json.loads(body)["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        return "the reply is not a chat completion"
    if not isinstance(content, str):
        return "the reply has no text"
    found = _outer_object(_unthought(content))
    try:
        answer = json.loads(found) if found else None
    except (ValueError, RecursionError):
        answer = None
    if not isinstance(answer, dict):
        return "the answer is not a JSON object"
    option, reason = answer.get("option"), answer.get("reason")
    if isinstance(option, str) and _NUMBER.fullmatch(option.strip()):
        option = int(option.strip())
    if isinstance(option, str) and option in options:
        option = options.index(option) + 1
    if type(option) is not int or not 1 <= option <= len(options):
        # `repr` of a long int raises past 4300 digits; json reads none that long, but the words never convert one.
        shown = option if isinstance(option, (str, type(None), bool, float)) or type(option) is int and \
            abs(option) < 10 ** 40 else type(option).__name__
        return f"option {str(shown)[:40]!r} is not one of the {len(options)} offered"
    reason = " ".join(reason.split()) if isinstance(reason, str) else ""
    return option, reason if len(reason) <= REASON_MAX else reason[:REASON_MAX - 1] + "…"


def _meter(connection, entry, *, outcome, started, result=None, answer=None, cause=None, error=None) -> str | None:
    """One judgment-ledger row per call: the provider, and the pick as a number, never its words.

    The ledger refuses a name it will not hold (a model name over its cap) before it writes; that refusal is returned,
    never raised: the call is made and charged, and losing its metering row is the cheaper mistake (`judgment`).
    """
    import sd_db

    try:
        sd_db.record_judgment(
            connection, caller="sd-dashboard", stage="review-suggest", provider=entry.name, model=entry.model,
            primitive="choice", outcome=outcome, cause=cause, answer=None if answer is None else str(answer),
            tokens_in=getattr(result, "tokens_in", None), tokens_out=getattr(result, "tokens_out", None),
            duration_ms=int((time.monotonic() - started) * 1000), error_class=error,
            error_detail=None if result is None or result.http_status is None else str(result.http_status))
    except sd_db.JudgmentRefused as problem:
        return f"{entry.name}: {problem}"
    return None


def _unmetered(found: dict, refusals: list) -> dict:
    """`found`, with `unmetered` naming each call the judgment ledger refused, when one was."""
    said = [refusal for refusal in refusals if refusal]
    return {**found, "unmetered": "; ".join(said)} if said else found


def suggest(connection, item: int, note: int, *, environ=None, transport=None):
    """One open question of batch `item`: `{item, note, provider, option, position, reason}`, `{..., why}` when the
    provider's answer does not read, or `(status, error)` when nothing answered."""
    import sd_db
    from sd_db import review, workflow
    from sd_db.registry import read as read_registry

    from .review_screen import BLIND

    if not ASKING.acquire(blocking=False):
        return 409, {"error": "A suggestion is still running; press again when it is shown."}
    try:
        try:
            found = review.read(connection, item)
        except workflow.MissingItem as problem:
            return 404, {"error": str(problem)}
        except review.ReviewError as problem:
            return 400, {"error": str(problem)}
        if found["closed"] is not None:
            return 409, {"error": f"sd:{item} is closed; nothing was sent."}
        mode = found["header"]["mode"]
        if mode in BLIND:
            return 409, {"error": f"sd:{item} is {mode}: a suggestion would show before the label; nothing was sent."}
        question = next((q for q in found["questions"] if q["note"] == note and q["open"]), None)
        if question is None:
            return 409, {"error": f"Note #{note} is not open in sd:{item}; read again. Nothing was sent.", "reload": True}
        try:
            registry = read_registry(connection=connection)
            order = registry.order(ROLE)
        except sd_db.SdDbError as problem:
            return 503, {"error": f"The provider registry did not read: {problem}. Nothing was sent."}
        if not order:
            return 503, {"error": f"No suggestion: {NO_PROVIDER}. Nothing was sent."}
        from . import pack_module

        # One reading per repository the row's material comes from; an entry must pass every one.
        named = sources(connection, found, question)
        if named is None:
            return 403, {"error": f"sd:{item} names no registered repository its rows were read in, so no "
                                  f"repository's review consent covers them. Nothing was sent."}
        readings = [allowances(registry, repo) for repo in named]
        try:
            refuse = pack_module("sd_registry").refuse_allowance
        except ImportError as problem:
            return 503, {"error": f"The review consent could not be read: {problem}. Nothing was sent."}
        # Every way a call ends goes on: a failed call or an unreadable answer asks the next entry, and each is metered
        # before it does; only a readable pick ends the chain early (review of build/sd-3015, round 1).
        # `failed` is each call that ended without a pick, in order; `last` the provider of the last answer that came.
        prompt, failed, unmetered, last, said, asked = _prompt(question), [], [], None, "", 0
        for entry in order:
            # Consent first: an entry it does not allow is never sent the row, so no call and no meter (sd:12212).
            why = next((refused or refuse(entry, allowed.get(entry.name)) for allowed, refused in readings
                        if refused or refuse(entry, allowed.get(entry.name))), None)
            if why:
                failed.append(f"{entry.name}: {why}")
                continue
            asked += 1
            started = time.monotonic()
            try:
                result = sd_db.call(connection, entry=entry, prompt=prompt,
                                    environ=_environ(entry.env) if environ is None else environ,
                                    timeout=TIMEOUT, registry=registry, transport=transport)
            except (sd_db.CallRefused, sd_db.LedgerRefused, http.client.HTTPException) as problem:
                unmetered.append(_meter(connection, entry, outcome="unavailable", cause="unavailable", started=started,
                                        error=type(problem).__name__))
                failed.append(f"{entry.name}: {problem}")
                continue
            if result.http_status != 200:
                why = result.reason or f"HTTP {result.http_status}"
                timed_out = result.http_status is None and "timed out" in why
                unmetered.append(_meter(connection, entry, outcome="timeout" if timed_out else "unavailable",
                                        started=started, cause="timeout" if timed_out else "unavailable", result=result))
                failed.append(f"{entry.name}: {why}")
                continue
            picked = pick(result.body, question["options"])
            if isinstance(picked, str):
                unmetered.append(_meter(connection, entry, outcome="invalid", cause="invalid", started=started,
                                        result=result))
                failed.append(f"{entry.name}: {picked}")
                last, said = entry.name, picked
                continue
            position, reason = picked
            unmetered.append(_meter(connection, entry, outcome="ok", started=started, result=result, answer=position))
            found = {"item": item, "note": note, "provider": entry.name, "position": position,
                     "option": question["options"][position - 1], "reason": reason}
            return _unmetered(found, unmetered)
        if last is not None:
            # An answer came and none read: the row says why, never a label; with one provider, in its words alone.
            why = said if len(failed) == 1 else "; ".join(failed)
            return _unmetered({"item": item, "note": note, "provider": last, "why": why}, unmetered)
        if not asked:
            return 403, {"error": "No fallback provider may receive this batch's rows: " + "; ".join(failed)
                         + ". Nothing was sent."}
        return 502, {"error": "No fallback provider answered: " + "; ".join(failed)}
    finally:
        ASKING.release()
