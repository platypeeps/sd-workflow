"""Mirror targets: links, Notion targets, identity, receipts and the queue lock (pack sd:11310)."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from sd_lib import git_output, import_sd_db
from sd_research_publish_base import (
    BY_NAME,
    DATABASE_BOUND,
    DATABASE_HOME,
    DESTINATIONS,
    ENVIRON,
    NOTION_SCOPES,
    QUEUE,
    SETTING_VARIABLES,
    notion_id,
)

#: The three spellings of a github.com `origin` this pack reads elsewhere
#: (`sd_ship_remote.slug`), with no credential in them. Anything else -- no
#: origin, another host, a token in the URL -- names no GitHub repository.
GITHUB_ORIGIN = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?")


def source_url(repo: Path, src: str) -> str | None:
    """The GitHub URL of `src` for a mirror's pointer line, or None.

    Read from `origin`, so the drain never composes an owner itself: it did,
    and a moved repository's pages named its old owner for six days
    (sd:1999). `blob/HEAD/` is GitHub's name for the
    default branch, whatever it is called: the link is where to edit, and a
    commit permalink would change the request on every commit.
    """
    match = GITHUB_ORIGIN.fullmatch(git_output(["remote", "get-url", "origin"], repo) or "")
    if not match or not src:
        return None
    try:
        path = (repo / src).resolve().relative_to(repo.resolve())
    except ValueError:
        return None
    return "https://github.com/%s/%s/blob/HEAD/%s" % (
        match[1], match[2], quote(path.as_posix(), safe="/"))


#: A Markdown link or image whose target has no scheme and is no anchor or
#: absolute path: one a mirror cannot follow. A target may hold balanced
#: parentheses, `report(2026).md`, one level deep, as CommonMark allows.
#: The `code` branch matches an inline code span first, so a link written
#: inside one stays as written: its backtick run closes only on a run as
#: long (sd:6279).
RELATIVE_LINK = re.compile(
    r"(?P<code>(?<!`)(?P<ticks>`+)(?!`).*?[^`](?P=ticks)(?!`))"
    r"|(?P<bang>!?)\[(?P<label>[^\]\n]*)\]\((?![A-Za-z][A-Za-z0-9+.-]*:|#|/)"
    r"(?P<path>(?:[^()\s#]|\([^()\s#]*\))+)(?P<anchor>#(?:[^()\s]|\([^()\s]*\))*)?\)")


def repo_links(text: str, repo: Path, src: str, pages: dict[str, str] | None = None) -> str:
    """`text` with each repo-relative link pointing at its file on GitHub.

    A mirror has no repository beside it: Notion read `[x](DESIGN.md)` as
    `https://DESIGN.md` (sd:6156). Without a GitHub origin the link keeps
    its text only. Fenced code and code spans are left as written; a fence
    closes only on a run of its own character at least as long (sd:6279).

    `pages` is given for a team mirror: teammates cannot open a private
    repo's GitHub file (sd:12093), so a link to a team document with a
    Notion `page=` links that page, and any other keeps its text only.
    """
    folder = Path(src).parent

    def linked(match: re.Match[str]) -> str:
        if match["code"]:
            return match["code"]
        path = (folder / unquote(match["path"])).as_posix()
        if pages is not None:
            page = pages.get(os.path.normpath(path))
            return "%s[%s](https://app.notion.com/p/%s)" % (match["bang"], match["label"], page) \
                if page else match["label"]
        url = source_url(repo, path)
        if not url:
            return match["label"]
        return "%s[%s](%s%s)" % (match["bang"], match["label"], url, match["anchor"] or "")

    lines: list[str] = []
    closer: re.Pattern[str] | None = None
    for line in text.split("\n"):
        if closer:
            closer = None if closer.match(line) else closer
        elif fence := FENCE.match(line):
            mark = fence.group(1)
            closer = re.compile(r"^\s*%s{%d,}\s*$" % (re.escape(mark[0]), len(mark)))
        else:
            line = RELATIVE_LINK.sub(linked, line)
        lines.append(line)
    return "\n".join(lines)


def notion_target(
    raw: dict[str, Any], repo: Path, folder: str = ""
) -> tuple[dict[str, str] | None, str]:
    """One Notion designation resolved to a container, or what was missing.

    `team=True` is the only way a brief reaches the shared space; see
    `NOTION_SCOPES` for why that direction is the one that must be asked for.
    An explicit `space=` overrides the folder but never the scope: naming a
    folder says where inside a space, not which space.

    The container is carried as `space_id`, a Notion page id, and `resolve`
    says how it was arrived at. `id` is every configured default and any
    `space=` written as an id or a page URL; a rename cannot touch those.
    `name` is a `space=` written as a plain name, which no id can be derived
    from -- there the drain does look the folder up by name, and the contract
    makes an empty lookup a failure to report rather than a folder to create.

    A default also carries `subfolder`, the repo's own page under that folder,
    the way a Drive default carries `Briefs/<repo>`. The repo's `channels`
    setting may name that page instead (`folder`, sd:3462). An explicit
    `space=` carries none: naming a container says where the document goes,
    and appending to what the user named would put it somewhere they did not
    ask for.

    A default with nothing configured returns no target and says so, naming
    the setting to set. Falling back would mirror the document into whichever
    page this file happened to name, which is another account's page on every
    machine but one. A setting that is not a page id is not configured: an
    operator who pasted a folder's name has not named a folder this can reach.
    A setting that cannot be read returns no target either, naming the cause.
    """
    scope, setting, phrase = NOTION_SCOPES[bool(raw.get("team"))]
    named = str(raw.get("space", "")).strip()
    if named:
        override = notion_id(named)
        return {
            "destination": "notion",
            "scope": scope,
            "space_id": override,
            "resolve": "id" if override else "name",
            "space": "" if override else named,
            "subfolder": "",
            "page": str(raw.get("page", "")).strip(),
            "target": "the %s folder in your %s space" % (named, scope),
        }, ""

    value, unknown = publish_setting(setting)
    if unknown:
        return None, "notion= not queued: %s" % unknown
    configured = notion_id(value)
    if not configured:
        return None, (
            "notion= has no %s folder configured: run `sd config set %s <page id>` "
            "with the Notion page id of that folder, or name one with space=" % (scope, setting)
        )
    return {
        "destination": "notion",
        "scope": scope,
        "space_id": configured,
        "resolve": "id",
        "space": "",
        "subfolder": folder or repo.name,
        "page": str(raw.get("page", "")).strip(),
        "target": phrase % (folder or repo.name),
    }, ""


def mirror_targets(
    cfg: dict[str, Any], repo: Path, channels: dict[str, dict[str, str]] | None = None
) -> tuple[list[dict[str, str]], list[str]]:
    """The outward destinations this DOCS entry designates, and what was wrong.

    A document publishes to the dashboard whatever this returns, and to no
    vault: `obsidian=` is refused by name, with the destinations left; these are the copies that leave the machine. Nothing here infers a
    destination from a title, a path or a neighbour, and nothing promotes a
    document because it looks finished.

    Returns a list because a document may be designated for several places at
    once. `notion=` and `drive=` on one entry are two mirrors, not a choice.

    A designation that names no container gets its destination's default, and
    both defaults name the repo: `Briefs/<repo>` for Drive, and for Notion the
    repo's own page under the configured briefs folder, so a reader who knows
    where one brief is knows where all of them are, whichever copy they found first. Notion's default used to
    stop at the folder, which dropped every repo's briefs into one page
    alongside the per-repo pages already there.

    Problems are returned rather than raised, and returned *per destination*.
    A malformed designation is the user's to fix, and one bad key must not cost
    the other destination its request: the local copies are written either way,
    so withholding a valid mirror would punish the destination that was fine.

    `channels` is the repo's setting (sd:3462), None for none. A destination
    it leaves out is refused by name, and the others still publish. A folder
    it names stands in for the default, and a document's own container wins
    over it. A pinned page or file wins over both, and is named, so the
    operator knows that document did not move.
    """
    targets: list[dict[str, str]] = []
    problems: list[str] = []
    if cfg.get("obsidian") not in (None, False):
        problems.append("obsidian: the vault target is gone (sd:11255); the dashboard is where the document reads, "
                        "and it may publish to %s" % " or ".join(BY_NAME))
    for dest in DESTINATIONS:
        raw = cfg.get(dest.name)
        if raw is None or raw is False:
            continue
        # `notion=dict()` is a designation, and an empty dict is falsy -- so
        # presence is what counts here, not truth. `notion=True` is the same
        # designation written shorter.
        if raw is True:
            raw = {}
        if not isinstance(raw, dict):
            problems.append(
                "%s= must be a dict, not %s" % (dest.name, type(raw).__name__)
            )
            continue
        if channels is not None and dest.name not in channels:
            problems.append("%s: not a channel of this repo; not queued" % dest.name)
            continue
        folder = (channels or {}).get(dest.name, {}).get("folder", "")
        pinned = str(raw.get(dest.what, "")).strip()
        if folder and pinned and not str(raw.get(dest.where, "")).strip():
            problems.append("%s: %s= pins the %s, which stays where it is and does not move "
                            "to %s; delete %s= to create it there"
                            % (dest.name, dest.what, dest.what, folder, dest.what))
        if dest.name == "notion":
            target, problem = notion_target(raw, repo, folder)
            if target is None:
                problems.append(problem)
            else:
                targets.append(target)
            continue
        # Notion returned above, so this is the destination whose default is
        # a path the drain resolves rather than a container it is handed.
        where = str(raw.get(dest.where, "")).strip() or folder or dest.default % repo.name
        target = {
            "destination": dest.name,
            dest.where: where,
            dest.what: str(raw.get(dest.what, "")).strip(),
            # Worded here rather than by whoever reads the request. `sd-status`
            # prints this verbatim, so it never has to carry a second copy of
            # the destination table to say which place a row is waiting on.
            "target": "the %s %s" % (where, dest.noun),
        }
        # A writing piece names the Google account its realm picks (pack
        # sd:7243); the drain writes with it. Part of the identity, so a copy
        # in one account is never carried into the other. A document that
        # names none keeps the request it had, byte for byte.
        account = str(raw.get("account", "")).strip()
        if account:
            target["account"] = account
        targets.append(target)
    return targets, problems


def ignore_dashboard(repo: Path) -> str:
    """Keep `docs/dashboard/` out of the repo's history, idempotently.

    The folder is a publication surface, regenerated on every commit. Tracking
    it would put a generated diff in front of a reader on every render, and the
    hook that re-renders after a commit would make the working tree dirty the
    moment it finished.
    """
    entry = "docs/dashboard/"
    path = repo / ".gitignore"
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError as problem:
        return "gitignore: cannot read .gitignore (%s)" % problem
    if any(line.strip().rstrip("/") == entry.rstrip("/") for line in text.splitlines()):
        return "gitignore: docs/dashboard/ already ignored"
    try:
        with path.open("a", encoding="utf-8") as handle:
            if text and not text.endswith("\n"):
                handle.write("\n")
            handle.write("%s\n" % entry)
    except OSError as problem:
        return "gitignore: cannot write .gitignore (%s)" % problem
    return "gitignore: added docs/dashboard/"


def mirror_identity(
    request: dict[str, Any], target: dict[str, str], what: str
) -> dict[str, Any]:
    """What a recorded page or file id belongs to.

    The repository and the document, because the queue filename does not say
    either one: it is keyed on the repo's *basename*, so two checkouts both
    called `research` share a path, and both may designate a document called
    `report` into the same default folder. Adopting across that would hand one
    repository's brief the other's page and overwrite it on the next drain.

    Then the container the id was created under, taken from the target so that
    a destination added to `DESTINATIONS` carries its own container fields
    here without anything being remembered.

    Two fields of the target are left out. `what` is the id itself, which is
    what is being looked up. `target` is display text: a Notion folder written
    as a page URL and the same folder written as its bare id resolve to one
    `space_id` and differ only in the wording, and dropping a recorded id over
    a spelling is the duplicate this function exists to prevent. `revision`
    and `title` are not here either -- the revision changes on every render,
    and a renamed document keeps its page, which is exactly when the recorded
    id is the only thing that still finds it.
    """
    fields: dict[str, Any] = {
        field: request.get(field) for field in ("repo", "document")
    }
    fields.update({field: value for field, value in target.items()
                   if field not in (what, "target")})
    return fields


def recorded(path: Path, wanted: dict[str, Any], what: str) -> str:
    """The page or file id a request already sitting at `path` records.

    The contract calls the request the durable record, and the drain's step 4
    is what makes it one: the id goes into the request the moment the
    destination returns it, before the designation is amended. A render
    between those two steps overwrote the request, and the id was then written
    nowhere -- so the next drain enqueued a create and left a second page
    carrying the same title. That is the duplicate steps 4 and 5 exist to
    prevent, arriving by the one route neither of them watches.

    So a render carries the recorded id forward, while the request still names
    the same document in the same repository in the same container -- see
    `mirror_identity`. It never invents one: an absent, unreadable,
    half-written or differently-addressed request records nothing, and the
    drain falls back to adopting by title, which is what it does for a page it
    has never seen.
    """
    try:
        pending = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(pending, dict):
        return ""
    # A trash request's id names a copy that may already be in the trash
    # (sd:5492): a re-tick adopts the live one by its pointer, under step 3.
    if pending.get("action") == TRASH:
        return ""
    if any(pending.get(field) != value for field, value in wanted.items()):
        return ""
    return str(pending.get(what, "")).strip()


def carried_identity(identity: dict[str, Any], cfg: dict[str, Any], where: str) -> dict[str, Any]:
    """The part of `identity` a recorded id must match to be carried: all of
    it, but for an entry that `moves` (a writing piece's file, pack sd:7243),
    whose copy the drain moves to the new container `where` names."""
    return {field: value for field, value in identity.items()
            if not (cfg.get("moves") is True and field == where)}


def delivered_url(receipt: Path, wanted: dict[str, Any], cfg: dict[str, Any]) -> str:
    """The URL drain step 6 left on `receipt`, for a routine brief's entry
    `cfg` (one carrying its `content`), or "".

    A brief has no step 5 (sd:5102): no designation records the copy, so the
    receipt is what lets the next generation update it. Like `recorded`, it
    is reused only in the container it went to -- the receipt's
    `delivered_to` equal to `wanted` -- and only for the same item. A
    receipt that names no container, from before it was recorded or for an
    older generation, reuses nothing, and the drain adopts by title in the
    named container (contract step 3).
    """
    if not isinstance(cfg.get("content"), str):
        return ""
    record = load_record(receipt)
    went = record.get("delivered_to")
    if not isinstance(went, dict) or record.get("item") != cfg.get("item"):
        return ""
    # `wanted` lacks the folder for an entry that moves (`carried_identity`).
    channel = BY_NAME.get(str(went.get("destination")))
    if carried_identity(went, cfg, channel.where if channel else "") != wanted:
        return ""
    url = record.get("url")
    return url.strip() if isinstance(url, str) else ""


def receipts() -> Path:
    """Where the last-queued fingerprint of every request is kept.

    Beside the queue and not in it: `bin/sd-status` globs `*.json` in the
    queue, and a receipt inside it would read as one more pending mirror.
    Derived from `QUEUE` rather than configured separately, so a test or an
    operator who moves the queue moves the receipts with it and nothing here
    can write beside the machine's real queue by mistake. One file per
    request, under the request's own name, so two repositories rendering at
    once never contend for one file.
    """
    return QUEUE.with_name(QUEUE.name + "-receipts")


def queue_lock_path() -> Path:
    """The sidecar every writer of the queue takes, beside it.

    Beside the queue and not in it, for the reason `receipts()` gives; and
    created once, never removed, because unlinking it would let a writer
    that holds the lock be joined by one that creates a fresh inode and
    locks that instead.
    """
    return QUEUE.with_name(QUEUE.name + ".lock")


@contextlib.contextmanager
def queue_locked() -> Iterator[None]:
    """Hold the queue for one read-compare-write, against writers anywhere.

    A render's enqueue and a drain's acknowledgement are each a read, a
    comparison and a write of the same request file, and nothing serialised
    them: an acknowledgement read generation A, a render wrote B, and the
    acknowledgement's unlink then removed B with A on the receipt -- the
    request lost until somebody rendered again. Under one lock the render
    lands wholly before the acknowledgement's read, where the fingerprint
    comparison keeps it, or wholly after its unlink, where nothing is left to
    remove.

    Blocking: the holder is a render or a drain's last step, nothing a
    session start waits on, and each holds it for one document's worth of
    work. An `OSError` here is the queue being unwritable, which is the caller's to report.
    """
    path = queue_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def mirror_fingerprint(request: dict[str, Any], target: dict[str, str], what: str) -> str:
    """What a drain would write, as one digest: the same digest means the
    same mirror.

    The request's `content`, because that is what the drain mirrors -- the
    Markdown as it stood at enqueue, stored in the request, and not the file
    at `source`, which may have changed by the time a drain reads it. With
    the path hashed instead: queued as A, edited to B before any drain, the
    drain read the path, published B and acknowledged A's fingerprint, and
    restoring A then read as delivered (`MUTABLE_SOURCE: remote=B, source=A,
    queue=False`). Hashing what the request stores keeps the fingerprint and
    the payload from disagreeing. Then the title, because it is what the
    mirror is called; the identity `mirror_identity` compares, because a
    document moved to another container is a new mirror; the designation's
    own page or file id, because a `page=` the user wrote is an instruction
    the drain has to see; and the source path and `source_url`, because the
    request carries them and the mirror's pointer line names them; and the
    `item`, because `delivered` records the URL on it. A request
    with no `source_url` hashes exactly what it did before the field existed,
    so a repository without a GitHub origin re-queues nothing on upgrade; one
    with it re-queues each document once, which is what corrects a pointer a
    drain composed with the wrong owner (sd:1999).

    Not the revision: a commit that touches nothing the mirror is made of
    still moves HEAD, and re-queueing on every commit is the defect this
    exists to close. Not a recorded id either: the drain writes one into the
    request after the fact, and it must not make the next render see a
    change.
    """
    named = mirror_identity(request, target, what)
    named.update(title=request.get("title", ""), source=request.get("source", ""),
                 designated=request.get(what, ""))
    if request.get("source_url"):
        named.update(source_url=request["source_url"])
    # The item the drain's `delivered` records the URL on (sd:3979): a change
    # re-queues once, so the URL reaches the new item. Absent, the digest is
    # what it was before the field joined it.
    if request.get("item") is not None:
        named.update(item=request["item"])
    # The Archify diagram the Notion page shows (sd:6066): `content` holds
    # only its marker, so a changed drawing changes the digest here.
    if request.get("image"):
        named.update(image=request["image"].get("sha256"))
    digest = hashlib.sha256(json.dumps(named, sort_keys=True).encode("utf-8"))
    digest.update(str(request.get("content", "")).encode("utf-8"))
    return digest.hexdigest()


#: A fence opener at any indent; its closer is the same character, at least
#: as many times.
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def load_record(path: Path) -> dict[str, Any]:
    """The object at `path`, or `{}` for anything that is not one.

    A missing file is the ordinary case -- no request queued, no receipt yet
    -- and is answered without raising; the `try` is for the file that is
    there and unreadable or not JSON.
    """
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


#: A request's `action` when it asks the drain to move a copy to the trash,
#: not to mirror one (sd:5492). A mirror request carries no `action`.
TRASH = "trash"


def existing_database() -> tuple[Any, str]:
    """The workflow database at `DATABASE_HOME`, opened to read: `(connection, "")`,
    `(None, "")` on a machine with none (no database file and no `hub.json`),
    or `(None, cause)`. A failed import or open is a cause, never "none".
    """
    imported = import_sd_db()
    if imported.module is None:
        return None, imported.problem
    try:
        from sd_db import hub  # noqa: PLC0415 - the checkout's `lib/`
        if not (imported.module.database.local_path(DATABASE_HOME).exists()
                or hub.configured(DATABASE_HOME)):
            return None, ""
        return imported.module.connect(home=DATABASE_HOME, write=False, busy_timeout=DATABASE_BOUND), ""
    except Exception as problem:  # an unknown is not "no setting": every failure is the cause
        return None, "cannot open the workflow database: %s" % (problem or type(problem).__name__)


def publish_setting(key: str) -> tuple[str, str]:
    """`(value, "")` for the publish setting `key`, `""` when unset, or `("", cause)` when unknown (sd:5141).

    Row wins: once the database holds a row for `key`, the variable in
    `SETTING_VARIABLES` is not read, and a cleared row reads unset. The
    variable answers only while no row exists, and on a machine with no
    database. A read that fails is unknown, never the variable's value: a
    stale variable would send a mirror where the operator no longer points.
    """
    variable = str(ENVIRON.get(SETTING_VARIABLES[key], "")).strip()
    connection, problem = existing_database()
    if connection is None:
        return ("", "%s is unknown: %s" % (key, problem)) if problem else (variable, "")
    try:
        from sd_db import writes  # noqa: PLC0415 - the checkout's `lib/`
        held = writes.read_settings(connection, [key])
    except Exception as problem:  # a failed read is unknown, never the variable's value
        return "", "%s is unknown: %s" % (key, str(problem) or type(problem).__name__)
    finally:
        connection.close()
    return ((held[key] or "").strip(), "") if key in held else (variable, "")
