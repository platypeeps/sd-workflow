"""Fixtures for `sd_notify` and `sd notify` (sd:15772): real manifests, a real database, and no real push.

Two shapes, as `tests/test_sd_plugin.py` keeps them apart. The verb runs `bin/sd` as a subprocess with `HOME` and
`XDG_CONFIG_HOME` pointed at a temporary directory, so the exit code and the lines asserted are the ones a job sees;
each channel there is a script the fixture wrote, which records its call in a file and reaches no network. `deliver`
and `notify_operator` run in this process with their runner (`sd_notify._run`) replaced, so a timeout or a program that will not
start costs no seconds and the arguments the runner was handed are read directly.

No case may send a message: every one either names its own script, replaces the runner, or runs with a `PATH` that
holds no `notify`.
"""

from __future__ import annotations

import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import sd_db

from tests.clean_env import clean_environment

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SD = REPO_ROOT / "bin" / "sd"
if str(REPO_ROOT / "lib" / "sd_pack") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "lib" / "sd_pack"))

import sd_lib  # noqa: E402
import sd_notify  # noqa: E402


class NotifyFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # Resolved, as `sd plugin add` stores the canonical path: /var is /private/var on macOS.
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.config_home = self.tmp / "config"
        self.calls = self.tmp / "calls.log"
        self.empty = self.tmp / "empty-path"
        self.empty.mkdir()

    def run_sd(self, *args: str, path: str = "/usr/bin:/bin", **extra: str) -> subprocess.CompletedProcess[str]:
        # `SD_NOTIFY` is emptied, not inherited: a developer's own would take every message here and send it.
        return subprocess.run(
            [sys.executable, str(SD), *args], capture_output=True, text=True, timeout=120,
            env=clean_environment(**{"PATH": path, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.config_home),
                                     "SD_NOTIFY": "", **extra}))

    def script(self, path: pathlib.Path, *, code: int = 0) -> pathlib.Path:
        """A stand-in for a channel's program: it records the folder it ran in and its arguments, then exits `code`."""

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "#!/bin/sh\n"
            f"{{ printf 'cwd=%s\\n' \"$(pwd -P)\"; for a in \"$@\"; do printf 'arg=%s\\n' \"$a\"; done; echo ==; }} "
            f">> {str(self.calls)!r}\nexit {code}\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def called(self) -> list[dict[str, object]]:
        """Each call a script recorded, oldest first: `{cwd, args}`."""

        if not self.calls.exists():
            return []
        found = []
        for block in self.calls.read_text(encoding="utf-8").split("==\n"):
            lines = block.splitlines()
            if lines:
                found.append({"cwd": lines[0].removeprefix("cwd="), "args": [line.removeprefix("arg=") for line in lines[1:]]})
        return found

    def plugin(self, folder: str, prefix: str, channels: object = None) -> pathlib.Path:
        root = self.tmp / folder
        root.mkdir(parents=True, exist_ok=True)
        body: dict[str, object] = {"prefix": prefix, "interface": 2}
        if channels is not None:
            body["channels"] = channels
        (root / "sd-plugin.json").write_text(json.dumps(body), encoding="utf-8")
        return root

    def registered(self, folder: str, prefix: str, channels: object = None) -> pathlib.Path:
        root = self.plugin(folder, prefix, channels)
        added = self.run_sd("plugin", "add", str(root))
        self.assertEqual(added.returncode, 0, added.stderr)
        return root

    def marks(self) -> dict[str, dict[str, object]]:
        """Each `pushed:` and `unsent:` watermark the database holds: key -> body. A second row of one key fails here."""

        connection = sd_db.connect(home=self.home, write=False)
        try:
            rows = connection.execute("SELECT key, body FROM state WHERE kind = 'watermark' ORDER BY id").fetchall()
        finally:
            connection.close()
        self.assertEqual(len(rows), len({row[0] for row in rows}), [row[0] for row in rows])
        return {row[0]: json.loads(row[1]) for row in rows}


class ChannelsRead(NotifyFixture):
    """`channels()`: every channel a registered plugin declares, read from its manifest through the machine config."""

    def test_each_registered_plugin_s_channels_are_listed_in_registry_order_with_their_plugin_and_folder(self) -> None:
        one = self.plugin("one", "aa", [{"id": "phone", "label": " Phone ", "send": ["bin/push", "{title}"]},
                                        {"id": "mail", "label": "Mail", "send": ["bin/mail", "{body}"]}])
        self.plugin("quiet", "bb")
        three = self.plugin("three", "cc", [{"id": "chat", "label": "Chat", "send": ["post", "{title}", "{body}"]}])
        config = {"plugins": [str(three), str(self.tmp / "quiet"), str(one)]}
        with mock.patch.object(sd_lib, "machine_config", return_value=config):
            found = sd_notify.channels()
        self.assertEqual(found, [
            {"id": "chat", "label": "Chat", "send": ["post", "{title}", "{body}"], "plugin": "cc", "root": str(three)},
            {"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"], "plugin": "aa", "root": str(one)},
            {"id": "mail", "label": "Mail", "send": ["bin/mail", "{body}"], "plugin": "aa", "root": str(one)}])

    def test_a_machine_with_no_plugin_or_none_that_declares_a_channel_has_no_channel(self) -> None:
        for config in ({}, {"plugins": [str(self.plugin("quiet", "bb"))]}):
            with self.subTest(config=config), mock.patch.object(sd_lib, "machine_config", return_value=config):
                self.assertEqual(sd_notify.channels(), [])

    def test_a_manifest_whose_channels_went_bad_since_add_gives_none_and_keeps_the_other_plugin_s(self) -> None:
        bad = self.plugin("bad", "aa", [{"id": "phone", "label": "Phone", "send": "bin/push"}])
        good = self.plugin("good", "bb", [{"id": "chat", "label": "Chat", "send": ["post"]}])
        with mock.patch.object(sd_lib, "machine_config", return_value={"plugins": [str(bad), str(good)]}):
            self.assertEqual([(c["plugin"], c["id"]) for c in sd_notify.channels()], [("bb", "chat")])


