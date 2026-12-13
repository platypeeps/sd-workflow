"""Delivered mirrors: acknowledging requests, recording item URLs and trashing pages (pack sd:11310)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sd_lib import import_sd_db
from sd_research_publish_base import (
    BY_NAME,
    DATABASE_BOUND,
    DATABASE_HOME,
    QUEUE,
    Destination,
    repo_home,
    repo_key,
)
from sd_research_publish_targets import (
    TRASH,
    load_record,
    queue_lock_path,
    queue_locked,
    receipts,
)


def already_queued(path: Path, receipt: Path, wanted: str,
                   identity: dict[str, Any], located: bool = True) -> str:
    """`pending` when the request at `path` already asks for exactly this,
    `delivered` when nothing is pending and the destination already holds
    it, or `""` when the request must be written.

    The queue is read before the receipt, and a request that asks for a
    different generation is overwritten whatever the receipt says. The
    receipt describes the destination; the queue describes what the next
    drain will do to it, and a request left asking for something the source
    no longer says is a drain about to write it: deliver title A, queue the
    rename to B, revert to A before any drain ran -- with the receipt read
    first, A read as delivered and B stayed queued, and the next drain
    renamed the page the source called A. Overwriting costs one rewrite of a
    mirror that already matches; leaving it costs a wrong one.

    Two records, and neither is inferred from the other. `delivered` is what
    a drain wrote, recorded by `mirror_delivered()` at the moment it finished; the
    request's absence is not that record. A drain reads a request, writes
    the mirror, and deletes the file -- and a render that queued newer content
    between the read and the delete had its request deleted too, with nothing
    written for it. Treating the empty slot as "delivered" then suppressed
    that content for ever: remote A, source B, queue empty. So absence says
    nothing, and content the receipt does not name as delivered is queued.

    `pending` is read off the request itself, which carries its own
    fingerprint: a readable file naming the same identity and the same
    content is already asking for exactly this. A truncated or hand-edited
    file is not a request anyone will drain, and is rewritten.

    A receipt that names no URL is not a delivery when the request names no
    page or file either (`located` false): nothing says where a copy went,
    so a drain that acknowledged without `--url` left the document
    "designated, no copy yet" for good (sd:5897). It is queued again, and
    the next drain records where it wrote.
    """
    if path.exists():
        pending = load_record(path)
        if pending.get("fingerprint") != wanted:
            return ""
        if any(pending.get(field) != value for field, value in identity.items()):
            return ""
        return "pending"
    record = load_record(receipt)
    if record.get("delivered") == wanted and (located or record.get("url")):
        return "delivered"
    return ""


def mirror_delivered(name: str, fingerprint: str, url: str = "") -> tuple[int, str]:
    """Record that the drain wrote the generation `fingerprint` of request
    `name`, and remove the request only while it is still that generation.

    The drain's last step, replacing a hand deletion. Deleting the file
    acknowledged whatever it held at that moment, and after a render that
    ran during the drain that was content the drain had not written. This
    acknowledges the generation the drain read -- the `fingerprint` field
    of the request, as it stood in step 1 -- and leaves a newer request in
    place for the next drain.

    Returns the exit status and a one-line report: 0 when every step
    finished, 2 when a request naming an item came with no URL (nothing
    written), 1 when any step did not finish (sd:3979). Recording comes
    before removing: a receipt that says `delivered` with the request still
    present costs one skipped re-render at worst, while a removed request
    with nothing recorded is the defect this exists to close.

    The read, the comparison and the unlink happen under the queue lock. The
    comparison against a record read before the lock, or before the receipt
    write, is the window a render fits in: it wrote B after the read, and
    the unlink took B with A's fingerprint on the receipt.

    `url` is where the drain's mirror landed. It goes on the receipt, and on
    the item the drained generation names (sd:3514, sd:3979).
    """
    try:
        with queue_locked():
            return acknowledge_request(name, fingerprint, url)
    except OSError as problem:
        return 1, "delivered: cannot lock the queue at %s (%s); request left in place" % (
            queue_lock_path(), problem)


def record_item_url(item: Any, repo: str, document: str, title: str, channel: str,
                    url: str) -> tuple[str, str]:
    """Record `url` on `item` in the workflow database: `(answer, "")` with
    `recorded` or `unchanged`, or `("", reason)` when it was not recorded.

    A failed import, open or write is a reason, never a pass: the caller
    leaves its state for the next run. A machine with no database is one too.
    """
    connection, problem = open_database()
    if connection is None:
        return "", problem
    try:
        from sd_db import channels  # noqa: PLC0415
        return channels.record_url(connection, item, repo, document, title, channel, url,
                                   "sd-research-kit"), ""
    except Exception as problem:  # refused or failed: the row is as it was
        return "", str(problem) or type(problem).__name__
    finally:
        connection.close()


def item_named(item: Any, repo: Any) -> str:
    """`system sd:5103`, as a person reads an item (sd:5124); bare `sd:<n>` only when `sd_db` will not import."""
    imported = import_sd_db()
    return imported.module.repos.item_ref(item, repo) if imported.module is not None else "sd:%s" % item


def open_database() -> tuple[Any, str]:
    """The workflow database at `DATABASE_HOME`: `(connection, "")`, or `(None, reason)`.

    A failed import or open is a reason, never a pass; a machine with no
    database is one too.
    """
    imported = import_sd_db()
    if imported.module is None:
        return None, imported.problem
    try:
        return imported.module.connect(home=DATABASE_HOME, busy_timeout=DATABASE_BOUND), ""
    except Exception as problem:  # an unknown is not a pass: every failure is the reason
        return None, "cannot open the workflow database: %s" % (problem or type(problem).__name__)


def record_item_row(item: Any, fingerprint: str, url: str) -> tuple[str, str]:
    """Confirm the row plan of generation `fingerprint` on `item` (sd:3982):
    `(answer, "")` with `recorded` or `unchanged`, or `("", reason)`.
    """
    connection, problem = open_database()
    if connection is None:
        return "", problem
    try:
        from sd_db import projection  # noqa: PLC0415
        return projection.record_row(connection, item, fingerprint, url, "sd-research-kit"), ""
    except Exception as problem:  # refused or failed: the row is as it was
        return "", str(problem) or type(problem).__name__
    finally:
        connection.close()


def acknowledge_request(name: str, fingerprint: str, url: str = "") -> tuple[int, str]:
    """The acknowledgement itself, for a caller holding the queue lock.

    Read here, under the lock, and compared here: the record this reads is
    the one the unlink acts on, because nothing can write the file between
    the two while the lock is held.

    The item record comes first, then the receipt, then the removal, and the
    item is recorded for the generation the drain read only: a newer pending
    request names its own item, which the next drain records. A stop after
    the record leaves the request, and the rerun's record answers `unchanged`.
    """
    path = QUEUE / name
    pending = load_record(path)
    if not pending:
        return 1, "delivered: no readable request at %s" % path
    trashed = trash_answer(name, pending, fingerprint)
    if trashed:
        return trashed
    drained = pending.get("fingerprint") == fingerprint
    item = pending.get("item") if drained else None
    if pending.get("destination") == ROW_DESTINATION:
        # A row's facts are recorded for the generation its plan bound them
        # to, even under a newer request: `record_row` checks that binding on
        # the item, and the file name keeps one item per request (sd:3982).
        item = pending.get("item")
        if not url:
            return 2, ("delivered: %s is a row request; give --url <row url>; nothing "
                       "written" % name)
        _, problem = record_item_row(item, fingerprint, url)
        if problem:
            return 1, ("delivered: %s not recorded (%s); request and receipt left in "
                       "place" % (item_named(item, pending.get("repo")), problem))
    elif item is not None:
        if not url:
            return 2, ("delivered: %s names %s; give --url <url> so the item can link "
                       "it; nothing written" % (name, item_named(item, pending.get("repo"))))
        _, problem = record_item_url(
            item, str(pending.get("repo", "")), str(pending.get("document", "")),
            str(pending.get("title", "")), str(pending.get("destination", "")), url)
        if problem:
            return 1, ("delivered: %s not recorded (%s); request and receipt left in "
                       "place" % (item_named(item, pending.get("repo")), problem))
    receipt = receipts() / name
    record = load_record(receipt)
    record.update(delivered=fingerprint)
    if url:
        record.update(url=url)
    # Where this URL went (sd:5122): the container `enqueue` recorded for this
    # generation, so `delivered_url` reuses it there only. A newer generation
    # queued since names its own container, not this URL's: none is recorded.
    if url and record.get("queued") == fingerprint and isinstance(record.get("identity"), dict):
        record.update(delivered_to=record["identity"])
    else:
        record.pop("delivered_to", None)
    # The item of the generation delivered, or none: a newer request's item
    # is not where this URL went.
    if item is not None:
        record.update(item=item)
    else:
        record.pop("item", None)
    try:
        receipts().mkdir(parents=True, exist_ok=True)
        receipt.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    except OSError as problem:
        return 1, "delivered: cannot write receipt for %s (%s); request left in place" % (
            name, problem)
    if not drained:
        return 0, ("delivered: recorded %s for %s; a newer request is pending and "
                   "stays" % (fingerprint[:12], name))
    try:
        path.unlink()
    except OSError as problem:
        return 1, "delivered: recorded %s for %s; cannot remove the request (%s)" % (
            fingerprint[:12], name, problem)
    return 0, "delivered: recorded %s for %s; request removed" % (fingerprint[:12], name)


def delivered_main(argv: list[str]) -> int:
    """The `delivered` verb: `<request file name> <fingerprint> [--url <url>]`.

    The one verb that takes arguments. R10-D6 forbids a *checkout* argument,
    because a command that can be pointed at a repository can act on one the
    caller is not standing in; this verb acts on the machine's one queue and
    names a request in it, which no working directory could resolve.
    """
    url = ""
    if len(argv) == 4 and argv[2] == "--url":
        url = argv[3]
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            print("delivered: --url must be the http(s) address of the mirror, not %r" % url,
                  file=sys.stderr)
            return 2
        argv = argv[:2]
    if len(argv) != 2 or not argv[0] or not argv[1]:
        print("usage: sd-research-kit delivered <request file name> <fingerprint> [--url <url>]",
              file=sys.stderr)
        return 2
    name = Path(argv[0]).name
    status, said = mirror_delivered(name, argv[1], url)
    print(said, file=sys.stdout if status == 0 else sys.stderr)
    return status
#: What a trash request drops from the mirror request it replaces: the text
#: and the paths a mirror reads. The container stays, for a drain that finds
#: the copy by its pointer.
TRASH_DROPS = ("content", "image", "rendered", "markdown", "revision", "fingerprint", "action")


def enqueue_trash(repo: Path, document: str, destination: str, *, designated: str = "",
                  item: int | None = None, url: str = "") -> tuple[str, str]:
    """Queue the trash of `document`'s `destination` copy, before its
    designation is dropped (sd:5492): `(state, line)`.

    `state` is `queued` (a trash request sits in the slot), `nothing` (no
    request was queued and no copy delivered, so nothing is written), or `""`
    when it refused, with nothing written. The request names the copy by
    everything that records it: `designated` (the `page=` or `file=` the
    designation holds), an id the pending request carries, `url` (the item's
    `fields.published`) and the URL the receipt says was delivered. Where none
    does but a request was pending, a drain may have created the page before
    its step 4, so the request keeps that request's container and the drain
    looks for the copy by its pointer.

    It replaces whatever request sits in the slot: a pending mirror of a
    document no longer designated is not one to drain. A re-tick replaces
    the trash in turn, before any drain, and carries no id from it
    (`recorded`). The receipt notes the trash's generation first, so an
    acknowledgement that finds a newer request in the slot still knows which
    trash it answers (`acknowledge_trash`).
    """
    dest = BY_NAME.get(destination)
    if dest is None:
        return "", "trash: %r is not a destination; expected %s" % (destination, " or ".join(BY_NAME))
    home = repo_home(repo)
    name = "%s.%s.%s.json" % (repo_key(home), document, destination)
    try:
        with queue_locked():
            request, said = trash_request(QUEUE / name, receipts() / name, str(home), document,
                                          dest, designated=designated, item=item, url=url)
            if request:
                write_trash(name, request)
    except OSError as problem:
        return "", "trash: %s not queued (%s)" % (name, problem)
    return ("queued" if request else said[0]), said[1]


def trash_request(path: Path, receipt_path: Path, home: str, document: str, dest: Destination, *,
                  designated: str, item: int | None, url: str) -> tuple[dict[str, Any], tuple[str, str]]:
    """The trash request `enqueue_trash` writes, from the pending request and
    the receipt, and its report; `{}` with the state when it writes none."""
    pending, receipt = load_record(path), load_record(receipt_path)
    refused = trash_unknown(path, pending, receipt_path, receipt, home)
    if refused:
        return {}, ("", refused)
    mine = receipt.get("repo") == home and receipt.get("document") == document
    shipped = receipt.get("url") if mine and receipt.get("delivered") else ""
    copy_id = (designated or str(pending.get(dest.what) or "")).strip()
    url = (url or (shipped if isinstance(shipped, str) else "")).strip()
    if not (copy_id or url or pending):
        return {}, ("nothing", "trash: %s: no %s copy was queued or delivered; nothing to "
                               "trash" % (document, dest.name))
    request = {k: v for k, v in pending.items() if k not in TRASH_DROPS}
    request.update(action=TRASH, repo=home, document=document, destination=dest.name, url=url)
    request[dest.what] = copy_id
    if item is not None:
        request["item"] = item
    request["fingerprint"] = hashlib.sha256(json.dumps(request, sort_keys=True).encode("utf-8")).hexdigest()
    return request, ("queued", "trash: queued %s -> %s" % (
        document, copy_id or url or "the copy its pointer names"))


def trash_unknown(path: Path, pending: dict[str, Any], receipt_path: Path, receipt: dict[str, Any],
                  home: str) -> str:
    """Why `trash_request` cannot tell which copy exists, or "": an unreadable request or receipt is unknown, not none."""
    if path.exists() and not pending:
        return "trash: %s is not a readable request, so whether a copy exists is not known; nothing queued" % path
    if pending and pending.get("repo") != home:
        return "trash: %s holds another checkout's request (%s); nothing queued" % (path, pending.get("repo"))
    if receipt_path.exists() and not receipt:
        return ("trash: %s is not a readable receipt, so whether a copy was delivered is not known; "
                "nothing queued" % receipt_path)
    return ""


def write_trash(name: str, request: dict[str, Any]) -> None:
    """The receipt's note of the trash's generation, then the request itself, atomically."""
    receipt = load_record(receipts() / name)
    receipt.update({field: request[field] for field in ("repo", "document", "destination")})
    receipt.update(trashing={"fingerprint": request["fingerprint"], "item": request.get("item")})
    # An earlier trash of the same copy left its mark: this one is not done until its own drain says so.
    receipt.pop("trashed", None)
    receipts().mkdir(parents=True, exist_ok=True)
    (receipts() / name).write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    QUEUE.mkdir(parents=True, exist_ok=True)
    path = QUEUE / name
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")
    os.replace(partial, path)


def drop_item_url(item: Any, repo: str, document: str, channel: str) -> tuple[str, str]:
    """`record_item_url`'s inverse, for a trashed copy: `(answer, "")` with
    `dropped` or `unchanged`, or `("", reason)`."""
    connection, problem = open_database()
    if connection is None:
        return "", problem
    try:
        from sd_db import channels  # noqa: PLC0415
        return channels.drop_url(connection, item, repo, document, channel, "sd-research-kit"), ""
    except Exception as problem:  # refused or failed: the row is as it was
        return "", str(problem) or type(problem).__name__
    finally:
        connection.close()


def trash_answer(name: str, pending: dict[str, Any], fingerprint: str) -> tuple[int, str] | None:
    """`delivered`'s answer when `fingerprint` is a trash's generation, or None for a mirror's."""
    held = load_record(receipts() / name)
    trashing = held.get("trashing")
    if pending.get("action") != TRASH and held.get("trashed") == fingerprint:
        # A rerun of a trash already acknowledged, with a newer request in the slot: nothing more to record.
        return 0, "delivered: trashed %s for %s already; a newer request is pending and stays" % (
            fingerprint[:12], name)
    if pending.get("action") == TRASH or (isinstance(trashing, dict)
                                          and trashing.get("fingerprint") == fingerprint):
        return acknowledge_trash(name, pending, fingerprint)
    return None


