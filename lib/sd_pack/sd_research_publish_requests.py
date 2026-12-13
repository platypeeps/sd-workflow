"""Mirror requests: projecting rows, planning, enqueueing and writing requests (pack sd:11310)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

from sd_research_publish_base import (
    BY_NAME,
    DASHBOARD_DIR,
    ENVIRON,
    MIRROR_DRY_RUN,
    QUEUE,
    SKIP_MIRROR,
    notion_id,
    publish_refusal,
    repo_home,
    repo_key,
    revision,
)
from sd_research_publish_delivery import (
    ROW_DESTINATION,
    already_queued,
    item_named,
    open_database,
)
from sd_research_publish_images import notion_diagram, prune_images, render_png
from sd_research_publish_targets import (
    carried_identity,
    delivered_url,
    load_record,
    mirror_fingerprint,
    mirror_identity,
    mirror_targets,
    publish_setting,
    queue_locked,
    receipts,
    recorded,
    repo_links,
    source_url,
)
from sd_research_publish_text import soft_wraps_joined, source_text

#: Where rows go: each target's data source id, a setting beside the two
#: Notion folder ids. Never defaulted: an id belongs to one workspace.
ROW_DATABASES = (("experiments", "sd.notion_experiments"), ("tasks", "sd.notion_experiment_tasks"))


def row_databases() -> tuple[dict[str, str], str]:
    """Each target's database id, hyphenated lowercase, or `({}, reason)` naming the setting.

    A bare id, a hyphenated one and `collection://<id>` are accepted; a name
    is not, for the reason `NotionScope` gives for folders.
    """
    found: dict[str, str] = {}
    for target, setting in ROW_DATABASES:
        value, unknown = publish_setting(setting)
        if unknown:
            return {}, unknown
        named = notion_id(value.removeprefix("collection://")) if value else ""
        if not named:
            return {}, ("%s %s; run `sd config set %s <data source id>` with the %s database's id"
                        % (setting, "holds no id" if value else "is unset", setting, target))
        found[target] = str(uuid.UUID(named))
    return found, ""


def row_request_name(item: Any) -> str:
    """The queue file of item `item`'s row request: one per item, whatever its target."""
    return "sd-item-%s.%s.json" % (item, ROW_DESTINATION)


def project() -> tuple[int, list[str]]:
    """Queue one `notion-row` request per designated item whose row would change (sd:3982).

    Reads every item first and writes after: a read that fails (no database,
    a hub that does not answer, a build mismatch, a restore open) writes
    nothing and leaves earlier requests as they were. An item whose
    designation lists a `yielded` field is queued again whatever the receipt
    says, so each drain sees a hand-back. A request pending for an item no
    longer designated is named with its path, never deleted. Exit 1 when
    anything was not queued; the requests written still stand.
    """
    databases, problem = row_databases()
    if problem:
        return 1, ["project: %s; nothing queued" % problem]
    connection, problem = open_database()
    if connection is None:
        return 1, ["project: %s; nothing queued, and requests queued earlier stay" % problem]
    problems: list[str] = []
    requests: list[tuple[dict[str, Any], dict[str, Any]]] = []
    try:
        from sd_db import projection  # noqa: PLC0415
        from sd_db.writes import unresolved_state  # noqa: PLC0415
        if unresolved_state(connection, "restore"):
            return 1, ["project: a restore is unresolved, so the item rows may be older than the "
                       "receipts; nothing queued, and requests queued earlier stay"]
        for row, held in projection.designated_rows(connection, problems):
            if held["as"] == "off":
                continue
            try:
                requests.append((projection.request_for(connection, row, held, databases), held))
            except projection.ProjectionRefusal as refusal:
                problems.append("%s: %s" % (item_named(row["id"], row["repo"]), refusal))
    except Exception as error:  # an unknown is not a pass: nothing is written
        return 1, ["project: cannot read the designated items (%s); nothing queued, and requests "
                   "queued earlier stay" % (error or type(error).__name__)]
    finally:
        connection.close()
    reports = ["project: %s; not queued" % line for line in problems]
    try:
        QUEUE.mkdir(parents=True, exist_ok=True)
        with queue_locked():
            reports += write_row_requests(requests)
    except OSError as error:
        return 1, reports + ["project: cannot write the queue at %s (%s)" % (QUEUE, error)]
    return (1 if problems else 0), reports