class TheEnvironment(NotifyFixture):
    """Review of sd:15861: `deliver` took an environment and read the plugin registry from this process's own."""

    def test_the_channels_are_those_of_the_environment_the_caller_gives(self) -> None:
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        environ = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.config_home)}
        ran: list[dict[str, object]] = []

        def runner(argv: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
            ran.append({"argv": list(argv), **options})
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        self.assertEqual([(c["plugin"], c["id"], c["root"]) for c in sd_notify.channels(environ)], [("aa", "phone", str(root))])
        with mock.patch.object(sd_notify, "_run", side_effect=runner):
            said = sd_notify.deliver("Lane failed", "sd:7", environ=environ)
        self.assertEqual((said, [(call["argv"], call["cwd"]) for call in ran]),
                         ({"phone": "sent"}, [(["bin/push", "Lane failed"], str(root))]))


class Delivery(NotifyFixture):
    """`deliver`: one message to each channel in turn, and what each said. The runner is replaced: nothing is started."""

    def setUp(self) -> None:
        super().setUp()
        self.bin = self.tmp / "bin"
        self.environ = {"PATH": str(self.bin)}
        self.ran: list[dict[str, object]] = []
        self.answers: dict[str, object] = {}

    def on_path(self, name: str) -> str:
        return str(self.script(self.bin / name))

    def runner(self, argv: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
        self.ran.append({"argv": list(argv), **options})
        answer = self.answers.get(pathlib.Path(argv[0]).name, 0)
        if isinstance(answer, BaseException):
            raise answer
        return subprocess.CompletedProcess(argv, answer, b"", b"")

    def deliver(self, declared: list[dict[str, object]], *, title: str = "Lane failed", body: str = "sd:7 at step gate",
                **environ: str) -> dict[str, str]:
        with mock.patch.object(sd_notify, "channels", return_value=declared) as read, \
                mock.patch.object(sd_notify, "_run", side_effect=self.runner):
            said = sd_notify.deliver(title, body, environ={**self.environ, **environ})
        self.read = read.call_count
        return said

    def test_a_channel_s_command_gets_the_title_and_the_body_and_runs_from_the_plugin_s_folder(self) -> None:
        push = self.on_path("push")
        root = str(self.tmp / "one")
        said = self.deliver([{"id": "phone", "label": "Phone", "plugin": "aa", "root": root,
                              "send": ["push", "--title={title}", "{body}", "{title}: {body}", "plain"]}])
        self.assertEqual(said, {"phone": "sent"})
        self.assertEqual(len(self.ran), 1)
        call = self.ran[0]
        self.assertEqual(call["argv"], [push, "--title=Lane failed", "sd:7 at step gate",
                                        "Lane failed: sd:7 at step gate", "plain"])
        self.assertEqual(call["cwd"], root)
        # No shell, no terminal to wait on, and a bound: one stalled channel may not hold a tick.
        self.assertNotIn("shell", call)
        self.assertIs(call["stdin"], subprocess.DEVNULL)
        self.assertEqual(call["timeout"], sd_notify.SECONDS)
        self.assertEqual(call["env"], self.environ)
        self.assertEqual(sorted(call), ["argv", "cwd", "env", "stdin", "timeout"])

    def test_a_program_named_by_a_path_is_run_as_written_from_the_plugin_s_folder(self) -> None:
        said = self.deliver([{"id": "phone", "label": "Phone", "plugin": "aa", "root": "/plugins/one",
                              "send": ["bin/push", "{title}"]}])
        self.assertEqual(said, {"phone": "sent"})
        self.assertEqual((self.ran[0]["argv"], self.ran[0]["cwd"]), (["bin/push", "Lane failed"], "/plugins/one"))

    def test_a_message_is_one_argument_whatever_it_holds(self) -> None:
        self.on_path("push")
        title, body = "a; rm -rf $HOME `x`", "two words\nand {title} --flag"
        self.deliver([{"id": "phone", "label": "Phone", "plugin": "aa", "root": None, "send": ["push", "{title}", "{body}"]}],
                     title=title, body=body)
        # The title lands first, so a body that spells `{title}` is not filled in a second time.
        self.assertEqual(self.ran[0]["argv"][1:], [title, body])
        self.assertIsNone(self.ran[0]["cwd"])

    def test_a_title_or_a_body_that_spells_the_other_s_placeholder_stays_as_written(self) -> None:
        """Both names are filled in one pass over the argument, so the text of one is never read for the other's."""
        self.on_path("push")
        title, body = "see {body} below", "under {title}, {body} and {title}"
        self.deliver([{"id": "phone", "label": "Phone", "plugin": "aa", "root": None,
                       "send": ["push", "{title}", "{body}", "{title} / {body} / {title}", "{titles} {Body} { title }"]}],
                     title=title, body=body)
        self.assertEqual(self.ran[0]["argv"][1:], [title, body, f"{title} / {body} / {title}", "{titles} {Body} { title }"])

    def test_every_channel_is_tried_and_each_says_why_it_did_not_send(self) -> None:
        for name in ("refuses", "stalls", "breaks", "works"):
            self.on_path(name)
        self.answers = {"refuses": 3, "stalls": subprocess.TimeoutExpired("stalls", sd_notify.SECONDS),
                        "breaks": PermissionError(13, "Permission denied")}
        declared = [{"id": name, "label": name, "plugin": "aa", "root": None, "send": [name, "{title}"]}
                    for name in ("refuses", "absent", "stalls", "breaks", "works")]
        said = self.deliver(declared)
        self.assertEqual(said, {"refuses": "not sent: exit 3", "absent": "not sent: absent is not on PATH",
                                "stalls": f"not sent: no answer in {sd_notify.SECONDS} s",
                                "breaks": "not sent: Permission denied", "works": "sent"})
        self.assertEqual(list(said), ["refuses", "absent", "stalls", "breaks", "works"])
        # The one not on PATH is never handed to the runner; each of the others is, the failing ones included.
        self.assertEqual([pathlib.Path(call["argv"][0]).name for call in self.ran], ["refuses", "stalls", "breaks", "works"])

    def test_a_declared_channel_keeps_the_message_off_the_notify_command(self) -> None:
        self.on_path("notify")
        self.on_path("push")
        said = self.deliver([{"id": "phone", "label": "Phone", "plugin": "aa", "root": None, "send": ["push", "{title}"]}])
        self.assertEqual(said, {"phone": "sent"})
        self.assertEqual([pathlib.Path(call["argv"][0]).name for call in self.ran], ["push"])

    def test_with_no_channel_declared_the_message_goes_to_notify_on_path_with_the_caller_s_arguments(self) -> None:
        notify = self.on_path("notify")
        self.assertEqual(self.deliver([]), {"notify": "sent"})
        self.assertEqual(self.ran[0]["argv"], [notify, "-t", "Lane failed", "-c", "ntfy", "--", "sd:7 at step gate"])
        self.assertIsNone(self.ran[0]["cwd"])

    def test_sd_notify_names_the_command_and_no_plugin_is_read(self) -> None:
        self.on_path("notify")
        named = str(self.script(self.tmp / "elsewhere" / "tell"))
        declared = [{"id": "phone", "label": "Phone", "plugin": "aa", "root": None, "send": ["push", "{title}"]}]
        self.assertEqual(self.deliver(declared, SD_NOTIFY=named), {"notify": "sent"})
        self.assertEqual(self.read, 0)
        self.assertEqual([call["argv"] for call in self.ran], [[named, "-t", "Lane failed", "-c", "ntfy", "--", "sd:7 at step gate"]])

    def test_a_message_that_starts_with_a_hyphen_is_never_a_channel_s_option(self) -> None:
        """sd:15826: a bare `{title}` or `{body}` handed the message to the program as an option. A space goes before it
        there; an argument that is no message, one after `--` and one the message does not start stay as written."""
        self.on_path("push")
        title, body = "\0-9 left the job", "--- a/file"
        self.deliver([{"id": "phone", "label": "Phone", "plugin": "aa", "root": None,
                       "send": ["push", "-t", "{title}", "--title={title}", "{body}", "--", "{title}", "{body}"]}],
                     title=title, body=body)
        self.assertEqual(self.ran[0]["argv"][1:], ["-t", " -9 left the job", "--title=-9 left the job", " --- a/file", "--",
                                                   "-9 left the job", body])

    def test_the_notify_command_gets_a_body_that_starts_with_a_hyphen_as_the_body(self) -> None:
        """sd:15964: with no `--` before it, the command read the body as options, refused it, and the message was lost."""
        notify = self.on_path("notify")
        self.deliver([], body="-9 left the job")
        self.assertEqual(self.ran[0]["argv"], [notify, "-t", "Lane failed", "-c", "ntfy", "--", "-9 left the job"])

    def test_the_notify_command_s_failure_is_the_notify_channel_s_answer(self) -> None:
        self.on_path("notify")
        self.answers = {"notify": 4}
        self.assertEqual(self.deliver([]), {"notify": "not sent: exit 4"})

    def test_with_no_channel_and_no_notify_command_there_is_no_way_out_and_nothing_runs(self) -> None:
        self.assertEqual(self.deliver([]), {})
        self.assertEqual(self.ran, [])


class TheProgram(NotifyFixture):
    """`deliver` with nothing replaced (sd:15861): a real script as the channel's program, and a short bound."""

    def program(self, text: str) -> dict[str, str]:
        path = self.tmp / "bin" / "tell"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{text}\n", encoding="utf-8")
        path.chmod(0o755)
        return {"PATH": "/usr/bin:/bin", "SD_NOTIFY": str(path)}

    def test_a_nul_in_a_title_or_a_body_is_dropped_and_the_message_goes_out(self) -> None:
        """No argument may hold a NUL: `subprocess` raised `ValueError`, which failed the dispatch tick that pushes."""
        environ = self.program(f"for a in \"$@\"; do printf 'arg=%s\\n' \"$a\"; done >> {str(self.calls)!r}")
        said = sd_notify.deliver("Build\0 blocked", "the \0review", environ=environ)
        self.assertEqual(said, {"notify": "sent"})
        self.assertEqual(self.calls.read_text(encoding="utf-8"), "arg=-t\narg=Build blocked\narg=-c\narg=ntfy\narg=--\narg=the review\n")

    def test_a_program_that_hangs_is_ended_with_everything_it_started(self) -> None:
        """Only the program itself was killed at the bound. A wrapper's child lived on and could still deliver a message
        recorded as not sent, which the next tick then sent again."""
        late = self.tmp / "late"
        environ = self.program(f"( sleep 1; echo delivered > {str(late)!r} ) &\nsleep 30")
        with mock.patch.object(sd_notify, "SECONDS", 0.2):
            said = sd_notify.deliver("Lane failed", "sd:7", environ=environ)
        self.assertEqual(said, {"notify": "not sent: no answer in 0.2 s"})
        time.sleep(1.5)
        self.assertFalse(late.exists(), "the program's child outlived the bound and delivered")

    def test_a_program_that_prints_a_lot_is_not_read(self) -> None:
        """Its output goes nowhere: nothing reads it, and a megabyte of it does not wait on a full pipe."""
        environ = self.program("head -c 1048576 /dev/zero; head -c 1048576 /dev/zero >&2; exit 4")
        self.assertEqual(sd_notify.deliver("Lane failed", "sd:7", environ=environ), {"notify": "not sent: exit 4"})

    def test_a_program_that_exits_in_time_keeps_the_sender_it_left_running(self) -> None:
        """Only a program past its bound loses its group: one that hands the send to a child and exits still delivers."""
        late = self.tmp / "late"
        environ = self.program(f"( sleep 0.5; echo delivered > {str(late)!r} ) > /dev/null 2>&1 &")
        self.assertEqual(sd_notify.deliver("Lane failed", "sd:7", environ=environ), {"notify": "sent"})
        time.sleep(1.5)
        self.assertEqual(late.read_text(encoding="utf-8"), "delivered\n")


class TheTick(NotifyFixture):
    """`sd_operations.push_failures` (sd:15861): the dispatch tick's pushes are bounded as a whole."""

    def setUp(self) -> None:
        super().setUp()
        sd_db.initialise(home=self.home)
        self.connection = sd_db.connect(home=self.home)
        self.addCleanup(self.connection.close)

    def pushed(self, text: str, seconds: float) -> tuple[list[str], list[str]]:
        """A tick with three failures due, less those pushed before, and `text` as the push program: the keys sent,
        and the marks left."""
        import sd_operations
        from sd_db import build, today

        program = self.tmp / "bin" / "tell"
        program.parent.mkdir(parents=True, exist_ok=True)
        program.write_text(f"#!/bin/sh\n{text}\n", encoding="utf-8")
        program.chmod(0o755)
        due = [{"key": f"build:{number}", "title": f"Build blocked: sd:{number}", "body": "x"} for number in (1, 2, 3)
               if f"pushed:build:{number}" not in self.marks()]  # as `push_due` leaves out what went out
        with mock.patch.object(sd_notify, "SECONDS", seconds), mock.patch.object(today, "push_due", return_value=due), \
                mock.patch.object(build, "lane_hosts", return_value=[None]):
            sent = sd_operations.push_failures(self.connection, {"PATH": "/usr/bin:/bin", "SD_NOTIFY": str(program)})
        return sent, sorted(self.marks())

    def test_a_channel_that_hangs_costs_the_tick_its_bound_once_not_once_for_each_due_message(self) -> None:
        self.assertEqual(self.pushed("sleep 30", 0.2), ([], ["unsent:build:1"]))

    def test_a_channel_that_refuses_at_once_stops_no_later_message(self) -> None:
        """Only time ends the loop: a message one channel will never take holds no other message back."""
        self.assertEqual(self.pushed("exit 4", 30), ([], ["unsent:build:1", "unsent:build:2", "unsent:build:3"]))
        self.assertEqual(self.pushed("exit 0", 30), (["build:1", "build:2", "build:3"],
                                                     ["pushed:build:1", "pushed:build:2", "pushed:build:3"]))

    def test_a_message_that_times_out_every_tick_does_not_go_first_every_tick(self) -> None:
        """Review of sd:15861: the due rows came in one order each tick, and the loop stops at the bound. A first message
        whose send hung each time took every tick, and the later ones waited until they aged out a day on."""
        hangs_on_one = 'case "$2" in *sd:1) sleep 30;; esac'
        self.assertEqual(self.pushed(hangs_on_one, 1), ([], ["unsent:build:1"]), "tick one: the bound, once")
        # Tick two: the message tried before goes last, so the two never tried go out before its bound is spent again.
        self.assertEqual(self.pushed(hangs_on_one, 1), (["build:2", "build:3"], ["pushed:build:2", "pushed:build:3", "unsent:build:1"]))
        self.assertEqual(self.pushed(hangs_on_one, 1), ([], ["pushed:build:2", "pushed:build:3", "unsent:build:1"]))

    def test_among_the_messages_tried_before_the_one_tried_longest_ago_goes_first(self) -> None:
        """A channel that was down for a tick leaves every message marked unsent. One that then hangs each time is tried
        last the tick after, so it does not hold the others as it did while it was first."""
        self.assertEqual(self.pushed("exit 4", 30), ([], ["unsent:build:1", "unsent:build:2", "unsent:build:3"]))
        for number in (1, 2, 3):  # the outage, some minutes ago: a mark's stamp is its last try, to the second
            self.connection.execute("UPDATE state SET timestamp = ? WHERE key = ?", (f"2026-09-01T10:0{number}:00+00:00", f"unsent:build:{number}"))
        self.connection.commit()
        hangs_on_one = 'case "$2" in *sd:1) sleep 30;; esac'
        self.assertEqual(self.pushed(hangs_on_one, 1)[0], [], "the oldest try is first, and hangs")
        self.assertEqual(self.pushed(hangs_on_one, 1), (["build:2", "build:3"], ["pushed:build:2", "pushed:build:3", "unsent:build:1"]))


class TheEnds(NotifyFixture):
    """sd:15855: a landing, a builder's end and a run over budget go out through the same tick as the failures, once
    each, and only while `sd.auto` names `push`. The push program is a script that records its arguments."""

    ORIGIN = "https://dashboard.example.ts.net:8443"

    def setUp(self) -> None:
        super().setUp()
        sd_db.initialise(home=self.home)
        self.connection = sd_db.connect(home=self.home)
        self.addCleanup(self.connection.close)
        self.program = self.script(self.tmp / "bin" / "tell")
        self.environ = {"PATH": "/usr/bin:/bin", "SD_NOTIFY": str(self.program), "HOME": str(self.home),
                        "XDG_CONFIG_HOME": str(self.config_home)}
        self.item = sd_db.create_item(self.connection, title="A private title", kind="task")
        self.failed = sd_db.create_item(self.connection, title="Failed", kind="task")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        for entry, item, status in (("e1", self.item, "merged"), ("e2", self.failed, "failed")):
            self.connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                    (f"lane:v1:example-owner/app:{entry}", stamp,
                                     json.dumps({"id": entry, "item": item, "status": status, "step": "prepare"})))
        self.connection.commit()

    def switch(self, value: str) -> None:
        done = self.run_sd("config", "set", "sd.auto", value)
        self.assertEqual(done.returncode, 0, done.stderr)

    def tick(self, environ: dict[str, str] | None = None) -> list[str]:
        import sd_operations
        from sd_db import build

        with mock.patch.object(build, "lane_hosts", return_value=[None]):
            return sd_operations.push_failures(self.connection, environ or self.environ)

    def sent(self) -> list[list[str]]:
        return [call["args"] for call in self.called()]

    def test_the_new_kinds_need_the_switch_and_failures_do_not(self) -> None:
        self.assertEqual(self.tick(), ["lane:example-owner/app:e2"])
        self.switch("threads,rule")
        self.assertEqual(self.tick(), [])
        self.switch("threads,push")
        self.assertEqual(self.tick(), ["landed:example-owner/app:e1"])
        # A config that does not read turns the ends off and no failure: the tick still runs.
        (self.config_home / sd_lib.CONFIG_RELATIVE_PATH).write_text("{not json", encoding="utf-8")
        self.connection.execute("DELETE FROM state WHERE kind = 'watermark'")
        self.connection.commit()
        self.assertEqual(self.tick(), ["lane:example-owner/app:e2"])

    def test_a_config_whose_plugins_do_not_read_still_pushes_a_failure_through_the_notify_command(self) -> None:
        """sd:15934: the refusal of the plugin list ended the tick, so no failure was pushed while the config was bad."""
        config = self.config_home / sd_lib.CONFIG_RELATIVE_PATH
        config.parent.mkdir(parents=True)
        self.program.rename(self.program.with_name("notify"))
        environ = {**self.environ, "PATH": f"{self.program.parent}:/usr/bin:/bin"}
        del environ["SD_NOTIFY"]
        self.connection.execute("UPDATE state SET body = json_set(body, '$.status', 'failed') WHERE key LIKE '%:e1'")
        self.connection.commit()
        for text in ('{"plugins": {}}', '{"plugins": [7]}', "{not json"):
            with self.subTest(config=text), mock.patch.object(sd_notify, "_SAID", set()), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                config.write_text(text, encoding="utf-8")
                self.connection.execute("DELETE FROM state WHERE kind = 'watermark'")
                self.connection.commit()
                self.assertEqual(sorted(self.tick(environ)), ["lane:example-owner/app:e1", "lane:example-owner/app:e2"])
                # Two messages in one tick, and the reason is said once.
                self.assertEqual(err.getvalue().count("the notify command takes the message"), 1, err.getvalue())
        self.assertEqual(len(self.sent()), 6)

    def test_a_landed_entry_is_pushed_once_over_two_ticks(self) -> None:
        """The message is the item's ref, what happened and the item's dashboard link, and no item title. The link is
        the address `dashboard.json` names; with no such file it is the loopback one."""
        self.switch("push")
        (self.home / ".config" / "sd").mkdir(parents=True)
        (self.home / ".config" / "sd" / "dashboard.json").write_text(json.dumps({"origin": self.ORIGIN}), encoding="utf-8")
        self.assertEqual(sorted(self.tick()), ["landed:example-owner/app:e1", "lane:example-owner/app:e2"])
        self.assertEqual(self.tick(), [])
        landed = [argv for argv in self.sent() if "landed" in argv[1]]
        self.assertEqual(landed, [["-t", f"app sd:{self.item} landed", "-c", "ntfy", "--", f"{self.ORIGIN}/items/{self.item}"]])
        self.assertEqual(sorted(self.marks()), ["pushed:landed:example-owner/app:e1", "pushed:lane:example-owner/app:e2"])
        self.assertNotIn("A private title", self.calls.read_text(encoding="utf-8"))

    def test_a_send_that_failed_is_tried_again_and_then_goes_out_once(self) -> None:
        self.switch("push")
        self.script(self.program, code=4)
        self.assertEqual(self.tick(), [])
        self.assertEqual(sorted(self.marks()), ["unsent:landed:example-owner/app:e1", "unsent:lane:example-owner/app:e2"])
        self.script(self.program)
        self.assertEqual(sorted(self.tick()), ["landed:example-owner/app:e1", "lane:example-owner/app:e2"])
        self.assertEqual(self.tick(), [])
        self.assertEqual(sorted(self.marks()), ["pushed:landed:example-owner/app:e1", "pushed:lane:example-owner/app:e2"])

    def test_an_ended_and_an_overdue_builder_are_each_pushed_once_with_the_loopback_link(self) -> None:
        from sd_db import teammate

        self.switch("push")
        sd_db.upsert_repo(self.connection, "/srv/example/app", remote="https://github.com/example-owner/app")
        ended, late = (sd_db.create_item(self.connection, title=title, kind="task", repo="/srv/example/app") for title in ("Ended", "Late"))
        done = teammate.start(self.connection, [ended], worktree="/srv/worktrees/a", branch="fix/a", budget_minutes=60, owner="builder")["id"]
        teammate.end(self.connection, ended)
        run = teammate.start(self.connection, [late], worktree="/srv/worktrees/b", branch="fix/b", budget_minutes=1, owner="builder")["id"]
        # Budget 1 and grace 30: silent for 45 minutes, it went overdue 14 minutes ago.
        then = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 45 * 60))
        self.connection.execute("UPDATE runner_run SET created_at = ?, heartbeat_at = ? WHERE id = ?", (then, then, run))
        self.connection.commit()
        self.assertEqual(sorted(key.split(":")[0] for key in self.tick()), ["ended", "landed", "lane", "overdue"])
        self.assertEqual(self.tick(), [])
        said = {argv[1]: argv[5] for argv in self.sent()}
        self.assertEqual({title: body for title, body in said.items() if "builder" in title},
                         {f"app sd:{ended} builder ended": f"http://127.0.0.1:8767/items/{ended}",
                          f"app sd:{late} builder over budget": f"http://127.0.0.1:8767/items/{late}"})
        self.assertLessEqual({f"pushed:ended:{done}", f"pushed:overdue:{run}"}, set(self.marks()))


