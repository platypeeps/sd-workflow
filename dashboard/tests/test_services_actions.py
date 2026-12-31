"""Real HTTP service controls with disposable plists and a fake launchctl."""

import json
import os
import plistlib
import subprocess
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import health_collectors, health_screen, management_screen, runtime
from sd_dashboard.runtime import LABEL as DASHBOARD_LABEL
from sd_db import services

from .support import with_built_ins
from .test_v2_health import (
    BRANCHES,
    CHECKOUT,
    CLEAN_DOCTOR,
    DISK,
    TREES,
    fleet_of,
    ports_snapshot,
    scan_of,
)
from .test_workflow_actions import BrowserSession


class ServicesActions(BrowserSession):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name)
        self.agents = self.root / "LaunchAgents"
        self.daemons = self.root / "LaunchDaemons"
        self.agents.mkdir()
        self.daemons.mkdir()
        self.program = self.root / "fixture-service"
        self.program.write_text("#!/bin/sh\n")
        self.program.chmod(0o755)
        self.domain = f"gui/{os.getuid()}"
        self.label = "com.example.fixture-service"
        self.configs, self.observations, self.calls = {}, {}, []
        self.add_service(self.label)
        self.add_service(self.label, system=True)
        self.add_service(DASHBOARD_LABEL)
        self.add_service("com.example.scheduled", scheduled=True)
        self.services_backend = services.ServiceBackend(user_agents=self.agents,
            system_daemons=self.daemons, uid=os.getuid(), runner=self.launchctl)
        self.listening.RequestHandlerClass.services_backend = self.services_backend

    def add_service(self, label, *, system=False, scheduled=False):
        config = {"Label": label, "ProgramArguments": [str(self.program), "--secret", "HIDDEN"],
                  "RunAtLoad": True, "KeepAlive": True}
        if scheduled:
            config.pop("KeepAlive")
            config["StartCalendarInterval"] = {"Hour": 9, "Minute": 0}
        folder = self.daemons if system else self.agents
        (folder / (label + ".plist")).write_bytes(plistlib.dumps(config))
        service = ("system" if system else self.domain) + "/" + label
        self.configs[service] = config
        self.observations[service] = ["running", 111, 0, 2]

    def launchctl(self, argv):
        self.calls.append(argv)
        if argv[1] == "print-disabled":
            return subprocess.CompletedProcess(argv, 0, "\tdisabled services = {\n\t}\n", "")
        if argv[1] == "print":
            service = argv[2]
            if service not in self.observations:
                return subprocess.CompletedProcess(argv, 113, "", "SECRET diagnostic")
            # A fifth element is launchd's signal line after a run that ended in a
            # signal; a code of None omits the exit-code line, as launchd does then.
            state, pid, code, runs, *rest = self.observations[service]
            config = self.configs[service]
            folder = self.daemons if service.startswith("system/") else self.agents
            lines = [service + " = {", "\tpath = " + str(folder / (config["Label"] + ".plist")),
                     "\tprogram = " + str(self.program), "\tstate = " + state,
                     "\truns = " + str(runs)]
            if code is not None:
                lines.append("\tlast exit code = " + str(code))
            if rest:
                lines.append("\tlast terminating signal = " + rest[0])
            if pid:
                lines.append("\tpid = " + str(pid))
            lines += ["\targuments = {", *("\t\t" + value for value in config["ProgramArguments"]),
                      "\t}", "\tenvironment = {", "\t\tSECRET = HIDDEN", "\t}", "}"]
            return subprocess.CompletedProcess(argv, 0, "\n".join(lines), "")
        if argv[1] == "bootout":
            self.observations.pop(argv[2], None)
        elif argv[1] == "bootstrap":
            config = plistlib.loads(Path(argv[3]).read_bytes())
            service = argv[2] + "/" + config["Label"]
            self.observations[service] = ["not running", None, 0, 0]
        elif argv[1] == "kickstart":
            self.observations[argv[2]] = ["running", 222, 0, 1]
        else:
            self.fail(f"Unexpected launchctl command: {argv}")
        return subprocess.CompletedProcess(argv, 0, "HIDDEN", "")

    def actions(self):
        return [call for call in self.calls if call[1] not in ("print", "print-disabled")]

    def state(self, label=None):
        return services.service_state(self.connection, label or self.label, backend=self.services_backend)

    def listed(self):
        """What Management's page reads (`management_screen._services`), by label and scope (pack sd:7517)."""
        return {(row["label"], row["scope"]): row for row in management_screen._services(self.connection, self.services_backend)}

    def test_services_show_safe_state_scope_and_only_supported_controls(self):
        before = self.snapshot()
        rows = self.listed()
        self.assertEqual(set(rows), {(self.label, "user"), (self.label, "system"), (DASHBOARD_LABEL, "user"),
                                     ("com.example.scheduled", "user")})
        user = rows[(self.label, "user")]
        self.assertEqual((user["state"], user["pid"]), ("running", 111))
        allowed = {key: [action for action, capability in row["capabilities"].items() if capability["allowed"]]
                   for key, row in rows.items()}
        self.assertEqual(allowed[(self.label, "user")], ["stop", "restart"])
        # System daemons, the dashboard itself and a scheduled job are read-only.
        for key in ((self.label, "system"), (DASHBOARD_LABEL, "user"), ("com.example.scheduled", "user")):
            self.assertEqual(allowed[key], [], key)
        text = json.dumps(list(rows.values()))
        for secret in ("SECRET", "HIDDEN", "--secret", "ProgramArguments"):
            self.assertNotIn(secret, text)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.actions(), [])

    def test_signal_ended_service_renders_its_signal_and_keeps_controls(self):
        """A SIGTERM'd, restarted service has no exit code; it carries the
        signal and stays controllable instead of reading unknown (sd:1331)."""
        self.observations[self.domain + "/" + self.label] = ["running", 31900, None, 6, "Terminated: 15"]
        row = self.listed()[(self.label, "user")]
        self.assertEqual((row["state"], row["pid"], row["last_signal"], row["last_exit"]), ("running", 31900, 15, None))
        self.assertTrue(row["capabilities"]["stop"]["allowed"])
        # A stopped service that died of a crash signal is failed, named by
        # signal, and still startable.
        self.observations[self.domain + "/" + self.label] = ["not running", None, None, 7, "Segmentation fault: 11"]
        row = self.listed()[(self.label, "user")]
        self.assertEqual((row["state"], row["last_signal"], row["last_exit"]), ("failed", 11, None))
        self.assertTrue(row["capabilities"]["start"]["allowed"])
        self.assertEqual(self.actions(), [])

    def test_stop_start_and_restart_use_exact_installed_service_and_revision(self):
        files = {path: path.read_bytes() for path in self.root.rglob("*.plist")}
        initial = self.state()
        status, _, stopped = self.post(f"/api/services/{self.label}/stop", {"revision": initial["revision"]})
        self.assertEqual(status, 200)
        self.assertEqual(stopped["request"]["status"], "accepted")
        self.assertEqual(stopped["service"]["state"], "unloaded")
        self.assertEqual([argv[1:] for argv in self.actions()], [["bootout", self.domain + "/" + self.label]])
        before = self.snapshot()
        self.assertEqual(self.post(f"/api/services/{self.label}/stop", {"revision": initial["revision"]})[0], 409)
        self.assertEqual(self.snapshot(), before)
        status, _, started = self.post(f"/api/services/{self.label}/start", {"revision": stopped["service"]["revision"]})
        self.assertEqual(status, 200)
        self.assertEqual(started["request"]["status"], "accepted")
        expected_start = [["bootstrap", self.domain, str(self.agents / (self.label + ".plist"))],
                          ["kickstart", self.domain + "/" + self.label]]
        self.assertEqual([argv[1:] for argv in self.actions()][1:], expected_start)
        status, _, restarted = self.post(f"/api/services/{self.label}/restart", {"revision": started["service"]["revision"]})
        self.assertEqual(status, 200)
        self.assertEqual(restarted["request"]["status"], "accepted")
        self.assertEqual([argv[1:] for argv in self.actions()][3:],
                         [["bootout", self.domain + "/" + self.label], *expected_start])
        request = self.listed()[(self.label, "user")]["last_request"]
        self.assertEqual((request["action"], request["status"]), ("restart", "accepted"))
        self.assertEqual(files, {path: path.read_bytes() for path in self.root.rglob("*.plist")})

    def test_auth_forgery_and_unsupported_targets_have_no_side_effects(self):
        state = self.state()
        before = self.snapshot()
        for path, payload in (
            (f"/api/services/{self.label}/stop", {"revision": state["revision"], "command": "custom"}),
            (f"/api/services/{self.label}/stop", {}),
            (f"/api/services/{self.label}/stop", {"revision": "broken"}),
            (f"/api/services/{self.label}/enable", {"revision": state["revision"]}),
            (f"/api/services/system:{self.label}/stop", {"revision": state["revision"]}),
            ("/api/services/com.unknown.fixture/stop", {"revision": state["revision"]}),
        ):
            self.assertIn(self.post(path, payload)[0], (400, 404))
        for label in (DASHBOARD_LABEL, "com.example.scheduled"):
            self.assertEqual(self.post(f"/api/services/{label}/stop", {"revision": self.state(label)["revision"]})[0], 400)
        for headers in ({"Origin": "https://other.invalid"}, {"Cookie": ""}, {"X-SD-CSRF": "0" * 64}):
            self.assertEqual(self.post(f"/api/services/{self.label}/stop", {"revision": state["revision"]}, **headers)[0], 403)
        self.assertEqual(self.request(f"/api/services/{self.label}/stop")[0], 404)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.actions(), [])