def write_row_requests(requests: list[tuple[dict[str, Any], dict[str, Any]]]) -> list[str]:
    """Write each request that is neither pending nor delivered, for a caller holding the queue lock."""
    reports: list[str] = []
    named = set()
    for request, held in requests:
        name = row_request_name(request["item"])
        named.add(name)
        path = QUEUE / name
        state = already_queued(path, receipts() / name, request["fingerprint"], {})
        if state == "delivered" and held.get("yielded"):
            state = ""
        if state == "pending":
            reports.append("project: %s: already queued for %s (unchanged): %s"
                           % (item_named(request["item"], request["repo"]), request["target"], path))
            continue
        if state == "delivered":
            reports.append("project: %s: unchanged since it was last projected; not queued again"
                           % item_named(request["item"], request["repo"]))
            continue
        path.write_text(json.dumps(request, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        reports += record_queued(name, dict(queued=request["fingerprint"], repo=request["repo"],
                                            document=request["document"], destination=ROW_DESTINATION))
        held_back = " (sd holds no claim on %s until handed back)" % ", ".join(held["yielded"]) \
            if held.get("yielded") else ""
        reports.append("project: queued %s -> %s%s" % (item_named(request["item"], request["repo"]),
                                                         request["target"], held_back))
    for path in sorted(QUEUE.glob(row_request_name("*"))):
        if path.name not in named:
            reports.append("project: %s is pending for an item no longer designated; --plan refuses it "
                           "as stale. Delete it by hand with no drain running" % path)
    return reports


def row_request(path: Path, verb: str) -> tuple[dict[str, Any], str]:
    """The `notion-row` request at `path`, or `({}, reason)`.

    The request must sit under its own item's name, so the mark and the
    `delivered` that follow act on the request planned.
    """
    request = load_record(path)
    if request.get("destination") != ROW_DESTINATION:
        return {}, "%s: %s is not a readable %s request" % (verb, path, ROW_DESTINATION)
    if path.name != row_request_name(request.get("item")):
        return {}, "%s: %s names sd:%s, whose request is %s" % (
            verb, path, request.get("item"), row_request_name(request.get("item")))
    return request, ""


def plan_request(path: Path, live_path: Path | None) -> tuple[int, str]:
    """`project --plan`: the guard's answer for one request, as JSON, or `(1, reason)`.

    `live_path` None is `--missing`.
    """
    request, problem = row_request(path, "plan")
    if problem:
        return 1, problem
    live: Any = None
    if live_path is not None:
        try:
            live = json.loads(live_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            return 1, "plan: cannot read the live fetch %s (%s)" % (live_path, error)
        if not isinstance(live, dict):
            return 1, "plan: the live fetch %s is not an object" % live_path
    databases, problem = row_databases()
    if problem:
        return 1, "plan: %s" % problem
    connection, problem = open_database()
    if connection is None:
        return 1, "plan: %s" % problem
    try:
        from sd_db import projection  # noqa: PLC0415
        planned = projection.plan(connection, request, live, databases=databases, who="sd-research-kit")
    except Exception as error:  # refused or failed: nothing was recorded
        return 1, "plan: %s" % (str(error) or type(error).__name__)
    finally:
        connection.close()
    return 0, json.dumps(planned, indent=2, sort_keys=True)


def mark_request(path: Path) -> tuple[int, str]:
    """`project --writing`: the drain's mark just before its create call, or `(1, reason)` (sd:4742).

    The next plan reads the mark as "the create may have landed" and searches
    for the row; without it, a plan-only run reads as nothing written.
    """
    request, problem = row_request(path, "writing")
    if problem:
        return 1, problem
    connection, problem = open_database()
    if connection is None:
        return 1, "writing: %s" % problem
    try:
        from sd_db import projection  # noqa: PLC0415
        projection.mark_writing(connection, request["item"], request.get("fingerprint"))
    except Exception as error:  # refused or failed: nothing was recorded
        return 1, "writing: %s" % (str(error) or type(error).__name__)
    finally:
        connection.close()
    return 0, "writing: %s's create is marked; create the row now, in one call, then run delivered" % (
        item_named(request["item"], request.get("repo")))


def project_main(argv: list[str]) -> int:
    """The `project` verb: `project`, `project --plan <request> --live <file>|--missing`, or
    `project --writing <request>`."""
    if not argv:
        status, reports = project()
        for line in reports:
            print(line, file=sys.stdout if status == 0 else sys.stderr)
        return status
    if argv[:1] == ["--plan"] and len(argv) in (3, 4) and argv[1]:
        if argv[2:] == ["--missing"]:
            status, said = plan_request(Path(argv[1]), None)
        elif len(argv) == 4 and argv[2] == "--live" and argv[3]:
            status, said = plan_request(Path(argv[1]), Path(argv[3]))
        else:
            status, said = 2, ""
        if status != 2:
            print(said, file=sys.stdout if status == 0 else sys.stderr)
            return status
    if argv[:1] == ["--writing"] and len(argv) == 2 and argv[1]:
        status, said = mark_request(Path(argv[1]))
        print(said, file=sys.stdout if status == 0 else sys.stderr)
        return status
    print("usage: sd-research-kit project [--plan <request> --live <file>|--missing] [--writing <request>]",
          file=sys.stderr)
    return 2


def enqueue(repo: Path, docs: list[dict[str, Any]],
            channels: dict[str, dict[str, str]] | None = None) -> list[str]:
    """Write one sync request per document per designated destination, for
    every document whose mirror would differ from the one last queued.

    Unchanged documents are skipped, and said to be. Every render used to
    re-queue every designated document -- eight requests per commit in one
    repository -- and each drain then rewrote eight mirrors nobody had
    touched. `SD_MIRROR_REQUEUE=1` queues them all regardless, for a mirror
    that was lost on the far side and has to be written again.

    A linked worktree queues nothing unless `SD_PUBLISH_FROM_WORKTREE=1`
    says to; see `publish_refusal`. Nothing is queued, and nothing pending is
    touched, while `SD_SKIP_MIRROR` holds a reason; see `SKIP_MIRROR`.
    `SD_MIRROR_DRY_RUN=1` reports each request it would write and writes
    none; see `MIRROR_DRY_RUN`.

    `channels` is the repo's setting (sd:3462): see `mirror_targets` for the
    folders, and `stale_requests` for a pending request it now refuses.
    """
    held = str(ENVIRON.get(SKIP_MIRROR, "")).strip()
    if held:
        return ["mirror: not queued: %s (%s)" % (held, SKIP_MIRROR)]
    refused = publish_refusal(repo, "mirror")
    if refused:
        return [refused]
    home = repo_home(repo)
    wanted, reports = wanted_targets(docs, home, channels)
    if not wanted:
        return reports

    dry = bool(ENVIRON.get(MIRROR_DRY_RUN))
    if not dry:
        QUEUE.mkdir(parents=True, exist_ok=True)
    rev = revision(repo)
    key = repo_key(home)
    force = bool(ENVIRON.get("SD_MIRROR_REQUEUE"))
    pages = notion_pages(docs)
    with queue_locked():
        for cfg, target in wanted:
            out = str(cfg.get("out", "")).strip()
            try:
                request = mirror_request(repo, home, cfg, target, rev, pages)
                name = "%s.%s.%s.json" % (key, out or "doc", target["destination"])
                path = QUEUE / name
                what = BY_NAME[target["destination"]].what
                identity = mirror_identity(request, target, what)
                digest = mirror_fingerprint(request, target, what)
                state = "" if force else already_queued(path, receipts() / name, digest, identity,
                                                        bool(request[what]))
                if state:
                    reports.append(unchanged_report(state, out, target["target"], rev))
                    continue
                # The designation is the answer where it gives one; the queue records
                # what a drain did, and never overrides what the document says.
                # A writing piece's file keeps its copy across its two folders
                # (pack sd:7243): the drain moves it from Drafts to Published.
                carry = carried_identity(identity, cfg, BY_NAME[target["destination"]].where)
                carried = "" if request[what] else (recorded(path, carry, what)
                                                    or delivered_url(receipts() / name, carry, cfg))
                request[what] = request[what] or carried
                reverted = not force and reverts_to_delivered(path, name, digest)
                if dry:
                    reports.append(queued_report(out, target["target"], what, carried, reverted,
                                                 "would queue") + " (%s)" % MIRROR_DRY_RUN)
                    continue
                failed = drawn(request)
                if failed:
                    reports.append("mirror: %s: %s; not queued" % (out, failed))
                    continue
                write_request(path, request, digest)
                reports += record_queued(name, dict(
                    queued=digest, revision=rev, repo=str(home), document=out,
                    destination=target["destination"], identity=identity if isinstance(cfg.get("content"), str) else None))
                reports.append(queued_report(out, target["target"], what, carried, reverted))
            except OSError as problem:  # one file's request held, named; the rest still queue (pack sd:7243 review)
                reports.append("mirror: %s: the request was not written: %s; not queued"
                               % (out, problem.strerror or problem))
        if not dry:
            prune_images()
    return reports


def wanted_targets(docs: list[dict[str, Any]], home: Path, channels: dict[str, dict[str, str]] | None
                   ) -> tuple[list[tuple[dict[str, Any], dict[str, str]]], list[str]]:
    """Each `(document, target)` pair `enqueue` writes, and its reports so far."""
    reports = stale_requests(home, channels)
    wanted: list[tuple[dict[str, Any], dict[str, str]]] = []
    for cfg in docs:
        targets, problems = mirror_targets(cfg, home, channels)
        problems += designated_item(cfg)[1]
        reports += ["mirror: %s in %s" % (p, cfg.get("out", "?")) for p in problems]
        for target in targets:
            out = str(cfg.get("out", "")).strip()
            name = "%s.%s.%s.json" % (repo_key(home), out or "doc", target["destination"])
            owner = foreign_owner(name, home)
            if owner:
                reports.append("mirror: %s: %s belongs to %s, a repo of the same name; not queued"
                               % (out, name, owner))
            else:
                wanted.append((cfg, target))
    return wanted, reports


def unchanged_report(state: str, out: str, target: str, rev: str) -> str:
    """What `enqueue` says of a document `already_queued` found `pending` or `delivered`."""
    if state == "pending":
        return "mirror: %s: already queued -> %s (unchanged since %s)" % (out, target, rev[:12])
    return "mirror: %s: unchanged since it was last mirrored; not queued again" % out


def drawn(request: dict[str, Any]) -> str:
    """Take the SVG off the request's `image` and draw its PNG if it is not
    there yet: "" when the request may be written, else why not (sd:6066).

    Drawn before the request is written, so no request names a PNG that is
    not there; a failed draw leaves the slot as it was.
    """
    image = request.get("image")
    if not image:
        return ""
    svg, png = image.pop("svg"), Path(image["path"])
    return "" if png.is_file() else render_png(svg, png)


def write_request(path: Path, request: dict[str, Any], digest: str) -> None:
    """Write `request` as the generation `digest`: what `mirror_delivered()` acknowledges."""
    request["fingerprint"] = digest
    # Beside it and renamed into place (sd:8825): a failed write keeps the last
    # request whole. A short dot name: no `*.json` glob reads it as a request,
    # and a request name near the 255-byte bound still fits.
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".part")
    os.close(handle)
    part = Path(name)
    try:
        part.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)


def foreign_owner(name: str, home: Path) -> str:
    """The other repo that owns request `name`, or "" (sd:8825).

    `repo_key` is the directory's name, so two repos of one name share each
    request name; the request or receipt already there keeps its owner.
    A pending request keeps its owner even when that checkout is gone: it
    holds content no drain has published, and writing over it loses that.
    Only a drained receipt, its request removed, of an owner that is no
    directory any more owns nothing: it would refuse this repo for good
    (sd:8990).
    """
    owner = load_record(QUEUE / name).get("repo")
    if owner and owner != str(home):
        return str(owner)
    owner = load_record(receipts() / name).get("repo")
    if owner and owner != str(home) and Path(owner).is_dir():
        return str(owner)
    return ""


def stale_requests(home: Path, channels: dict[str, dict[str, str]] | None) -> list[str]:
    """Each pending request of this repo for a channel its setting leaves out.

    Refused, never deleted (sd:3462): drain step 2 reads the setting and
    leaves such a request unwritten, and a deletion here could race a drain
    that passed step 2 before the setting changed. Named on every render,
    with its path, until the operator deletes it with no drain running.
    """
    if channels is None:
        return []
    reports = []
    for path in sorted(QUEUE.glob("%s.*.json" % repo_key(home))):
        request = load_record(path)
        channel = request.get("destination")
        if request.get("repo") == str(home) and channel in BY_NAME and channel not in channels:
            reports.append("mirror: %s: not a channel of this repo; the pending request %s stays "
                           "and drain step 2 refuses it. Delete it by hand with no drain running"
                           % (channel, path))
    return reports


def notion_pages(docs: list[dict[str, Any]]) -> dict[str, str]:
    """Each team-scoped document's normalised `src` mapped to its Notion `page=` id.

    Only `team=True` ones: a team mirror's link must open for teammates, and
    a private page is as closed to them as the repository (sd:12093 review).
    """
    return {os.path.normpath(str(cfg["src"]).strip()): page for cfg in docs
            if isinstance(cfg.get("notion"), dict) and cfg["notion"].get("team") is True
            and isinstance(cfg.get("src"), str)
            and (page := notion_id(str(cfg["notion"].get("page", ""))))}


def mirror_request(repo: Path, home: Path, cfg: dict[str, Any],
                   target: dict[str, str], rev: str,
                   pages: dict[str, str] | None = None) -> dict[str, Any]:
    """The request `enqueue` writes for one document and one destination,
    before its fingerprint and any carried id. `pages` is `notion_pages`
    of every configured document, read for a team mirror's links."""
    out = str(cfg.get("out", "")).strip()
    src = str(cfg.get("src", "")).strip()
    # A routine brief (sd:5102, `brief_docs`) is a row, not a file: it carries
    # its text, and its source is the item. A writing piece's file (pack
    # sd:7243, `piece_docs`) carries its text too, and names its own source,
    # `sd:<item>/<file>`.
    brief = isinstance(cfg.get("content"), str)
    piece = brief and isinstance(cfg.get("source"), str)
    request = {
        # The repository, not the checkout: this is what `sd-status`
        # resolves a row against and what a carried id is compared on.
        # The three paths below are the checkout's, because that is where
        # the rendered files are.
        "repo": str(home),
        "revision": rev,
        "document": out,
        "title": cfg.get("title", out),
        "source": cfg["source"] if piece else "sd:%s" % cfg.get("item") if brief else str(repo / src) if src else "",
        # The pointer line's link, read from `origin` and never
        # composed by the drain; None where origin names no GitHub repo,
        # and on a team page, whose readers may not open a private repo
        # (sd:12111).
        "source_url": None if target.get("scope") == "team" else source_url(repo, src),
        "rendered": "" if brief else str(repo / DASHBOARD_DIR / (out + ".html")),
        # What the drain mirrors, read once here. The three paths
        # above say where it came from and where the copies sit;
        # none of them is what gets published. Joined here, once, for
        # every destination and so for the fingerprint too (sd:5872).
        "content": cfg["content"] if brief else repo_links(
            source_text(repo / src), repo, src,
            (pages or {}) if target.get("scope") == "team" else None) if src else "",
    }
    # A Notion page shows the Archify diagram as an image, and only it
    # (sd:6066): Drive and the served page keep the text as written.
    if not brief and target.get("destination") == "notion":
        request["content"], image = notion_diagram(request["content"])
        if image:
            request["image"] = image
    request["content"] = soft_wraps_joined(request["content"])
    request.update(target)
    request.update(designated_item(cfg)[0])
    if cfg.get("moves") is True:  # the drain moves a carried copy into the folder (pack sd:7243)
        request["moves"] = True
    return request


def designated_item(cfg: dict[str, Any]) -> tuple[dict[str, int], list[str]]:
    """`{"item": <n>}` for the sd item a DOCS entry names, and what was wrong.

    Where `delivered --url` lands the URL
    (sd:3514, sd:3979). Part of the fingerprint when present, so naming or
    changing an item queues the document once and the next drain records
    its URL there. A bad value is reported and not carried.
    """
    item = cfg.get("item")
    if item is None:
        return {}, []
    if type(item) is not int or item < 1:
        return {}, ["item= must be an sd item number such as 3465, not %r" % (item,)]
    return {"item": item}, []


def reverts_to_delivered(path: Path, name: str, digest: str) -> bool:
    """Whether writing `digest` over the request at `path` returns it to the
    generation a drain last delivered.

    Rewritten then and not withdrawn (sd:1991). A drain reads its request
    outside the queue lock, so the one being replaced may already be on the
    destination with its acknowledgement still to come -- or never coming,
    from a drain that stopped after writing. Withdrawn, that acknowledgement
    finds nothing and records nothing, every later render reads the receipt's
    old `delivered`, and the replaced text stays on the destination for good.
    Only a request left standing puts the delivered text back, at the cost of
    one rewrite of a mirror that may already match; this says that is why.
    """
    return path.exists() and load_record(receipts() / name).get("delivered") == digest


def record_queued(name: str, fields: dict[str, Any]) -> list[str]:
    """Record on the receipt what was just queued, or say why it could not.

    The request is written by then; only the memory of it is not, and the cost
    of that is one more queue of this document next time.
    """
    try:
        receipts().mkdir(parents=True, exist_ok=True)
        record = load_record(receipts() / name)
        record.update(fields)
        record.pop("fingerprint", None)
        # Only a routine brief records its container (sd:5122, `delivered_url`):
        # a document's receipt keeps the shape it had.
        if record.get("identity") is None:
            record.pop("identity", None)
        (receipts() / name).write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8")
    except OSError as problem:
        return ["mirror: cannot write receipt for %s (%s)" % (fields["document"], problem)]
    return []


def queued_report(out: str, target: str, what: str, carried: str, reverted: bool,
                  verb: str = "queued") -> str:
    """The line a render prints for a request it wrote, or would write."""
    notes = ""
    if carried:
        notes += ", updating the %s already recorded" % what
    if reverted:
        notes += ("; back to the delivered version, replacing a pending request "
                  "a drain may already hold")
    return "mirror: %s %s -> %s%s" % (verb, out, target, notes)