def acknowledge_trash(name: str, pending: dict[str, Any], fingerprint: str) -> tuple[int, str]:
    """`delivered` for a trash request, under the queue lock (sd:5492).

    The drain moved the copy to the trash; this takes its URL off the item,
    then off the receipt, then removes the request while it is still that
    generation. The copy is gone whatever is pending now, so a newer request
    a re-tick queued meanwhile stays, and the URL still goes: its drain finds
    no page and creates one. A step that does not finish leaves the request
    and exits 1; the rerun's drop answers `unchanged`.
    """
    path = QUEUE / name
    receipt = load_record(receipts() / name)
    trashing = receipt.get("trashing")
    if not isinstance(trashing, dict):
        trashing = {}
    drained = pending.get("action") == TRASH and pending.get("fingerprint") == fingerprint
    if not drained and trashing.get("fingerprint") != fingerprint:
        return 1, ("delivered: %s is a trash request of another generation than %s; nothing "
                   "recorded" % (name, fingerprint[:12]))
    item = pending.get("item") if drained else trashing.get("item")
    repo, document = (str(pending.get(k) or receipt.get(k) or "") for k in ("repo", "document"))
    destination = str(pending.get("destination") or receipt.get("destination") or "")
    if item is not None:
        _, problem = drop_item_url(item, repo, document, destination)
        if problem:
            return 1, ("delivered: the trashed copy's URL is still on %s (%s); request and "
                       "receipt left in place" % (item_named(item, repo), problem))
    for field in ("delivered", "url", "delivered_to", "item", "trashing"):
        receipt.pop(field, None)
    receipt.update(trashed=fingerprint)
    try:
        receipts().mkdir(parents=True, exist_ok=True)
        (receipts() / name).write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    except OSError as problem:
        return 1, "delivered: cannot write receipt for %s (%s); request left in place" % (name, problem)
    if not drained:
        return 0, ("delivered: trashed %s for %s; a newer request is pending and stays"
                   % (fingerprint[:12], name))
    try:
        path.unlink()
    except OSError as problem:
        return 1, "delivered: trashed %s for %s; cannot remove the request (%s)" % (
            fingerprint[:12], name, problem)
    return 0, "delivered: trashed %s for %s; request removed" % (fingerprint[:12], name)


#: The destination of an item's row request (sd:3982). Not a row in
#: `DESTINATIONS`: that table is the keys a DOCS entry may name, and an item is
#: not a document, so a `notion-row=` key on a document stays a typo.
ROW_DESTINATION = "notion-row"
