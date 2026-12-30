"""`dashboard.sh serve --sample` (sd:15849): the dashboard on a throwaway home that holds sample rows.

Two processes. The parent makes a temporary folder and starts the child with that folder as HOME and a short list of
other variables, since a module may read the environment as it loads. The child makes the database, writes the rows and
serves them on a free port. The parent holds the child's stdin open: however the parent ends, the child reads the end
of it and stops. The parent then removes the folder.

The child does not use `server.main`, so it loads no plugin, asks no model and resumes no command. `refused` is what
keeps a press inside the folder: the one POST door (`server.Dashboard._post`) asks it about every request. `reads` is
what keeps this machine off the pages: the GET door asks it, and the reads it lets through take `fleet` and `MACHINE`
in place of the fleet child, the gate slots, the load and the installed `sd-ship`. `sample_walk` is the one thing here that
starts commands: it takes one sample task to its merge.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import sample_walk

#: What the child gets of the caller's environment. No `XDG_*`, `SD_*` or `REPO_ROOT`: one may name the real database.
PASSED = ("PATH", "LANG", "TERM", "TMPDIR")
#: The names that can point a store away from HOME; the child refuses to start with one set.
ELSEWHERE = ("XDG_", "SD_", "REPO_ROOT")
#: The folder's name, which the child looks for before it writes.
FOLDER_PREFIX = "sd-sample-"
#: No launchd job carries it, so the sample's job inventory finds none of this machine's.
LABEL_PREFIX = "local.sd-sample"
#: How long the child has to end once its stdin closed.
STOP_SECONDS = 10

#: The writes a visitor may press, each to the sample's own database. A route that is not here is refused, a new one too.
ALLOWED = re.compile(r"/api/(?:items(?:/[1-9][0-9]{0,18}(?:/status|/notes)?)?|notes/[1-9][0-9]{0,18}/resolve|snooze|sample/walk)")
OFF = "Sample data: this control is off. Install sd to use it."

#: The reads that answer from the sample's own database and folder. Any other is refused, a new one too: Machines, for one,
#: reads this machine's processes and jobs. `test_a_page_that_is_on_touches_only_the_sample` watches each one here.
READS = re.compile(
    r"/api/(?:now|queue(?:/builds|/runner)?|tasks(?:/[1-9][0-9]{0,18}|/sweep/status)?|items/[1-9][0-9]{0,18}/capture-context"
    r"|capture-repos|palette|activity(?:/wins)?|reports|messages"
    r"|documents|designs|usage(?:/strip)?"
    r"|contributions(?:/page)?|shadow/state|today/github|github/(?:dependabot|tracked)|settings|help|sample/walk)")
OFF_PAGE = "Sample data: this page is off. It would show your machine or its files. Install sd to use it."
#: What Help shows for a value it reads from this machine.
OFF_VALUE = "off in a sample"
#: Queue's three probes of this machine (`queue_screen.document`), each as a quiet machine answers it.
MACHINE = {
    "gates": lambda: {"running": 0, "cap": 2, "waiting": 0},
    "load": lambda: {"load1": 1.0, "load5": 1.0, "load15": 1.0, "trend": "steady"},
    "retry": lambda: {"retry": False, "requeue": False, "requeue_off": OFF},
}

REPOS = ("garden-planner", sample_walk.REPO)
#: Title, priority, days until due (None: no date), repository, the statuses it moves through, its notes.
ROWS = (
    ("Renew the certificate of the example site", 1, -2, 0, (), ()),
    ("Answer the two open questions about the import format", 2, -1, 1, (), ()),
    ("Remove the unused export button", 3, -3, 0, (), ()),
    ("Add a frost warning to the planting calendar", 2, None, 0, ("in_progress",),
     ("The forecast read works. The warning still needs its text.",)),
    ("Import recipes from a text file", 2, None, 1, ("in_progress",),
     ("The parser reads titles and steps.", "Next: amounts such as 1 1/2 cups.")),
    ("Check the new search on a phone", 2, 0, 1, (), ()),
    (sample_walk.TITLE, 3, 4, 1, (), ()),
    ("Draw the beds to scale", 3, 6, 0, (), ()),
    ("Sort the plants by month", 3, None, 0, ("in_progress", "done"), ("Shipped. The list opens on this month.",)),
)


def refused(path: str, payload: dict | None = None) -> bool:
    """Whether a sample answers 403 to this POST: by its address, then by a body that would start something."""
    if not ALLOWED.fullmatch(path):
        return True
    if payload is None:
        return False
    if path == "/api/items":
        return bool({"fix", "build", "ref"} & set(payload))
    return path.endswith("/status") and payload.get("status") == "ready"


def reads(path: str) -> bool:
    """Whether a sample answers a GET that is no page and no asset."""
    return READS.fullmatch(path) is not None


def fleet(area: str) -> dict:
    """`fleet.collect`'s answer for a machine with no other checkout and no session."""
    if area == "repos":
        return {"root": "", "rootExists": True, "repos": [], "counts": {"repos": 0, "dirty": 0, "ahead": 0, "unread": 0}}
    return {"root": "", "rootExists": True, "worktrees": [], "processes": [], "processes_error": "", "abandoned": 0,
            "counts": {"worktrees": 0, "processes": 0}}


