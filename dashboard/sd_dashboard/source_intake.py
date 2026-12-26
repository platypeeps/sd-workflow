"""Add sources to a research checkout's ledger from the Research page's Sources tab (sd:5112).

The operator pastes URLs or drops files; this module writes one ledger row per source, deterministically, with no
model in the loop, and lands it through the merge lane. It never writes the operator's checkout:

1. A dropped file is first staged, `POST /api/research/intake/file` with the raw bytes, under
   `<state>/system/source-intake/staged/<sha256>`; the JSON request names it by that hash. The server's JSON bound is
   64 KiB, so a file never rides in it.
2. `POST /api/research/intake` fetches `origin`, adds a worktree outside `~/repos` on a fresh branch
   `source-intake/<stamp>` at `origin/main`, and reads the ledger there: the first registry file (the Research page's
   `REGISTRIES` order) with a table headed by a Grade column.
3. Each source becomes one row in that table's own columns: the next free S-ID when the first column is an ID, the
   grade `U` (added, not yet read), the title and link, and "added <day>, not yet read" in the notes cell. A URL's
   title is the page's `<title>`, through the source review's bounded fetch, else its host and path. A file keeps its
   name, and lives in `10-sources/files/`, or, over `FILE_BYTES`, under the bulk storage root
   (`sd config get sd.bulk_storage_root`) as `<root>/<repository>/sources/`, linked from the row.
4. A URL the ledger already holds, or a file whose SHA-256 a stored file has, is refused by name, and so is the whole
   request: nothing is written.
5. It commits (`Authored-with: script`), files an item with `--ref source-intake:<stamp>`, and enqueues the branch
   with `sd-ship lane enqueue --deliver`. A failure before the item undoes the worktree, its branch and any bulk copy;
   a failed enqueue keeps the commit and the item, notes the item with the reason, and answers the line that retries.

The source review (`adversarial`'s `source` kind, sd:5101) then reads each new row and recommends its real grade.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

__all__ = ["FILE_BYTES", "READING", "STAGE_BYTES", "add", "request", "stage", "state_dir", "stored_name"]

#: The general ledger for a source no topic checkout fits (sd:5112 decision): the default target.
READING = "research/reading"
#: A file larger than this is not committed; it goes under the bulk storage root, and the row links it there.
FILE_BYTES = 5 * 1024 * 1024
#: The largest file the stage takes, and how long a staged file no request used is kept.
STAGE_BYTES = 200 * 1024 * 1024
STAGE_DAYS = 1
#: An upload's bounds: one wait on the socket, and the whole upload; a client that drips bytes trips the second.
STAGE_READ_SECONDS = 30
STAGE_SECONDS = 900
#: Sources one request may add, one title fetch's bound (the source review's fetch, cut shorter), and all of a
#: request's title fetches together: past it, a URL is named by its host and path without a fetch.
SOURCES = 20
TITLE_SECONDS = 8
TITLES_SECONDS = 30
TITLE_CHARS = 120
#: The files a drop may hold: what a ledger row can cite and the source review can read.
SUFFIXES = (".pdf", ".md", ".markdown", ".html", ".htm", ".txt")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
SHA = re.compile(r"[0-9a-f]{64}")
#: Where a checkout keeps its source ledger, in the order the Research page shows them.
REGISTRIES = ("SOURCES.md", "10-sources/registry.md", "10-sources/references.md")
#: A checkout key: its path under REPO_ROOT, one group deep. The first character rules out `.` and `..`.
KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,99})?")
LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")
BARE = re.compile(r"<(https?://[^>\s]+)>")
GIT_SECONDS = 60
ENQUEUE_SECONDS = 180
#: The lane's bounds (`sd_ship_body.LINE_LIMIT`, `TITLE_LIMIT`): `lane enqueue` refuses a longer line (sd:11631).
LINE_LIMIT = 72
TITLE_LIMIT = 63


def repo_root() -> Path:
    """The folder the research checkouts sit under, as the collectors walk it."""
    return Path(os.environ.get("REPO_ROOT", "~/repos")).expanduser()


def research_checkout(root: Path, key: str) -> Path | None:
    """The research checkout a key names: `collect_research`'s walk, one group deep, so no other path is read."""
    repo = root / key
    if not KEY.fullmatch(key):
        return None
    # The walk's guard: a linked group, checkout or config is never read. REPO_ROOT itself may be a link, as the walk allows.
    conf = repo / "research.conf.py"
    if ("/" in key and repo.parent.is_symlink()) or repo.is_symlink() or conf.is_symlink() or not conf.is_file():
        return None
    return repo if repo.resolve().is_relative_to(root.resolve()) else None


