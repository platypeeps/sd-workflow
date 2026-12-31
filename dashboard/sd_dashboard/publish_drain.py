"""Publish now (sd:5102): one headless drain of a document's mirror requests, by the pack's publication contract.

A Documents row posts `/api/publish/documents/publish-now` with `{"root", "file"}`, a Briefs row `/api/publish/briefs/publish-now` with
`{"item"}`. `start` runs in the POST, in the adversarial review's run shape (`adversarial.py`), and answers 202 at once:

1. The lock, `<state>/lock`, taken without waiting: a second drain while one holds it is a 409 naming the run.
2. The document's requests: `<key>.<out>.notion.json` and `<key>.<out>.drive.json` in the pack's `QUEUE` whose `repo`
   is this checkout. None is a 400: tick a destination first. One that carries `hold` (sd:16001) is never drained, as
   it may show a team page's readers a local path: the run names it `held`, and a document with no other request is a 400.
   One that cannot be read is held the same way, with `could not be read`: nobody can say what it carries.
3. The run's state file, `<state>/runs/<id>.json`, as `queued`, with each request's name and fingerprint, and the
   prompt beside it as `<id>.prompt.md`.
4. This file as a script, in a session of its own, holding the lock's descriptor.

The runner (`run`) marks the run `running` and pipes the prompt to `claude -p`, bounded at `DRAIN_SECONDS` (its process
group killed past it). The prompt names the contract's six drain steps and nothing else to do. The tools are the
allowlist below: Notion and Drive may search, read, create in a container and update; nothing deletes, moves, shares or
changes a permission. Edit covers the queue and, for a document, its checkout's research.conf.py; Bash covers the two
commands the steps name. The allowlist cannot pin a container: the prompt and the contract do. `--restricted` drops the
user's settings and the servers defined there, so the run loads its two servers alone (`servers`); without them it had
no Notion tool and left every request (sd:5942).

A trash request (an untick, sd:5489) adds two tools for that run only: Notion's `notion-delete-pages` and Drive's
`update_drive_file`, both of which move one copy to the trash, recoverably. The prompt then names the contract's trash
rule in place of "never trash". A drain with no trash request gets neither.

A Drive update (sd:7252), a Drive request that names its `file`, adds Drive's `get_doc_as_markdown` and
`update_drive_file`, the kit's `highlight` and Write to `sd-<run id>-*` names at the top of workspace-mcp's attachments
folder: the contract has an update read the Doc back, mark what changed since that
copy, and replace the body. The prompt names that step; its "never trash" still holds. A drain with no Drive update gets
none of the three, except `update_drive_file` for a trash request.

An image request (sd:6066), a Notion request whose `image` names the PNG of its Archify diagram, adds Notion's
`notion-create-file-upload` and the kit's `upload`, which sends that PNG to the upload Notion opened; the prompt names the
step that puts the image line `upload` prints in place of the request's marker. A drain with no image request gets
neither.

The outcome is read from the queue, not from the model: a request whose receipt says its fingerprint was delivered is
`delivered`, with the receipt's URL; any other is `left`, and the run is `failed`. A request left behind is the safe
state the contract's failure table recovers from at the next drain.

`status` answers `GET /api/publish/documents/publish-now/<id>` from the state file, as `adversarial.status` does.
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path

try:
    from .claude_env import SHELL_ENV
    from .publishing import held as hold_reason
except ImportError:  # run as a script by its own runner (`run`), so this folder is on sys.path
    from claude_env import SHELL_ENV
    from publishing import held as hold_reason

__all__ = ["DRAIN_SECONDS", "STARTUP", "alive", "allowed", "brief_request", "iso", "request", "run", "start", "status",
           "write_json"]

#: The bound on one drain, in seconds.
DRAIN_SECONDS = 900
#: How long a queued run may wait for its runner to say it started before it reads as failed.
STARTUP = 60
RUN_ID = re.compile(r"drain-[A-Za-z0-9._-]{1,60}-[0-9]{8}T[0-9]{6}Z")
#: The MCP tools the drain may call: look, read, create in a container, update. Server names as Claude Code knows them.
NOTION = ("notion-search", "notion-fetch", "notion-create-pages", "notion-update-page")
DRIVE = ("search_drive_files", "list_drive_items", "get_doc_content", "create_drive_folder", "import_to_google_doc",
         "create_doc", "batch_update_doc", "modify_doc_text", "insert_doc_elements")
#: What a trash request adds, for that drain only (sd:5489): each moves one copy to the trash, where it can be restored.
TRASH_TOOLS = ("mcp__notion__notion-delete-pages", "mcp__workspace-mcp__update_drive_file")
#: What a Drive update adds, for that drain only (sd:7252): the read-back and the replace; the kit's `highlight` marks.
UPDATE_TOOLS = ("mcp__workspace-mcp__get_doc_as_markdown", "mcp__workspace-mcp__update_drive_file")
#: What an image request adds, for that drain only (sd:6066): an upload Notion opens; the kit's `upload` sends the PNG.
IMAGE_TOOLS = ("mcp__notion__notion-create-file-upload",)
#: `SHELL_ENV` (claude_env) sources ~/.config/shell/env.sh and maps its CUSTOM_ token (sd:5791).
CLAUDE = (SHELL_ENV + 'ulimit -S -n 65536 2>/dev/null; '
          'exec "${CLAUDE_BIN:-$(command -v claude || echo "$HOME/.local/bin/claude")}" -p --model sonnet '
          '--restricted --no-session-persistence --tools "Read,Edit,Write,Bash" --add-dir "$1" "$2" "$3" "$6" --allowedTools "$4" '
          '--strict-mcp-config --mcp-config "$5"')
STEP5_DOC = "write `page=` or `file=` into {conf}, on the entry the request names; change nothing else in it."
#: A brief's designation is its item's `fields.publish`; step 6 records the URL on that item (`fields.published`), and the
#: delivered URL carries into the same container on the next publish; it no longer pins the copy, so the drain writes no file.
STEP5_BRIEF = ("skip it: this is a routine brief, and step 6 records the URL on its item; "
               "the delivered URL carries into the same container next time.")
PROMPT = """Drain these mirror requests by the publication contract, {contract},
section "How an outward mirror is updated", steps 1 to 6. Read that section first, then follow it exactly.

