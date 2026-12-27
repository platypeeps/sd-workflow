"""One way out for a message to the operator, and a record of each one (sd:15772).

A registered plugin declares its channels in its manifest (`channels`, `sd_main_manifest.validate_channels`): an id, a
label and the command that delivers one message. `notify_operator` hands a message to every channel in turn and
records what each said under the `pushed:<key>` watermark that `sd_db.today.push_due` already reads, so each key goes out once and
Activity's Notifications lists what went out, where, and whether it arrived. A message no channel took is recorded as
`unsent:<key>`, one row per key however often it is tried again.

With no channel declared, with `SD_NOTIFY` set, or with a machine config whose plugins do not read, the message goes to
the `notify` command, as it did before the hook: a machine whose plugins declare none loses nothing.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any

#: The most a channel's command may take, in seconds.
SECONDS = 30
#: The watermark of a message no channel took, beside `sd_db.today.PUSHED` for one that went out.
UNSENT = "unsent:"


def tried(connection: Any) -> dict[str, str]:
    """Each key that holds an `unsent:` mark, and when it was last tried: the mark's stamp, which each try renews."""
    return {row[0][len(UNSENT):]: row[1] for row in connection.execute(
        "SELECT key, timestamp FROM state WHERE kind = 'watermark' AND substr(key, 1, ?) = ?", (len(UNSENT), UNSENT))}