#: What a stored source opens as (sd:11630): the kinds Add source stores, and how each is served. HTML is sandboxed: a
#: fetched page runs no script on the dashboard's origin.
SOURCE_TYPES = {".pdf": "application/pdf", ".md": "text/plain; charset=utf-8", ".markdown": "text/plain; charset=utf-8",
                ".txt": "text/plain; charset=utf-8", ".htm": "text/html; charset=utf-8", ".html": "text/html; charset=utf-8"}


def source_file(root: Path, key: str, file: str, bulk: Path | None) -> Path | None:
    """The stored source a ledger row links (sd:11630): a path under the checkout, or an absolute one under
    `<bulk>/<checkout name>/`, where Add source keeps a large file. None for any other path, kind or a missing file."""
    repo = research_checkout(root, key)
    if repo is None or not file or "\0" in file or Path(file).suffix.lower() not in SOURCE_TYPES:
        return None
    if file.startswith("/") and bulk is None:
        return None
    base = bulk / repo.name if file.startswith("/") and bulk is not None else repo
    try:
        target = (base / file).resolve(strict=True)
        inside = target.is_relative_to(base.resolve(strict=True))
    except (OSError, RuntimeError):
        return None
    return target if inside and target.is_file() else None


def _cell(text: str, limit: int = 200) -> str:
    """Markdown cell text as plain text: links keep their label, emphasis and code marks go."""
    text = LINK.sub(r"\1", text)
    text = BARE.sub(r"\1", text)
    text = re.sub(r"~~(.*?)~~", r"\1", text)
    text = re.sub(r"(\*\*|__|`|\*)", "", text).replace("\\|", "|").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _url(cells: list[str]) -> str:
    for cell in cells:
        match = LINK.search(cell) or BARE.search(cell) or re.search(r"https?://[^\s|)>]+", cell)
        if match:
            url = match.group(2) if match.re is LINK else match.group(1) if match.re is BARE else match.group(0)
            return url if len(url) <= 400 else ""
    return ""


def _row(line: str) -> list[str]:
    body = line.strip()
    body = body[1:] if body.startswith("|") else body
    body = body[:-1] if body.endswith("|") else body
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", body)]


def source_key(url: str) -> str:
    """The key a link and a ledger row share: the URL without its fragment or a trailing slash."""
    return url.strip().split("#", 1)[0].rstrip("/")


def _wrap(text: str) -> str:
    """`text` with each paragraph and `- ` list entry wrapped at `LINE_LIMIT`; a long word is broken."""
    return "\n".join(textwrap.fill(line, LINE_LIMIT, subsequent_indent="  " if line.startswith("- ") else "",
                                    break_on_hyphens=False) if line else ""
                     for line in text.split("\n"))


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "system" / "source-intake"


def _state() -> Path:
    """`state_dir` under the name it had before sd:15864. This module's own code calls this one: a plugin's test patches
    `_state` and then stages through `stage`, so a patch of either name moves the folder."""
    return state_dir()


def stored_name(raw: str, suffixes: tuple[str, ...] = SUFFIXES) -> str:
    """A dropped file's name as stored: letters, digits, dot, dash and underscore, the rest dashes; its suffix kept."""
    base = os.path.basename(raw or "").strip()
    stem, suffix = os.path.splitext(base)
    if suffix.lower() not in suffixes:
        raise ValueError(f"{base or 'A file'} is not one of {', '.join(suffixes)}, so it is not added.")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._")[:100] or "source"
    return stem + suffix.lower()