Requests, one JSON file each:
{requests}

Read each file first. A request with a `hold` field is not drained, whatever the field holds: write nothing outward for
it, leave the file, and report its `hold` text as the reason it is left.

- Step 2: read the channels setting with `{sd_db} repo channels {checkout}`.
- Step 4: write the id into the request file above.
- Step 5: {step5}
- Step 6: run `{kit} delivered <request file name> <fingerprint> --url <url>`.
{image}{update}
Write only in the container the request resolves to. {never} A request you cannot finish stays in the queue as it is.
End with one line per request: `<request file name>: delivered <url>`, `<request file name>: trashed` or
`<request file name>: left: <reason>`.
"""
NEVER = "Never delete, move, trash or share a page or file, and change no permission."
#: For a drain that holds an image request (sd:6066): the contract's image step, with the kit's verb spelled out.
#: sd:15785: the authorization is one line on the kit's stdin, never an argument, which a process list shows. The
#: command's lines start at the margin: a heredoc ends only on a line that is its word alone.
IMAGE = ("- Step 3, the image: a request with `image` follows the contract's \"A Notion request with an image\": call "
         "`notion-create-file-upload`, then run the three lines below as one Bash call, with the URL it returned and "
         "the value of the authorization header it returned as the one line between the two `AUTH` lines. Never pass "
         "that value as an argument.\n"
         "{kit} upload <request file name> <upload_url> <<'AUTH'\n<authorization>\nAUTH\n"
         "  Write the content with the line `upload` printed in place of the line `{marker}`. An upload that fails "
         "leaves the request; never write the page with the marker in it.\n")
#: For a drain that holds a Drive update (sd:7252): the contract's "An update marks what changed", with the kit spelled out.
DRIVE_UPDATE_STEP = ("- Step 3, a Drive request that names its `file`: follow the contract's \"An update marks what changed\". Read "
          "the Doc with `get_doc_as_markdown` (`comment_mode: \"none\"`) and Write it to `{work}previous.md`, Write the "
          "request's `content` to `{work}content.md`, run `{kit} highlight --previous {work}previous.md --since "
          "\"<time>\" {work}content.md {work}marked.html`, then replace the body with `update_drive_file`, `file_path` "
          "`{work}marked.html` and `source_format: \"html\"`. A read or a highlight that fails leaves the request.\n")
#: For a drain that holds a trash request: the contract's section, and nothing beyond the one copy.
NEVER_BUT_TRASH = ("A request with `action: \"trash\"` follows the contract's section \"An unticked destination moves its copy "
                   "to the trash\" in place of steps 3 to 5, and step 6 without `--url`. Trash only the one copy each such "
                   "request names; never delete, move, trash or share anything else, and change no permission.")


def state_dir() -> Path:
    """`st_state_dir publish-drain`: what runs write and nobody edits."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "system" / "publish-drain"