def seed(connection, home: Path) -> int:
    """The sample rows, through the calls the dashboard's own controls use, so a schema change breaks a test.

    The number of the row that `sample_walk` moves is the answer."""
    from sd_db import repos, workflow

    checkouts = []
    for name in REPOS:
        folder = home / "repos" / name
        subprocess.run(["git", "init", "--quiet", "-b", "main", str(folder)], check=True, stdin=subprocess.DEVNULL, timeout=60)
        checkouts.append(repos.add(connection, folder))
    connection.commit()
    walked = 0
    today = datetime.now(UTC).date()  # the day Today's Needs you counts from
    for title, priority, days, repo, statuses, notes in ROWS:
        due = None if days is None else (today + timedelta(days=days)).isoformat()
        item = workflow.capture_task(connection, title=title, priority=priority, due=due, repo=checkouts[repo],
                                     who="sample")["item"]["id"]
        walked = item if title == sample_walk.TITLE else walked
        for note in notes:
            workflow.add_item_note(connection, item, body=note, who="sample")
        for status in statuses:
            workflow.change_status(connection, item, status, who="sample")
    return walked


def child() -> int:
    """Serve HOME, which the parent made, until stdin ends. Any other HOME may hold a real database: write nothing there."""
    home = Path.home()
    if (not home.name.startswith(FOLDER_PREFIX) or not home.is_dir() or any(home.iterdir())
            or any(name.startswith(ELSEWHERE) for name in os.environ)):
        print("sd-dashboard: the sample writes only to the empty folder it makes itself; "
              "start it with dashboard.sh serve --sample", file=sys.stderr, flush=True)
        return 2
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C reaches the whole terminal; the parent ends this process
    import sd_db
    from sd_db.migrate import initialise

    from . import server

    try:
        database = initialise().path
        connection = sd_db.connect(database)
        try:
            walk = sample_walk.current = sample_walk.Walk(connection, home, seed(connection, home))
        finally:
            connection.close()
        served = server.build(database, port=0, sample=True)
    except Exception as problem:  # noqa: BLE001 - said in one line; the parent removes what was made
        print(f"sd-dashboard: the sample did not start: {type(problem).__name__}: {problem}", file=sys.stderr, flush=True)
        return 1

    def end() -> None:
        sys.stdin.buffer.read()
        walk.stop()
        served.shutdown()

    threading.Thread(target=end, daemon=True, name="sd-sample-end").start()
    print(f"sd-dashboard with sample data on http://127.0.0.1:{served.server_address[1]}\n"
          "Ctrl-C stops it and removes everything it made.", flush=True)
    try:
        served.serve_forever()
    finally:
        served.server_close()
    return 0


def _interrupted(number, frame):
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["child"]:
        return child()
    if argv:
        print("usage: dashboard.sh serve --sample (it takes no other argument)", file=sys.stderr)
        return 2
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    for number in signals:
        signal.signal(number, _interrupted)
    try:
        with tempfile.TemporaryDirectory(prefix=FOLDER_PREFIX) as folder:
            home = os.path.realpath(folder)
            environment = {name: os.environ[name] for name in PASSED if name in os.environ}
            process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).with_name("bootstrap.py")), "sample", "child"],
                stdin=subprocess.PIPE, cwd=home, env={**environment, "HOME": home, "SYSTEM_TOOLS_LABEL_PREFIX": LABEL_PREFIX})
            assert process.stdin is not None  # PIPE above
            try:
                return process.wait()
            finally:
                for number in signals:  # a second Ctrl-C would leave the folder behind
                    signal.signal(number, signal.SIG_IGN)
                process.stdin.close()
                try:
                    process.wait(STOP_SECONDS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":  # pragma: no cover - the entrypoint
    raise SystemExit(main())