def stage(name: str, length: str, stream, *, suffixes: tuple[str, ...] = SUFFIXES,
          limit: int = STAGE_BYTES) -> tuple[int, dict]:
    """Keep one dropped file's bytes under its SHA-256 until a request names it; `(status, document)`.

    Each page's `Upload` stages here, with its own `suffixes` and `limit` (sd:6690, sd:13737)."""
    if not length.isdigit() or not 0 < int(length) <= limit:
        return 400, {"error": f"A dropped file is 1 byte to {limit / (1024 * 1024):g} MB."}
    try:
        stored = stored_name(unquote(name), suffixes)  # the page sends it URI-encoded: a header carries ASCII only
    except ValueError as problem:
        return 400, {"error": str(problem)}
    folder = _state() / "staged"
    folder.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - STAGE_DAYS * 86400
    for old in folder.iterdir():
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
    digest, left, deadline = hashlib.sha256(), int(length), time.monotonic() + STAGE_SECONDS
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".part-", delete=False) as sink:
        try:
            while left:
                if time.monotonic() > deadline:
                    raise OSError(f"the upload took longer than {STAGE_SECONDS} s")
                # read1: whatever has arrived, so the deadline is checked between drips (the server bounds each wait).
                chunk = stream.read1(min(left, 1 << 20))
                if not chunk:
                    raise OSError("the upload ended before its length")
                digest.update(chunk)
                sink.write(chunk)
                left -= len(chunk)
        except OSError:
            Path(sink.name).unlink(missing_ok=True)
            raise
    sha = digest.hexdigest()
    os.replace(sink.name, folder / sha)
    return 200, {"sha256": sha, "size": int(length), "name": stored}


def request(values: dict, who: str):
    """`POST /api/research/intake`: `{target?, urls?, files?}`, checked here, written by `add` on the connection."""
    if not set(values) <= {"target", "urls", "files"}:
        raise ValueError("Adding sources takes a target, urls and files, and nothing else.")
    target = values.get("target") or READING
    urls, files = values.get("urls") or [], values.get("files") or []
    if not isinstance(target, str) or not isinstance(urls, list) or not isinstance(files, list):
        raise ValueError("Adding sources takes a checkout key, a list of URLs and a list of staged files.")
    if not urls and not files:
        raise ValueError("Paste a URL or drop a file to add a source.")
    if len(urls) + len(files) > SOURCES:
        raise ValueError(f"Add at most {SOURCES} sources at once.")
    for url in urls:
        if not isinstance(url, str) or len(url) > 400 or not re.fullmatch(r"https?://[^\s/|<>]+[^\s|<>]*", url):
            raise ValueError(f"{str(url)[:80]!r} is not an http or https address.")
    for one in files:
        if not isinstance(one, dict) or not {"name", "sha256"} <= set(one) <= {"name", "sha256", "size"} or not SHA.fullmatch(str(one["sha256"])):
            raise ValueError("Each file is the name and sha256 the drop's upload answered.")
    return lambda connection: add(connection, target=target, urls=urls, files=files, who=who)


def _git(directory: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, timeout=GIT_SECONDS,
                          check=False)
    if done.returncode:
        raise OSError(f"git {args[0]} in {directory} failed: {(done.stderr or done.stdout).strip()[-300:]}")
    return done.stdout.strip()


def _title(url: str, deadline: float) -> str:
    """The page's `<title>` through the source review's bounded fetch, else the URL's host and path; no fetch starts
    with under a second left before `deadline`, the request's title budget."""
    from . import adversarial

    left = min(TITLE_SECONDS, deadline - time.monotonic())
    found = re.search(r"^Its title: (.+)\.$", adversarial._fetch(url, seconds=left), re.MULTILINE) if left >= 1 else None
    parts = urlsplit(url)
    title = found.group(1) if found else (parts.netloc + parts.path.rstrip("/"))
    return re.sub(r"\s+", " ", title).replace("|", "-").replace("[", "(").replace("]", ")")[:TITLE_CHARS].strip()