def iso(now: datetime.datetime) -> str:
    return now.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_json(path: Path, document: dict) -> None:
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(partial, path)


def allowed(queue: Path, checkout: Path | None, sd_db: str, kit: str, trash: bool = False, image: bool = False,
            work: str | None = None) -> str:
    """The `--allowedTools` value: the MCP allowlist (with `TRASH_TOOLS` when `trash`, `IMAGE_TOOLS` when `image`,
    `UPDATE_TOOLS` and Write to names starting `work` for a Drive update), Read, Edit on the queue and the conf (None for a brief), and
    the two commands, with `upload` when `image` and `highlight` for a Drive update."""
    tools = [f"mcp__notion__{name}" for name in NOTION] + [f"mcp__workspace-mcp__{name}" for name in DRIVE]
    tools += list(TRASH_TOOLS) if trash else []
    tools += list(IMAGE_TOOLS) if image else []
    tools += [tool for tool in UPDATE_TOOLS if tool not in tools] if work else []
    tools += ["Read", f"Edit(/{queue}/**)", *([f"Edit(/{checkout / 'research.conf.py'})"] if checkout else []),
              f"Bash({sd_db} repo channels *)", f"Bash({kit} delivered *)", *([f"Bash({kit} upload *)"] if image else []),
              *([f"Write(/{work}*)", f"Bash({kit} highlight *)"] if work else [])]
    # Comma-separated: a Bash rule holds spaces, and claude reads the list by commas as well as spaces.
    return ",".join(tools)


def servers() -> str:
    """The `--mcp-config` value: notion and workspace-mcp, the servers `allowed` names. notion finds the login claude
    stored under its name, so no credential reaches argv (sd:5764)."""
    return json.dumps({"mcpServers": {
        "notion": {"type": "http", "url": "https://mcp.notion.com/mcp"},
        "workspace-mcp": {"type": "http", "url": os.environ.get("WORKSPACE_MCP_URL", "http://127.0.0.1:8083/mcp")}}})


def _requests(queue: Path, checkout: Path, out: str) -> list[dict]:
    """This document's pending Notion and Drive requests: name, path, fingerprint and why it is held, if it is."""
    from . import publishing

    found: list[dict] = []
    for channel in publishing.OUTWARD:
        path = queue / f"{publishing.repo_key(checkout)}.{out}.{channel}.json"
        record = publishing._record(path)
        if why := _unread(path):
            found.append({"name": path.name, "path": str(path), "channel": channel, "hold": why})
        elif record and publishing._same(record.get("repo"), checkout):
            found.append({"name": path.name, "path": str(path), "channel": channel,
                          "hold": publishing.held(record),
                          "fingerprint": record.get("fingerprint"), "trash": record.get("action") == publishing.TRASH,
                          "image": isinstance(record.get("image"), dict),
                          # A Drive request naming its file replaces that Doc's body (sd:7252); a trash request only trashes.
                          "update": channel == "drive" and record.get("action") != publishing.TRASH
                          and bool(str(record.get("file") or "").strip())})
    return found