class TheRecord(NotifyFixture):
    """`notify_operator`: `pushed:<key>` once a channel took the message, else `unsent:<key>`, one row per key."""

    CHANNEL = {"label": "x", "plugin": "aa", "root": None}

    def setUp(self) -> None:
        super().setUp()
        sd_db.initialise(home=self.home)
        self.connection = sd_db.connect(home=self.home)
        self.addCleanup(self.connection.close)
        self.codes: dict[str, int] = {}
        for name in ("push", "post"):
            self.script(self.tmp / "bin" / name)

    def notify(self, key: str, *names: str, title: str = "Lane failed", body: str = "sd:7") -> dict[str, str]:
        declared = [{**self.CHANNEL, "id": name, "send": [name, "{title}"]} for name in names]

        def runner(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(argv, self.codes.get(pathlib.Path(argv[0]).name, 0), b"", b"")

        with mock.patch.object(sd_notify, "channels", return_value=declared), \
                mock.patch.object(sd_notify, "_run", side_effect=runner):
            return sd_notify.notify_operator(self.connection, title, body, key=key, environ={"PATH": str(self.tmp / "bin")})

    def test_a_message_one_channel_took_is_recorded_pushed_with_what_each_channel_said(self) -> None:
        self.codes = {"push": 2}
        said = self.notify("lane:pack:7", "push", "post")
        self.assertEqual(said, {"push": "not sent: exit 2", "post": "sent"})
        self.assertEqual(self.marks(), {"pushed:lane:pack:7": {"title": "Lane failed", "body": "sd:7", "channels": said}})

    def test_two_plugins_with_one_channel_id_keep_an_outcome_each(self) -> None:
        """Review of sd:15861: an id is unique within one manifest only. Two plugins' `phone` shared one outcome, so the
        second's failure hid the first's send: the key was recorded unsent and the first got the message again next tick."""
        declared = [{"id": "phone", "label": "x", "plugin": "aa", "root": None, "send": ["push", "{title}"]},
                    {"id": "phone", "label": "x", "plugin": "bb", "root": None, "send": ["post", "{title}"]}]

        def runner(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(argv, int(pathlib.Path(argv[0]).name == "post"), b"", b"")

        with mock.patch.object(sd_notify, "channels", return_value=declared), \
                mock.patch.object(sd_notify, "_run", side_effect=runner):
            said = sd_notify.notify_operator(self.connection, "Lane failed", "sd:7", key="lane:pack:7", environ={"PATH": str(self.tmp / "bin")})
        # The id alone names a channel while one plugin declares it; where two do, each is named by its plugin too.
        self.assertEqual(said, {"aa:phone": "sent", "bb:phone": "not sent: exit 1"})
        self.assertEqual(self.marks(), {"pushed:lane:pack:7": {"title": "Lane failed", "body": "sd:7", "channels": said}})

    def test_a_message_no_channel_took_is_recorded_unsent_and_never_as_pushed(self) -> None:
        self.codes = {"push": 2, "post": 1}
        said = self.notify("lane:pack:7", "push", "post")
        self.assertEqual(self.marks(), {"unsent:lane:pack:7": {"title": "Lane failed", "body": "sd:7", "channels": said}})
        self.assertNotIn("sent", said.values())

    def test_a_message_tried_again_keeps_one_row_per_key(self) -> None:
        self.codes = {"push": 2}
        for _ in range(3):
            self.notify("lane:pack:7", "push")
        self.notify("lane:pack:8", "push", body="sd:8")
        self.assertEqual(sorted(self.marks()), ["unsent:lane:pack:7", "unsent:lane:pack:8"])
        self.codes = {}
        self.notify("lane:pack:7", "push")
        marks = self.marks()
        self.assertEqual(marks["pushed:lane:pack:7"]["channels"], {"push": "sent"})
        self.assertEqual(marks["unsent:lane:pack:8"]["body"], "sd:8")

    def test_a_message_that_goes_out_after_a_failed_try_is_no_longer_recorded_unsent(self) -> None:
        """The marks say what is true now: once a channel took the message, its `unsent:` row is gone with the same write
        that records it pushed. Another key's unsent row stays."""
        self.codes = {"push": 2}
        self.notify("lane:pack:7", "push")
        self.notify("lane:pack:8", "push", body="sd:8")
        self.assertEqual(sorted(self.marks()), ["unsent:lane:pack:7", "unsent:lane:pack:8"])
        self.codes = {}
        self.notify("lane:pack:7", "push")
        self.assertEqual(sorted(self.marks()), ["pushed:lane:pack:7", "unsent:lane:pack:8"])
        from sd_db import activity_reads
        self.assertEqual([key for key, _, _ in activity_reads.notify_marks(self.connection, since="2000-01-01")],
                         ["unsent:lane:pack:8", "pushed:lane:pack:7"])

    def test_the_record_is_what_activity_reads(self) -> None:
        from sd_db import activity_reads
        self.notify("lane:pack:7", "push")
        (key, _stamp, body), = activity_reads.notify_marks(self.connection, since="2000-01-01")
        self.assertEqual((key, json.loads(body)["channels"]), ("pushed:lane:pack:7", {"push": "sent"}))

    def test_nothing_is_recorded_when_there_was_no_way_out(self) -> None:
        self.assertEqual(self.notify("lane:pack:7"), {})
        self.assertEqual(self.marks(), {})


class TheVerb(NotifyFixture):
    """`sd notify TITLE [BODY] [--key KEY]`: exit 0 once a channel took the message, 1 when none did."""

    def setUp(self) -> None:
        super().setUp()
        sd_db.initialise(home=self.home)

    def test_a_plugin_s_channel_delivers_the_message_from_its_folder_and_the_verb_says_so(self) -> None:
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}", "{body}"]}])
        self.script(root / "bin" / "push")
        done = self.run_sd("notify", "Backup failed", "disk full", "--key", "backup:1")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "phone: sent\n", ""))
        self.assertEqual(self.called(), [{"cwd": str(root), "args": ["Backup failed", "disk full"]}])
        self.assertEqual(self.marks(), {"pushed:backup:1": {"title": "Backup failed", "body": "disk full",
                                                              "channels": {"phone": "sent"}}})

    def test_one_failing_channel_does_not_stop_the_next_and_the_verb_still_exits_0(self) -> None:
        one = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]},
                                             {"id": "gone", "label": "Gone", "send": ["no-such-program", "{title}"]}])
        two = self.registered("two", "bb", [{"id": "chat", "label": "Chat", "send": ["bin/post", "{body}"]}])
        self.script(one / "bin" / "push", code=7)
        self.script(two / "bin" / "post")
        done = self.run_sd("notify", "Backup failed", "disk full", "--key", "backup:1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines(), ["phone: not sent: exit 7",
                                                    "gone: not sent: no-such-program is not on PATH", "chat: sent"])
        self.assertEqual([call["cwd"] for call in self.called()], [str(one), str(two)])
        self.assertEqual(self.marks()["pushed:backup:1"]["channels"],
                         {"phone": "not sent: exit 7", "gone": "not sent: no-such-program is not on PATH", "chat": "sent"})

    def test_a_message_no_channel_took_exits_1_and_is_recorded_unsent(self) -> None:
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        self.script(root / "bin" / "push", code=7)
        done = self.run_sd("notify", "Backup failed", "--key", "backup:1")
        self.assertEqual((done.returncode, done.stdout), (1, "phone: not sent: exit 7\n"))
        self.assertEqual(self.marks(), {"unsent:backup:1": {"title": "Backup failed", "body": "",
                                                              "channels": {"phone": "not sent: exit 7"}}})

    def test_a_channel_whose_program_is_missing_from_the_plugin_s_folder_says_why(self) -> None:
        self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        done = self.run_sd("notify", "Backup failed")
        self.assertEqual((done.returncode, done.stdout), (1, "phone: not sent: No such file or directory\n"))

    def test_with_no_channel_and_no_notify_command_it_exits_1_names_both_and_records_nothing(self) -> None:
        self.registered("quiet", "bb")
        done = self.run_sd("notify", "Backup failed", "--key", "backup:1", path=str(self.empty))
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertEqual(done.stderr, "sd notify: no plugin declares a channel and no notify command is on PATH\n")
        self.assertEqual(self.marks(), {})

    def test_sd_notify_takes_the_message_with_the_notify_command_s_arguments_and_no_channel_runs(self) -> None:
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        self.script(root / "bin" / "push")
        notify = self.script(self.tmp / "legacy" / "tell")
        done = self.run_sd("notify", "Backup failed", "disk full", SD_NOTIFY=str(notify))
        self.assertEqual((done.returncode, done.stdout), (0, "notify: sent\n"))
        self.assertEqual([call["args"] for call in self.called()], [["-t", "Backup failed", "-c", "ntfy", "--", "disk full"]])

    def test_a_notify_command_on_path_takes_the_message_when_no_plugin_declares_a_channel(self) -> None:
        self.script(self.tmp / "legacy" / "notify")
        done = self.run_sd("notify", "Backup failed", path=f"{self.tmp / 'legacy'}:/usr/bin:/bin")
        self.assertEqual((done.returncode, done.stdout), (0, "notify: sent\n"))
        self.assertEqual([call["args"] for call in self.called()], [["-t", "Backup failed", "-c", "ntfy", "--", ""]])

    def test_a_key_that_went_out_before_sends_nothing_and_exits_0(self) -> None:
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        self.script(root / "bin" / "push")
        self.assertEqual(self.run_sd("notify", "Backup failed", "--key", "backup:1").returncode, 0)
        again = self.run_sd("notify", "Backup failed again", "--key", "backup:1")
        self.assertEqual((again.returncode, again.stdout), (0, "sd notify: backup:1 went out before; nothing sent\n"))
        self.assertEqual([call["args"] for call in self.called()], [["Backup failed"]])
        self.assertEqual(self.marks()["pushed:backup:1"]["title"], "Backup failed")
        other = self.run_sd("notify", "Backup failed", "--key", "backup:2")
        self.assertEqual((other.returncode, other.stdout), (0, "phone: sent\n"))
        self.assertEqual(len(self.called()), 2)

    def test_a_key_no_channel_took_is_tried_again(self) -> None:
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        self.script(root / "bin" / "push", code=7)
        self.assertEqual(self.run_sd("notify", "Backup failed", "--key", "backup:1").returncode, 1)
        self.script(root / "bin" / "push")
        again = self.run_sd("notify", "Backup failed", "--key", "backup:1")
        self.assertEqual((again.returncode, again.stdout), (0, "phone: sent\n"))
        self.assertEqual(len(self.called()), 2)
        self.assertEqual(sorted(self.marks()), ["pushed:backup:1"])

    def test_without_a_key_each_call_sends_and_is_recorded_under_a_key_of_its_own(self) -> None:
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        self.script(root / "bin" / "push")
        for title in ("Backup failed", "Restore failed"):
            self.assertEqual(self.run_sd("notify", title).returncode, 0)
        self.assertEqual([call["args"] for call in self.called()], [["Backup failed"], ["Restore failed"]])
        marks = self.marks()
        self.assertEqual(sorted(body["title"] for body in marks.values()), ["Backup failed", "Restore failed"])
        for key in marks:
            self.assertTrue(re.fullmatch(r"pushed:note:\d{8}T\d{6}Z-[0-9a-f]{8}", key), key)

    def test_the_message_goes_out_when_the_database_does_not_open(self) -> None:
        """Review of sd:15861: the verb opened the database for writing before it sent. One that was missing or of
        another schema ended it with a traceback and no message, so a script that reports a database failure this
        way reported nothing. The message goes out; one stderr line says it is not recorded."""
        import sqlite3

        from sd_db.schema import SCHEMA_VERSION

        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        self.script(root / "bin" / "push")
        database = self.home / ".local" / "share" / "sd" / "sd.db"

        def schema(version: int) -> None:
            connection = sqlite3.connect(database)
            connection.execute(f"PRAGMA user_version = {version}")
            connection.close()

        for case, broken in (("behind", lambda: schema(SCHEMA_VERSION - 1)), ("ahead", lambda: schema(SCHEMA_VERSION + 1)),
                             ("missing", lambda: [path.unlink() for path in database.parent.glob("sd.db*")]),
                             ("not a database", lambda: database.write_text("not a database\n" * 400, encoding="utf-8"))):
            with self.subTest(case=case):
                broken()
                before = len(self.called())
                done = self.run_sd("notify", f"Database {case}", "--key", f"db:{case}")
                self.assertEqual((done.returncode, done.stdout), (0, "phone: sent\n"), done.stderr)
                self.assertEqual([call["args"] for call in self.called()[before:]], [[f"Database {case}"]])
                lines = done.stderr.splitlines()
                self.assertEqual(len(lines), 1, done.stderr)
                self.assertTrue(lines[0].startswith(f"sd notify: db:{case} is not recorded: "), lines[0])
        # The send's own exit code stands: a channel that refuses is still exit 1, with its line.
        self.script(root / "bin" / "push", code=7)
        done = self.run_sd("notify", "Database gone")
        self.assertEqual((done.returncode, done.stdout, len(done.stderr.splitlines())), (1, "phone: not sent: exit 7\n", 1), done.stderr)

    def test_the_message_goes_out_when_the_record_cannot_be_written(self) -> None:
        """A database another writer holds: the send is done by the time the record waits its five seconds and gives up."""
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        self.script(root / "bin" / "push")
        holder = sd_db.connect(home=self.home)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        try:
            done = self.run_sd("notify", "Lane failed", "--key", "lane:1")
        finally:
            holder.execute("ROLLBACK")
        self.assertEqual((done.returncode, done.stdout), (0, "phone: sent\n"), done.stderr)
        self.assertEqual([call["args"] for call in self.called()], [["Lane failed"]])
        self.assertEqual(len(done.stderr.splitlines()), 1, done.stderr)
        self.assertTrue(done.stderr.startswith("sd notify: lane:1 is not recorded: "), done.stderr)
        self.assertEqual(self.marks(), {})

    def test_a_call_with_no_title_is_a_usage_error_that_sends_nothing(self) -> None:
        root = self.registered("one", "aa", [{"id": "phone", "label": "Phone", "send": ["bin/push", "{title}"]}])
        self.script(root / "bin" / "push")
        self.assertEqual(self.run_sd("notify").returncode, 2)
        self.assertEqual(self.called(), [])


if __name__ == "__main__":
    unittest.main()