class HealthServiceRows(ServicesActions):
    """sd:3707: Health's service rows read this fake launchctl, and their Restart posts the route `sd services` shares."""

    fleet_backend = staticmethod(fleet_of(TREES))

    def setUp(self):
        super().setUp()
        with_built_ins(self)
        self.listening.RequestHandlerClass.ports_backend = staticmethod(ports_snapshot)
        for name, value in (("disk_scan", scan_of(DISK)), ("branch_scan", scan_of(BRANCHES)),
                            ("doctor_scan", lambda **_: CLEAN_DOCTOR)):
            patcher = patch.object(health_collectors, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(runtime, "checkout_commit", lambda: CHECKOUT)
        patcher.start()
        self.addCleanup(patcher.stop)
        health_screen._SCANS.clear()
        self.addCleanup(health_screen._SCANS.clear)

    def rows(self):
        status, _, body = self.request("/api/machines", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        area = next(area for area in json.loads(body)["areas"] if area["id"] == "svc")
        self.assertEqual(area["error"], "")
        return {row["id"]: row for row in area["rows"]}

    def test_rows_read_launchctl_and_restart_runs_the_sd_services_code(self):
        self.listening.RequestHandlerClass.served_commit = CHECKOUT
        rows = self.rows()
        self.assertEqual(sorted(rows), sorted([f"svc:{self.label}", f"svc:{DASHBOARD_LABEL}"]))
        row = rows[f"svc:{self.label}"]
        self.assertEqual((row["state"], row["type"], row["can"]["restart"]["allowed"]), ("ok", "service", True))
        self.assertEqual(rows[f"svc:{DASHBOARD_LABEL}"]["state"], "ok")
        self.assertEqual(self.actions(), [])
        status, _, answer = self.post(f"/api/services/{self.label}/restart", {"revision": row["revision"]})
        self.assertEqual(status, 200, answer)
        self.assertEqual([call[1] for call in self.actions()], ["bootout", "bootstrap", "kickstart"])
        self.assertEqual(answer["request"]["status"], "accepted")
        # The revision the page showed is spent: a second post of it is refused, and launchctl hears nothing more.
        status, _, _ = self.post(f"/api/services/{self.label}/restart", {"revision": row["revision"]})
        self.assertEqual(status, 409)
        self.assertEqual(len(self.actions()), 3)

    def test_a_dashboard_started_on_another_commit_is_stale_and_cannot_be_restarted_from_its_page(self):
        self.listening.RequestHandlerClass.served_commit = "a" * 40
        row = self.rows()[f"svc:{DASHBOARD_LABEL}"]
        self.assertEqual((row["state"], row["type"]), ("caution", "dashboard service"))
        self.assertIn(f"served {'a' * 40}, checkout {CHECKOUT}", row["detail"])
        status, _, answer = self.post(f"/api/services/{DASHBOARD_LABEL}/restart", {"revision": row["revision"]})
        self.assertEqual(status, 400)
        self.assertIn("protected", answer["error"])
        self.assertEqual(self.actions(), [])