def _bulk_root() -> Path | None:
    from . import pack_call

    value = pack_call("sd_lib", "core_setting", "bulk_storage_root")
    return Path(value).expanduser() if value else None


def _unfenced(text: str) -> list[str]:
    """Each line stripped, and a fenced block's lines blank: an example of a table is not the ledger (sd:15370)."""
    fence, out = "", []
    for line in map(str.strip, text.splitlines()):
        mark = re.match(r"`{3,}(?!.*`)|~{3,}", line)
        out.append("" if fence or mark else line)
        if not fence and mark:
            fence = mark.group()
        elif mark and mark.group() == line and line.startswith(fence):
            fence = ""
    return out


def _table(work: Path):
    """The ledger file and table rows are added to: `(path, heads, line after its last row, all lines)`."""
    for name in REGISTRIES:
        path = work / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        lines, seen = text.splitlines(), _unfenced(text)
        for i in range(len(lines) - 1):
            head, rule = seen[i], seen[i + 1]
            if head.startswith("|") and re.fullmatch(r"\|[\s:|-]+\|?", rule):
                heads = [_cell(h).lower() for h in _row(head)]
                if "grade" in heads:
                    end = i + 2
                    while end < len(lines) and seen[end].startswith("|"):
                        end += 1
                    return path, heads, end, lines
    raise ValueError(f"No ledger in {work.name} has a table with a Grade column ({', '.join(REGISTRIES)}).")


def _table_rows(text: str):
    """The cells of each row under a table's header: no fenced line, and no prose with a pipe (sd:15370). A table may
    leave out its outer pipes (sd:2414); a blank line, a heading or a fence ends it."""
    table, lines = False, _unfenced(text)
    for line, below in zip(lines, [*lines[1:], ""], strict=True):
        if not line or re.match(r"#{1,6}\s", line):
            table = False
        elif "|" in line and table:
            yield _row(line)
        elif "|" in line:
            table = "-" in below and bool(re.fullmatch(r"[\s:|-]+", below)) and (line.startswith("|") or "|" in below)