def start(connection, checkout: Path, out: str, *, brief: bool = False, now: datetime.datetime | None = None,
          spawn=subprocess.Popen):
    """Steps 1 to 4 above: `(202, run)`, or `(409, {"error"})` while a drain holds the lock. `brief` drains a routine
    brief's requests, whose designation is no file (`STEP5_BRIEF`)."""
    from . import pack_bin, publishing

    now = now or datetime.datetime.now(datetime.timezone.utc)
    kit = publishing.kit()
    queue = kit.QUEUE
    state = state_dir()
    runs = state / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    handle = open(state / "lock", "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            return 409, {"error": f"A drain is already running (run {handle.read().strip() or 'unknown'}); one runs "
                                  f"at a time. Wait for it to finish, then press Publish now again."}
        requests = _requests(queue, checkout, out)
        if not requests:
            raise ValueError(f"Nothing is queued for {out}: tick Drive or Notion under Publish to first.")
        held = [r for r in requests if r["hold"]]
        requests = [r for r in requests if not r["hold"]]
        if not requests:
            raise ValueError(f"Nothing was sent for {out}: " + "; ".join(f"{r['name']} is held: {r['hold']}" for r in held)
                             + ". The next render that is queued replaces it.")
        label = re.sub(r"[^A-Za-z0-9._-]", "-", Path(out).name)[:60].strip("-.") or "x"
        run_id = f"drain-{label}-{now.astimezone(datetime.timezone.utc):%Y%m%dT%H%M%SZ}"
        record = runs / f"{run_id}.json"
        if record.exists():
            return 409, {"error": f"Run {run_id} started this second; press Publish now again in a moment."}
        bin_dir = pack_bin()
        command, pack = publishing.kit_command()
        sd_db, script = f"{bin_dir / 'sd'} db", f"{sys.executable} {command}"
        contract = bin_dir.parent / "skills" / "_shared" / "references" / "publication-contract.md"
        prompt = runs / f"{run_id}.prompt.md"
        trash = any(r["trash"] for r in requests)
        image = any(r.get("image") for r in requests)
        # A Drive update writes its read-back, content and marked copy where workspace-mcp reads a file_path: the top
        # level of its attachments folder (a subfolder is unverified), each name prefixed with the run id.
        # The research plugin names that folder (sd:16369).
        folder = work = None
        if any(r.get("update") for r in requests):
            try:
                slides = publishing.kit("sd_research_slides")
            except publishing.NoEngine:  # a research plugin on interface 1: its engine loaded above, so only this is missing
                from . import research_slides as slides
            folder = slides.attachments()
            folder.mkdir(parents=True, exist_ok=True)
            work = f"{folder}/sd-{run_id}-"
        prompt.write_text(PROMPT.format(
            contract=contract,
            requests="\n".join(f"- {r['path']}" for r in requests), sd_db=sd_db, checkout=checkout, kit=script,
            step5=STEP5_BRIEF if brief else STEP5_DOC.format(conf=checkout / "research.conf.py"),
            never=NEVER_BUT_TRASH if trash else NEVER,
            image=IMAGE.format(kit=script, marker=kit.IMAGE_MARKER) if image else "",
            update=DRIVE_UPDATE_STEP.format(kit=script, work=work) if work else ""), encoding="utf-8")
        document = {"id": run_id, "state": "queued", "reason": None, "checkout": str(checkout), "out": out,
                    "queue": str(queue), "receipts": str(kit.receipts()), "references": str(contract.parent),
                    "requests": requests, "held": held, "results": None, "prompt": str(prompt),
                    "allowed": allowed(queue, None if brief else checkout, sd_db, script, trash, image, work),
                    "work": str(folder) if folder else None,
                    "servers": servers(),
                    "timeout": DRAIN_SECONDS,
                    "started": iso(now), "finished": None, "pid": None}
        write_json(record, document)
        handle.seek(0)
        handle.truncate()
        handle.write(run_id)
        handle.flush()
        try:
            from . import runner_environment
            runner = spawn([sys.executable, str(Path(__file__).resolve()), "run", str(record), str(handle.fileno())],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           pass_fds=(handle.fileno(),), start_new_session=True, cwd=str(state),
                           env={**runner_environment(), **pack})
        except OSError as problem:
            write_json(record, {**document, "state": "failed", "reason": f"the runner did not start: {problem}",
                                "finished": iso(datetime.datetime.now(datetime.timezone.utc))})
            raise
        # Reaped here when it ends, so a long-lived server keeps no zombie.
        threading.Thread(target=runner.wait, name=f"publish drain {run_id}", daemon=True).start()
        return 202, public(document)
    finally:
        handle.close()