def channels(environ: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Each channel a registered plugin declares, in registry order: `{id, label, send, plugin, root}`. The registry is
    the machine config of `environ`, this process's own when None."""
    import sd_lib
    import sd_main_plugin

    found = []
    for entry in sd_main_plugin.described(sd_main_plugin.registry(sd_lib.machine_config(sd_lib.machine_config_path(environ)))):
        declared = entry.get("channels")
        for channel in declared if isinstance(declared, list) else []:
            found.append({**channel, "plugin": entry.get("prefix") or "", "root": entry.get("root")})
    return found


def _run(argv: list[str], *, timeout: float, **popen: Any) -> subprocess.CompletedProcess[bytes]:
    """One channel's program, leading a group of its own, with its output dropped: nothing reads it (sd:15861).

    At `timeout`, or an interruption, the whole group is ended (`sd_lib.end_group`) and the error raised. Killing the
    program alone left a wrapper's child running: it could still deliver a message recorded as not sent, which the
    next tick then sent again. A program that exits in time keeps what it started, as before: a sender it left
    running still delivers.
    """
    import sd_lib

    process = sd_lib.spawn_group(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **popen)
    try:
        sd_lib.release_term()  # a SIGTERM during the spawn is held until here, where the group can be ended (sd:5792)
        return subprocess.CompletedProcess(argv, process.wait(timeout=timeout))
    except BaseException:
        sd_lib.end_group(process)
        raise


#: Each reason `_declared` gave in this process: a tick with ten messages says it once (sd:15934).
_SAID: set[str] = set()


def _declared(env: dict[str, str]) -> list[dict[str, Any]]:
    """`channels(env)`, or none and one stderr line where the machine config or its `plugins` value does not read
    (sd:15934): the refusal ended the send, so a bad config kept every failure from the operator."""
    from sd_lib import ConfigError
    from sd_main_base import Refusal

    try:
        return channels(env)
    except (ConfigError, Refusal) as error:
        if str(error) not in _SAID:
            _SAID.add(str(error))
            print(f"sd notify: no plugin channel is read, so the notify command takes the message: {error}", file=sys.stderr)
        return []


def _filled(send: list[str], title: str, body: str) -> list[str]:
    """A channel's `send` with the message in it. One pass over each argument: a title that spells `{body}` is text, not
    a second place for the body.

    Before `--`, an argument the message starts with a hyphen gets a space in front, or the program reads it as an
    option (sd:15826).
    """
    message = {"{title}": title.replace("\0", ""), "{body}": body.replace("\0", "")}  # a dropped NUL can hide the hyphen
    argv = [re.sub(r"\{title\}|\{body\}", lambda found: message[found[0]], part) for part in send]
    options = send.index("--") if "--" in send else len(send)
    return [f" {part}" if at < options and part.startswith("-") and not send[at].startswith("-") else part
            for at, part in enumerate(argv)]


def deliver(title: str, body: str, *, environ: dict[str, str] | None = None) -> dict[str, str]:
    """Hand one message to each channel: `{channel id: "sent", or why it was not}`, the id as `<plugin>:<id>` where two
    plugins declare it. Empty when there is no way out.

    The `notify` command takes the message when no plugin declares a channel or `SD_NOTIFY` names the command; its
    outcome is the channel `notify`.
    """
    env = dict(os.environ if environ is None else environ)
    declared = [] if env.get("SD_NOTIFY") else _declared(env)
    if declared:
        # An id is unique in one manifest only (review of sd:15861): two plugins' same id shared one outcome, so a send
        # that failed hid one that worked. Where two declare an id, each is named by its plugin too.
        ids = [c["id"] for c in declared]
        ways = [(c["id"] if ids.count(c["id"]) == 1 else f"{c['plugin']}:{c['id']}",
                 _filled(c["send"], title, body), c.get("root")) for c in declared]
    else:
        notify = env.get("SD_NOTIFY") or shutil.which("notify", path=env.get("PATH"))
        # `--` ends the options: a body that starts with a hyphen is the message (sd:15964).
        ways = [("notify", [notify, "-t", title, "-c", "ntfy", "--", body], None)] if notify else []
    said: dict[str, str] = {}
    for name, argv, root in ways:
        program = argv[0] if os.sep in argv[0] else shutil.which(argv[0], path=env.get("PATH"))
        if not program:
            said[name] = f"not sent: {argv[0]} is not on PATH"
            continue
        try:
            # No argument may hold a NUL, and a failure text can (sd:15861): it is dropped, and the message goes out.
            done = _run([program, *(part.replace("\0", "") for part in argv[1:])], cwd=root or None, timeout=SECONDS,
                        env=env, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            said[name] = f"not sent: no answer in {SECONDS} s"
        except OSError as error:
            said[name] = f"not sent: {error.strerror or type(error).__name__}"
        else:
            said[name] = "sent" if done.returncode == 0 else f"not sent: exit {done.returncode}"
    return said


def _record(connection: Any, title: str, body: str, key: str, said: dict[str, str]) -> None:
    """What `deliver` said, kept: `pushed:<key>` once a channel took the message, else `unsent:<key>`. A key that goes
    out after a failed try loses its `unsent:` row in the same write.

    A watermark keeps one row per key, so a message tried again every tick stays one row.
    """
    import sd_lib
    sd_lib.import_sd_db()  # the gateway first, as for every sd_db import here
    from sd_db import today
    from sd_db.database import transaction
    from sd_db.writes import record_state

    landed = "sent" in said.values()
    with transaction(connection):
        record_state(connection, "watermark", key=(today.PUSHED if landed else UNSENT) + key,
                     body={"title": title, "body": body, "channels": said})
        if landed:  # the marks say what is true now: a message that went out is not unsent
            connection.execute("DELETE FROM state WHERE kind = 'watermark' AND key = ?", (UNSENT + key,))


def notify_operator(connection: Any, title: str, body: str, *, key: str,
                    environ: dict[str, str] | None = None) -> dict[str, str]:
    """`deliver`, then the record (`_record`). Nothing is recorded when there was no way out at all: the next call
    tries again."""
    said = deliver(title, body, environ=environ)
    if said:
        _record(connection, title, body, key, said)
    return said


def notify_verb(args: Any) -> int:
    """`sd notify TITLE [BODY] [--key KEY]`: one message through the hook, for a script or a job. Exit 1 when none took it.

    The send does not wait on the database (review of sd:15861): a script reports a database failure this way. Where
    the database does not open, or does not take the record, the message still goes out, the exit code is the
    send's, and one stderr line says the message is not recorded. A key cannot be read there, so it sends again.
    """
    import sqlite3

    import sd_lib
    sd_lib.import_sd_db()
    from sd_db import today
    from sd_db.database import connect, default_path
    from sd_db.errors import SdDbError

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = args.key or f"note:{stamp}-{hashlib.sha256((args.title + args.body).encode()).hexdigest()[:8]}"
    refusals = (OSError, sqlite3.Error, SdDbError)  # no file, a lock, another schema, a hub that does not answer
    connection, lost = None, ""
    try:
        try:
            connection = connect(default_path(), write=True)
            if args.key and connection.execute("SELECT 1 FROM state WHERE kind = 'watermark' AND key = ?",
                                               (today.PUSHED + key,)).fetchone():
                print(f"sd notify: {key} went out before; nothing sent")
                return 0
        except refusals as error:
            lost = str(error) or type(error).__name__
        said = deliver(args.title, args.body)
        if said and not lost:
            try:
                _record(connection, args.title, args.body, key, said)
            except refusals as error:
                lost = str(error) or type(error).__name__
    finally:
        if connection is not None:
            connection.close()
    for name, outcome in said.items():
        print(f"{name}: {outcome}")
    if not said:
        print("sd notify: no plugin declares a channel and no notify command is on PATH", file=sys.stderr)
    elif lost:
        print(f"sd notify: {key} is not recorded: {lost.splitlines()[0]}", file=sys.stderr)
    return 0 if "sent" in said.values() else 1
