"""A build run supervisor's diagnostics and its heartbeat thread (pack sd:13599).

Part of the `build_run` family, split by verb (pack sd:11310); it imports `build` and no sibling.

- `Heart` beats the run from a thread of its own, on its own connection, while the child the
  supervisor waits on still has a live process group and is inside its deadline. The main thread's
  beat stays; the thread keeps a live child's run fresh while the main thread is held up (a lock
  past every retry, a `ps` or a hub read that hangs), and beats nothing for a child whose group
  reads gone or that ran past its deadline: a stuck supervisor then goes stale and the reap
  takes it, as before.
- `diagnose_signals` prints who stopped a supervisor and where its threads were, then lets the
  signal act as it would have.
- `process_tree` and `last_tool_call` are what a timed-out child's run records before its group
  is ended: 6 of 7 timed-out runs in 14 days named nothing more than the timeout (ruling #125401).
"""

from __future__ import annotations

import faulthandler
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from . import build
from .build_run_base import HUB_FAULTS

#: The signals that end a supervisor with no word of their own; SIGINT already prints a traceback.
SIGNALS = (signal.SIGTERM, signal.SIGHUP)
#: How much of a timed-out child's process tree and last tool call a run's detail keeps.
TREE_MAX = 2400
ROW_MAX = 200
CALL_MAX = 600
#: How much of the stream log's tail `last_tool_call` reads.
TAIL_BYTES = 1 << 20


def say(text: str) -> None:
    """One diagnostic line on stderr, which the tick sends to the run's `<run>.supervisor.log`."""
    try:
        print(f"sd: {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):  # a closed stderr loses the line, never the run
        pass


class Heart:
    """The run's beat from a thread: `watch` names the child, `unwatch` drops it, `stop` ends the thread.

    `connect()` opens the thread's own connection, once, on the first beat: an sqlite3 connection
    refuses a second thread. A beat that fails (a hub fault, a lock) is no beat and no verdict: the
    thread tries again at the next one, and the main thread's beat and the reap are unchanged.
    """

    def __init__(self, connect: Callable[[], Any], ident: str, *, beat_seconds: float, probe: Any,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.connect, self.ident, self.beat_seconds, self.probe, self.clock = connect, ident, beat_seconds, probe, clock
        self.lock = threading.Lock()
        self.child: tuple[int, float] | None = None
        self.said: set[tuple[int, str]] = set()
        self.stopping = threading.Event()
        self.connection: Any = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self.loop, name=f"sd-heart-{self.ident}", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=max(self.beat_seconds, 1.0) + 10.0)

    def watch(self, pgid: int, deadline: float) -> None:
        with self.lock:
            self.child = (pgid, deadline)

    def unwatch(self) -> None:
        with self.lock:
            self.child = None

    def loop(self) -> None:
        try:
            while not self.stopping.wait(self.beat_seconds):
                self.pulse()
        finally:
            if self.connection is not None:
                try:
                    self.connection.close()
                except Exception:  # noqa: BLE001 - a close that fails leaves nothing to undo
                    pass

    def pulse(self) -> str:
        """One beat when the watched child earns it: `idle`, `late`, `gone`, `unknown`, `beat` or `ended`."""
        with self.lock:
            child = self.child
        if child is None:
            return "idle"  # between children the main thread beats as it goes
        pgid, deadline = child
        if self.clock() >= deadline:
            self.once(pgid, "late", f"build run {self.ident}: child group {pgid} ran past its deadline and the "
                                    f"supervisor has not ended it; the thread beats no more")
            return "late"
        live = self.probe.group(pgid)
        if live is not True:
            if live is False:
                self.once(pgid, "gone", f"build run {self.ident}: child group {pgid} reads gone while the "
                                        f"supervisor still waits on it; the thread beats no more")
            return "gone" if live is False else "unknown"
        try:
            if self.connection is None:
                self.connection = self.connect()
            beaten = build.beat(self.connection, self.ident)
        except (*HUB_FAULTS, sqlite3.Error, OSError) as fault:
            self.once(pgid, "fault", f"build run {self.ident}: the heartbeat thread's beat failed: {fault}")
            return "unknown"
        return "beat" if beaten else "ended"

    def once(self, pgid: int, kind: str, text: str) -> None:
        if (pgid, kind) not in self.said:
            self.said.add((pgid, kind))
            say(text)


def diagnose_signals(describe: Callable[[], str]) -> Callable[[], None]:
    """Name each `SIGNALS` signal and every thread's stack on stderr before it acts; the undo.

    The handler writes nothing to the database: it runs between two bytecodes of the main thread,
    which may hold a transaction. It then puts back the handler it replaced and sends the signal
    again, so the process ends as it would have, with the signal's exit status. Off the main
    thread no handler can be set, and nothing is changed.
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    try:
        faulthandler.enable(file=sys.stderr, all_threads=True)
    except (OSError, ValueError, AttributeError):  # a stderr with no file descriptor
        pass
    before: dict[int, Any] = {}

    def handler(signum: int, frame: Any) -> None:
        try:
            say(f"{describe()} got {signal.Signals(signum).name} from outside; its threads were at:")
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        except Exception:  # noqa: BLE001 - the diagnostic must never keep the signal from acting
            pass
        previous = before.get(signum, signal.SIG_DFL)
        signal.signal(signum, previous)
        if callable(previous):
            previous(signum, frame)
        elif previous != signal.SIG_IGN:
            os.kill(os.getpid(), signum)

    for signum in SIGNALS:
        before[signum] = signal.signal(signum, handler)

    def undo() -> None:
        for signum, previous in before.items():
            if signal.getsignal(signum) is handler:
                signal.signal(signum, previous)
    return undo


def process_tree(groups: Collection[int]) -> str:
    """`ps` rows (pid, parent, group, elapsed, command) of every process in `groups`; why, when unread."""
    try:
        done = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,etime=,command="], capture_output=True,
                              text=True, timeout=10, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as fault:
        return f"process tree unread: {type(fault).__name__}"
    if done.returncode != 0:
        return f"process tree unread: ps exited {done.returncode}"
    wanted = {str(group) for group in groups}
    rows = []
    for line in done.stdout.splitlines():
        fields = line.split(None, 4)
        if len(fields) >= 4 and fields[2] in wanted:
            row = " ".join(fields)  # a claude child's command holds its whole prompt
            rows.append(row if len(row) <= ROW_MAX else row[:ROW_MAX] + " ...")
    text = "\n".join(rows) if rows else "no process left in its groups"
    return text if len(text) <= TREE_MAX else text[:TREE_MAX] + " ..."


def last_tool_call(log: Path, offset: int = 0) -> str | None:
    """The last tool call a claude child's stream log shows from `offset`, and whether its result came;
    None when it shows none. A log that does not read says so: unread is not "no call"."""
    try:
        with open(log, "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(offset, size - TAIL_BYTES))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError as fault:
        return f"stream log unread: {type(fault).__name__}"
    call: dict | None = None
    answered: set[str] = set()
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        message = record.get("message") if isinstance(record, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for part in content if isinstance(content, list) else ():
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use":
                call = part
            elif part.get("type") == "tool_result" and isinstance(part.get("tool_use_id"), str):
                answered.add(part["tool_use_id"])
    if call is None:
        return None
    named = json.dumps(call.get("input"), sort_keys=True, ensure_ascii=False)
    named = named if len(named) <= CALL_MAX else named[:CALL_MAX] + " ..."
    state = "its result came" if call.get("id") in answered else "no result yet"
    return f"{call.get('name')} {named} ({state})"