def request(values: dict, *, config_path=None, repo_root=None):
    """The POST's checks: `{root, file}` naming a research document the page lists; the start as a write."""
    from . import documents, documents_screen, publishing

    if set(values) != {"root", "file"} or not all(isinstance(values[k], str) for k in values):
        raise ValueError("Send the document's root and file.")
    if documents.resolve(values["root"], values["file"], config_path, repo_root) is None:
        raise ValueError(f"No document {values['root']}/{values['file']} is served: read the documents again.")
    root = next((r for r in documents.roots(config_path, repo_root) if r.key == values["root"]), None)
    checkout = documents_screen._checkout(root) if root else None
    if checkout is None or not (checkout / "research.conf.py").is_file():
        raise ValueError("Only a research-kit document is mirrored: its checkout holds no research.conf.py.")
    outs = [out for out in publishing.choices(checkout)["docs"] if f"{Path(out).name}.html" == values["file"]]
    if len(outs) != 1:
        raise ValueError(f"research.conf.py has no single literal entry rendering {values['file']}.")
    return lambda connection: start(connection, checkout, outs[0])


def brief_request(values: dict):
    """POST /api/publish/briefs/publish-now: `{item}` naming a routine brief; the start as a write."""
    from . import publishing

    if set(values) != {"item"} or type(values["item"]) is not int:
        raise ValueError("Send the brief's item.")

    def write(connection):
        try:
            row, checkout, _ = publishing._brief(connection, values["item"])
        except publishing.Refused as refused:
            raise ValueError(str(refused)) from None
        return start(connection, checkout, row["title"], brief=True)

    return write


def public(document: dict) -> dict:
    """What a page reads: the state file less the runner's own fields."""
    return {key: value for key, value in document.items()
            if key not in ("pid", "allowed", "servers", "timeout", "prompt", "receipts", "references")}


def alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def status(run_id: str, *, now: datetime.datetime | None = None):
    """`(status, document)` for one run; a run whose runner is gone without an outcome reads failed."""
    if not RUN_ID.fullmatch(run_id):
        return 404, {"error": "No such drain run."}
    try:
        document = json.loads((state_dir() / "runs" / f"{run_id}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 404, {"error": "No such drain run."}
    except (OSError, ValueError) as problem:
        return 503, {"error": f"The state of run {run_id} could not be read: {problem}"}
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if document["state"] == "running" and not alive(document.get("pid")):
        document.update(state="failed", reason=f"the runner (pid {document.get('pid')}) stopped without recording an "
                                               f"outcome; the queue still holds what was not delivered")
    elif document["state"] == "queued":
        started = datetime.datetime.fromisoformat(document["started"].replace("Z", "+00:00"))
        if (now - started).total_seconds() > STARTUP:
            document.update(state="failed", reason=f"the runner never started within {STARTUP} s")
    return 200, public(document)


def _record(path: Path) -> dict:
    """`publishing._record`, here because the runner runs this file alone: the JSON object at `path`, or `{}`."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _unread(path: Path) -> str:
    """Why the request at `path` could not be read, or `""` for one that reads and for none (sd:16001)."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as problem:
        return f"could not be read ({type(problem).__name__})"
    return "" if isinstance(value, dict) else "could not be read (not a JSON object)"


def outcome(document: dict) -> tuple[list[dict], str | None]:
    """Each request's result from the queue and its receipt, and the run's failure reason (None when all delivered)."""
    results, left, held = [], [], [(r["name"], r["hold"]) for r in document.get("held", [])]
    for asked in document["requests"]:
        receipt = _record(Path(document["receipts"]) / asked["name"])
        pending = _record(Path(asked["path"]))
        if asked.get("trash") and asked["fingerprint"] and receipt.get("trashed") == asked["fingerprint"]:
            newer = bool(pending) and pending.get("fingerprint") != asked["fingerprint"]
            results.append({"name": asked["name"], "state": "trashed", "url": None,
                            "newer": "a tick queued the copy again; the next drain writes it" if newer else None})
        elif asked["fingerprint"] and receipt.get("delivered") == asked["fingerprint"]:
            newer = bool(pending) and pending.get("fingerprint") != asked["fingerprint"]
            results.append({"name": asked["name"], "state": "delivered", "url": receipt.get("url"),
                            "newer": "a render queued newer content; the next drain writes it" if newer else None})
        elif "hold" in pending:  # marked while the drain ran
            held.append((asked["name"], hold_reason(pending)))
        elif why := _unread(Path(asked["path"])):
            held.append((asked["name"], why))
        else:
            results.append({"name": asked["name"], "state": "left", "url": None, "newer": None})
            left.append(asked["name"])
    results += [{"name": name, "state": "held", "url": None, "newer": None} for name, _ in held]
    reasons = [f"left in the queue: {', '.join(left)}; the next drain picks them up"] if left else []
    if held:
        reasons.append("held, not sent: " + "; ".join(f"{name}: {why}" for name, why in held)
                       + "; the next render that is queued replaces it")
    return results, "; ".join(reasons) or None


def run(record: Path, lock: int | None = None) -> int:
    """The runner: claude on the prompt, then the outcome from the queue; 0 when every request was delivered."""
    document = json.loads(record.read_text(encoding="utf-8"))
    document.update(state="running", pid=os.getpid())
    write_json(record, document)
    log = record.with_suffix(".log")
    argv = ["sh", "-c", CLAUDE, "sh", document["queue"], document["checkout"], document["references"], document["allowed"],
            # A run queued before sd:5942 names no servers: it loads none and leaves its requests, as it did then.
            document.get("servers", '{"mcpServers": {}}'),
            # A Drive update's attachments folder (sd:7252), which Read already reaches; Write stays scoped to the run's
            # prefix by its rule. Any other run names the references again, which adds nothing.
            document.get("work") or document["references"]]
    with open(log, "w", encoding="utf-8") as sink, open(document["prompt"], encoding="utf-8") as prompt:
        child = subprocess.Popen(argv, stdin=prompt, stdout=sink, stderr=subprocess.STDOUT, cwd=document["checkout"],
                                 start_new_session=True, pass_fds=(lock,) if lock is not None else ())
        try:
            code = child.wait(timeout=document["timeout"])
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:  # EPERM: macOS for an exiting group, or a sandbox (sd:7900)
                child.kill()
            child.wait()
            code = None
    results, reason = outcome(document)
    if code is None:
        reason = f"the drain did not end within {document['timeout']} s; its process group was killed" + (
            f"; {reason}" if reason else "")
    elif code != 0 and reason:
        said = [line for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
        reason = f"claude exited {code}" + (f" ({said[-1][:300]})" if said else "") + f"; {reason}"
    document.update(state="failed" if reason else "done", reason=reason, results=results,
                    finished=iso(datetime.datetime.now(datetime.timezone.utc)))
    # Claude has exited, so this is the lock's last descriptor: free it before the write a page reads as settled.
    if lock is not None:
        os.close(lock)
    write_json(record, document)
    return 1 if reason else 0


if __name__ == "__main__":
    # `run <state file> <lock descriptor>`: the descriptor stays open, unread, until this process and claude exit.
    if len(sys.argv) != 4 or sys.argv[1] != "run":
        sys.exit("usage: publish_drain.py run <state file> <lock descriptor>")
    sys.exit(run(Path(sys.argv[2]), int(sys.argv[3])))