def _cells(heads: list[str], *, sid: str, title: str, link: str, day: str) -> str:
    """One row in the table's own columns (sd:5112): ID, Grade, Source, Link and notes are found by their headings."""
    out = ["—"] * len(heads)
    taken = set()
    if heads[0] in ("id", "#"):
        out[0] = sid
        taken.add(0)
    grade = heads.index("grade")
    out[grade] = "U"
    taken.add(grade)
    linked = next((k for k, h in enumerate(heads) if h in ("link", "url") and k not in taken), None)
    source = next((k for k, h in enumerate(heads) if k not in taken and k != linked and
                   re.match(r"(source|doc|document|title|name|reference)\b", h)), None)
    if source is None:
        source = next(k for k in range(len(heads)) if k not in taken and k != linked)
    out[source] = f"[{title}]({link})" if linked is None else title
    taken.add(source)
    if linked is not None:
        out[linked] = f"[link]({link})"
        taken.add(linked)
    free = [k for k in range(len(heads)) if k not in taken]
    if free:
        note = next((k for k in free if re.search(r"status|note", heads[k])), free[-1])
        out[note] = f"added {day}, not yet read"
    return "| " + " | ".join(out) + " |"


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def add(connection, *, target: str, urls: list, files: list, who: str) -> dict:
    """Write the rows in a fresh worktree, commit, file the item and enqueue it; see the module's steps."""
    from sd_db import paths, repos, workflow, writes

    from . import server
    from .queue_screen import _run, command, conventional

    checkout = research_checkout(repo_root(), target)
    if checkout is None:
        raise workflow.WorkflowError(f"{target} is not a research checkout under the repo root")
    home = repos.row_for(connection, checkout)
    if home is None:
        raise workflow.WorkflowError(f"{target} is not a registered repository (see sd db repo list), so its ledger "
                                     f"cannot land through the lane")
    staged = _state() / "staged"
    for one in files:
        if not (staged / one["sha256"]).is_file():
            raise workflow.WorkflowError(f"{one['name']} was not staged, or its stage expired; drop it again")
    named = [stored_name(one["name"]) for one in files]
    big = [one for one in files if (staged / one["sha256"]).stat().st_size > FILE_BYTES]
    bulk = _bulk_root() if big else None
    if big and bulk is None:
        raise workflow.WorkflowError(f"{big[0]['name']} is over {FILE_BYTES // (1024 * 1024)} MB and no bulk storage "
                                     f"root is set (sd config set sd.bulk_storage_root <folder>), so it is not added")
    shelf = bulk / checkout.name / "sources" if bulk else None

    _git(checkout, "fetch", "-q", "origin")
    base = _git(checkout, "rev-parse", "--verify", "origin/main^{commit}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    branch, work = f"source-intake/{stamp}", Path.home() / "worktrees" / f"{checkout.name}-source-intake-{stamp}"
    work.parent.mkdir(parents=True, exist_ok=True)
    _git(checkout, "worktree", "add", "-q", "-b", branch, str(work), base)
    copied: list[Path] = []
    filed = None
    try:
        ledger, heads, end, lines = _table(work)
        # Every ledger of the checkout, not just the one the rows go in: the claim map reads an S-ID checkout-wide.
        texts = {name: (work / name).read_text(encoding="utf-8") for name in REGISTRIES
                 if (work / name).is_file()}
        held = {source_key(url): name for name, text in texts.items() for row in _table_rows(text)
                if (url := _url(row[1:]))}
        files_dir = work / "10-sources" / "files"
        # ponytail: hashes every stored file on each add, and S-IDs count from origin/main, so two adds queued at once can
        # take one S-ID; keep a hash index beside the files, or allocate from the lane's queue, if either starts to bite.
        stored = [path for folder in (files_dir, shelf) if folder and folder.is_dir()
                  for path in folder.iterdir() if path.is_file()]
        hashes = {_sha(path): path.name for path in stored}
        # Names compare case-folded: a case-insensitive disk holds Report.txt and report.txt as one file.
        taken = {path.name.casefold() for path in stored}
        # Each source is checked against what the checkout holds and against the sources before it in this batch.
        refused, urls_seen, shas_seen, names_seen = [], {}, {}, set()
        for url in urls:
            key = source_key(url)
            if key in held:
                refused.append(f"{url} (already in {held[key]})")
            elif key in urls_seen:
                refused.append(f"{url} (the same source as {urls_seen[key]})")
            urls_seen.setdefault(key, url)
        for one, name in zip(files, named, strict=False):
            sha, folded = one["sha256"], name.casefold()
            if sha in hashes:
                refused.append(f"{name} (the same file as {hashes[sha]})")
            elif sha in shas_seen:
                refused.append(f"{name} (the same file as {shas_seen[sha]}, dropped with it)")
            elif folded in taken:
                refused.append(f"{name} (another file has that name)")
            elif folded in names_seen:
                refused.append(f"{name} (another file dropped with it is stored under that name)")
            shas_seen.setdefault(sha, name)
            names_seen.add(folded)
        if refused:
            raise workflow.WorkflowError(f"Not added, and nothing was written: {', '.join(refused)}")
        numbers = [int(m.group(1)) for text in texts.values() for line in text.splitlines()
                   if (m := re.match(r"\|\s*S(\d+)\b", line.strip()))]
        next_id = max(numbers, default=0) + 1
        day = stamp[:4] + "-" + stamp[4:6] + "-" + stamp[6:8]
        added, new, titles = [], [], time.monotonic() + TITLES_SECONDS
        for url in urls:
            title = _title(url, titles)
            new.append(_cells(heads, sid=f"S{next_id}", title=title, link=url, day=day))
            added.append({"kind": "url", "title": title, "key": source_key(url), "id": f"S{next_id}"})
            next_id += 1
        for one, name in zip(files, named, strict=False):
            source = staged / one["sha256"]
            if source.stat().st_size > FILE_BYTES:
                shelf.mkdir(parents=True, exist_ok=True)
                place = shelf / name
                shutil.copyfile(source, place)
                copied.append(place)
                link, key = (f"<{place}>" if " " in str(place) else str(place)), f"file:{place}"
            else:
                files_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, files_dir / name)
                relative = os.path.relpath(files_dir / name, ledger.parent)
                link, key = relative, f"file:{(files_dir / name).relative_to(work).as_posix()}"
            new.append(_cells(heads, sid=f"S{next_id}", title=name, link=link, day=day))
            added.append({"kind": "file", "title": name, "key": key, "id": f"S{next_id}", "bulk": key.startswith("file:/")})
            next_id += 1
        if heads[0] in ("id", "#"):
            for one in added:
                one["key"] = one["key"] if one["kind"] == "url" else f"id:{one['id']}"
        else:
            for one in added:
                one.pop("id")
        ledger.write_text("\n".join(lines[:end] + new + lines[end:]) + "\n", encoding="utf-8")
        _git(work, "add", "-A")
        summary = f"Add {len(added)} source{'s' if len(added) > 1 else ''} to {target}'s ledger"
        # The lane's title: a Conventional Commit within its bound (sd:11631).
        subject = textwrap.shorten(f"docs(sources): add {len(added)} source{'s' if len(added) > 1 else ''} "
                                   f"to {target}", TITLE_LIMIT, placeholder="...")
        listed = "\n".join(f"- {one['title']}" for one in added)
        # Filed before the commit, so the commit's trailer closes it.
        filed = server.capture_ref(connection, ref=f"source-intake:{stamp}", who=who, title=summary,
                                   body=f"{listed}\n\nWorktree: {work}", repo=home["path"])
        item = filed["item"]["id"]
        _git(work, "commit", "-q", "-m", subject, "-m", _wrap(
             f"Added from the Research page's Sources tab as grade U, not yet read (source-intake:{stamp}):"
             f"\n\n{listed}"), "-m", f"Authored-with: script\nCloses: sd:{item}")
        head = _git(work, "rev-parse", "HEAD")
    except BaseException:
        for place in copied:
            place.unlink(missing_ok=True)
        subprocess.run(["git", "-C", str(checkout), "worktree", "remove", "--force", str(work)], capture_output=True,
                       timeout=GIT_SECONDS, check=False)
        subprocess.run(["git", "-C", str(checkout), "branch", "-D", branch], capture_output=True, timeout=GIT_SECONDS,
                       check=False)
        if filed is not None:  # its commit failed: the item says so, for the operator to close
            writes.add_note(connection, filed["item"]["id"], "comment",
                            f"Not committed: the intake stopped after filing this item; {work} and {branch} "
                            f"are removed, so add the sources again and close this item with a reason")
            connection.commit()
        raise
    for one in files:
        (staged / one["sha256"]).unlink(missing_ok=True)
    body = _state() / f"{stamp}.md"
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text(_wrap(f"## Summary\n\nsd:{item}: {summary}, as grade U rows, not yet read. The source review "
                          f"on the Research page grades each one.\n\n{listed}\n\n## Test plan\n\nLedger rows and "
                          f"source files only; the gate runs the repository's check.") + "\n", encoding="utf-8")
    argv = [command("sd-ship"), "-C", str(work), "lane", "enqueue", "--item", str(item), "--title",
            conventional(subject, "docs"), "--body-file", str(body), "--deliver"]
    answer = _run(argv, ENQUEUE_SECONDS)
    enqueued = answer.get("exit") == 0 and answer.get("ok") is not False
    if not enqueued:
        reason = answer.get("error") or answer.get("message") or f"exit {answer.get('exit')}"
        writes.add_note(connection, item, "comment",
                        f"Not enqueued: {reason}. The commit {head[:12]} is in {work}; retry with: {shlex.join(argv)}")
        connection.commit()
    return {"item": item, "branch": branch, "worktree": str(work), "head": head, "ledger": ledger.relative_to(work).as_posix(),
            "repo": paths.key(str(home["path"])), "added": added, "enqueued": enqueued,
            "error": "" if enqueued else f"Not enqueued: {reason}. sd:{item} names the line that retries."}


#: The name plugins imported before it had a public one (sd:15864): an installed plugin still imports it.
_name = stored_name
