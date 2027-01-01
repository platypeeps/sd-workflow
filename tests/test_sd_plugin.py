"""Fixtures for `sd plugin`: real manifests, real config files, real exits.

Every case runs `bin/sd` as a subprocess with `XDG_CONFIG_HOME` pointed at a
temporary directory, so the machine config under test is never the developer's
own and the exit code asserted is the exit code a caller sees.

Two cases are load-bearing.

`test_an_unrelated_config_key_survives_registration`: `sd plugin add` is the
first thing in this pack that *writes* the machine config -- until now
`sd_lib.machine_config` only read it -- and that file already holds settings
this command knows nothing about. A registration that dropped them would be
the framework damaging state it does not own.

`test_a_manifest_edit_is_seen_without_re-registering`: the registry stores a
path, and everything else is read from the manifest at use time. If that ever
regresses to caching the manifest's contents, this is the test that fails --
and the failure it catches is a plugin editing its manifest while every reader
goes on seeing the values captured at registration.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import sd_db
from sd_db import writes as sd_writes
from sd_db.testing.family import patch_family

from tests.clean_env import clean_environment

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SD = REPO_ROOT / "bin" / "sd"

# The eight keys, written here as a literal on purpose. The plugin-kind
# vocabulary is fixed at eight and a change to it is a decision record; a
# test that read the set out of `bin/sd` would agree with whatever
# the source said and pin nothing. This is the assertion that a ninth key
# cannot arrive quietly -- `RefusalTests.test_every_key_in_the_vocabulary_is_
# validated` is the one that reads the source, and it enumerates from there so
# a key added without a validator fails rather than passes.
THE_EIGHT_KEYS = {
    "fields", "initial-status", "protected-fields", "transitions",
    "human-only", "unique-fields", "floor", "sections",
}

# A kind that satisfies every check, so a case can break exactly one thing.
WELL_FORMED_KIND: dict[str, object] = {
    "fields": ["status", "score", "my-rating"],
    "initial-status": "inbox",
    "protected-fields": ["my-rating"],
    "transitions": {"inbox": ["approved", "declined"], "approved": ["published"]},
    "human-only": {"approve": "approved", "decline": "declined"},
    "unique-fields": ["status"],
    "floor": {"score": 6},
    "sections": {"order": ["Body", "Provenance"], "template": "templates/tip.md"},
}


def load_sd():
    """`bin/sd`'s body, `lib/sd_pack/sd_main.py` since sd:11310. Loading `bin/sd` sets the path it uses."""

    spec = importlib.util.spec_from_loader(
        "sd_cli", importlib.machinery.SourceFileLoader("sd_cli", str(SD)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return importlib.import_module("sd_main")


load_sd()  # puts `lib/sd_pack` on the path
PACK = importlib.import_module("sd_main_base")
PLUGIN = importlib.import_module("sd_main_plugin")


class PluginFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # `sd plugin add` stores the canonical path, so one checkout cannot
        # register twice under two spellings. On macOS that resolves
        # /var -> /private/var, so the fixture resolves too or every path
        # comparison here fails on the symlink rather than on behaviour.
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.config_home = self.tmp / "config"
        self.config_path = self.config_home / "sd-ai-command-pack" / "config.json"

    def only_silent(self, silent: str) -> None:
        """Read every root but `silent` before the wait on the bound starts, so load cannot make one miss it (sd:16249)."""
        in_turn = PLUGIN._read_in_turn
        self.enterContext(mock.patch.object(PLUGIN, "_read_in_turn", lambda root, deadline, read: (
            in_turn(root, deadline, read) if root == silent else read())))

    def run_sd(self, *args: str, timeout: float | None = None, stdin: str | None = None
               ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SD), *args],
            input=stdin or "",  # never the terminal the suite runs on: `update` asks there (sd:16124)
            capture_output=True,
            text=True,
            timeout=timeout,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(self.tmp / "home"),
                "XDG_CONFIG_HOME": str(self.config_home),
            },
        )

    def plugin(self, folder: str = "pack", /, **manifest: object) -> pathlib.Path:
        """A plugin checkout whose manifest is `manifest`, defaults filled in.

        The folder is positional only: `name` is a manifest key (sd:15772), and a
        helper that took it by keyword could not write one.
        """

        root = self.tmp / folder
        root.mkdir(parents=True, exist_ok=True)
        body: dict[str, object] = {"prefix": "pp", "interface": PACK.INTERFACE}
        body.update(manifest)
        (root / "sd-plugin.json").write_text(json.dumps(body), encoding="utf-8")
        return root

    def kinded(self, name: str = "pack", *, kind: dict[str, object] | None = None,
               **manifest: object) -> pathlib.Path:
        """A plugin whose `kinds.tip` is well formed, with its files on disk.

        The template and the vendored directory are written for real because
        the reader checks that both exist. A manifest naming a template that
        is not there is exactly the failure registration is the cheapest place
        to catch, and a fixture that faked the file would test the opposite.
        """

        root = self.tmp / name
        (root / "templates").mkdir(parents=True, exist_ok=True)
        (root / "templates" / "tip.md").write_text("# {title}\n", encoding="utf-8")
        (root / "vendor").mkdir(parents=True, exist_ok=True)
        (root / "vendor" / "upstream.py").write_text("print('hi')\n", encoding="utf-8")
        body = dict(WELL_FORMED_KIND) if kind is None else kind
        return self.plugin(name, kinds={"tip": body}, **manifest)

    def write_config(self, payload: dict[str, object]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(payload), encoding="utf-8")

    def config(self) -> dict[str, object]:
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def listed(self) -> list[dict[str, object]]:
        """The installed plugins `sd plugin list` names: the pack's own built-ins are `BuiltInTests`' subject (sd:16113)."""

        result = self.run_sd("plugin", "list", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        return [entry for entry in json.loads(result.stdout) if not entry.get("builtin")]


class AddTests(PluginFixture):
    def test_a_registration_round_trips_through_list(self) -> None:
        added = self.run_sd("plugin", "add", str(self.plugin()))
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertEqual([e["prefix"] for e in self.listed()], ["pp"])

    def test_the_registry_stores_a_path_and_not_the_manifest(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin())).returncode, 0)
        self.assertEqual(self.config()["plugins"], [str(self.tmp / "pack")])

    def test_a_manifest_edit_is_seen_without_re_registering(self) -> None:
        root = self.plugin()
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        self.assertIsNone(self.listed()[0].get("pages"))
        (root / "pages").mkdir()
        (root / "sd-plugin.json").write_text(
            json.dumps({"prefix": "pp", "interface": PACK.INTERFACE, "dashboard": {"pages": "pages"}}), encoding="utf-8"
        )
        self.assertEqual(self.listed()[0]["pages"], str(root / "pages"))

    def test_a_prefix_edited_to_a_reserved_one_is_a_manifest_error(self) -> None:
        """Review of build/sd-3953: `add` alone refused it, so the dashboard let the edited plugin's pages hold the
        backbone's `sd.*` and `build.*` settings."""
        root = self.plugin()
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        for prefix in ("sd", "build"):
            with self.subTest(prefix=prefix):
                (root / "sd-plugin.json").write_text(json.dumps({"prefix": prefix, "interface": PACK.INTERFACE}), encoding="utf-8")
                self.assertIn("reserved by the backbone", self.listed()[0].get("manifestError", ""))

    def test_an_unreadable_root_is_reported_rather_than_hidden(self) -> None:
        root = self.plugin()
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        (root / "sd-plugin.json").unlink()
        entry = self.listed()[0]
        self.assertFalse(entry["readable"])
        result = self.run_sd("plugin", "list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("UNREADABLE", result.stdout)

    def test_an_unreadable_root_does_not_block_another_registration(self) -> None:
        broken = self.plugin("broken")
        self.assertEqual(self.run_sd("plugin", "add", str(broken)).returncode, 0)
        (broken / "sd-plugin.json").unlink()
        other = self.plugin("other", prefix="qq")
        self.assertEqual(self.run_sd("plugin", "add", str(other)).returncode, 0)

    def test_an_unrelated_config_key_survives_registration(self) -> None:
        self.write_config({"google": {"accounts": {"personal": {"roles": ["mail_send"]}}}})
        result = self.run_sd("plugin", "add", str(self.plugin()))
        self.assertEqual(result.returncode, 0, result.stderr)
        config = self.config()
        self.assertEqual(config["google"], {"accounts": {"personal": {"roles": ["mail_send"]}}})
        self.assertEqual(config["plugins"], [str(self.tmp / "pack")])

    def test_the_manifest_may_be_named_directly(self) -> None:
        manifest = self.plugin() / "sd-plugin.json"
        self.assertEqual(self.run_sd("plugin", "add", str(manifest)).returncode, 0)

    def test_the_pages_folder_is_reported_when_declared(self) -> None:
        root = self.plugin()
        (root / "pages").mkdir()
        root = self.plugin(dashboard={"pages": "pages"})
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        self.assertEqual(self.listed()[0]["pages"], str(root / "pages"))

    def test_a_manifest_declaring_every_block_registers(self) -> None:
        """The inverse of what 6b-1 asserted, and the point of step 8-i.

        Until this step the case here was
        `test_keys_this_slice_does_not_enforce_are_left_alone`, which
        registered `{"tip": {"floor": 3, "sections": ["Body"], "nonsense":
        True}}` and asserted it was accepted -- `kinds` was read and carried,
        never enforced (R11-D13). All three of those values now refuse: the
        vocabulary is closed, `floor` names the field it bounds, and
        `sections` carries the template that renders it. The old test is not
        edited to pass; it is replaced by its opposite, and
        `RefusalTests.test_the_shape_6b_accepted_is_now_refused` keeps the
        superseded manifest around as the record of what changed.
        """

        root = self.kinded(issues={"repo": "o/r"},
                           vendor={"up": {"source": "o/up", "path": "vendor"}})
        added = self.run_sd("plugin", "add", str(root))
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertEqual(self.config()["plugins"], [str(root)])
        entry = self.listed()[0]
        self.assertEqual(entry["kinds"], ["tip"])
        self.assertEqual(entry["issues"], "o/r")
        self.assertEqual(entry["vendor"], ["up"])


class InterfaceTests(PluginFixture):
    """sd:15848: a manifest's `interface` is the contract it was written for, judged against the versions the pack serves."""

    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.config_home)}))
        self.sd = load_sd()

    def added(self, root: pathlib.Path) -> tuple[object, str]:
        """`add` in this process, so a test can move the pack's versions: its exit or refusal, and its stderr."""
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                return self.sd.add(argparse.Namespace(path=str(root))), err.getvalue()
            except self.sd.Refusal as refusal:
                return str(refusal), err.getvalue()

    def serves(self, oldest: int, newest: int) -> None:
        self.enterContext(patch_family(self.sd, "INTERFACE_OLDEST", oldest))
        self.enterContext(patch_family(self.sd, "INTERFACE", newest))

    def test_add_refuses_an_interface_the_pack_does_not_serve(self) -> None:
        self.write_config({"plugins": []})
        for value, why in ((PACK.INTERFACE + 1, "Update the pack"), (0, "`interface` is 0"), (True, "`interface` is true"),
                           ("1", '`interface` is "1"'), (None, "`interface` is null"), (1.0, "`interface` is 1.0")):
            with self.subTest(value=value):
                result = self.run_sd("plugin", "add", str(self.plugin(interface=value)))
                self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                self.assertIn(why, result.stderr)
                self.assertEqual(self.config(), {"plugins": []})

    def test_an_older_interface_still_served_registers_with_one_warning(self) -> None:
        self.serves(1, 2)
        unnamed = self.plugin("unnamed", prefix="qq")
        (unnamed / "sd-plugin.json").write_text('{"prefix": "qq"}', encoding="utf-8")
        for root, said in ((self.plugin(interface=1), ""), (unnamed, "names no `interface`, so it reads as 1")):
            with self.subTest(root=root.name):
                code, err = self.added(root)
                self.assertEqual(code, 0)
                self.assertEqual(len(err.splitlines()), 1, err)
                self.assertIn("interface 1", err)
                self.assertIn("interface 2", err)
                self.assertIn("docs/plugins.md, Interface versions", err)
                self.assertIn(said, err)

    def test_a_plugin_on_interface_1_refuses(self) -> None:
        """sd:16633: by the pack's own versions, as `sd_dashboard.research_slides` is gone."""
        code, _ = self.added(self.plugin(interface=1))
        self.assertIn("written for interface 1 and this pack serves 2 to 2. Update the plugin", str(code))
        self.assertFalse(self.config_path.exists())

    def test_each_built_in_names_the_packs_interface(self) -> None:
        for manifest in sorted((SD.parents[1] / "plugins").glob("*/sd-plugin.json")):
            with self.subTest(plugin=manifest.parent.name):
                self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["interface"], PACK.INTERFACE)

    def test_an_interface_the_pack_dropped_refuses_and_names_the_guide(self) -> None:
        self.serves(3, 3)
        code, _ = self.added(self.plugin(interface=2))
        self.assertIn("docs/plugins.md, Interface versions", str(code))
        self.assertIn("Update the plugin", str(code))
        self.assertFalse(self.config_path.exists())

    def test_a_newer_plugin_with_a_newer_key_hears_the_version_not_the_key(self) -> None:
        code, _ = self.added(self.plugin(interface=PACK.INTERFACE + 1, hologram={}))
        self.assertIn("Update the pack", str(code))
        self.assertNotIn("hologram", str(code))

    def test_a_newer_interface_leaves_the_other_plugins_kinds_readable(self) -> None:
        """A `manifestError` on one plugin refuses every kind and the installer: a version mismatch is not one."""
        from sd_db import records

        store = {"driver": "db"}
        workflow = {"tip": {"status": dict.fromkeys(("inbox", "approved", "declined", "published"), "planning")}}
        good = self.kinded("good", kind={k: v for k, v in WELL_FORMED_KIND.items() if k != "unique-fields"}, prefix="qq", store=store, workflow=workflow)
        newer = self.plugin("newer")
        for root in (good, newer):
            self.assertEqual(self.added(root)[0], 0)
        self.plugin("newer", interface=PACK.INTERFACE + 1, hologram={"panels": []}, dashboard={"holograms": True})
        entries = self.sd.described([str(good), str(newer)])
        self.assertEqual([("interfaceError" in e, "manifestError" in e, "dashboardError" in e, e["interface"]) for e in entries],
                         [(False, False, False, PACK.INTERFACE), (True, False, False, PACK.INTERFACE + 1)])
        self.assertEqual(records.rules_for("tip", home=self.tmp / "home", entries=entries).prefix, "qq")
        listed = self.run_sd("plugin", "list")
        self.assertIn("interface: ", next(line for line in listed.stdout.splitlines() if line.startswith("pp ")))
        spec = importlib.util.spec_from_file_location("sd_install_interface", SD.parent / "sd_install.py")
        installer = importlib.util.module_from_spec(spec)
        self.enterContext(mock.patch.dict(sys.modules, {spec.name: installer}))  # its dataclasses look their module up
        spec.loader.exec_module(installer)
        context = argparse.Namespace(home=self.tmp / "home", environ={"XDG_CONFIG_HOME": str(self.config_home)},
                                     checkout=SD.parents[1])
        self.assertEqual(installer.plugin_payload(context).bins, [])

    def test_the_starter_names_the_interface_and_registers_with_no_warning(self) -> None:
        root = self.tmp / "starter"
        made = self.run_sd("plugin", "new", str(root))
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))["interface"], PACK.INTERFACE)
        self.assertEqual(self.added(root), (0, ""))

    def test_the_guide_lists_each_interface_version_once(self) -> None:
        guide = (SD.parents[1] / "docs" / "plugins.md").read_text(encoding="utf-8")
        table = guide.partition("## Interface versions")[2].partition("\n## ")[0]
        self.assertEqual([int(n) for n in re.findall(r"^\| (\d+) \|", table, re.MULTILINE)],
                         list(range(1, PACK.INTERFACE + 1)))


class RefusalTests(PluginFixture):
    def assert_refused(self, *args: str, because: str) -> None:
        result = self.run_sd(*args)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(because, result.stderr)

    def test_a_missing_manifest_refuses(self) -> None:
        self.assert_refused(
            "plugin", "add", str(self.tmp / "absent"), because="no sd-plugin.json"
        )

    def test_a_file_that_is_not_the_manifest_refuses_and_the_manifest_itself_registers(self) -> None:
        """sd:15862: `add` took any file, checked it, and registered its folder, whose `sd-plugin.json` every later
        read takes: another manifest, or none, and then the root did not read and `sd_install.py --user` refused."""
        root = self.plugin("drafts")
        (root / "sd-plugin.json").rename(root / "draft.json")
        refused = self.run_sd("plugin", "add", str(root / "draft.json"))
        self.assertEqual((refused.returncode, refused.stdout), (1, ""), refused.stderr)
        self.assertIn(f"{root / 'draft.json'} is not a plugin folder or its sd-plugin.json", refused.stderr)
        self.assertEqual(self.listed(), [])
        (root / "draft.json").rename(root / "sd-plugin.json")
        added = self.run_sd("plugin", "add", str(root / "sd-plugin.json"))
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertEqual([entry["root"] for entry in self.listed()], [str(root)])

    def test_malformed_json_refuses(self) -> None:
        root = self.tmp / "broken"
        root.mkdir()
        (root / "sd-plugin.json").write_text("{", encoding="utf-8")
        self.assert_refused("plugin", "add", str(root), because="not valid JSON")

    def test_a_manifest_that_is_not_an_object_refuses(self) -> None:
        root = self.tmp / "list"
        root.mkdir()
        (root / "sd-plugin.json").write_text("[]", encoding="utf-8")
        self.assert_refused("plugin", "add", str(root), because="not a JSON object")

    def test_a_missing_prefix_refuses(self) -> None:
        root = self.tmp / "np"
        root.mkdir()
        (root / "sd-plugin.json").write_text('{"interface": PACK.INTERFACE}', encoding="utf-8")
        self.assert_refused("plugin", "add", str(root), because="declares no `prefix`")

    def test_a_malformed_prefix_refuses(self) -> None:
        for prefix in ("Upper", "x", "ninechars", "a1"):
            with self.subTest(prefix=prefix):
                self.assert_refused(
                    "plugin", "add", str(self.plugin(f"p{len(prefix)}{prefix}", prefix=prefix)),
                    because="not two to eight lowercase letters",
                )

    def test_an_eight_letter_prefix_registers(self) -> None:
        """sd:15114: the research plugin keeps `/research` and `/api/research/*`, so its prefix is eight letters."""
        added = self.run_sd("plugin", "add", str(self.plugin("research", prefix="research")))
        self.assertEqual(added.returncode, 0, added.stderr)

    def test_a_reserved_prefix_refuses(self) -> None:
        # Lead review of build/sd-3014: `build.rate_hold.<host>` is the runner's, keyed per host, so no exact
        # key list keeps it from `remove`; the whole `build` namespace is the backbone's.
        # Class pass, next round: `sweep.<realm>.*` was the realm sweeps', and the mail plugin still
        # reads such a row where its own key has none (sd:16368).
        # sd:15114: eight letters fit `refresh.*` and `display.*`, core rows too. `issues` and `skills` were too until
        # built-in plugins took them (sd:16363, sd:16356); their core rows are in CORE_SETTINGS.
        for reserved in ("sd", "se", "build", "sweep", "refresh", "display"):
            with self.subTest(prefix=reserved):
                self.assert_refused(
                    "plugin", "add", str(self.plugin(reserved, prefix=reserved)),
                    because="reserved by the backbone",
                )

    def test_a_second_registration_of_one_prefix_refuses(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin("one"))).returncode, 0)
        self.assert_refused(
            "plugin", "add", str(self.plugin("two")), because="already registered"
        )

    def test_tile_and_tabs_refuse_now_that_nothing_reads_them(self) -> None:
        """sd:12087: `dashboard.pages` replaced `tile` and `tabs`; their loader was deleted long before."""
        self.assert_refused(
            "plugin", "add", str(self.plugin(dashboard={"tile": "./bin/tile", "tabs": ["one"]})),
            because="unknown key(s): tabs, tile",
        )

    def test_a_pages_folder_outside_the_plugin_or_missing_refuses(self) -> None:
        for value, why in (("../elsewhere", "must be a relative path inside the plugin"),
                           ("nowhere", "does not exist"), ("sd-plugin.json", "is not a folder")):
            with self.subTest(value=value):
                self.assert_refused("plugin", "add", str(self.plugin(dashboard={"pages": value})), because=why)

    def test_a_malformed_machine_config_refuses(self) -> None:
        self.write_config({"plugins": {"pp": {"root": "/somewhere"}}})
        self.assert_refused(
            "plugin", "add", str(self.plugin()), because="`plugins` is not a list of paths"
        )

    def test_the_shape_6b_accepted_is_now_refused(self) -> None:
        """The exact manifest 6b-1's test registered, kept as the record.

        `{"tip": {"floor": 3, "sections": ["Body"], "nonsense": True}}` was a
        passing case one step ago, because `kinds` was read and carried and
        never enforced. It is three refusals now, and keeping the literal here
        is what makes the change legible: a reader comparing the two steps
        sees the manifest, not a sentence about it.
        """

        root = self.plugin(kinds={"tip": {"floor": 3, "sections": ["Body"], "nonsense": True}})
        self.assert_refused("plugin", "add", str(root),
                            because="outside the closed vocabulary")

    def test_registering_one_root_twice_refuses(self) -> None:
        root = self.plugin()
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        self.assert_refused("plugin", "add", str(root), because="already registered")


class ManifestVocabularyTests(PluginFixture):
    """The top level of a manifest, which was open until 2026-09-22.

    Every nested block refused a key its table did not name. The top level did
    not, and that is the one place the silence is total: a misspelled block is
    not malformed, it is absent. `"configg"` registered clean, declared
    nothing, and the first sign was `sd config get hoa.google_account`
    refusing months later. Registration is where a typo costs one line.
    """

    def test_an_unknown_top_level_key_refuses(self) -> None:
        result = self.run_sd("plugin", "add", str(self.plugin(configg={})))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("outside the closed vocabulary", result.stderr)
        self.assertIn("configg", result.stderr)

    def test_the_misspelling_that_caused_the_outage_refuses(self) -> None:
        """The exact shape of the `hoa` regression, as a case.

        A manifest that misspells `config` used to register with an exit code
        of 0 and declare no settings at all. The refusal has to name the key,
        because "a key is wrong" sends the reader back to a diff they already
        read without seeing it.
        """

        manifest = {"configg": {"google_account": {"description": "d", "pattern": "^.+$"}}}
        result = self.run_sd("plugin", "add", str(self.plugin(**manifest)))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("configg", result.stderr)

    def test_the_vocabulary_is_the_keys_the_reader_reads(self) -> None:
        """Enumerated from the source, not from a list written here.

        `MANIFEST_KEYS` and the `manifest.get("...")` call sites are two
        spellings of one fact, and a list maintained by hand drifts the moment
        somebody adds a key to one of them. Reading the call sites is what
        makes a key added without a validator -- or a validator for a key no
        manifest may carry -- fail here instead of passing.
        """

        source = "".join(path.read_text(encoding="utf-8")  # bin/sd's body, split by verb (sd:11310)
                         for path in sorted((SD.parents[1] / "lib" / "sd_pack").glob("sd_main*.py")))
        read = set(re.findall(r'manifest\.get\(\s*"([^"]+)"', source))
        self.assertEqual(set(load_sd().MANIFEST_KEYS), read)

    def test_every_key_in_the_vocabulary_is_validated(self) -> None:
        """A legal key handed junk must refuse, or it is a key nothing reads.

        12345 is an interface no pack serves (sd:15848); every other key names
        a block, and a block that is an integer is malformed.
        """

        for key in sorted(load_sd().MANIFEST_KEYS):
            with self.subTest(key=key):
                result = self.run_sd("plugin", "add", str(self.plugin(**{key: 12345})))
                self.assertEqual(result.returncode, 1,
                                 f"{key} accepted an integer: {result.stdout}")

    def test_an_unknown_dashboard_key_refuses(self) -> None:
        """`dashboard` is closed too, and checked before the early return of a block that names no `pages`."""

        result = self.run_sd(
            "plugin", "add", str(self.plugin(dashboard={"actionz": []})))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("actionz", result.stderr)

    def test_dashboard_actions_refuse_now_that_nothing_runs_one(self) -> None:
        """Nothing ran a declared action, and no registered plugin holds the key: it refuses by name, with or without pages."""

        actions = [{"id": "sync", "label": "Sync", "run": "true"}]
        for dashboard in ({"actions": actions}, {"pages": "pages", "actions": actions}, {"actions": []}):
            with self.subTest(dashboard=dashboard):
                root = self.plugin(dashboard=dashboard)
                (root / "pages").mkdir(exist_ok=True)
                result = self.run_sd("plugin", "add", str(root))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("`dashboard.actions` is gone: nothing ran an action. A page's own route does the work now",
                              result.stderr)
        self.assertEqual(self.listed(), [])


class KindTests(PluginFixture):
    """The closed vocabulary, and the consistency checks inside one kind."""

    def add_kind(self, **changes: object) -> subprocess.CompletedProcess[str]:
        kind = dict(WELL_FORMED_KIND)
        for key, value in changes.items():
            spelled = key.replace("_", "-")
            if value is None:
                kind.pop(spelled, None)
            else:
                kind[spelled] = value
        return self.run_sd("plugin", "add", str(self.kinded(kind=kind)))

    def assert_kind_refused(self, because: str, **changes: object) -> None:
        result = self.add_kind(**changes)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(because, result.stderr)

    def test_the_vocabulary_is_eight_keys(self) -> None:
        """The eight-key vocabulary, as an assertion rather than a sentence.

        The count and the names both, because the rule fixes both: a rename
        that kept the count at eight would still be a vocabulary change, and
        this is the test that makes somebody write the decision record.
        """

        self.assertEqual(set(load_sd().KIND_KEYS), THE_EIGHT_KEYS)
        self.assertEqual(len(THE_EIGHT_KEYS), 8)

    def test_a_ninth_key_refuses(self) -> None:
        result = self.add_kind(nonsense=True)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("outside the closed vocabulary", result.stderr)
        self.assertIn("nonsense", result.stderr)

    def test_every_key_in_the_vocabulary_is_validated(self) -> None:
        """Enumerated from `bin/sd`, so an unvalidated ninth key fails here.

        Each key is handed a value of the wrong type and the registration must
        refuse. A key added to `KIND_KEYS` with no validator behind it accepts
        the junk, and this is what says so -- the alternative, a list of cases
        written by hand, tests only the keys somebody remembered.
        """

        for key in sorted(load_sd().KIND_KEYS):
            with self.subTest(key=key):
                kind = dict(WELL_FORMED_KIND)
                kind[key] = 12345
                result = self.run_sd("plugin", "add", str(self.kinded(kind=kind)))
                self.assertEqual(result.returncode, 1,
                                 f"{key} accepted an integer: {result.stdout}")

    def test_both_required_keys_are_required(self) -> None:
        for key in ("fields", "initial-status"):
            with self.subTest(key=key):
                self.assert_kind_refused("declares no", **{key.replace("-", "_"): None})

    def test_the_six_optional_keys_are_optional(self) -> None:
        """A kind with only `fields` and `initial-status` is a kind.

        The verb that needs `sections` refuses when it is asked to render, and
        that refusal belongs to the verb: registration validating what a
        plugin's own commands never call would reject well-formed manifests
        for a capability they do not want.
        """

        kind = {"fields": ["status"], "initial-status": "inbox"}
        result = self.run_sd("plugin", "add", str(self.kinded(kind=kind)))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_protected_field_the_kind_does_not_have_refuses(self) -> None:
        """The vacuous-check failure, caught at the one place it is cheap.

        `protected-fields: ["my_rating"]` against a kind whose field is
        `my-rating` protects nothing and reads in review as though it protects
        something. This rollout has already shipped three gates that certified
        nothing for exactly this reason.
        """

        self.assert_kind_refused("not one of the kind's `fields`",
                                 protected_fields=["my_rating"])

    def test_a_unique_field_the_kind_does_not_have_refuses(self) -> None:
        self.assert_kind_refused("not one of the kind's `fields`", unique_fields=["absent"])

    def test_a_floor_on_a_field_the_kind_does_not_have_refuses(self) -> None:
        self.assert_kind_refused("not one of the kind's `fields`", floor={"absent": 6})

    def test_a_boolean_floor_refuses(self) -> None:
        """`isinstance(True, int)` is true, so this needs its own exclusion.

        Without it `"floor": {"score": true}` registers as a minimum of 1 --
        a floor that is on, reads as configured, and stops nothing.
        """

        self.assert_kind_refused("not a number", floor={"score": True})

    def test_an_initial_status_no_transition_mentions_refuses(self) -> None:
        self.assert_kind_refused("no transition mentions", initial_status="nowhere")

    def test_a_human_only_target_no_transition_mentions_refuses(self) -> None:
        self.assert_kind_refused("no transition mentions",
                                 human_only={"approve": "nowhere"})

    def test_a_self_transition_refuses(self) -> None:
        self.assert_kind_refused("transitions to itself",
                                 transitions={"inbox": ["inbox"]},
                                 initial_status="inbox",
                                 human_only={"approve": "inbox"})

    def test_sections_without_a_template_refuses(self) -> None:
        self.assert_kind_refused("declares no `template`", sections={"order": ["Body"]})

    def test_a_template_that_is_not_there_refuses(self) -> None:
        self.assert_kind_refused(
            "does not exist",
            sections={"order": ["Body"], "template": "templates/absent.md"})

    def test_a_directory_where_the_template_should_be_refuses(self) -> None:
        """Existence is not the check. Found by review on #678.

        A directory at `templates/tip.md` satisfies "it is there" and fails
        the moment somebody renders a note -- the deferral registration is
        supposed to prevent. `vendor.*.path` keeps taking either, because a
        vendored tree is the ordinary case there.
        """

        root = self.kinded()
        (root / "templates" / "tip.md").unlink()
        (root / "templates" / "tip.md").mkdir()
        result = self.run_sd("plugin", "add", str(root))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("is not a regular file", result.stderr)

    def test_a_vendored_path_may_be_a_directory_or_a_file(self) -> None:
        for path in ("vendor", "vendor/upstream.py"):
            with self.subTest(path=path):
                root = self.kinded(f"v-{path.replace('/', '-')}",
                                   vendor={"up": {"source": "o/up", "path": path}})
                result = self.run_sd("plugin", "add", str(root))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.run_sd("plugin", "lock", str(root)).returncode, 0)
                self.write_config({})

    def test_a_template_outside_the_checkout_refuses(self) -> None:
        for escape in ("../../etc/passwd", "/etc/passwd"):
            with self.subTest(path=escape):
                result = self.add_kind(sections={"order": ["Body"], "template": escape})
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("inside the plugin", result.stderr)

    def test_a_template_symlinked_out_of_the_checkout_refuses(self) -> None:
        """The escape a `..` check cannot see.

        `templates/tip.md` may be a relative path with no `..` in it and still
        be a link to somewhere else on the machine, so the check resolves
        before it compares.
        """

        outside = self.tmp / "elsewhere.md"
        outside.write_text("# elsewhere\n", encoding="utf-8")
        root = self.kinded()
        link = root / "templates" / "linked.md"
        link.symlink_to(outside)
        kind = dict(WELL_FORMED_KIND)
        kind["sections"] = {"order": ["Body"], "template": "templates/linked.md"}
        (root / "sd-plugin.json").write_text(
            json.dumps({"prefix": "pp", "interface": PACK.INTERFACE, "kinds": {"tip": kind}}), encoding="utf-8")
        result = self.run_sd("plugin", "add", str(root))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("outside the plugin checkout", result.stderr)

    def test_a_path_the_filesystem_cannot_express_refuses_instead_of_crashing(self) -> None:
        """A NUL byte in a declared path is a refusal, not a traceback.

        One of two faults `resolve()` cannot answer for. This one JSON can
        write and no filesystem can hold, and it raises `ValueError` on 3.9
        and 3.14 alike. Its sibling below is the symlink loop.
        """

        result = self.add_kind(sections={"order": ["Body"], "template": "templates/a\u0000b.md"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not a usable path", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_a_symlink_loop_refuses_on_every_interpreter_rather_than_crashing(self) -> None:
        """The fault whose *class* changes with the interpreter.

        `resolve()` raises `RuntimeError("Symlink loop from ...")` on
        3.10-3.12 and returns the link itself on 3.9 and 3.13+, where the
        refusal then comes from `exists()` instead. So the assertion is the
        refusal and the absence of a traceback, not one particular sentence:
        pinning the 3.13 wording would turn a version difference into a red
        build, and pinning neither is how this shipped crashing on the one
        interpreter CI was already running.
        """

        root = self.kinded()
        first, second = root / "templates" / "one.md", root / "templates" / "two.md"
        first.symlink_to(second)
        second.symlink_to(first)
        kind = dict(WELL_FORMED_KIND)
        kind["sections"] = {"order": ["Body"], "template": "templates/one.md"}
        (root / "sd-plugin.json").write_text(
            json.dumps({"prefix": "pp", "interface": PACK.INTERFACE, "kinds": {"tip": kind}}), encoding="utf-8")
        result = self.run_sd("plugin", "add", str(root))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sections.template", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_an_empty_kinds_block_refuses(self) -> None:
        result = self.run_sd("plugin", "add", str(self.plugin(kinds={})))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not a non-empty object", result.stderr)

    def test_a_manifest_with_no_kinds_is_untouched(self) -> None:
        """Absent is not an error. The `sys` plugin declares no kinds today."""

        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin())).returncode, 0)

    def test_a_kind_that_goes_bad_after_registration_is_reported(self) -> None:
        root = self.kinded()
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        (root / "templates" / "tip.md").unlink()
        listed = self.run_sd("plugin", "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("manifest:", listed.stdout)
        self.assertIn("does not exist", listed.stdout)


class IssuesAndVendorTests(PluginFixture):
    def assert_refused(self, root: pathlib.Path, because: str) -> None:
        result = self.run_sd("plugin", "add", str(root))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(because, result.stderr)

    def test_a_repo_that_is_not_owner_slash_name_refuses(self) -> None:
        for bad in ("justname", "o/r/extra", "o /r"):
            with self.subTest(repo=bad):
                self.assert_refused(self.plugin(issues={"repo": bad}), "not owner/name")

    def test_an_issues_block_with_no_repo_refuses(self) -> None:
        self.assert_refused(self.plugin(issues={"tracker": "jira"}), "declares no `repo`")

    def test_a_vendor_entry_needs_a_source_and_a_path(self) -> None:
        root = self.kinded("v1", vendor={"up": {"path": "vendor"}})
        self.assert_refused(root, "declares no `source`")
        root = self.kinded("v2", vendor={"up": {"source": "o/up"}})
        self.assert_refused(root, "is not a non-empty path")

    def test_a_vendored_path_outside_the_checkout_refuses(self) -> None:
        root = self.kinded("v3", vendor={"up": {"source": "o/up", "path": "../elsewhere"}})
        self.assert_refused(root, "inside the plugin")

    def test_listed_skills_and_agents_register_and_list(self) -> None:
        """sd:15129: what `sd_install.py --user` copies must exist at `add`, and `list --json` names it."""
        root = self.plugin("payload", skills=["sd-example"], agents=["sd-example-agent"])
        self.assert_refused(root, "skills['sd-example']")
        (root / "skills" / "sd-example").mkdir(parents=True)
        (root / "skills" / "sd-example" / "SKILL.md").write_text("example\n", encoding="utf-8")
        self.assert_refused(root, "agents['sd-example-agent']")
        (root / "agents").mkdir()
        (root / "agents" / "sd-example-agent.md").write_text("agent\n", encoding="utf-8")
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        [entry] = self.listed()
        self.assertEqual((entry["skills"], entry["agents"]), (["sd-example"], ["sd-example-agent"]))
        self.assert_refused(self.plugin("upper", prefix="up", skills=["Sd_x"]), "is not ^[a-z]")

    def test_a_listed_command_must_be_an_executable_inside_the_plugin(self) -> None:
        """sd:15130: `bin` names what `sd_install.py --user` links onto PATH."""
        root = self.plugin("kit", bin=["sd-example-kit"])
        self.assert_refused(root, "bin['sd-example-kit']")
        (root / "bin").mkdir()
        (root / "bin" / "sd-example-kit").write_text("#!/bin/sh\n", encoding="utf-8")
        self.assert_refused(root, "is not executable")
        (root / "bin" / "sd-example-kit").chmod(0o755)
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        [entry] = self.listed()
        self.assertEqual(entry["bin"], ["sd-example-kit"])


# `WELL_FORMED_KIND`'s ladder is inbox, approved, declined and published: its
# `initial-status` plus every word its `transitions` name.
WORKFLOW_STATUS = {"inbox": "planning", "approved": "ready",
                   "declined": "done", "published": "done"}
STORE = {"driver": "db"}


class WorkflowTests(PluginFixture):
    """`workflow`: the kinds a plugin wants imported as rows (sd:1425, sd:1098).

    Every refusal must name its fault. Before the block existed, any `workflow`
    refused as outside the vocabulary, so a case asserting only exit 1 would
    pass against the code it is meant to change.
    """

    def declared(self, workflow: object, *, store: object = STORE,
                 kind: dict[str, object] | None = None) -> pathlib.Path:
        # Under the `db` driver the status is the row's stage, which no `unique-fields` check reads.
        body = dict(WELL_FORMED_KIND, fields=["status", "score", "my-rating", "due"], **{"unique-fields": ["score"]})
        manifest: dict[str, object] = {"workflow": workflow}
        if store is not None:
            manifest["store"] = store
        return self.kinded(kind=body if kind is None else kind, **manifest)

    def assert_refused(self, root: pathlib.Path, because: str) -> None:
        result = self.run_sd("plugin", "add", str(root))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(because, result.stderr)

    def test_a_declaration_registers_and_lists(self) -> None:
        workflow = {"tip": {"status": WORKFLOW_STATUS, "due-field": "due"}}
        added = self.run_sd("plugin", "add", str(self.declared(workflow)))
        self.assertEqual(added.returncode, 0, added.stderr)
        listed = self.run_sd("plugin", "list", "--json")
        self.assertEqual(json.loads(listed.stdout)[0]["workflow"], workflow)
        self.assertIn("workflow: tip", self.run_sd("plugin", "list").stdout)

    def test_a_kind_with_no_transitions_maps_its_initial_status(self) -> None:
        kind = {"fields": ["status"], "initial-status": "open"}
        root = self.declared({"tip": {"status": {"open": "planning"}}}, kind=kind)
        added = self.run_sd("plugin", "add", str(root))
        self.assertEqual(added.returncode, 0, added.stderr)

    def test_a_kind_that_is_not_declared_refuses(self) -> None:
        workflow = {"tip": {"status": WORKFLOW_STATUS}, "topic": {"status": {"a": "done"}}}
        self.assert_refused(self.declared(workflow), "names 'topic', which is not a declared kind")

    def test_a_workflow_with_no_store_refuses(self) -> None:
        root = self.declared({"tip": {"status": WORKFLOW_STATUS}}, store=None)
        self.assert_refused(root, "the manifest needs `\"store\": {\"driver\": \"db\"}`")

    def test_a_ladder_word_with_no_status_refuses(self) -> None:
        status = {k: v for k, v in WORKFLOW_STATUS.items() if k != "published"}
        self.assert_refused(self.declared({"tip": {"status": status}}),
                            "maps no status for ladder word(s): published")

    def test_a_word_the_ladder_cannot_hold_refuses(self) -> None:
        status = dict(WORKFLOW_STATUS, drafting="in_progress")
        self.assert_refused(self.declared({"tip": {"status": status}}),
                            "maps 'drafting', which the kind's ladder cannot hold")

    def test_a_status_outside_the_six_refuses(self) -> None:
        status = dict(WORKFLOW_STATUS, published="shipped")
        self.assert_refused(self.declared({"tip": {"status": status}}),
                            "`workflow['tip'].status` maps 'published' to 'shipped', not one of")

    def test_a_due_field_the_kind_does_not_have_refuses(self) -> None:
        workflow = {"tip": {"status": WORKFLOW_STATUS, "due-field": "deadline"}}
        self.assert_refused(self.declared(workflow),
                            "due-field` is 'deadline', which is not one of the kind's `fields`")

    def test_an_unknown_key_refuses(self) -> None:
        workflow = {"tip": {"status": WORKFLOW_STATUS, "due_field": "due"}}
        self.assert_refused(self.declared(workflow), "`workflow['tip']` carries unknown key(s): due_field")

    def test_an_empty_block_or_status_refuses(self) -> None:
        self.assert_refused(self.declared({}), "`workflow` is not a non-empty object")
        self.assert_refused(self.declared({"tip": {"status": {}}}),
                            "`workflow['tip'].status` is not a non-empty object")
        self.assert_refused(self.declared({"tip": {}}), "`workflow['tip'].status` is not a non-empty object")

    def test_a_declaration_that_goes_bad_after_registration_is_reported(self) -> None:
        root = self.declared({"tip": {"status": WORKFLOW_STATUS}})
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        manifest["workflow"]["tip"]["status"]["published"] = "shipped"
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        entry = json.loads(self.run_sd("plugin", "list", "--json").stdout)[0]
        self.assertNotIn("workflow", entry)
        self.assertIn("'shipped', not one of", entry["manifestError"])


class LockTests(PluginFixture):
    def test_lock_writes_a_pin_for_the_manifest_and_each_vendor_entry(self) -> None:
        root = self.kinded(vendor={"up": {"source": "o/up", "path": "vendor"}})
        done = self.run_sd("plugin", "lock", str(root))
        self.assertEqual(done.returncode, 0, done.stderr)
        lock = json.loads((root / "sd-plugin.lock").read_text(encoding="utf-8"))
        self.assertTrue(lock["manifest"].startswith("sha256:"))
        self.assertTrue(lock["vendor"]["up"]["hash"].startswith("sha256:"))
        self.assertEqual(lock["vendor"]["up"]["source"], "o/up")

    def test_a_file_that_is_not_the_manifest_refuses_and_writes_no_lock(self) -> None:
        """sd:15880: `lock` pinned any file, in a lock `--check` of the folder reads against its own manifest."""
        root = self.kinded()
        draft = root / "draft.json"
        draft.write_bytes((root / "sd-plugin.json").read_bytes())
        for verb in ((), ("--check",)):
            with self.subTest(verb=verb):
                refused = self.run_sd("plugin", "lock", str(draft), *verb)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""), refused.stderr)
                self.assertIn(f"{draft} is not a plugin folder or its sd-plugin.json: `lock` pins {root}", refused.stderr)
        self.assertFalse((root / "sd-plugin.lock").exists())
        self.assertEqual(self.run_sd("plugin", "lock", str(root / "sd-plugin.json")).returncode, 0)

    def test_check_passes_on_an_unchanged_checkout(self) -> None:
        root = self.kinded(vendor={"up": {"source": "o/up", "path": "vendor"}})
        self.assertEqual(self.run_sd("plugin", "lock", str(root)).returncode, 0)
        done = self.run_sd("plugin", "lock", str(root), "--check")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("matches its sd-plugin.lock", done.stdout)

    def test_a_changed_manifest_is_named_by_check(self) -> None:
        """The gap 6b-6 recorded: a registration whose manifest moved under it.

        Actions and tabs are fixed in the manifest and never sent by the page,
        which is what "pinned" meant then. This is the other half -- the
        manifest itself no longer changes unnoticed.
        """

        root = self.kinded()
        self.assertEqual(self.run_sd("plugin", "lock", str(root)).returncode, 0)
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        manifest["dashboard"] = {"tile": "./tile", "tabs": ["new"]}
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        done = self.run_sd("plugin", "lock", str(root), "--check")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("sd-plugin.json changed", done.stderr)

    def test_a_bad_dashboard_block_keeps_the_rest_of_the_listing(self) -> None:
        """Lead review of build/sd-3014: a registered plugin whose manifest still carries the old `tile` and
        `tabs` was listed with its identity and `dashboardError` alone, so its kinds, rules and settings
        vanished from the records and Settings readers. The error is named and the rest is still read."""
        root = self.kinded()
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        manifest["dashboard"] = {"tile": "./tile", "tabs": ["new"]}
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        entry = json.loads(self.run_sd("plugin", "list", "--json").stdout)[0]
        self.assertIn("unknown key(s): tabs, tile", entry["dashboardError"])
        self.assertIn("kinds", entry)

    def test_a_bad_payload_or_key_keeps_the_rest_of_the_listing(self) -> None:
        """The installer refuses on `manifestError`; the kinds of the same manifest are still read."""
        root = self.kinded()
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        for extra, why in (({"skills": None}, "`skills` is not a non-empty list"),
                           ({"skils": ["sd-example"]}, "closed vocabulary: skils ")):
            with self.subTest(extra):
                (root / "sd-plugin.json").write_text(json.dumps({**manifest, **extra}), encoding="utf-8")
                entry = json.loads(self.run_sd("plugin", "list", "--json").stdout)[0]
                self.assertIn(why, entry.get("manifestError", ""))
                self.assertIn("kinds", entry)

    def test_changed_vendored_content_is_named_by_check(self) -> None:
        root = self.kinded(vendor={"up": {"source": "o/up", "path": "vendor"}})
        self.assertEqual(self.run_sd("plugin", "lock", str(root)).returncode, 0)
        (root / "vendor" / "upstream.py").write_text("print('changed')\n", encoding="utf-8")
        done = self.run_sd("plugin", "lock", str(root), "--check")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("vendor.up changed", done.stderr)

    def test_a_renamed_file_inside_a_vendored_tree_is_drift(self) -> None:
        """Path and content are both hashed, so a pure rename is not free."""

        root = self.kinded(vendor={"up": {"source": "o/up", "path": "vendor"}})
        self.assertEqual(self.run_sd("plugin", "lock", str(root)).returncode, 0)
        (root / "vendor" / "upstream.py").rename(root / "vendor" / "renamed.py")
        self.assertEqual(self.run_sd("plugin", "lock", str(root), "--check").returncode, 1)

    def test_a_symlink_in_a_vendored_tree_refuses(self) -> None:
        root = self.kinded(vendor={"up": {"source": "o/up", "path": "vendor"}})
        (root / "vendor" / "link.py").symlink_to(self.tmp / "absent.py")
        done = self.run_sd("plugin", "lock", str(root))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("symlink", done.stderr)

    def test_check_without_a_lock_refuses_rather_than_passing(self) -> None:
        """A missing lock is not a clean one, and this is the difference.

        `--check` is what a plugin's CI runs. Exiting 0 because nothing was
        ever pinned is the shape of gate this rollout has now removed three
        of.
        """

        root = self.kinded()
        done = self.run_sd("plugin", "lock", str(root), "--check")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("run `sd plugin lock` first", done.stderr)

    def test_reordering_the_manifests_keys_is_drift(self) -> None:
        """Bytes, not the parsed object.

        A lock over `json.loads(...)` goes on matching after a key is
        reordered -- a diff the reviewer sees and the lock does not.
        """

        root = self.kinded()
        self.assertEqual(self.run_sd("plugin", "lock", str(root)).returncode, 0)
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        (root / "sd-plugin.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        self.assertEqual(self.run_sd("plugin", "lock", str(root), "--check").returncode, 1)


class ConfigTests(PluginFixture):
    """`sd config`, and the declaration in the manifest that gates it."""

    DECLARED: dict[str, object] = {
        "google_account": {"description": "alias in google.accounts to send as",
                           "pattern": "[a-z]+"},
        "drive_writing_folder": {"description": "Drive folder ID for private drafts"},
    }

    def configured(self, name: str = "pack", declared: object = None,
                   **manifest: object) -> pathlib.Path:
        root = self.plugin(name, config=self.DECLARED if declared is None else declared,
                           **manifest)
        added = self.run_sd("plugin", "add", str(root))
        self.assertEqual(added.returncode, 0, added.stderr)
        return root

    def test_a_declared_key_round_trips(self) -> None:
        self.configured()
        done = self.run_sd("config", "set", "pp.google_account", "personal")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("(unset) -> personal", done.stdout)
        got = self.run_sd("config", "get", "pp.google_account")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout.strip(), "personal")

    def test_settings_live_under_their_own_namespace(self) -> None:
        """Not at the config root, where `plugins` and `google` already are.

        A plugin free to write beside them could shadow one, and the registry
        is the key `sd plugin add` owns. The namespace makes that collision
        impossible rather than policed.
        """

        self.configured()
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "work").returncode, 0)
        config = self.config()
        self.assertEqual(config["config"], {"pp": {"google_account": "work"}})
        self.assertIn("plugins", config)

    def test_an_unrelated_config_key_survives_a_setting(self) -> None:
        self.write_config({"google": {"accounts": {"personal": {"roles": ["mail_send"]}}}})
        self.configured()
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "work").returncode, 0)
        self.assertEqual(self.config()["google"],
                         {"accounts": {"personal": {"roles": ["mail_send"]}}})

    def test_an_undeclared_key_refuses_and_lists_what_is_declared(self) -> None:
        """The behaviour `pack.py config set` had, kept rather than dropped.

        Step 10 deletes that surface. A generic key-value store would have
        turned this typo into a setting nothing reads -- strictly worse than
        what is being removed, which is not what a replacement is for.
        """

        self.configured()
        done = self.run_sd("config", "set", "pp.nonsense", "x")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("declares no config key 'nonsense'", done.stderr)
        self.assertIn("drive_writing_folder", done.stderr)

    def test_an_unregistered_prefix_refuses(self) -> None:
        self.configured()
        done = self.run_sd("config", "set", "ppp.google_account", "personal")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("no plugin registered under prefix 'ppp'", done.stderr)

    def test_a_value_that_fails_the_pattern_refuses(self) -> None:
        self.configured()
        done = self.run_sd("config", "set", "pp.google_account", "Person@example.com")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("does not match", done.stderr)

    def test_a_pattern_is_anchored_even_when_the_manifest_forgot(self) -> None:
        """`fullmatch`, not `search`.

        A plugin author who writes `[a-z]+` without `^...$` would otherwise
        ship a rule that accepts anything *containing* a match -- the
        permissive failure that reads as a working validation.
        """

        self.configured()
        done = self.run_sd("config", "set", "pp.google_account", "personal!")
        self.assertEqual(done.returncode, 1, done.stdout)

    def test_a_key_with_no_pattern_takes_any_non_empty_value(self) -> None:
        self.configured()
        done = self.run_sd("config", "set", "pp.drive_writing_folder", "1AbC_-9")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_getting_an_unset_key_refuses_with_the_remedy(self) -> None:
        """Inherited from `pack.py`: the remedy matters more than the diagnosis.

        The skills calling this are told to stop and show the user exactly
        this output, so "is not set" alone leaves somebody hunting for the
        command that fixes it.
        """

        self.configured()
        done = self.run_sd("config", "get", "pp.google_account")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("is not set", done.stderr)
        self.assertIn("sd config set pp.google_account <value>", done.stderr)
        self.assertIn("alias in google.accounts", done.stderr)

    def test_list_shows_every_declared_key_set_or_not(self) -> None:
        self.configured()
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "work").returncode, 0)
        done = self.run_sd("config", "list", "pp")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("google_account", done.stdout)
        self.assertIn("work", done.stdout)
        self.assertIn("drive_writing_folder", done.stdout)
        self.assertIn("(unset)", done.stdout)

    def test_list_reports_a_key_the_manifest_stopped_declaring(self) -> None:
        """Reported, not deleted. The plugin may be mid-rename."""

        root = self.configured()
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "work").returncode, 0)
        (root / "sd-plugin.json").write_text(json.dumps(
            {"prefix": "pp", "interface": PACK.INTERFACE, "config": {"drive_writing_folder": {"description": "d"}}}),
            encoding="utf-8")
        done = self.run_sd("config", "list", "pp")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("not declared by pp any more: google_account", done.stdout)

    def test_unset_removes_the_namespace_when_it_empties(self) -> None:
        self.configured()
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "work").returncode, 0)
        done = self.run_sd("config", "unset", "pp.google_account")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("config", self.config())

    def test_unsetting_what_is_not_set_refuses(self) -> None:
        self.configured()
        done = self.run_sd("config", "unset", "pp.google_account")
        self.assertEqual(done.returncode, 1, done.stdout)

    def test_unset_shared_with_no_database_refuses_and_keeps_the_line(self) -> None:
        self.configured()
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "work").returncode, 0)
        done = self.run_sd("config", "unset", "--shared", "pp.google_account")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("no workflow database", done.stderr)
        self.assertEqual(self.config()["config"], {"pp": {"google_account": "work"}})

    def test_a_plugin_that_declares_no_config_refuses(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin())).returncode, 0)
        done = self.run_sd("config", "get", "pp.anything")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("declares no `config` keys", done.stderr)

    def test_a_key_without_a_prefix_is_a_usage_error(self) -> None:
        """Exit 2, not 1: malformed invocation rather than a refusal."""

        self.configured()
        self.assertEqual(self.run_sd("config", "get", "google_account").returncode, 2)

    def test_a_declaration_with_no_description_refuses_at_registration(self) -> None:
        root = self.plugin(config={"k": {"pattern": "x"}})
        done = self.run_sd("plugin", "add", str(root))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("declares no `description`", done.stderr)

    def test_a_pattern_that_does_not_compile_refuses_at_registration(self) -> None:
        """At registration, not at the first `set`.

        A regex that only fails when somebody tries to use it is a manifest
        that registered clean and was broken the whole time.
        """

        root = self.plugin(config={"k": {"description": "d", "pattern": "[unclosed"}})
        done = self.run_sd("plugin", "add", str(root))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("does not compile", done.stderr)

    def test_an_empty_config_block_refuses(self) -> None:
        done = self.run_sd("plugin", "add", str(self.plugin(config={})))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("not a non-empty object", done.stderr)


class ListTests(PluginFixture):
    def test_listing_nothing_is_not_a_failure(self) -> None:
        shipped = [path.parent.name for path in (REPO_ROOT / "plugins").glob("*/sd-plugin.json")]
        self.write_config({"plugins_off": shipped})
        result = self.run_sd("plugin", "list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no plugins registered", result.stdout)

    def test_a_bad_invocation_exits_two(self) -> None:
        for args in (("plugin",), ("plugin", "sync"), ("nonesuch",)):
            with self.subTest(args=args):
                self.assertEqual(self.run_sd(*args).returncode, 2)


class BuiltInTests(PluginFixture):
    """sd:16113: a plugin that ships in the pack, `plugins/<prefix>/`, is on until this machine's `plugins_off` names it."""

    def setUp(self) -> None:
        super().setUp()
        load_sd()
        self.engine = importlib.import_module("sd_main_plugin")
        self.root = str(REPO_ROOT / "plugins" / "messages")
        self.here = mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.config_home)})

    def built_in(self) -> list[str]:
        listed = self.run_sd("plugin", "list", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        return [entry["prefix"] for entry in json.loads(listed.stdout) if entry.get("builtin")]

    def test_no_off_list_registers_every_built_in(self) -> None:
        shipped = sorted(path.parent.name for path in (REPO_ROOT / "plugins").glob("*/sd-plugin.json"))
        self.assertIn("messages", shipped)
        self.assertEqual(self.built_in(), shipped, "a machine with no config")
        own = str(self.plugin())
        self.write_config({"plugins": [own]})
        entries = json.loads(self.run_sd("plugin", "list", "--json").stdout)
        self.assertEqual([entry["root"] for entry in entries],
                         [own, *(str(REPO_ROOT / "plugins" / prefix) for prefix in shipped)], "installed roots first")
        self.assertNotIn("builtin", entries[0])
        self.assertIn(f"messages  {self.root}  built-in", self.run_sd("plugin", "list").stdout)

    def test_every_built_in_loads_with_none_skipped(self) -> None:
        """Through the loader the dashboard starts with, so a built-in it would skip fails the gate."""
        entries = json.loads(self.run_sd("plugin", "list", "--json").stdout)
        dashboard = str(REPO_ROOT / "dashboard")
        sys.path.insert(0, dashboard)
        self.addCleanup(sys.path.remove, dashboard)
        plugins = importlib.import_module("sd_dashboard.v2.plugins")
        self.addCleanup(plugins.install, [])
        plugins.install(entries)
        self.assertEqual(plugins.SKIPPED, [])
        self.assertEqual([row["prefix"] for row in plugins.LOADED],
                         [pathlib.Path(root).name for root in self.engine.shipped().values()], "the prefix is the folder's name")
        self.assertIn("messages", [row["prefix"] for row in plugins.LOADED])

    def test_off_and_on_move_one_name_and_never_the_stored_list(self) -> None:
        own = str(self.plugin())
        self.write_config({"plugins": [own], "google.accounts": ["alias"], "config": {"messages": {"kept": "yes"}}})
        before = self.config()
        off = self.run_sd("plugin", "remove", "messages")
        self.assertEqual((off.returncode, off.stderr), (0, ""))
        self.assertIn("turned off messages", off.stdout)
        self.assertIn("Restart the dashboard", off.stdout)
        self.assertEqual(self.config(), {**before, "plugins_off": ["messages"]})
        self.assertNotIn("messages", self.built_in())
        self.assertEqual(self.run_sd("plugin", "remove", "messages").returncode, 1, "it is off already")
        on = self.run_sd("plugin", "add", self.root)
        self.assertEqual((on.returncode, on.stdout), (0, "turned on messages\n"), on.stderr)
        self.assertEqual(self.config(), before)
        self.assertIn("messages", self.built_in())
        again = self.run_sd("plugin", "add", self.root)
        self.assertEqual(again.returncode, 1)
        self.assertIn("messages is on already", again.stderr)
        self.assertEqual(self.config(), before)

    def test_a_cut_off_turn_off_leaves_the_part_on(self) -> None:
        self.write_config({"plugins": []})
        before = self.config_path.read_bytes()
        with self.here, mock.patch.object(pathlib.Path, "replace", side_effect=OSError("cut off")), \
                contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(OSError):
            self.engine.plugin_remove(argparse.Namespace(name="messages"))
        self.assertEqual((self.config_path.read_bytes(), out.getvalue()), (before, ""))
        self.assertIn("messages", self.built_in())

    def test_a_built_in_that_does_not_read_is_listed_beside_an_installed_one_that_does_not(self) -> None:
        """Neither has a prefix, and no prefix is not a held one."""
        with mock.patch.object(self.engine, "describe", lambda root: {"root": root, "readable": False, "why": "no manifest",
                                                                      **({"builtin": True} if root == self.root else {})}):
            self.assertEqual([entry["root"] for entry in self.engine.described(["/example/gone", self.root])], ["/example/gone", self.root])

    def test_a_built_in_whose_prefix_is_held_refuses(self) -> None:
        """The installed plugin keeps the prefix, however it came by it, and turning the built-in on writes nothing."""
        held = str(self.plugin("mine", prefix="messages"))
        for config in ({"plugins": [held], "plugins_off": ["messages"]}, {"plugins": [held]}):
            with self.subTest(config=config):
                self.write_config(config)
                refused = self.run_sd("plugin", "add", self.root)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn(f"prefix 'messages' is already registered by {held}", refused.stderr)
                self.assertEqual(self.config(), config)
                self.assertEqual([entry["root"] for entry in json.loads(self.run_sd("plugin", "list", "--json").stdout)
                                  if entry.get("prefix") == "messages"], [held])

    def test_the_documented_commands_turn_this_pack_s_built_in_off_and_on(self) -> None:
        """By name, so they hold on a machine whose `sd` runs from a serving tree that is not the reader's clone."""
        text = (REPO_ROOT / "docs" / "plugins.md").read_text(encoding="utf-8")
        steps = re.findall(r"^sd plugin (\w+) (\S+) +# turn it", text, re.M)
        self.assertEqual([verb for verb, _ in steps], ["remove", "add"])
        for verb, name in steps:
            done = self.run_sd("plugin", verb, name)
            self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.config(), {})
        self.assertIn("messages", self.built_in())

    def test_another_pack_checkout_s_built_in_is_not_installed(self) -> None:
        """Installed, it would hold the prefix and serve that checkout's code in place of this pack's own."""
        other = self.tmp / "other-pack"
        shutil.copytree(self.root, other / "plugins" / "messages")
        (other / "lib" / "sd_pack").mkdir(parents=True)
        (other / "lib" / "sd_pack" / "sd_main_plugin.py").touch()
        for config in ({"plugins_off": ["messages"]}, {}):
            self.write_config(config)
            for path in (other / "plugins" / "messages", other / "plugins" / "messages" / "sd-plugin.json"):
                with self.subTest(config=config, path=path.name):
                    refused = self.run_sd("plugin", "add", str(path))
                    self.assertEqual((refused.returncode, refused.stdout), (1, ""), refused.stderr)
                    self.assertIn("another pack checkout's built-in", refused.stderr)
                    self.assertIn("sd plugin add messages", refused.stderr)
                    self.assertEqual(self.config(), config)

    def test_a_plugin_takes_a_built_in_s_prefix_only_while_it_is_off(self) -> None:
        mine = self.plugin("mine", prefix="messages")
        refused = self.run_sd("plugin", "add", str(mine))
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(f"prefix 'messages' is already registered by {self.root}", refused.stderr)
        self.write_config({"plugins_off": ["messages"]})
        self.assertEqual(self.run_sd("plugin", "add", str(mine)).returncode, 0)

    def test_update_leaves_the_pack_checkout_alone(self) -> None:
        own = str(self.plugin())
        self.write_config({"plugins": [own]})
        entries = [{"root": own, "prefix": "pp", "readable": True, "checkout": own},
                   {"root": self.root, "prefix": "messages", "readable": True, "builtin": True}]
        moved: list[str] = []

        def update(checkout: pathlib.Path, members: list, commit: object, roots: list) -> list[str]:
            moved.append(str(checkout))
            return []

        with self.here, mock.patch.object(self.engine, "described", return_value=entries), \
                mock.patch.object(self.engine, "update_checkout", update), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.engine.plugin_update(argparse.Namespace(name=None, commit=None)), 0)
            with self.assertRaisesRegex(self.engine.Refusal, "messages is built in: it moves with the pack"):
                self.engine.plugin_update(argparse.Namespace(name="messages", commit=None))
        self.assertEqual(moved, [own])

    def test_an_unread_config_is_no_answer_for_built_ins(self) -> None:
        self.config_path.parent.mkdir(parents=True)
        for text, why in (("{", "config.json"), ('{"plugins_off": "messages"}', "`plugins_off` is not a list of names"),
                          ('{"plugins_off": [1]}', "`plugins_off` is not a list of names")):
            self.config_path.write_text(text, encoding="utf-8")
            for args in (("plugin", "list"), ("plugin", "remove", "messages"), ("plugin", "add", self.root)):
                with self.subTest(text=text, args=args):
                    result = self.run_sd(*args)
                    self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
                    self.assertIn(why, result.stderr)
                    self.assertEqual(self.config_path.read_text(encoding="utf-8"), text)

    def test_an_off_name_with_no_folder_is_ignored(self) -> None:
        self.write_config({"plugins_off": ["gone"]})
        self.assertIn("messages", self.built_in())
        self.assertEqual(self.run_sd("plugin", "remove", "messages").returncode, 0)
        self.assertEqual(self.config()["plugins_off"], ["gone", "messages"])
        self.assertEqual(self.run_sd("plugin", "add", self.root).returncode, 0)
        self.assertEqual(self.config()["plugins_off"], ["gone"], "kept: a later pack may ship it again")

    def test_a_config_with_an_off_list_reads_on_the_older_shape(self) -> None:
        """An older pack reads `plugins` alone and writes the file whole: that list never names a built-in, and any
        other registration keeps the field."""
        self.write_config({"plugins": [], "plugins_off": ["messages"]})
        own = str(self.plugin())
        self.assertEqual(self.run_sd("plugin", "add", own).returncode, 0)
        self.assertEqual((self.config()["plugins"], self.config()["plugins_off"]), ([own], ["messages"]))
        self.assertEqual(self.run_sd("plugin", "add", self.root).returncode, 0)
        self.assertEqual(self.run_sd("plugin", "remove", "pp").returncode, 0)
        self.assertEqual(self.config()["plugins"], [])


class DescriptionTests(PluginFixture):
    """sd:15418 ruling #151293: a manifest's top-level `description` tells the operator what the plugin adds.

    `sd plugin list` and its JSON carry it; a manifest without one still registers and lists, as `No description`."""

    TEXT = "Adds a page of example rows. For an operator who tries plugins."

    def test_a_description_reaches_the_json_and_the_text_listing(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin(description=self.TEXT))).returncode, 0)
        entry = json.loads(self.run_sd("plugin", "list", "--json").stdout)[0]
        self.assertEqual(entry["description"], self.TEXT)
        self.assertNotIn("manifestError", entry)
        self.assertIn(f"    {self.TEXT}", self.run_sd("plugin", "list").stdout.splitlines())

    def test_a_manifest_without_one_still_loads_and_lists_no_description(self) -> None:
        added = self.run_sd("plugin", "add", str(self.plugin()))
        self.assertEqual(added.returncode, 0, added.stderr)
        entry = json.loads(self.run_sd("plugin", "list", "--json").stdout)[0]
        self.assertIsNone(entry["description"])
        self.assertNotIn("manifestError", entry)
        self.assertIn("    No description", self.run_sd("plugin", "list").stdout.splitlines())

    def test_a_description_that_is_not_one_plain_line_refuses(self) -> None:
        for value, why in (("", "is empty"), ("  ", "is empty"), ("x" * 301, "longer than 300"),
                           ("One line.\nAnother.", "one line"), (["a"], "not a string")):
            with self.subTest(value=value):
                added = self.run_sd("plugin", "add", str(self.plugin(description=value)))
                self.assertEqual(added.returncode, 1, added.stdout)
                self.assertIn(why, added.stderr)

    def test_a_description_edited_bad_since_add_is_a_manifest_error_not_a_lost_plugin(self) -> None:
        root = self.plugin(description=self.TEXT)
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        self.plugin(description=7)
        entry = json.loads(self.run_sd("plugin", "list", "--json").stdout)[0]
        self.assertEqual(entry["prefix"], "pp")
        self.assertIn("not a string", entry["manifestError"])


class NameTests(PluginFixture):
    """sd:15772: a manifest's top-level `name` is what the plugin is called where it is listed, in place of its prefix.

    Optional, as `description` is: `sd plugin list --json` carries one that is there and no key for one that is not."""

    def entry(self) -> dict[str, object]:
        return dict(json.loads(self.run_sd("plugin", "list", "--json").stdout)[0])

    def test_a_name_is_registered_and_reaches_the_json_listing_trimmed(self) -> None:
        added = self.run_sd("plugin", "add", str(self.plugin(name="  3D-Printing: the shop's ")))
        self.assertEqual(added.returncode, 0, added.stderr)
        entry = self.entry()
        self.assertEqual(entry["name"], "3D-Printing: the shop's")
        self.assertNotIn("manifestError", entry)

    def test_a_manifest_without_one_registers_and_lists_no_name(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin())).returncode, 0)
        entry = self.entry()
        self.assertNotIn("name", entry)
        self.assertNotIn("manifestError", entry)

    def test_a_name_of_the_most_characters_registers_and_one_more_refuses(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin("fits", name="n" * 40))).returncode, 0)
        self.assertEqual(self.entry()["name"], "n" * 40)
        over = self.run_sd("plugin", "add", str(self.plugin("over", prefix="qq", name="n" * 41)))
        self.assertEqual(over.returncode, 1, over.stdout)
        self.assertIn("`name` is longer than 40 characters or holds a control character", over.stderr)

    def test_a_name_that_is_not_one_plain_line_refuses_and_registers_nothing(self) -> None:
        for value, why in (("", "`name` is not a non-empty string"), ("   ", "`name` is not a non-empty string"),
                           (7, "`name` is not a non-empty string"), (["Mail"], "`name` is not a non-empty string"),
                           ({"en": "Mail"}, "`name` is not a non-empty string"), (True, "`name` is not a non-empty string"),
                           ("Two\nlines", "`name` is longer than 40 characters or holds a control character"),
                           ("Tab\there", "`name` is longer than 40 characters or holds a control character"),
                           ("Del\x7f", "`name` is longer than 40 characters or holds a control character")):
            with self.subTest(value=value):
                added = self.run_sd("plugin", "add", str(self.plugin(name=value)))
                self.assertEqual(added.returncode, 1, added.stdout)
                self.assertIn(why, added.stderr)
                self.assertFalse(self.config_path.exists(), "a refused manifest registered")

    def test_a_name_edited_bad_since_add_is_a_manifest_error_not_a_lost_plugin(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin(name="Mail"))).returncode, 0)
        self.plugin(name=["Mail"])
        entry = self.entry()
        self.assertEqual(entry["prefix"], "pp")
        self.assertIn("`name` is not a non-empty string", entry["manifestError"])
        self.assertNotIn("name", entry)

    def test_an_edited_name_is_listed_without_registering_again(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin(name="Mail"))).returncode, 0)
        self.plugin(name="Post")
        self.assertEqual(self.entry()["name"], "Post")


class ChannelTests(PluginFixture):
    """sd:15772: `channels` is how a plugin delivers one message to the operator, each `{id, label, send}`.

    `send` is run without a shell, so it is a list whose first argument is the program; `{title}` and `{body}` stand
    for the message in any later one. `sd_notify` runs whatever is registered here, so each bad shape refuses at `add`."""

    PHONE = {"id": "phone", "label": "Phone", "send": ["bin/push", "--title", "{title}", "{body}"]}

    def entry(self) -> dict[str, object]:
        return dict(json.loads(self.run_sd("plugin", "list", "--json").stdout)[0])

    def test_declared_channels_are_registered_and_reach_the_json_listing_in_their_order(self) -> None:
        chat = {"id": "team-chat2", "label": "  Team chat ", "send": ["post"]}
        added = self.run_sd("plugin", "add", str(self.plugin(channels=[self.PHONE, chat])))
        self.assertEqual(added.returncode, 0, added.stderr)
        entry = self.entry()
        self.assertEqual(entry["channels"], [self.PHONE, {"id": "team-chat2", "label": "Team chat", "send": ["post"]}])
        self.assertNotIn("manifestError", entry)

    def test_a_manifest_without_channels_registers_and_lists_none(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin())).returncode, 0)
        self.assertNotIn("channels", self.entry())

    def test_a_channels_value_that_is_not_a_list_of_objects_refuses(self) -> None:
        for value, why in (([], "`channels` is not a non-empty list"), ({"phone": self.PHONE}, "`channels` is not a non-empty list"),
                           ("bin/push", "`channels` is not a non-empty list"), (False, "`channels` is not a non-empty list"),
                           (["bin/push"], "`channels` holds something that is not an object of id, label and send"),
                           ([self.PHONE, None], "`channels` holds something that is not an object of id, label and send"),
                           ([{**self.PHONE, "shell": True}], "`channels` holds something that is not an object of id, label and send")):
            with self.subTest(value=value):
                added = self.run_sd("plugin", "add", str(self.plugin(channels=value)))
                self.assertEqual(added.returncode, 1, added.stdout)
                self.assertIn(why, added.stderr)
                self.assertFalse(self.config_path.exists(), "a refused manifest registered")

    def test_a_channel_id_that_is_missing_malformed_or_declared_twice_refuses_and_names_it(self) -> None:
        for channels, why in (([{"label": "Phone", "send": ["push"]}], "channel id None is not"),
                              ([{**self.PHONE, "id": "Phone"}], "channel id 'Phone' is not"),
                              ([{**self.PHONE, "id": "my phone"}], "channel id 'my phone' is not"),
                              ([{**self.PHONE, "id": 7}], "channel id 7 is not"),
                              ([{**self.PHONE, "id": "p" * 33}], f"channel id {'p' * 33!r} is not"),
                              ([self.PHONE, {**self.PHONE, "label": "Again"}], "channel id 'phone' is declared twice")):
            with self.subTest(channels=channels):
                added = self.run_sd("plugin", "add", str(self.plugin(channels=channels)))
                self.assertEqual(added.returncode, 1, added.stdout)
                self.assertIn(why, added.stderr)

    def test_a_channel_with_no_label_refuses_and_names_the_channel(self) -> None:
        for label in (None, "", "  ", 7, ["Phone"]):
            with self.subTest(label=label):
                channel = {**self.PHONE, "label": label} if label is not None else {"id": "phone", "send": ["push"]}
                added = self.run_sd("plugin", "add", str(self.plugin(channels=[channel])))
                self.assertEqual(added.returncode, 1, added.stdout)
                self.assertIn("channel 'phone' declares no `label`", added.stderr)

    def test_a_send_that_is_not_a_program_then_its_arguments_refuses_and_names_the_channel(self) -> None:
        # A string would need a shell; an option or the message in first place would run what the message says.
        for send in (None, "bin/push {title}", [], ["bin/push", 7], ["bin/push", ""], ["", "{title}"], ["--title", "{title}"],
                     ["{title}"], ["bin/{body}", "x"], {"program": "bin/push"}):
            with self.subTest(send=send):
                channel = {"id": "phone", "label": "Phone", **({} if send is None else {"send": send})}
                added = self.run_sd("plugin", "add", str(self.plugin(channels=[channel])))
                self.assertEqual(added.returncode, 1, added.stdout)
                self.assertIn("channel 'phone': `send` is a list of arguments, the program first and the message not in it",
                              added.stderr)
                self.assertFalse(self.config_path.exists(), "a refused manifest registered")

    def test_channels_edited_bad_since_add_are_a_manifest_error_and_no_channel_is_listed(self) -> None:
        self.assertEqual(self.run_sd("plugin", "add", str(self.plugin(channels=[self.PHONE]))).returncode, 0)
        self.plugin(channels=[{**self.PHONE, "send": "bin/push"}])
        entry = self.entry()
        self.assertEqual(entry["prefix"], "pp")
        self.assertIn("channel 'phone': `send` is a list of arguments", entry["manifestError"])
        self.assertNotIn("channels", entry)


class NewTests(PluginFixture):
    """sd:15772: `sd plugin new PATH` writes a starter plugin of four files and registers nothing.

    The load-bearing case is `test_the_starter_registers_as_written_and_its_page_reads_its_setting`: a starter that
    `sd plugin add` refused, or whose page did not load, would be a template of the mistake it exists to prevent."""

    FILES = ["pages/mynotes.html", "pages/mynotes.py", "pages/static/mynotes.js", "sd-plugin.json"]

    def new(self, folder: str = "my-notes", *options: str) -> subprocess.CompletedProcess[str]:
        return self.run_sd("plugin", "new", str(self.tmp / folder), *options)

    def files(self, root: pathlib.Path) -> list[str]:
        return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())

    def test_the_command_to_run_next_holds_a_folder_with_a_space_as_one_argument(self) -> None:
        """sd:15934: printed bare, the pasted command named two folders."""
        made = self.new("my notes")
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(made.stdout.splitlines()[-1],
                         f"Next: sd plugin add '{self.tmp / 'my notes'}', restart the dashboard, then open /mynotes.")

    def test_it_writes_a_manifest_one_page_its_html_and_its_script_and_registers_nothing(self) -> None:
        root = self.tmp / "my-notes"
        made = self.new()
        self.assertEqual((made.returncode, made.stderr), (0, ""))
        self.assertEqual(self.files(root), self.FILES)
        self.assertEqual(made.stdout.splitlines(), [
            f"wrote {root / 'sd-plugin.json'}", f"wrote {root / 'pages/mynotes.py'}", f"wrote {root / 'pages/mynotes.html'}",
            f"wrote {root / 'pages/static/mynotes.js'}",
            f"Next: sd plugin add {root}, restart the dashboard, then open /mynotes."])
        # The prefix and the name come from the folder's name; the page serves under the prefix and reads its one key.
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest, {
            "prefix": "mynotes", "interface": PACK.INTERFACE, "name": "My Notes",
            "description": "Adds the My Notes page. Replace this line: say what the plugin adds and who it is for.",
            "dashboard": {"pages": "pages"},
            "config": {"greeting": {"description": "The line the My Notes page shows: one line, 80 characters at most",
                                    "pattern": "[^\\u0000-\\u001f\\u007f]{1,80}"}}})
        page = (root / "pages/mynotes.py").read_text(encoding="utf-8")
        self.assertIn('PAGE = Page(section="My Notes", routes=("/mynotes",), html="mynotes.html", item="plugin",', page)
        self.assertIn('api=(Api("/api/mynotes/page", _read),)', page)
        self.assertIn('writes.read_settings(read.connection, ["mynotes.greeting"])', page)
        compile(page, "mynotes.py", "exec")
        html = (root / "pages/mynotes.html").read_text(encoding="utf-8")
        self.assertIn("<title>My Notes · system</title>", html)
        self.assertIn('<body data-page="My Notes">', html)
        self.assertIn('<script src="/ui/mynotes/mynotes.js"></script>', html)
        script = (root / "pages/static/mynotes.js").read_text(encoding="utf-8")
        self.assertIn("fetch('/api/mynotes/page'", script)
        # As text, never as markup: the greeting is a setting anyone with `sd config set` writes.
        self.assertIn("$('greeting').textContent = doc.greeting;", script)
        self.assertNotIn("innerHTML", script)
        self.assertFalse(self.config_path.exists(), "sd plugin new registered something")

    def test_the_prefix_is_the_folder_s_letters_and_the_name_its_words(self) -> None:
        for folder, prefix, name in (("garden-watering_log", "gardenwa", "Garden Watering Log"), ("Shop 3D", "shopd", "Shop 3D"),
                                     ("io", "io", "Io")):
            with self.subTest(folder=folder):
                self.assertEqual(self.new(folder).returncode, 0)
                manifest = json.loads((self.tmp / folder / "sd-plugin.json").read_text(encoding="utf-8"))
                self.assertEqual((manifest["prefix"], manifest["name"]), (prefix, name))
                self.assertEqual(self.files(self.tmp / folder), [name.replace("mynotes", prefix) for name in self.FILES])

    def test_the_options_name_the_prefix_and_the_name(self) -> None:
        made = self.new("2026-notes", "--prefix", "gw", "--name", "Garden: watering & more")
        self.assertEqual(made.returncode, 0, made.stderr)
        root = self.tmp / "2026-notes"
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        self.assertEqual((manifest["prefix"], manifest["name"]), ("gw", "Garden: watering & more"))
        self.assertEqual(self.files(root), ["pages/gw.html", "pages/gw.py", "pages/static/gw.js", "sd-plugin.json"])
        self.assertIn('section="Garden: watering & more", routes=("/gw",)', (root / "pages/gw.py").read_text(encoding="utf-8"))
        self.assertEqual(made.stdout.splitlines()[-1], f"Next: sd plugin add {root}, restart the dashboard, then open /gw.")

    def test_the_plugins_page_example_runs_as_written(self) -> None:
        """sd:16462: the page's own commands, in a fresh home, leave a plugin that `sd plugin list` shows and whose read
        answers. The files it says to edit are the ones the starter writes."""
        page = (REPO_ROOT / "docs" / "plugins.md").read_text(encoding="utf-8")
        example = page.split("## A minimal example\n", 1)[1].split("\n## ", 1)[0]
        block = example.split("```bash\n", 1)[1].split("```", 1)[0]
        home = self.tmp / "home"
        sd_db.initialise(home=home)
        script = f'sd() {{ {shlex.quote(sys.executable)} {shlex.quote(str(SD))} "$@"; }}\n{block}'
        done = subprocess.run(["bash", "-euo", "pipefail", "-c", script], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "HOME": str(home)}, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        listed, read = done.stdout.split("Next: sd plugin add", 1)[1].rsplit("{", 1)
        self.assertRegex(listed, r"(?m)^hello\b.*")
        self.assertIn("Hello from Hello.", read)
        self.assertEqual(sorted(re.findall(r"(?m)^\d\. `([^`]+)`", example)), self.files(home / "code" / "hello"))

    def test_the_starter_registers_as_written_and_its_page_reads_its_setting(self) -> None:
        root = self.tmp / "my-notes"
        self.assertEqual(self.new().returncode, 0)
        added = self.run_sd("plugin", "add", str(root))
        self.assertEqual(added.returncode, 0, added.stderr)
        entry = json.loads(self.run_sd("plugin", "list", "--json").stdout)[0]
        self.assertEqual((entry["prefix"], entry["name"], entry["pages"], entry["config"]),
                         ("mynotes", "My Notes", str(root / "pages"), ["greeting"]))
        self.assertTrue(entry["description"].startswith("Adds the My Notes page."))
        self.assertNotIn("manifestError", entry)
        self.assertNotIn("dashboardError", entry)
        # The page as the dashboard loads and serves it, without a browser session (`sd plugin api`, sd:14782).
        sd_db.initialise(home=self.tmp / "home")
        read = self.run_sd("plugin", "api", "/api/mynotes/page")
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(json.loads(read.stdout)["greeting"], "Hello from My Notes.")
        self.assertEqual(self.run_sd("config", "set", "mynotes.greeting", "Water the ferns").returncode, 0)
        self.assertEqual(json.loads(self.run_sd("plugin", "api", "/api/mynotes/page").stdout)["greeting"], "Water the ferns")
        refused = self.run_sd("config", "set", "mynotes.greeting", "x" * 81)
        self.assertNotEqual(refused.returncode, 0, "the starter's own pattern took 81 characters")

    def test_a_starter_the_dashboard_would_skip_refuses_with_the_loader_s_own_reason(self) -> None:
        """sd:15862: `new` took any prefix and name the manifest takes, and the dashboard's loader then skipped the page:
        `sd plugin new notes` wrote a page at /notes, then the core's, and said to open it. The loader's own check reads the
        starter before it is put in place, so the reason is the one Settings would show, no list of the core's names
        is kept here, and a refusal leaves nothing behind, as the one for a reserved prefix does."""
        (self.tmp / "tasks").mkdir()
        for folder, options, why in (("settings", (), "route /settings collides with a core page"),
                                     ("tasks", (), "route /tasks collides with a core page"),
                                     ("my-notes", ("--name", "Tasks"), "section Tasks collides with a core page")):
            with self.subTest(folder=folder):
                made = self.new(folder, *options)
                self.assertEqual((made.returncode, made.stdout), (2, ""), made.stderr)
                self.assertEqual(made.stderr.splitlines(), [
                    f"sd plugin new: the dashboard would skip this plugin: {why}; pass --prefix or --name"])
        # Nothing at the target: no folder made, and one that was there and empty is empty still.
        self.assertEqual(sorted(path.name for path in self.tmp.iterdir() if path.name in ("settings", "tasks", "my-notes")), ["tasks"])
        self.assertEqual(list((self.tmp / "tasks").iterdir()), [])
        # The remedy it names: the same folder with another prefix and name.
        self.assertEqual(self.new("settings", "--prefix", "mynotes", "--name", "My Notes").returncode, 0)

    def test_a_starter_that_takes_what_a_plugin_here_holds_refuses(self) -> None:
        """sd:16346: Notes left the core for a built-in, and `new notes` wrote a starter that `sd plugin add` then refused.
        A prefix is `add`'s own check; a page's name is the loader's, which reads the plugins that are on beside the starter."""
        mine = self.plugin("mine", prefix="garden")
        self.write_config({"plugins": [str(mine)]})
        built_in = REPO_ROOT / "plugins" / "notes"
        for folder, options, why in (
                ("notes", (), f"prefix 'notes' is already registered by {built_in}; pass --prefix"),
                ("garden", (), f"prefix 'garden' is already registered by {mine}; pass --prefix"),
                ("my-notes", ("--name", "Notes"),
                 "the dashboard would skip this plugin: section Notes is another plugin page's; pass --prefix or --name")):
            with self.subTest(folder=folder):
                made = self.new(folder, *options)
                self.assertEqual((made.returncode, made.stdout, made.stderr), (2, "", f"sd plugin new: {why}\n"))
                self.assertFalse((self.tmp / folder).exists())
        # Off, the built-in holds neither: the starter is written, and it registers.
        self.write_config({"plugins_off": ["notes"]})
        made = self.new("notes")
        self.assertEqual((made.returncode, made.stderr), (0, ""))
        added = self.run_sd("plugin", "add", str(self.tmp / "notes"))
        self.assertEqual(added.returncode, 0, added.stderr)

    def test_a_check_that_cannot_run_leaves_the_starter_and_says_so(self) -> None:
        """A machine with no dashboard to ask (no `sd_db` built yet) still gets its starter, and reads why nothing checked it."""
        load_sd()
        starter = importlib.import_module("sd_plugin_new")
        root = self.tmp / "my-notes"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.config_home)}), \
                mock.patch.object(starter, "_skipped", side_effect=ImportError("no dashboard here")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = starter.plugin_new(argparse.Namespace(path=str(root), prefix=None, name=None))
        self.assertEqual((code, self.files(root)), (0, self.FILES))
        self.assertEqual(err.getvalue(), "sd plugin new: the dashboard's loader did not check this plugin: ImportError: no dashboard here\n")
        self.assertEqual(out.getvalue().splitlines()[-1], f"Next: sd plugin add {root}, restart the dashboard, then open /mynotes.")

    def test_a_new_plugin_loads_in_the_dashboard_as_written(self) -> None:
        """sd:15862: the starter, registered, through the loader the dashboard starts with: one page, none skipped."""
        root = self.tmp / "my-notes"
        self.assertEqual(self.new().returncode, 0)
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)
        entries = self.listed()
        dashboard = str(REPO_ROOT / "dashboard")
        sys.path.insert(0, dashboard)
        self.addCleanup(sys.path.remove, dashboard)
        plugins = importlib.import_module("sd_dashboard.v2.plugins")
        self.addCleanup(plugins.install, [])
        plugins.install(entries)
        self.assertEqual(plugins.SKIPPED, [])
        self.assertEqual([(row["prefix"], row["routes"]) for row in plugins.LOADED], [("mynotes", ["/mynotes"])])

    def test_an_empty_folder_is_filled(self) -> None:
        (self.tmp / "my-notes").mkdir()
        self.assertEqual(self.new().returncode, 0)
        self.assertEqual(self.files(self.tmp / "my-notes"), self.FILES)

    def test_a_folder_that_holds_something_or_a_file_at_the_path_refuses_and_nothing_is_written(self) -> None:
        root = self.tmp / "my-notes"
        (root / "pages").mkdir(parents=True)
        (root / "pages" / "mynotes.py").write_text("mine\n", encoding="utf-8")
        taken = self.tmp / "taken"
        taken.write_text("a file\n", encoding="utf-8")
        for folder in ("my-notes", "taken"):
            with self.subTest(folder=folder):
                made = self.new(folder)
                self.assertEqual((made.returncode, made.stdout), (2, ""))
                self.assertIn(f"sd plugin new: {self.tmp / folder} exists and is not an empty folder; nothing was written",
                              made.stderr)
        self.assertEqual(self.files(root), ["pages/mynotes.py"])
        self.assertEqual((root / "pages" / "mynotes.py").read_text(encoding="utf-8"), "mine\n")
        self.assertEqual(taken.read_text(encoding="utf-8"), "a file\n")
        # A second run over its own output is that same refusal: no file of the first is replaced.
        self.assertEqual(self.new("again").returncode, 0)
        (self.tmp / "again" / "sd-plugin.json").write_text("{}\n", encoding="utf-8")
        self.assertEqual(self.new("again").returncode, 2)
        self.assertEqual((self.tmp / "again" / "sd-plugin.json").read_text(encoding="utf-8"), "{}\n")

    def test_a_prefix_that_is_not_2_to_8_lower_case_letters_refuses_and_nothing_is_written(self) -> None:
        for folder, options, prefix in (("my-notes", ("--prefix", "Notes"), "Notes"), ("my-notes", ("--prefix", "n"), "n"),
                                        ("my-notes", ("--prefix", "n2"), "n2"), ("my-notes", ("--prefix", "my-notes"), "my-notes"),
                                        ("my-notes", ("--prefix", "notebooks"), "notebooks"), ("2026", (), ""), ("x-1", (), "x")):
            with self.subTest(folder=folder, options=options):
                made = self.new(folder, *options)
                self.assertEqual((made.returncode, made.stdout), (2, ""))
                self.assertIn(f"sd plugin new: {prefix!r} is not a prefix: 2 to 8 lower-case letters; pass --prefix", made.stderr)
                self.assertFalse((self.tmp / folder).exists())

    def test_a_name_that_is_not_one_short_line_without_quote_backslash_or_brace_refuses(self) -> None:
        # The name is written into a Python string, a script and a document: each mark here would end one early.
        for name in ('The "best" notes', "back\\slash", "{brace", "brace}", "n" * 41, "two\nlines", "   "):
            with self.subTest(name=name):
                made = self.new("my-notes", "--name", name)
                self.assertEqual((made.returncode, made.stdout), (2, ""))
                self.assertIn("sd plugin new: the name is one line of up to 40 characters, with no quote, backslash, brace or "
                              "control character; pass --name", made.stderr)
                self.assertFalse((self.tmp / "my-notes").exists())
        self.assertEqual(self.new("my-notes", "--name", "n" * 40).returncode, 0)

    def test_a_name_the_manifest_refuses_is_refused_before_anything_is_written(self) -> None:
        """sd:15862: `new` held the name to its own list (the quotes, a backslash, a brace, a line feed) and the manifest
        to another (`validate_name`: no control character). A name with a tab or a carriage return wrote the four
        files, `sd plugin add` then refused the manifest, and the carriage return ended the script's string early."""
        for name in ("tab\there", "carriage\rreturn", "bell\x07rings", "del\x7fete", "escape\x1b[0m"):
            with self.subTest(name=name):
                made = self.new("my-notes", "--name", name)
                self.assertEqual((made.returncode, made.stdout), (2, ""), made.stderr)
                self.assertIn("sd plugin new: the name is one line of up to 40 characters, with no quote, backslash, brace or "
                              "control character; pass --name", made.stderr)
                self.assertFalse((self.tmp / "my-notes").exists())
        # What `new` takes, `add` takes: the longest name, with every mark the manifest allows.
        self.assertEqual(self.new("my-notes", "--name", "Garden: watering & more, <40 chars long>").returncode, 0)
        self.assertEqual(self.run_sd("plugin", "add", str(self.tmp / "my-notes")).returncode, 0)

    def test_a_name_with_markup_characters_is_shown_as_typed_by_the_page_it_writes(self) -> None:
        """The name is escaped where it goes into the document: `<` would open a tag there and end the heading early."""
        import html.parser

        name = "Q&A <beta> &amp; R&D"
        made = self.new("my-notes", "--name", name)
        self.assertEqual(made.returncode, 0, made.stderr)
        root = self.tmp / "my-notes"

        class Read(html.parser.HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.tags: list[str] = []
                self.open = ""
                self.page = ""
                self.text: dict[str, str] = {}

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                self.tags.append(tag)
                self.open = tag
                if tag == "body":
                    self.page = dict(attrs).get("data-page") or ""

            def handle_endtag(self, tag: str) -> None:
                self.open = ""

            def handle_data(self, data: str) -> None:
                if self.open in ("title", "h1"):
                    self.text[self.open] = self.text.get(self.open, "") + data

        read = Read()
        read.feed((root / "pages/mynotes.html").read_text(encoding="utf-8"))
        self.assertEqual((read.text["h1"], read.text["title"], read.page), (name, f"{name} · system", name))
        self.assertNotIn("beta", read.tags)
        # The manifest and the page module hold the name as typed: `sd plugin list` and the rail print text, not markup.
        self.assertEqual(json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))["name"], name)
        self.assertIn(f'section="{name}"', (root / "pages/mynotes.py").read_text(encoding="utf-8"))
        self.assertIn(f"'The {name} plugin is installed.'", (root / "pages/static/mynotes.js").read_text(encoding="utf-8"))
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)

    def test_a_prefix_the_backbone_reserves_refuses_as_sd_plugin_add_would(self) -> None:
        # `sd plugin add` refuses each of these, so a starter written under one could never be registered.
        load_sd()
        from sd_main_base import RESERVED_PREFIXES
        cases = [("my-notes", ("--prefix", prefix)) for prefix in sorted(RESERVED_PREFIXES)]
        for folder, options in (*cases, ("Display", ()), ("build", ())):
            with self.subTest(folder=folder, options=options):
                prefix = options[1] if options else folder.lower()
                made = self.new(folder, *options)
                self.assertEqual((made.returncode, made.stdout), (2, ""), made.stderr)
                self.assertIn(f"sd plugin new: {prefix!r} is reserved by the backbone; pass --prefix", made.stderr)
                self.assertFalse((self.tmp / folder).exists())

    def test_a_name_with_an_apostrophe_or_a_backtick_refuses_as_the_other_quote_does(self) -> None:
        # The script holds the name in a '...' string and in a `...` template: either mark ends it early, the script
        # does not parse, and the page stays at "Reading…".
        for name in ("Sam's Notes", "My `best` notes"):
            with self.subTest(name=name):
                made = self.new("my-notes", "--name", name)
                self.assertEqual((made.returncode, made.stdout), (2, ""), made.stderr)
                self.assertIn("with no quote, backslash, brace or control character; pass --name", made.stderr)
                self.assertFalse((self.tmp / "my-notes").exists())


class StalledRootTests(PluginFixture):
    """sd:2540. One plugin root that never answers must not block a lookup it does not own.

    The stalled root is a FIFO named `sd-plugin.json`: opening it for reading
    waits for a writer, the way an open() under an ungranted volume waited for
    16 hours on 2026-10-01 (sd:2537). A lookup waits for every root listed
    before the owner, so registry order decides what a stalled root costs:
    nothing after the owner; before it, a refusal within ROOT_READ_SECONDS,
    since the silent root may own the prefix.
    """

    def stalled(self) -> pathlib.Path:
        root = self.tmp / "stalled"
        root.mkdir()
        fifo = root / "sd-plugin.json"
        os.mkfifo(fifo)
        self.addCleanup(self.release, fifo)
        return root

    @staticmethod
    def release(fifo: pathlib.Path) -> None:
        """Give a reader still waiting in this process its writer, so its thread ends."""

        with contextlib.suppress(OSError):
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))

    def owner(self) -> pathlib.Path:
        return self.plugin("owner", config=ConfigTests.DECLARED)

    def test_the_owner_s_key_answers_while_a_later_root_hangs(self) -> None:
        """A lookup that waited for the later root would time it out and warn that it skipped it.

        sd:6885: the old wall-clock bound on the child failed under load; the warning does not.
        """
        self.write_config({"plugins": [str(self.owner()), str(self.stalled())],
                           "config": {"pp": {"google_account": "personal"}}})
        got = self.run_sd("config", "get", "pp.google_account", timeout=30)
        self.assertEqual((got.returncode, got.stdout.strip(), got.stderr), (0, "personal", ""),
                         "the lookup waited for a root listed after its owner")

    def test_an_earlier_silent_root_makes_the_key_refuse_within_the_bound(self) -> None:
        stalled, owner = self.stalled(), self.owner()
        self.write_config({"plugins": [str(stalled), str(owner)],
                           "config": {"pp": {"google_account": "personal"}}})
        got = self.run_sd("config", "get", "pp.google_account", timeout=30)
        self.assertNotEqual(got.returncode, 0, got.stdout)
        self.assertIn(f"prefix 'pp' is ambiguous: plugin root(s) {stalled}, registered before {owner}",
                      got.stderr)

    def test_a_core_key_reads_no_plugin_root(self) -> None:
        self.write_config({"plugins": [str(self.stalled())], "config": {"sd": {"gate_slots": "3"}}})
        got = self.run_sd("config", "get", "sd.gate_slots", timeout=30)
        self.assertEqual((got.returncode, got.stdout.strip(), got.stderr), (0, "3", ""))

    def test_a_root_silent_past_the_bound_is_skipped_with_a_warning(self) -> None:
        sd = load_sd()
        self.enterContext(patch_family(sd, "ROOT_READ_SECONDS", 0.3))
        self.enterContext(patch_family(sd, "root_read_seconds", lambda: sd.ROOT_READ_SECONDS))  # the message names the bound; load must not move it
        stalled, owner = str(self.stalled()), str(self.owner())
        self.only_silent(stalled)
        said, found = io.StringIO(), {}

        def scan() -> None:
            with contextlib.redirect_stderr(said):
                found.update({prefix: path for prefix, (path, _) in sd.scan([owner, stalled]).items()})

        worker = threading.Thread(target=scan, daemon=True)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive(), "the scan waited on the stalled root past its bound")
        self.assertEqual(list(found), ["pp"])
        self.assertIn(f"warning: skipped plugin root {stalled}: its sd-plugin.json did not answer within 0.3s",
                      said.getvalue())

    def test_the_list_returns_within_the_bound_and_names_the_silent_root(self) -> None:
        """sd:2555: `plugin list` read each root in turn, so the stalled one held the whole list."""

        sd = load_sd()
        self.enterContext(patch_family(sd, "ROOT_READ_SECONDS", 0.3))
        self.enterContext(patch_family(sd, "root_read_seconds", lambda: sd.ROOT_READ_SECONDS))  # the message names the bound; load must not move it
        stalled, owner = str(self.stalled()), str(self.owner())
        self.only_silent(stalled)
        said, shown, done = io.StringIO(), io.StringIO(), []
        args = argparse.Namespace(json=True)

        def listing() -> None:
            with mock.patch.object(sd.sd_lib, "machine_config", return_value={"plugins": [stalled, owner]}), \
                    contextlib.redirect_stderr(said), contextlib.redirect_stdout(shown):
                done.append(sd.plugin_list(args))

        worker = threading.Thread(target=listing, daemon=True)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive(), "the list waited on the stalled root past its bound")
        self.assertEqual(done, [0])
        silent = "its sd-plugin.json did not answer within 0.3s"
        self.assertEqual([(e["root"], e["readable"], e.get("prefix")) for e in json.loads(shown.getvalue()) if not e.get("builtin")],
                         [(stalled, False, None), (owner, True, "pp")])
        self.assertIn(f"warning: skipped plugin root {stalled}: {silent}", said.getvalue())

    def test_a_loaded_machine_stretches_the_bound_for_a_slow_root(self) -> None:
        """A gate at load 3 per core read a local manifest past 5 s and skipped it: starved, not hung."""

        sd = load_sd()
        self.enterContext(patch_family(sd, "ROOT_READ_SECONDS", 1.0))
        owner = str(self.owner())
        read = sd.read_manifest

        def starved_read(path: pathlib.Path) -> dict[str, object]:
            time.sleep(1.5)
            return read(path)

        self.enterContext(patch_family(sd, "read_manifest", starved_read))
        cores = os.cpu_count() or 1
        with mock.patch.object(sd.os, "getloadavg", return_value=(3.0 * cores, 0.0, 0.0)), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(list(sd.scan([owner])), ["pp"])
        with mock.patch.object(sd.os, "getloadavg", return_value=(99.0 * cores, 0.0, 0.0)):
            self.assertEqual(sd.root_read_seconds(), 3.0)
        with mock.patch.object(sd.os, "getloadavg", return_value=(0.0, 0.0, 0.0)):
            self.assertEqual(sd.root_read_seconds(), 1.0)

    def test_a_root_that_answers_again_serves_the_next_scan_and_skips_the_ones_that_gave_up(self) -> None:
        """sd:15541: a root's reads take turns on one thread. Once the stalled read ends, a scan whose bound passed is
        not read for, the next one reads the manifest as it is then, and the thread ends with its last read."""

        sd = load_sd()
        self.enterContext(patch_family(sd, "root_read_seconds", lambda: 0.3))
        owner, read, release, reads = str(self.owner()), sd.read_manifest, threading.Event(), []
        self.addCleanup(release.set)

        def stalled_read(path: pathlib.Path) -> dict[str, object]:
            reads.append(path)
            release.wait(30)
            return read(path)

        def held() -> list[threading.Thread]:
            return [thread for thread in threading.enumerate() if thread.name == f"sd plugin root {owner}"]

        self.enterContext(patch_family(sd, "read_manifest", stalled_read))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual([sd.scan([owner]), sd.scan([owner])], [{}, {}])
            self.assertEqual([entry["readable"] for entry in sd.described([owner])], [False])
        self.assertEqual((len(held()), len(reads)), (1, 1))
        release.set()
        self.enterContext(patch_family(sd, "root_read_seconds", lambda: 30.0))
        self.assertEqual(list(sd.scan([owner])), ["pp"])
        self.assertEqual(len(reads), 2, "a scan that gave up was read for")
        for thread in held():
            thread.join(10)
        self.assertEqual(held(), [])

    def test_scans_of_one_root_at_once_all_answer(self) -> None:
        """A root another scan reads now is waited for, not skipped as silent (sd:15541)."""

        sd = load_sd()
        self.enterContext(patch_family(sd, "root_read_seconds", lambda: 30.0))
        owner, read = str(self.owner()), sd.read_manifest

        def slow_read(path: pathlib.Path) -> dict[str, object]:
            time.sleep(0.05)
            return read(path)

        self.enterContext(patch_family(sd, "read_manifest", slow_read))
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            found = list(pool.map(lambda _: list(sd.scan([owner])), range(8)))
        self.assertEqual(found, [["pp"]] * 8)

    def test_registration_refuses_while_a_root_is_silent(self) -> None:
        """A silent root may own the prefix being registered; a uniqueness check cannot skip it."""

        stalled = str(self.stalled())
        self.write_config({"plugins": [stalled]})
        newcomer = self.plugin("newcomer")
        added = self.run_sd("plugin", "add", str(newcomer), timeout=60)
        self.assertNotEqual(added.returncode, 0, "a plugin registered while another root was silent")
        self.assertIn(f"plugin root(s) {stalled} did not answer within", added.stderr)
        self.assertEqual(self.config()["plugins"], [stalled])


class SharedPrefixTests(PluginFixture):
    """sd:2540 review round 2. Two registered roots with one prefix: the earlier entry owns it.

    A manifest edited after registration can give two roots one prefix. The
    owner must follow the registry, never whichever manifest answers first,
    or one store write lands in a different plugin from the next.
    """

    def owners(self, delays: dict[str, float], wanted: str | None) -> pathlib.Path:
        sd = load_sd()
        first, second = str(self.plugin("first")), str(self.plugin("second"))
        read = sd.read_manifest

        def slow_read(path: pathlib.Path) -> dict[str, object]:
            time.sleep(delays[path.parent.name])
            return read(path)

        self.enterContext(patch_family(sd, "read_manifest", slow_read))
        found = sd.scan([first, second], wanted=wanted)
        return found["pp"][0].parent

    def test_the_earlier_registry_entry_owns_a_shared_prefix_whatever_answers_first(self) -> None:
        for delays in ({"first": 0.4, "second": 0.0}, {"first": 0.0, "second": 0.4}):
            for wanted in ("pp", None):
                with self.subTest(delays=delays, wanted=wanted):
                    self.assertEqual(self.owners(delays, wanted).name, "first",
                                     "the root that answered first took the prefix, not the earlier registry entry")

    def test_a_later_duplicate_never_takes_a_prefix_from_an_earlier_root_past_the_bound(self) -> None:
        """Review round 3: the earlier root timed out, so it may own the prefix; refuse, never promote."""

        sd = load_sd()
        self.enterContext(patch_family(sd, "ROOT_READ_SECONDS", 0.3))
        first, second = str(self.kinded("first")), str(self.kinded("second"))
        self.only_silent(first)
        read = sd.read_manifest

        def slow_read(path: pathlib.Path) -> dict[str, object]:
            time.sleep(2.0 if path.parent.name == "first" else 0.0)
            return read(path)

        self.enterContext(patch_family(sd, "read_manifest", slow_read))
        lookups = {
            "scan for pp": lambda: sd.scan([first, second], wanted="pp"),
            "full scan": lambda: sd.scan([first, second]),
            "declared_config": lambda: sd.declared_config("pp"),
            "resolve_kind": lambda: sd.resolve_kind("pp.tip"),
        }
        with patch_family(sd, "registry", return_value=[first, second]), \
                mock.patch.object(sd.sd_lib, "machine_config", return_value={}), \
                contextlib.redirect_stderr(io.StringIO()):
            for name, lookup in lookups.items():
                with self.subTest(lookup=name):
                    with self.assertRaises(sd.Refusal, msg="a later duplicate took the prefix") as refused:
                        lookup()
                    self.assertIn(f"prefix 'pp' is ambiguous: plugin root(s) {first}, registered before {second}",
                                  str(refused.exception))


class CorePolicyConfigTests(PluginFixture):
    def test_core_policy_round_trips_without_a_plugin_and_preserves_unrelated_settings(self):
        self.write_config({"plugins": [], "config": {"pp": {"kept": "value"}}})
        for key, value in (("external_reviews", "configured"), ("copilot_review", "never")):
            with self.subTest(key=key):
                result = self.run_sd("config", "set", "sd." + key, value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.run_sd("config", "get", "sd." + key).stdout.strip(), value)
        listing = self.run_sd("config", "list", "sd", "--json")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertEqual(json.loads(listing.stdout)["external_reviews"]["value"], "configured")
        self.assertEqual(self.config()["config"]["pp"], {"kept": "value"})
        self.assertEqual(self.run_sd("config", "unset", "sd.external_reviews").returncode, 0)
        self.assertNotIn("external_reviews", self.config()["config"]["sd"])

    def test_the_retired_merge_keys_are_declared_by_nobody(self):
        """sd:3014: `repo.runner_merge` is the one merge setting; the old pair reads nothing."""
        self.write_config({"plugins": [], "config": {"sd": {"merge_authorization": "controlled"}}})
        for key in ("assistant_merge", "merge_authorization"):
            with self.subTest(key=key):
                self.assertNotEqual(self.run_sd("config", "set", "sd." + key, "controlled").returncode, 0)
                self.assertNotEqual(self.run_sd("config", "get", "sd." + key).returncode, 0)
        self.assertNotIn("assistant_merge", json.loads(self.run_sd("config", "list", "sd", "--json").stdout))
        self.assertIn("not declared by sd any more: merge_authorization", self.run_sd("config", "list", "sd").stdout)

    def test_new_user_has_no_grant_and_invalid_policy_writes_nothing(self):
        self.assertNotEqual(self.run_sd("config", "get", "sd.external_reviews").returncode, 0)
        for key, value in (("external_reviews", "true"), ("copilot_review", "sometimes"),
                           ("typo", "configured")):
            with self.subTest(key=key):
                self.assertNotEqual(self.run_sd("config", "set", "sd." + key, value).returncode, 0)
                self.assertFalse(self.config_path.exists())

    def test_the_auto_key_takes_a_list_of_its_four_names_and_refuses_another_word(self):
        """sd:15856, sd:15858. `sd.auto` names what runs with no word from the operator; unset names nothing."""
        self.assertNotEqual(self.run_sd("config", "get", "sd.auto").returncode, 0)
        for bad in ("bogus", "threads,bogus", "threads,", ",rule", "Threads", "threads push"):
            with self.subTest(bad=bad):
                self.assertNotEqual(self.run_sd("config", "set", "sd.auto", bad).returncode, 0)
                self.assertFalse(self.config_path.exists())
        for value in ("rule", "threads,push", "enqueue,rule,threads,push"):
            with self.subTest(value=value):
                self.assertEqual(self.run_sd("config", "set", "sd.auto", value).returncode, 0)
                self.assertEqual(self.run_sd("config", "get", "sd.auto").stdout.strip(), value)
        self.assertEqual(self.config()["config"]["sd"]["auto"], "enqueue,rule,threads,push")  # a machine key, in config.json


class PluginSettingRowTests(PluginFixture):
    """sd:5109: a plugin key is a `setting` row wherever a workflow database exists; `config.json` only where none does."""

    def configured(self) -> None:
        root = self.plugin(config=ConfigTests.DECLARED)
        added = self.run_sd("plugin", "add", str(root))
        self.assertEqual(added.returncode, 0, added.stderr)
        self.home = self.tmp / "home"
        sd_db.initialise(home=self.home)

    def row(self) -> object:
        connection = sd_db.connect(home=self.home)
        try:
            return sd_writes.read_settings(connection, ["pp.google_account"]).get("pp.google_account")
        finally:
            connection.close()

    def test_a_plugin_key_reads_the_row_and_ignores_the_file_line(self) -> None:
        self.configured()
        config = self.config()
        config["config"] = {"pp": {"google_account": "file"}}
        self.write_config(config)
        unset = self.run_sd("config", "get", "pp.google_account")
        self.assertNotEqual(unset.returncode, 0, unset.stdout)
        self.assertIn("pp.google_account is not set", unset.stderr)
        self.assertIn("is not read: the workflow database answers for it", unset.stderr)
        done = self.run_sd("config", "set", "pp.google_account", "row")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.row(), "row")
        self.assertEqual(self.config()["config"], {"pp": {"google_account": "file"}})
        self.assertEqual(self.run_sd("config", "get", "pp.google_account").stdout.strip(), "row")
        for _ in range(2):  # the file line first, then the row
            self.assertEqual(self.run_sd("config", "unset", "pp.google_account").returncode, 0)
        self.assertIsNone(self.row())

    def test_unset_deletes_the_file_line_before_the_shared_row(self) -> None:
        """Lane review of sd:13217: a remove that keeps a file key names `sd config unset` to delete it. With
        a database, unset cleared the shared row and kept the file line; with no row it refused, `not set`."""
        self.configured()
        self.write_config({**self.config(), "config": {"pp": {"google_account": "file"}}})
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "row").returncode, 0)
        first = self.run_sd("config", "unset", "pp.google_account")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertNotIn("config", self.config())
        self.assertEqual(self.row(), "row")
        self.assertIn("`sd config unset --shared pp.google_account` unsets it", first.stdout)
        second = self.run_sd("config", "unset", "pp.google_account")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIsNone(self.row())
        self.write_config({**self.config(), "config": {"pp": {"google_account": "file"}}})
        alone = self.run_sd("config", "unset", "pp.google_account")
        self.assertEqual(alone.returncode, 0, alone.stderr)
        self.assertNotIn("config", self.config())
        self.assertNotIn("--shared", alone.stdout)

    def test_unset_reads_the_row_before_it_deletes_the_line(self) -> None:
        """Lane review of sd:13217: unset deleted the line, then failed reading the row; a retry cleared it."""
        self.configured()
        self.write_config({**self.config(), "config": {"pp": {"google_account": "file"}}})
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "row").returncode, 0)
        db = sd_db.database.local_path(self.home)
        held = db.read_bytes()
        db.write_bytes(b"not a database" * 512)
        failed = self.run_sd("config", "unset", "pp.google_account")
        self.assertNotEqual(failed.returncode, 0, failed.stdout)
        self.assertEqual(self.config()["config"], {"pp": {"google_account": "file"}})
        db.write_bytes(held)
        retried = self.run_sd("config", "unset", "pp.google_account")
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertNotIn("config", self.config())
        self.assertEqual(self.row(), "row")

    def test_unset_local_deletes_the_line_alone_and_leaves_the_row(self) -> None:
        """Lane review of sd:13217: the dashboard named `sd config unset <key>` for this machine's line; with no
        line it cleared the shared row. `--local`, the command it names now, never touches the row."""
        self.configured()
        self.write_config({**self.config(), "config": {"pp": {"google_account": "file"}}})
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "row").returncode, 0)
        done = self.run_sd("config", "unset", "--local", "pp.google_account")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("config", self.config())
        self.assertEqual(self.row(), "row")
        again = self.run_sd("config", "unset", "--local", "pp.google_account")
        self.assertNotEqual(again.returncode, 0, again.stdout)
        self.assertIn("not set in this machine's config", again.stderr)
        self.assertEqual(self.row(), "row")
        both = self.run_sd("config", "unset", "--local", "--shared", "pp.google_account")
        self.assertNotEqual(both.returncode, 0, both.stdout)
        self.assertEqual(self.row(), "row")

    def test_unset_shared_deletes_the_row_alone_and_refuses_what_no_row_holds(self) -> None:
        """Lane review of sd:13217: `--shared` names the row's store, so the line this machine holds stays."""
        self.configured()
        self.write_config({**self.config(), "config": {"pp": {"google_account": "file"}}})
        self.assertEqual(self.run_sd("config", "set", "pp.google_account", "row").returncode, 0)
        done = self.run_sd("config", "unset", "--shared", "pp.google_account")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNone(self.row())
        self.assertEqual(self.config()["config"], {"pp": {"google_account": "file"}})
        again = self.run_sd("config", "unset", "--shared", "pp.google_account")
        self.assertNotEqual(again.returncode, 0, again.stdout)
        self.assertIn("not set in the workflow database", again.stderr)
        self.assertEqual(self.config()["config"], {"pp": {"google_account": "file"}})
        mine = self.run_sd("config", "unset", "--shared", "sd.external_reviews")
        self.assertNotEqual(mine.returncode, 0, mine.stdout)
        self.assertIn("this machine's alone", mine.stderr)

    def test_a_row_the_pattern_refuses_is_named_not_returned(self) -> None:
        self.configured()
        connection = sd_db.connect(home=self.home, write=True)
        try:
            sd_writes.set_setting(connection, "pp.google_account", "Not-Lower")
        finally:
            connection.close()
        got = self.run_sd("config", "get", "pp.google_account")
        self.assertNotEqual(got.returncode, 0)
        self.assertIn("in the workflow database does not match", got.stderr)

    def test_a_database_that_does_not_answer_is_not_the_file(self) -> None:
        self.configured()
        self.write_config({**self.config(), "config": {"pp": {"google_account": "file"}}})
        sd_db.default_path(self.home).write_bytes(b"not a database")
        got = self.run_sd("config", "get", "pp.google_account")
        self.assertNotEqual(got.returncode, 0)
        self.assertNotIn("file", got.stdout)


MANIFEST = "sd-plugin.json"
GIT = ["git", "-c", "user.name=operator", "-c", "user.email=operator@example.test",
       "-c", "init.defaultBranch=main", "-c", "advice.detachedHead=false"]


class LifecycleTests(PluginFixture):
    """sd:12087: add, update and remove for a checkout holding two plugins, `alpha/` and `beta/`.

    `origin.git` is the upstream; `plugins` is the registered checkout, a
    clone of it; `work` is a second clone that commits and pushes the change
    an update fetches.
    """

    def setUp(self) -> None:
        super().setUp()
        # An update this process runs asks on a terminal (sd:16124), the suite's own included.
        self.enterContext(mock.patch("sys.stdin", io.StringIO()))
        self.git("init", "--quiet", "--bare", str(self.tmp / "origin.git"), cwd=self.tmp)
        self.work = self.tmp / "work"
        self.git("clone", "--quiet", str(self.tmp / "origin.git"), str(self.work), cwd=self.tmp)
        for name, prefix in (("alpha", "aa"), ("beta", "bb")):
            self.manifest(self.work / name, {"prefix": prefix, "interface": PACK.INTERFACE,
                                             "config": ConfigTests.DECLARED})
        self.push("two plugins")
        self.checkout = self.tmp / "plugins"
        self.git("clone", "--quiet", str(self.tmp / "origin.git"), str(self.checkout), cwd=self.tmp)
        self.alpha, self.beta = self.checkout / "alpha", self.checkout / "beta"

    def git(self, *args: str, cwd: pathlib.Path) -> str:
        return subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, text=True, check=True,
                              env=clean_environment()).stdout.strip()

    @staticmethod
    def manifest(root: pathlib.Path, body: dict[str, object]) -> None:
        root.mkdir(parents=True, exist_ok=True)
        (root / "sd-plugin.json").write_text(json.dumps(body), encoding="utf-8")

    def push(self, message: str) -> str:
        self.git("add", "-A", cwd=self.work)
        self.git("commit", "--quiet", "-m", message, cwd=self.work)
        self.git("push", "--quiet", "origin", "HEAD:main", cwd=self.work)
        return self.git("rev-parse", "HEAD", cwd=self.work)

    def head(self) -> str:
        return self.git("rev-parse", "HEAD", cwd=self.checkout)

    def registered(self) -> None:
        for root in (self.alpha, self.beta):
            added = self.run_sd("plugin", "add", str(root))
            self.assertEqual(added.returncode, 0, added.stderr)

    def run_in(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return self.run_sd(*args, stdin=stdin)

    def break_beta(self) -> str:
        self.manifest(self.work / "beta", {"prefix": "bb", "interface": PACK.INTERFACE, "configg": {}})
        return self.push("beta goes bad")

    def environ(self) -> dict[str, str]:
        return {"HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.config_home)}

    def test_add_update_and_remove_two_plugins_of_one_checkout(self) -> None:
        self.registered()
        old = self.head()
        self.assertEqual({e["prefix"]: (e["checkout"], e["head"]) for e in self.listed()},
                         {"aa": (str(self.checkout), old), "bb": (str(self.checkout), old)})
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": "Moves.", "config": ConfigTests.DECLARED})
        new = self.push("alpha moves")
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertIn(f"aa: {old[:12]} -> {new[:12]}", updated.stdout)
        self.assertIn(f"bb: {old[:12]} -> {new[:12]}", updated.stdout, "one commit moves every plugin in the repo")
        self.assertIn("Restart the dashboard", updated.stdout)
        self.assertEqual([e["head"] for e in self.listed()], [new, new])
        for name in ("aa", "bb"):
            removed = self.run_in("plugin", "remove", name)
            self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(self.config()["plugins"], [])
        self.assertTrue((self.alpha / "sd-plugin.json").exists(), "the checkout stays on disk")

    def updated_on_a_terminal(self, answer: str, before_answer=lambda: None) -> tuple[int, str, str]:
        """`sd plugin update aa` in this process with a terminal on stdin: the exit code, stdout and stderr."""
        sd = load_sd()

        def readline() -> str:
            before_answer()
            return answer

        stdin = mock.Mock(isatty=mock.Mock(return_value=True), closed=False, readline=readline)
        with mock.patch.dict(os.environ, self.environ()), mock.patch("sys.stdin", stdin), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = sd.plugin_update(argparse.Namespace(name="aa", commit=None))
        return code, out.getvalue(), err.getvalue()

    def alpha_moves(self, message: str = "alpha moves") -> str:
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": "Moves.",
                                            "config": ConfigTests.DECLARED})
        (self.work / "alpha" / "page.py").write_text("one\ntwo\n", encoding="utf-8")
        return self.push(message)

    def test_an_update_prints_the_commits_and_the_diffstat_before_head_moves(self) -> None:
        """sd:16124: update said `old -> new` alone, after the fact."""
        self.registered()
        old, new = self.head(), self.alpha_moves("alpha \x1b[31mmoves")
        seen: list[str] = []
        code, out, err = self.updated_on_a_terminal("y\n", lambda: seen.append(self.head()))
        self.assertEqual((code, seen, self.head()), (0, [old], new), err)
        shown = err.split("Move ")[0]
        self.assertIn(f"{self.checkout}: {old[:12]} -> {new[:12]}\n", shown)
        self.assertRegex(shown, r"\n  \+ [0-9a-f]{7,} alpha \?\[31mmoves\n")
        self.assertRegex(shown, r"\n  alpha/page\.py +\| 2 \+\+\n")
        self.assertIn("2 files changed", shown)
        self.assertIn("\n  changes a manifest: alpha/sd-plugin.json\n", shown)
        self.assertIn(f"aa: {old[:12]} -> {new[:12]}", out)

    def test_a_no_on_a_terminal_leaves_head_and_the_journal_untouched(self) -> None:
        self.registered()
        old = self.head()
        first = self.alpha_moves()
        self.cut_off("aa")  # HEAD is at `first`, with the journal that names the way back
        held = self.journal().read_bytes()
        (self.work / "alpha" / "page.py").write_text("three\n", encoding="utf-8")
        self.push("alpha moves again")
        for answer in ("n\n", "\n", ""):
            with self.subTest(answer=answer):
                code, out, err = self.updated_on_a_terminal(answer)
                self.assertEqual((code, out), (1, ""), err)
                self.assertIn("nothing moved", err)
                self.assertEqual((self.head(), self.branch(), self.journal().read_bytes()), (first, "main", held))
        self.assertEqual(json.loads(held)["old"], old)

    def test_a_head_that_moved_while_the_question_waited_refuses(self) -> None:
        """The nightly run may move the checkout while a terminal waits for its answer."""
        self.registered()
        self.alpha_moves()

        def commit() -> None:
            self.git("commit", "--quiet", "--allow-empty", "-m", "mine", cwd=self.checkout)

        code, _, err = self.updated_on_a_terminal("y\n", commit)
        self.assertEqual(code, 1, err)
        self.assertIn("moved while the question waited", err)
        self.assertEqual(self.git("log", "-1", "--format=%s", cwd=self.checkout), "mine")
        self.assertFalse(self.journal().exists())

    def test_a_run_with_no_terminal_shows_the_change_and_moves_without_asking(self) -> None:
        """repo-sync runs this verb every night, with nothing on stdin."""
        self.registered()
        old, new = self.head(), self.alpha_moves()
        updated = self.run_sd("plugin", "update", "aa", stdin="")
        self.assertEqual((updated.returncode, self.head()), (0, new), updated.stderr)
        self.assertIn("alpha moves", updated.stderr)
        self.assertNotIn("[y/N]", updated.stderr)
        back = self.run_sd("plugin", "update", "aa", "--commit", old, stdin="")
        self.assertEqual((back.returncode, self.head()), (0, old), back.stderr)
        self.assertRegex(back.stderr, r"\n  - [0-9a-f]{7,} alpha moves\n")

    def test_an_update_with_nothing_new_prints_no_diff_and_asks_nothing(self) -> None:
        self.registered()
        code, out, err = self.updated_on_a_terminal("")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"aa: at {self.head()[:12]}", out)

    def test_a_long_history_is_cut_and_counted(self) -> None:
        self.registered()
        shown = importlib.import_module("sd_main_plugin").SHOWN
        for number in range(shown + 2):
            self.git("commit", "--quiet", "--allow-empty", "-m", f"step {number}", cwd=self.work)
        self.git("push", "--quiet", "origin", "HEAD:main", cwd=self.work)
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertEqual(len(re.findall(r"(?m)^  \+ ", updated.stderr)), shown)
        self.assertIn("\n  and 2 more commits\n", updated.stderr)

    def test_an_ordinary_update_keeps_the_branch_so_the_next_one_finds_its_upstream(self) -> None:
        """Lane review of sd:12211: update detached HEAD at `@{u}`, so the next run could not resolve
        `@{u}` and fell back to `origin/HEAD`, which may name another branch. An update without
        `--commit` fast-forwards the tracked branch and leaves HEAD on it."""
        self.registered()
        for message in ("alpha moves", "alpha moves again"):
            with self.subTest(message):
                self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": message,
                                                    "config": ConfigTests.DECLARED})
                new = self.push(message)
                updated = self.run_sd("plugin", "update", "aa")
                self.assertEqual(updated.returncode, 0, updated.stderr)
                self.assertEqual((self.head(), self.branch()), (new, "main"))
                self.assertEqual(self.git("rev-parse", "main", cwd=self.checkout), new)

    def test_an_update_whose_branch_does_not_fast_forward_refuses_and_nothing_moves(self) -> None:
        self.registered()
        (self.alpha / "local.txt").write_text("mine\n", encoding="utf-8")
        self.git("add", "-A", cwd=self.checkout)
        self.git("commit", "--quiet", "-m", "local work", cwd=self.checkout)
        mine = self.head()
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": "Moves.", "config": ConfigTests.DECLARED})
        self.push("alpha moves")
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn("does not fast-forward", updated.stderr)
        self.assertIn("nothing moved", updated.stderr)
        self.assertEqual((self.head(), self.branch()), (mine, "main"))

    def test_a_pin_detaches_and_a_later_plain_update_refuses_rather_than_switch(self) -> None:
        """`--commit` pins the checkout, detached; a later update without `--commit` has no branch to
        follow, so it refuses with the remedy instead of moving to `origin/HEAD`."""
        self.registered()
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": "Moves.", "config": ConfigTests.DECLARED})
        pin = self.push("alpha moves")
        pinned = self.run_sd("plugin", "update", "aa", "--commit", pin)
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        self.assertEqual((self.head(), self.branch()), (pin, ""), "a pin is a detached HEAD")
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": "Moves again.", "config": ConfigTests.DECLARED})
        self.push("alpha moves again")
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn("HEAD is detached", updated.stderr)
        self.assertIn("--commit", updated.stderr)
        self.assertEqual(self.head(), pin)

    def test_a_pin_at_the_current_commit_still_detaches(self) -> None:
        """Lead review of sd:12211: `--commit HEAD` on a branch resolved to the commit HEAD was at, so
        nothing checked out; the pin stayed on main and a later plain update moved past it."""
        self.registered()
        old = self.head()
        pinned = self.run_sd("plugin", "update", "aa", "--commit", "HEAD")
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        self.assertEqual((self.head(), self.branch()), (old, ""), "a pin is a detached HEAD")
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": "Moves.", "config": ConfigTests.DECLARED})
        self.push("alpha moves")
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn("HEAD is detached", updated.stderr)
        self.assertEqual(self.head(), old)

    def test_a_refused_pin_at_the_current_commit_puts_the_branch_back(self) -> None:
        """Lane review of sd:12211: `--commit HEAD` detached HEAD, a stale committed lock refused it, and the
        refusal had no earlier commit to go back to, so it left HEAD detached. A refusal after the checkout
        moved puts the branch back."""
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "config": ConfigTests.DECLARED})
        self.assertEqual(self.run_sd("plugin", "lock", str(self.work / "alpha")).returncode, 0)
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": "Moves.", "config": ConfigTests.DECLARED})
        new = self.push("alpha's lock goes stale")
        self.git("pull", "--quiet", cwd=self.checkout)
        self.registered()
        pinned = self.run_sd("plugin", "update", "aa", "--commit", "HEAD")
        self.assertEqual(pinned.returncode, 1, pinned.stdout)
        self.assertEqual((self.head(), self.branch()), (new, "main"))

    def test_a_re_run_refuses_a_registered_root_the_cut_off_update_deleted(self) -> None:
        """Lead review of sd:12211: the target deleted beta's folder and the update stopped after its
        checkout. The re-run read no checkout for the missing root, so it validated alpha alone and
        ended the journal. Every root the journal records, and every registered root gone from the
        checkout, is validated: a missing one refuses and the checkout goes back."""
        self.registered()
        old = self.head()
        shutil.rmtree(self.work / "beta")
        new = self.push("beta goes away")
        self.cut_off("aa")
        self.assertEqual(self.head(), new)
        self.assertFalse(self.beta.exists())
        again = self.run_sd("plugin", "update", "aa")
        self.assertEqual(again.returncode, 1, again.stdout)
        self.assertIn(f"bb: no {MANIFEST} at {self.beta / MANIFEST}", again.stderr)
        self.assertIn(f"back at {old[:12]}", again.stderr)
        self.assertEqual(self.head(), old)
        self.assertTrue((self.beta / MANIFEST).exists())
        self.assertFalse(self.journal().exists())

    def test_a_registered_root_gone_from_the_checkout_refuses_an_update(self) -> None:
        """No journal: a pull outside `update` deleted beta's folder; an update of alpha names it and refuses."""
        self.registered()
        shutil.rmtree(self.work / "beta")
        new = self.push("beta goes away")
        self.git("pull", "--quiet", cwd=self.checkout)
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        # No journal names its prefix, and no manifest is left to read one from: the root names it.
        self.assertIn(f"{self.beta}: no {MANIFEST} at {self.beta / MANIFEST}", updated.stderr)
        self.assertEqual(self.head(), new)

    def paged(self) -> None:
        """Give alpha and beta one dashboard page each, upstream and in the checkout, so a test can ask whether both load."""
        for name, prefix in (("alpha", "aa"), ("beta", "bb")):
            pages = self.work / name / "pages"
            pages.mkdir()
            (pages / f"{prefix}.py").write_text(
                "from sd_dashboard.v2.pages import Api, Page\n\n\n"
                f"def _x(read):\n    return {{'hello': '{prefix}'}}\n\n\n"
                f"PAGE = Page(section='Page {prefix}', routes=('/{prefix}',), html='{prefix}.html', item='sd:15785',\n"
                f"            api=(Api('/api/{prefix}/x', _x),))\n", encoding="utf-8")
            (pages / f"{prefix}.html").write_text(f"<!doctype html><title>{prefix}</title>", encoding="utf-8")
            self.manifest(self.work / name, {"prefix": prefix, "interface": PACK.INTERFACE, "config": ConfigTests.DECLARED,
                                             "dashboard": {"pages": "pages"}})
        self.push("each plugin gets a page")
        self.git("pull", "--quiet", cwd=self.checkout)

    def served(self) -> dict[str, object]:
        """Each plugin's page read as the dashboard serves it (`sd plugin api`): prefix -> its document, or its refusal."""
        found: dict[str, object] = {}
        for prefix in ("aa", "bb"):
            read = self.run_sd("plugin", "api", f"/api/{prefix}/x")
            found[prefix] = json.loads(read.stdout) if read.returncode == 0 else read.stderr.strip()
        return found

    def test_an_update_to_a_commit_that_deletes_a_registered_plugin_s_folder_refuses_and_goes_back(self) -> None:
        """The plain case, with no cut-off update and no pull outside `update`: upstream deletes beta's folder while this
        machine still registers it. A plugin repository drops a plugin this way; `update` must refuse and put the
        checkout back, so both plugins' pages go on serving until the operator removes the registration."""
        self.paged()
        self.registered()
        sd_db.initialise(home=self.tmp / "home")
        both = {"aa": {"hello": "aa"}, "bb": {"hello": "bb"}}
        self.assertEqual(self.served(), both)
        old, plugins = self.head(), self.config()["plugins"]
        shutil.rmtree(self.work / "beta")
        new = self.push("beta goes away")
        # By the other plugin's name, by the gone one's, and with no name: every one refuses the same way.
        for name in (("aa",), ("bb",), ()):
            with self.subTest(name=name):
                updated = self.run_sd("plugin", "update", *name)
                self.assertEqual(updated.returncode, 1, updated.stdout)
                self.assertEqual(updated.stdout, "", "a refused update named a move or asked for a restart")
                self.assertIn(f"sd: {self.checkout} at {new[:12]} is refused, so it is back at {old[:12]}: "
                              f"bb: no {MANIFEST} at {self.beta / MANIFEST}", updated.stderr)
                self.assertEqual(self.head(), old)
                self.assertEqual(self.branch(), "main", "a refused update puts the checkout back on its branch")
                self.assertTrue((self.beta / MANIFEST).is_file())
                self.assertEqual(self.git("status", "--porcelain", cwd=self.checkout), "")
                self.assertFalse(self.journal().exists(), "it went back, so nothing is cut off")
                self.assertEqual(self.config()["plugins"], plugins)
                self.assertEqual([(e["prefix"], e["readable"], e["head"], e.get("manifestError"), e.get("dashboardError"))
                                  for e in self.listed()], [("aa", True, old, None, None), ("bb", True, old, None, None)])
                self.assertEqual(self.served(), both)

    def test_a_bad_sibling_at_the_new_commit_puts_the_checkout_back(self) -> None:
        self.registered()
        old = self.head()
        self.break_beta()
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn("bb: manifest carries key(s) outside the closed vocabulary: configg", updated.stderr)
        self.assertIn(f"back at {old[:12]}", updated.stderr)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.branch(), "main", "a refused update puts the checkout back on its branch")

    def newer_beta(self) -> str:
        self.manifest(self.work / "beta", {"prefix": "bb", "interface": PACK.INTERFACE + 1})
        return self.push("beta needs a newer pack")

    def test_an_update_to_a_newer_interface_goes_back(self) -> None:
        """sd:15848: the pack that runs cannot serve the new commit, so the checkout stays at the one it can. A later
        update succeeds once the pack moved."""
        self.registered()
        old = self.head()
        new = self.newer_beta()
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn("Update the pack", updated.stderr)
        self.assertEqual((self.head(), self.branch()), (old, "main"))
        sd, err = load_sd(), io.StringIO()
        with mock.patch.dict(os.environ, self.environ()), patch_family(sd, "INTERFACE", PACK.INTERFACE + 1), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(sd.plugin_update(argparse.Namespace(name="aa", commit=None)), 0)
        self.assertEqual(self.head(), new)
        self.assertEqual(re.findall(r"^warning: (\w+)", err.getvalue(), re.M), ["aa"])

    def test_a_re_run_puts_back_a_cut_off_update_to_a_newer_interface(self) -> None:
        self.registered()
        old = self.head()
        new = self.newer_beta()
        self.cut_off("aa")
        self.assertEqual(self.head(), new)
        again = self.run_sd("plugin", "update", "aa")
        self.assertEqual(again.returncode, 1, again.stdout)
        self.assertIn("Update the pack", again.stderr)
        self.assertEqual((self.head(), self.branch()), (old, "main"))
        self.assertFalse(self.journal().exists())

    def test_a_new_commit_with_a_bad_name_or_channel_puts_the_checkout_back(self) -> None:
        """sd:15772: `update` runs `add`'s checks on `name` and `channels` too, so no update registers a channel
        `sd_notify` would then run as written."""
        self.registered()
        old = self.head()
        for block, why in (({"name": ["Beta"]}, "bb: `name` is not a non-empty string"),
                           ({"channels": [{"id": "phone", "label": "Phone", "send": "bin/push {title}"}]},
                            "bb: channel 'phone': `send` is a list of arguments")):
            with self.subTest(block=block):
                self.manifest(self.work / "beta", {"prefix": "bb", "interface": PACK.INTERFACE, **block})
                self.push("beta goes bad")
                updated = self.run_sd("plugin", "update", "aa")
                self.assertEqual(updated.returncode, 1, updated.stdout)
                self.assertIn(why, updated.stderr)
                self.assertIn(f"back at {old[:12]}", updated.stderr)
                self.assertEqual(self.head(), old)
        self.assertNotIn("channels", self.listed()[1])

    def test_a_new_commit_listing_a_skill_it_does_not_ship_puts_the_checkout_back(self) -> None:
        """Review of build/sd-4598: `update` runs `add`'s checks, `skills`, `agents` and `bin` included."""
        self.registered()
        old = self.head()
        self.manifest(self.work / "beta", {"prefix": "bb", "interface": PACK.INTERFACE, "skills": ["sd-gone"]})
        self.push("beta lists a skill it does not ship")
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn("bb: skills['sd-gone'] 'skills/sd-gone/SKILL.md' does not exist", updated.stderr)
        self.assertIn(f"back at {old[:12]}", updated.stderr)
        self.assertEqual(self.head(), old)

    def test_a_re_run_after_a_cut_off_update_validates_and_goes_back(self) -> None:
        self.registered()
        old = self.head()
        new = self.break_beta()
        self.cut_off()
        self.assertEqual((self.head(), self.branch()), (new, "main"), "the update fast-forwarded main")
        self.assertTrue(self.journal().exists(), "the cut-off update left its journal")
        updated = self.run_sd("plugin", "update")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn(f"back at {old[:12]}", updated.stderr)
        self.assertEqual(self.head(), old)
        self.assertEqual(self.branch(), "main", "the journal names the branch the cut-off update left")
        self.assertEqual(self.git("rev-parse", "main", cwd=self.checkout), old, "main goes back with HEAD")
        self.assertFalse(self.journal().exists(), "a finished rollback ends the journal")

    def journal(self) -> pathlib.Path:
        return self.checkout / ".git" / "sd-plugin-update.json"

    def cut_off(self, name: str | None = None) -> None:
        """An update that stops after its checkout, before it validates."""
        sd = load_sd()
        with mock.patch.dict(os.environ, self.environ()), patch_family(sd, "roll_back",
                                                                            side_effect=KeyboardInterrupt), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                sd.plugin_update(argparse.Namespace(name=name, commit=None))

    def test_a_repeat_of_a_whole_update_rolls_nothing_back(self) -> None:
        """Review of sd:12087, last round: a re-run read git's reflog, so it took a finished update for a
        cut-off one and went back past a plugin registered after it. Only an update's own journal, which a
        finished update ends, names a way back."""
        self.registered()
        gamma = {"interface": PACK.INTERFACE, "config": ConfigTests.DECLARED}
        self.manifest(self.work / "gamma", {**gamma, "prefix": "gg"})
        self.push("gamma arrives")
        self.assertEqual(self.run_sd("plugin", "update").returncode, 0)
        self.manifest(self.work / "gamma", {**gamma, "prefix": "cc"})
        new = self.push("gamma takes its prefix")
        first = self.run_sd("plugin", "update")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse(self.journal().exists(), "a finished update ends its journal")
        self.assertEqual(self.run_sd("plugin", "add", str(self.checkout / "gamma")).returncode, 0)
        again = self.run_sd("plugin", "update")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.head(), new)

    def test_a_journal_that_does_not_read_or_names_another_head_is_not_followed(self) -> None:
        """The journal is a file on disk: one that is not its shape, or that names a target HEAD is not at,
        names no way back, and the update ends it."""
        self.registered()
        old = self.head()
        for body in ("not json", "[]", json.dumps({"old": "0" * 40, "targets": "1" * 40, "branch": 7, "prefixes": []}),
                     json.dumps({"old": "0" * 40, "targets": ["1" * 40], "branch": None, "prefixes": {}})):
            with self.subTest(body=body):
                self.journal().write_text(body, encoding="utf-8")
                updated = self.run_sd("plugin", "update")
                self.assertEqual(updated.returncode, 0, updated.stderr)
                self.assertEqual(self.head(), old)
                self.assertFalse(self.journal().exists())

    def branch(self) -> str:
        return subprocess.run([*GIT, "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=self.checkout,
                              capture_output=True, text=True, env=clean_environment()).stdout.strip()

    def test_an_ignored_file_the_new_commit_tracks_is_kept_and_nothing_moves(self) -> None:
        self.registered()
        old = self.head()
        (self.checkout / ".git" / "info" / "exclude").write_text("alpha/local.json\n", encoding="utf-8")
        (self.alpha / "local.json").write_text("mine\n", encoding="utf-8")
        (self.work / "alpha" / "local.json").write_text("theirs\n", encoding="utf-8")
        self.push("alpha tracks local.json")
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn("nothing moved", updated.stderr)
        self.assertEqual((self.alpha / "local.json").read_text(encoding="utf-8"), "mine\n")
        self.assertEqual(self.head(), old)

    def test_a_rollback_over_an_ignored_file_refuses_and_keeps_it(self) -> None:
        (self.work / "alpha" / "cache.txt").write_text("tracked\n", encoding="utf-8")
        old = self.push("alpha tracks cache.txt")
        self.git("pull", "--quiet", cwd=self.checkout)
        self.registered()
        (self.work / "alpha" / "cache.txt").unlink()
        (self.work / ".gitignore").write_text("alpha/cache.txt\n", encoding="utf-8")
        new = self.break_beta()
        # The update stopped after its checkout; a file the new commit ignores appeared.
        self.cut_off()
        self.assertEqual(self.head(), new)
        (self.alpha / "cache.txt").write_text("mine\n", encoding="utf-8")
        updated = self.run_sd("plugin", "update")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn(f"Going back to {old} failed", updated.stderr)
        self.assertTrue(self.journal().exists(), "a rollback that failed keeps the journal for the next run")
        self.assertEqual((self.alpha / "cache.txt").read_text(encoding="utf-8"), "mine\n")
        # The command it names is the one it ran: it refuses too, and keeps the file.
        named = updated.stderr.split("then run: ", 1)[-1].strip()
        self.assertEqual(shlex.split(named)[:3], ["git", "-C", str(self.checkout)], updated.stderr)
        again = subprocess.run(shlex.split(named), capture_output=True, text=True, env=clean_environment())
        self.assertNotEqual(again.returncode, 0, named)
        self.assertEqual((self.alpha / "cache.txt").read_text(encoding="utf-8"), "mine\n")

    def test_no_known_way_back_names_a_command_that_keeps_ignored_files(self) -> None:
        self.registered()
        self.break_beta()
        self.git("pull", "--quiet", cwd=self.checkout)  # moved outside update: no journal names a way back
        updated = self.run_sd("plugin", "update")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn(f"git -C {self.checkout} checkout --no-overwrite-ignore --detach <commit>", updated.stderr)

    def malformed_lock(self, lock: bytes) -> None:
        self.registered()
        old = self.head()
        (self.work / "beta" / "sd-plugin.lock").write_bytes(lock)
        self.push("beta's lock does not read")
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout + updated.stderr)
        self.assertIn(f"back at {old[:12]}", updated.stderr)
        self.assertEqual(self.head(), old)

    def test_a_lock_that_is_not_an_object_puts_the_checkout_back(self) -> None:
        self.malformed_lock(b"[]")

    def test_a_lock_that_is_not_utf8_puts_the_checkout_back(self) -> None:
        self.malformed_lock(b"\xff\xfe")

    def test_a_dirty_checkout_refuses_before_it_moves(self) -> None:
        self.registered()
        old = self.head()
        self.manifest(self.work / "alpha", {"prefix": "aa", "interface": PACK.INTERFACE, "description": "Moves."})
        self.push("alpha moves")
        (self.checkout / "notes.txt").write_text("scratch\n", encoding="utf-8")
        updated = self.run_sd("plugin", "update", "aa")
        self.assertEqual(updated.returncode, 1, updated.stdout)
        self.assertIn("uncommitted or untracked files", updated.stderr)
        self.assertEqual(self.head(), old)

    def test_a_failed_rollback_names_the_commit_and_the_command(self) -> None:
        self.registered()
        old = self.head()
        self.break_beta()
        sd = load_sd()
        real, checkouts = sd.plugin_git, []

        def flaky(checkout: pathlib.Path, *args: str, **kwargs: object) -> tuple[int, str]:
            if args[:1] == ("checkout",):
                checkouts.append(args)
                if len(checkouts) == 2:
                    return 1, "error: the tree changed underneath"
            return real(checkout, *args, **kwargs)

        roots = [str(self.alpha), str(self.beta)]
        with mock.patch.dict(os.environ, self.environ()), patch_family(sd, "plugin_git", flaky):
            members = [sd.describe(root) for root in roots]
            with self.assertRaises(sd.Refusal) as refused:
                sd.update_checkout(self.checkout, members, None, roots)
        self.assertIn(f"Going back to {old} failed", str(refused.exception))
        # The update fast-forwarded main, so the way back moves main back too (lane review of sd:12211).
        self.assertIn(f"git -C {self.checkout} checkout --no-overwrite-ignore -B main {old}", str(refused.exception))

    def settings_row(self, key: str) -> object:
        connection = sd_db.connect(home=self.tmp / "home")
        try:
            return sd_writes.read_settings(connection, [key]).get(key)
        finally:
            connection.close()

    def with_rows(self) -> None:
        self.registered()
        sd_db.initialise(home=self.tmp / "home")
        for key, value in (("aa.google_account", "alias"), ("aa.drive_writing_folder", "folder")):
            done = self.run_sd("config", "set", key, value)
            self.assertEqual(done.returncode, 0, done.stderr)

    def with_file_key(self) -> None:
        """One `config.aa` key in this machine's file beside the database's rows."""
        self.write_config({**self.config(), "config": {"aa": {"drive_writing_folder": "mine"}}})

    def test_remove_asks_before_it_deletes_the_settings(self) -> None:
        """The prompt counts this machine's file keys alone; the database's rows stay (review of sd:12211)."""
        self.with_rows()
        self.with_file_key()
        kept = self.run_in("plugin", "remove", "aa", stdin="n\n")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertIn("delete 1 settings for aa from this machine's config? [y/N]", kept.stderr)
        self.assertIn("kept 1 settings for aa", kept.stdout)
        self.assertEqual(self.config()["config"], {"aa": {"drive_writing_folder": "mine"}})
        self.assertEqual(self.config()["plugins"], [str(self.beta)])
        self.assertEqual(self.run_sd("plugin", "add", str(self.alpha)).returncode, 0)
        self.assertEqual(self.run_sd("config", "get", "aa.google_account").stdout.strip(), "alias",
                         "kept rows come back with the plugin")
        # sd:13217: the kept key came back unowned, so the re-added plugin's remove asks nothing and keeps it.
        again = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("[y/N]", again.stderr)
        self.assertEqual(self.config()["config"], {"aa": {"drive_writing_folder": "mine"}})
        self.assertEqual(self.settings_row("aa.google_account"), "alias")
        listed = self.run_sd("config", "list", "aa")
        self.assertEqual(listed.returncode, 1)
        self.assertIn("no plugin registered", listed.stderr)

    def test_the_named_unset_deletes_a_shared_row_while_the_plugin_is_registered(self) -> None:
        """The way the kept-rows line names to delete a shared row works, and it is the operator's act."""
        self.with_rows()
        unset = self.run_sd("config", "unset", "--shared", "aa.google_account")
        self.assertEqual(unset.returncode, 0, unset.stderr)
        self.assertIsNone(self.settings_row("aa.google_account"))
        removed = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertIn("kept 1 shared settings for aa", removed.stdout)
        self.assertEqual(self.settings_row("aa.drive_writing_folder"), "folder")

    def test_a_shared_unset_with_no_plugin_takes_no_key_a_manifest_could_not_declare(self) -> None:
        """sd:15986, lead review: the core's rows whose key holds a dot of its own were cleared as a removed plugin's."""
        self.with_rows()
        core = ("policy.owner.example", "google.accounts.home.email")
        connection = sd_db.connect(home=self.tmp / "home")
        try:
            for key in core:
                sd_writes.set_setting(connection, key, "kept")
        finally:
            connection.close()
        for prefix in ("aa", "bb"):
            self.assertEqual(self.run_in("plugin", "remove", prefix, stdin="n\n").returncode, 0)
        for key in core:
            with self.subTest(key=key):
                refused = self.run_sd("config", "unset", "--shared", key)
                self.assertEqual((refused.returncode, self.settings_row(key)), (1, "kept"), refused.stdout)
                self.assertIn("no plugin registered", refused.stderr)
        done = self.run_sd("config", "unset", "--shared", "aa.google_account")
        self.assertEqual((done.returncode, self.settings_row("aa.google_account")), (0, None), done.stderr)

    def test_the_named_unset_deletes_a_shared_row_after_the_last_registration_went(self) -> None:
        """sd:15986: only the row writer, called by hand, cleared the rows a removed plugin left."""
        self.with_rows()
        removed = self.run_in("plugin", "remove", "aa", stdin="n\n")
        named = re.search(r"`(sd config unset [^`]*aa\.google_account)`", removed.stdout)
        assert named is not None, removed.stdout
        done = self.run_sd(*shlex.split(named[1])[1:])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNone(self.settings_row("aa.google_account"))
        self.assertEqual(self.settings_row("aa.drive_writing_folder"), "folder")
        again = self.run_sd(*shlex.split(named[1])[1:])
        self.assertIn("not set in the workflow database", again.stderr)
        # The core's own rows, and every other verb, still need a registered prefix that declares the key.
        for args, why in ((("--shared", "display.off"), "no plugin registered"),
                          (("--shared", "issues.categories"), "issues declares no `config` keys"),
                          (("aa.drive_writing_folder",), "no plugin registered")):
            with self.subTest(args=args):
                refused = self.run_sd("config", "unset", *args)
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertIn(why, refused.stderr)

    def test_the_shared_row_command_a_remove_names_keeps_the_kept_line(self) -> None:
        """Lane review of sd:13217: a remove named one `sd config unset` for its kept file line and for a
        shared row, and unset deletes the line first; run for the row, it deleted the line and kept the row.
        Each line names the store its command deletes: the row's command leaves the line, the line's the row."""
        self.with_rows()
        self.write_config({**self.config(), "config": {"aa": {"google_account": "kept"}}})
        removed = self.run_in("plugin", "remove", "aa", stdin="n\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        shared = next(line for line in removed.stdout.splitlines() if "shared settings for aa" in line)
        named = re.search(r"`(sd config unset [^`]*aa\.google_account)`", shared)
        assert named is not None, shared
        self.assertEqual(self.run_sd("plugin", "add", str(self.alpha)).returncode, 0)
        done = self.run_sd(*shlex.split(named[1])[1:])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNone(self.settings_row("aa.google_account"))
        self.assertEqual(self.config()["config"], {"aa": {"google_account": "kept"}})
        line = self.run_sd("config", "unset", "aa.google_account")
        self.assertEqual(line.returncode, 0, line.stderr)
        self.assertNotIn("config", self.config())
        self.assertEqual(self.settings_row("aa.drive_writing_folder"), "folder")

    def test_remove_keeps_the_shared_rows_another_machine_may_read(self) -> None:
        """Review of sd:12211: the rows are the fleet's, in the one workflow database, while a registration is
        one machine's. Removing a satellite's registration with `y` deleted the rows the hub's registration of
        the same plugin still reads. No record says which machines register a plugin, so the rows stay."""
        self.with_rows()
        removed = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(self.settings_row("aa.google_account"), "alias")
        self.assertEqual(self.settings_row("aa.drive_writing_folder"), "folder")
        self.assertNotIn("[y/N]", removed.stderr, "nothing on this machine to delete, so nothing to ask")
        self.assertIn("kept 2 shared settings for aa", removed.stdout)
        self.assertIn("sd config unset --shared aa.drive_writing_folder", removed.stdout)

    def test_no_answer_keeps_the_settings(self) -> None:
        self.with_rows()
        kept = self.run_in("plugin", "remove", "aa")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertEqual(self.settings_row("aa.google_account"), "alias")

    def test_remove_on_a_satellite_whose_hub_is_down_still_removes(self) -> None:
        """Lead review of sd:12211: the completion message read the shared rows from the hub before the local
        write, so a satellite with its hub down exited 1 and kept the registration. The remove writes first; the
        rows are read for the message only, and an unanswered read says so and names `sd config unset`."""
        self.registered()
        with contextlib.closing(__import__("socket").socket()) as probe:  # a loopback port no one listens on
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        hub = self.tmp / "home" / ".config" / "sd" / "hub.json"
        hub.parent.mkdir(parents=True, exist_ok=True)
        hub.write_text(json.dumps({"hub": "127.0.0.1", "port": port}), encoding="utf-8")
        removed = self.run_in("plugin", "remove", "aa", stdin="n\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(self.config()["plugins"], [str(self.beta)])
        self.assertIn("removed aa", removed.stdout)
        self.assertIn("could not list the shared settings for aa", removed.stdout)
        self.assertIn("sd config unset --shared aa.<key>", removed.stdout)

    def test_a_remove_cut_off_before_its_write_changes_nothing(self) -> None:
        """The file keys go in the write that drops the registration, and no row is deleted: a cut-off remove
        leaves everything as it was, and a re-run asks again."""
        self.with_rows()
        self.with_file_key()
        sd = load_sd()
        with mock.patch.dict(os.environ, self.environ()), patch_family(sd, "write_config",
                                                                            side_effect=OSError("disk full")), \
                mock.patch.object(sys, "stdin", io.StringIO("y\n")), contextlib.redirect_stderr(io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                sd.plugin_remove(argparse.Namespace(name="aa"))
        self.assertEqual(self.settings_row("aa.google_account"), "alias")
        self.assertEqual(self.config()["config"], {"aa": {"drive_writing_folder": "mine"}})
        self.assertIn(str(self.alpha), self.config()["plugins"])
        again = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("[y/N]", again.stderr)
        self.assertEqual(self.config()["plugins"], [str(self.beta)])
        self.assertNotIn("config", self.config())

    def test_a_key_set_while_remove_asks_is_left_unowned_too(self) -> None:
        """sd:13217: the remove reads the config again after its prompt. A key `config set` wrote meanwhile
        is the removed root's on that fresh record, and in no list the remove made before it asked: it
        stays, unowned like the rest."""
        self.registered()
        self.with_file_key()
        sd = load_sd()

        def set_meanwhile(_question: str) -> bool:
            config = self.config()
            config["config"]["aa"]["google_account"] = "late"
            config["plugin_setting_owners"] = {"aa": {"google_account": str(self.alpha)}}
            self.write_config(config)
            return False

        with mock.patch.dict(os.environ, self.environ()), patch_family(sd, "asked", side_effect=set_meanwhile), \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sd.plugin_remove(argparse.Namespace(name="aa")), 0)
        self.assertEqual(self.config()["config"], {"aa": {"drive_writing_folder": "mine", "google_account": "late"}})
        self.assertEqual(self.config()["plugin_setting_owners"],
                         {"aa": {"drive_writing_folder": "", "google_account": ""}})

    def remove_with_core_key(self) -> tuple[str, str]:
        """`aa` removed, its settings confirmed, while the core reads `aa.google_account` itself."""
        sd, out, err = load_sd(), io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.environ()), mock.patch.object(PLUGIN, "CORE_SETTINGS", frozenset({"aa.google_account"})), \
                mock.patch.object(sys, "stdin", io.StringIO("y\n")), contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            self.assertEqual(sd.plugin_remove(argparse.Namespace(name="aa")), 0, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_remove_keeps_a_setting_the_core_dashboard_reads(self) -> None:
        """Review of sd:12087: removing a plugin whose prefix the core reads deleted a row a core page still read."""
        self.with_rows()
        out, err = self.remove_with_core_key()
        self.assertIn("keeps aa.google_account: the core dashboard reads it", err)
        self.assertIn("kept 1 shared settings for aa", out)
        self.assertNotIn("sd config unset --shared aa.google_account", out)
        self.assertEqual(self.settings_row("aa.google_account"), "alias")

    def test_remove_keeps_a_core_key_in_the_config_file_too(self) -> None:
        """With no database, settings sit in config.json's `config.<prefix>`; the core's key stays there."""
        self.registered()
        for key in ("aa.google_account", "aa.drive_writing_folder"):
            self.assertEqual(self.run_sd("config", "set", key, "alias").returncode, 0)
        out, _ = self.remove_with_core_key()
        self.assertIn("deleted 1 settings for aa", out)
        self.assertEqual(self.config()["config"], {"aa": {"google_account": "alias"}})
        # sd:13217: the key that stays is unowned, as every key a removed root leaves is.
        self.assertEqual(self.config()["plugin_setting_owners"], {"aa": {"google_account": ""}})

    def test_an_areas_keys_are_its_plugins_to_declare(self) -> None:
        """sd:16355: the core reads no key of an area, so each of its settings is one its plugin may declare."""
        load_sd()
        config = importlib.import_module("sd_main_config")
        for prefix, key in (("hoa", "google_account"), ("hoa", "water_system_folder"), ("home", "drive_folder")):
            with self.subTest(prefix=prefix, key=key):
                self.assertTrue(config.declarable(prefix, key))

    def test_core_settings_names_every_key_the_core_reads_under_a_plugin_prefix(self) -> None:
        """The keys `remove` keeps: the build runner's, and two under a built-in plugin's prefix: Tickets' categories
        (sd:16363) and the list `sd skill intake` reads (sd:16356); no area's (sd:16355)."""
        from sd_db import build as sd_build  # noqa: PLC0415
        self.assertLessEqual({sd_build.AUTO_PICKUP, sd_build.PAUSED, "issues.categories", "skills.intake_repos"}, load_sd().CORE_SETTINGS)

    def test_remove_keeps_settings_another_registered_plugin_names(self) -> None:
        """Review of sd:12087: a manifest edited after registration took another plugin's prefix; removing it
        cleared that plugin's settings. A prefix two registered roots name keeps its settings."""
        self.with_rows()
        self.manifest(self.beta, {"prefix": "aa", "interface": PACK.INTERFACE, "config": ConfigTests.DECLARED})
        removed = self.run_in("plugin", "remove", str(self.beta), stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertNotIn("[y/N]", removed.stderr)
        # It registered as bb, so it owns bb's settings alone (lane review of sd:12211).
        self.assertIn(f"{self.beta} registered as bb and its manifest names aa now", removed.stderr)
        self.assertEqual(self.settings_row("aa.google_account"), "alias")
        self.assertEqual(self.config()["plugins"], [str(self.alpha)])

    def test_a_re_run_after_a_cut_off_update_refuses_a_changed_prefix(self) -> None:
        """Review of sd:12087: a re-run read the prefix from the moved checkout, so it accepted the prefix
        change a whole update refuses. It reads the prefix at the commit it would go back to."""
        self.registered()
        old = self.head()
        self.manifest(self.work / "beta", {"prefix": "cc", "interface": PACK.INTERFACE, "config": ConfigTests.DECLARED})
        new = self.push("beta renames its prefix")
        whole = self.run_sd("plugin", "update", "aa")
        self.assertEqual(whole.returncode, 1, whole.stdout)
        self.assertIn("its prefix changed from 'bb' to 'cc'", whole.stderr)
        self.cut_off()
        self.assertEqual(self.head(), new)
        # Git's reflog is not the record: another move of HEAD since the cut-off changes nothing.
        self.git("checkout", "--quiet", "--detach", old, cwd=self.checkout)
        self.git("checkout", "--quiet", "--detach", new, cwd=self.checkout)
        self.git("reflog", "expire", "--expire=now", "--all", cwd=self.checkout)
        again = self.run_sd("plugin", "update")
        self.assertEqual(again.returncode, 1, again.stdout)
        self.assertIn("its prefix changed from 'bb' to 'cc'", again.stderr)
        self.assertEqual(self.head(), old)

    def test_remove_keeps_settings_a_removed_plugin_kept_under_the_prefix_it_now_names(self) -> None:
        """Lane review of sd:12211: aa was removed with its settings kept; beta, registered as bb, then
        named aa in its manifest, and its remove deleted aa's kept keys. A registration owns the settings of
        the prefix it registered with, not the one its manifest names now."""
        self.registered()
        self.write_config({**self.config(), "config": {"aa": {"drive_writing_folder": "kept"},
                                                       "bb": {"drive_writing_folder": "beta's"}}})
        kept = self.run_in("plugin", "remove", "aa", stdin="n\n")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.manifest(self.beta, {"prefix": "aa", "interface": PACK.INTERFACE, "config": ConfigTests.DECLARED})
        removed = self.run_in("plugin", "remove", str(self.beta), stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(self.config().get("config"), {"aa": {"drive_writing_folder": "kept"}})
        self.assertIn("deleted 1 settings for bb", removed.stdout)
        self.assertEqual(self.config()["plugins"], [])

    def test_a_later_registration_of_a_kept_prefix_never_deletes_the_earlier_one_s_settings(self) -> None:
        """Lane review of sd:12211: alpha (aa) was removed with its settings kept; a different
        checkout whose manifest also says aa registered, and its remove with `y` deleted alpha's kept
        value. A setting belongs to the registration that wrote it, not to whoever holds its prefix now."""
        self.registered()
        self.with_file_key()
        kept = self.run_in("plugin", "remove", "aa", stdin="n\n")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        gamma = self.tmp / "gamma"
        self.manifest(gamma, {"prefix": "aa", "interface": PACK.INTERFACE, "config": ConfigTests.DECLARED})
        self.assertEqual(self.run_sd("plugin", "add", str(gamma)).returncode, 0)
        self.assertEqual(self.run_sd("config", "set", "aa.google_account", "gamma").returncode, 0)
        removed = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("deleted 1 settings for aa", removed.stdout)
        self.assertIn("remove keeps aa.drive_writing_folder: this registration did not write it", removed.stderr)
        self.assertEqual(self.config()["config"], {"aa": {"drive_writing_folder": "mine"}})
        # sd:13217: alpha's root, registered again, owns it no more than gamma did; the operator's unset deletes it.
        self.assertEqual(self.run_sd("plugin", "add", str(self.alpha)).returncode, 0)
        again = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertNotIn("[y/N]", again.stderr)
        self.assertEqual(self.config()["config"], {"aa": {"drive_writing_folder": "mine"}})
        self.assertEqual(self.run_sd("plugin", "add", str(self.alpha)).returncode, 0)
        self.assertEqual(self.run_sd("config", "unset", "aa.drive_writing_folder").returncode, 0)
        self.assertNotIn("config", self.config())
        self.assertNotIn("plugin_setting_owners", self.config())

    def test_a_plugin_registered_at_a_removed_plugin_s_path_never_deletes_its_kept_settings(self) -> None:
        """sd:13217, ruling #138199: the owner record names a root, and a path is all it knows of a plugin, so
        another plugin registered at alpha's path read as alpha, and its remove with `y` deleted the settings
        alpha kept. A keeping remove leaves its keys unowned: no later remove deletes them, the one `config
        set` wrote and the one found in the file alike; `sd config unset` does."""
        self.registered()
        self.assertEqual(self.run_sd("config", "set", "aa.google_account", "alias").returncode, 0)
        self.write_config({**self.config(), "config": {"aa": {"google_account": "alias",
                                                              "drive_writing_folder": "mine"}}})
        kept = self.run_in("plugin", "remove", "aa", stdin="n\n")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertIn("kept 2 settings for aa", kept.stdout)
        self.manifest(self.alpha, {"prefix": "aa", "interface": PACK.INTERFACE,
                                   "config": {"drive_writing_folder": {"description": "another plugin's folder"}}})
        self.assertEqual(self.run_sd("plugin", "add", str(self.alpha)).returncode, 0)
        removed = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(self.config().get("config"), {"aa": {"google_account": "alias", "drive_writing_folder": "mine"}},
                         "the plugin at alpha's path deleted the settings alpha kept")
        self.assertEqual(self.config()["plugin_setting_owners"], {"aa": {"drive_writing_folder": "", "google_account": ""}})
        self.assertNotIn("[y/N]", removed.stderr)
        for key in ("google_account", "drive_writing_folder"):
            self.assertIn(f"remove keeps aa.{key}: this registration did not write it; "
                          f"`sd config unset aa.{key}` deletes it", removed.stderr)
        self.assertIn("no later remove deletes them", kept.stdout)
        self.assertIn("`sd config unset aa.<key>`", kept.stdout)

    def test_an_add_reclaims_no_key_an_earlier_remove_recorded_as_its_root_s(self) -> None:
        """sd:13217: a remove before the ruling recorded each kept key as its root's, for the re-add to
        reclaim. Such a record names a root that is not registered, so `add` reads it as unowned."""
        self.write_config({"plugins": [], "config": {"aa": {"drive_writing_folder": "kept"}},
                           "plugin_setting_owners": {"aa": {"drive_writing_folder": str(self.alpha)},
                                                     "zz": {"google_account": str(self.alpha), "other": "/elsewhere"}}})
        self.assertEqual(self.run_sd("plugin", "add", str(self.alpha)).returncode, 0)
        self.assertEqual(self.config()["plugin_setting_owners"],
                         {"aa": {"drive_writing_folder": ""}, "zz": {"google_account": "", "other": "/elsewhere"}})
        removed = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertNotIn("[y/N]", removed.stderr)
        self.assertEqual(self.config()["config"], {"aa": {"drive_writing_folder": "kept"}})

    def test_a_remove_that_names_no_settings_leaves_its_keys_unowned_too(self) -> None:
        """sd:13217: a remove that keeps every setting unasked (here, another root does not read) left the keys
        `config set` wrote recorded as its root's, so a plugin added at that root later deleted them. A removed
        root owns nothing, whichever way its remove kept the keys."""
        self.registered()
        self.assertEqual(self.run_sd("config", "set", "aa.drive_writing_folder", "mine").returncode, 0)
        good = (self.beta / "sd-plugin.json").read_text(encoding="utf-8")
        (self.beta / "sd-plugin.json").write_text("{", encoding="utf-8")
        kept = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertIn("does not read, so it may own that prefix", kept.stderr)
        self.assertEqual(self.config()["plugin_setting_owners"], {"aa": {"drive_writing_folder": ""}})
        (self.beta / "sd-plugin.json").write_text(good, encoding="utf-8")
        self.assertEqual(self.run_sd("plugin", "add", str(self.alpha)).returncode, 0)
        removed = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertNotIn("[y/N]", removed.stderr)
        self.assertEqual(self.config()["config"], {"aa": {"drive_writing_folder": "mine"}})

    def test_remove_keeps_the_settings_of_a_registration_with_no_recorded_prefix(self) -> None:
        """A root registered before `add` recorded its prefix names none, so `remove` deletes nothing."""
        self.registered()
        self.write_config({"plugins": [str(self.alpha)], "config": {"aa": {"drive_writing_folder": "mine"}}})
        removed = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertNotIn("[y/N]", removed.stderr)
        self.assertIn("no prefix recorded", removed.stderr)
        self.assertEqual(self.config(), {"plugins": [], "config": {"aa": {"drive_writing_folder": "mine"}}})

    def test_remove_keeps_settings_while_another_registered_root_does_not_read(self) -> None:
        """Review of sd:12087, last round: a root whose manifest does not read names no prefix, so it may own
        the one this manifest names now. As `add` refuses then, `remove` keeps the settings."""
        self.with_rows()
        (self.beta / "sd-plugin.json").write_text("{", encoding="utf-8")
        removed = self.run_in("plugin", "remove", "aa", stdin="y\n")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertNotIn("[y/N]", removed.stderr)
        self.assertIn(f"keeps the settings for aa: {self.beta} does not read, so it may own that prefix", removed.stderr)
        self.assertEqual(self.settings_row("aa.google_account"), "alias")
        self.assertEqual(self.config()["plugins"], [str(self.beta)])

    def test_a_refused_checkout_during_a_re_run_keeps_the_way_back(self) -> None:
        """Review of sd:12087: a re-run of an update cut off at B wrote a journal for the newer C before git
        refused that checkout; HEAD stayed at B, the next run ended the journal and took B's changed prefix.
        The journal names every commit the update moved to, so B still reads as cut off."""
        self.registered()
        old = self.head()
        self.manifest(self.work / "beta", {"prefix": "cc", "interface": PACK.INTERFACE, "config": ConfigTests.DECLARED})
        self.push("beta renames its prefix")
        self.cut_off()
        (self.checkout / ".git" / "info" / "exclude").write_text("alpha/local.json\n", encoding="utf-8")
        (self.alpha / "local.json").write_text("mine\n", encoding="utf-8")
        (self.work / "alpha" / "local.json").write_text("theirs\n", encoding="utf-8")
        self.push("alpha tracks local.json")
        refused = self.run_sd("plugin", "update")
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("nothing moved", refused.stderr)
        (self.alpha / "local.json").unlink()
        again = self.run_sd("plugin", "update")
        self.assertEqual(again.returncode, 1, again.stdout)
        self.assertIn("its prefix changed from 'bb' to 'cc'", again.stderr)
        self.assertEqual(self.head(), old)

    def test_remove_names_no_settings_for_a_prefix_add_would_refuse(self) -> None:
        """Review of sd:12087: a reserved or malformed prefix reached the settings selectors: `sd` named the
        core's rows and `%` every row. Such a prefix names no settings, even one the config records."""
        self.with_rows()
        self.assertEqual(self.run_sd("config", "set", "sd.hub_name", "hub").returncode, 0)
        for prefix in ("sd", "%"):
            with self.subTest(prefix=prefix):
                self.write_config({**self.config(), "plugins": [str(self.alpha), str(self.beta)],
                                   "plugin_prefixes": {str(self.alpha): "aa", str(self.beta): prefix}})
                self.manifest(self.beta, {"prefix": prefix, "interface": PACK.INTERFACE})
                removed = self.run_in("plugin", "remove", str(self.beta), stdin="y\n")
                self.assertEqual(removed.returncode, 0, removed.stderr)
                self.assertNotIn("[y/N]", removed.stderr)
                self.assertIn("is not a plugin prefix, so it names no settings", removed.stderr)
                self.assertEqual(self.settings_row("sd.hub_name"), "hub")
                self.assertEqual(self.settings_row("aa.google_account"), "alias")

    def test_a_moved_checkout_is_removed_by_path_and_its_rows_carry_over(self) -> None:
        self.with_rows()
        moved = self.tmp / "moved"
        self.checkout.rename(moved)
        entry = next(e for e in self.listed() if e["root"] == str(self.alpha))
        self.assertFalse(entry["readable"])
        removed = self.run_in("plugin", "remove", str(self.alpha))
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("manifest does not read", removed.stderr)
        self.assertEqual(self.run_sd("plugin", "add", str(moved / "alpha")).returncode, 0)
        self.assertEqual(self.run_sd("config", "get", "aa.google_account").stdout.strip(), "alias")


class ModuleTests(PluginFixture):
    """`sd_main_plugin.module`: core code calls an engine a registered plugin ships (sd:13594)."""

    def test_a_second_thread_waits_for_a_module_the_first_is_still_loading(self) -> None:
        """The dashboard answers on threads: one that took the half-loaded module read a missing name."""
        load_sd()
        loader = importlib.import_module("sd_main_plugin")
        root = self.plugin("slow", prefix="slow")
        (root / "lib").mkdir()
        (root / "lib" / "sd_slow_engine.py").write_text(
            "import time\ntime.sleep(0.5)\nQUEUE = 'ready'\n", encoding="utf-8")
        self.write_config({"plugins": [str(root)]})
        self.addCleanup(sys.modules.pop, "sd_slow_engine", None)
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_home)}), \
                mock.patch.object(sys, "path", list(sys.path)):
            first = threading.Thread(target=loader.module, args=("slow", "sd_slow_engine"))
            first.start()
            self.addCleanup(first.join)
            deadline = time.monotonic() + 10
            while "sd_slow_engine" not in sys.modules and time.monotonic() < deadline:
                time.sleep(0.005)
            second = loader.module("slow", "sd_slow_engine")
            self.assertEqual(getattr(second, "QUEUE", None), "ready")
            first.join()


    def test_two_threads_of_one_process_each_write_the_config(self):
        """sd:15112: the dashboard's request threads share a pid, so a scratch file named by pid alone is one file."""
        load_sd()
        plugin = importlib.import_module("sd_main_plugin")
        written, real = threading.Barrier(2, timeout=10), pathlib.Path.write_text
        path, failed = self.config_home / "config.json", []

        def held(target, *args, **kwargs):
            real(target, *args, **kwargs)
            written.wait()  # both scratch files are down before either is moved into place

        def write(value):
            try:
                plugin.write_config({"value": value}, path)
            except OSError as error:
                failed.append(error)

        with mock.patch.object(pathlib.Path, "write_text", held):
            threads = [threading.Thread(target=write, args=(n,)) for n in (1, 2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(failed, [])
        self.assertIn(json.loads(path.read_text(encoding="utf-8"))["value"], (1, 2))

    def test_two_commands_that_write_the_config_at_once_keep_both_changes(self):
        """sd:15418: each command read the config, then replaced the file from that copy, so of two Installs at once
        the later write dropped the plugin the earlier one had registered, and both said registered."""
        load_sd()
        plugin, config = (importlib.import_module(name) for name in ("sd_main_plugin", "sd_main_config"))
        declared = {"config": {"city": {"description": "Where."}, "zone": {"description": "When."}}}
        roots = {name: str(self.plugin(name, prefix=name, **declared)) for name in ("aa", "bb", "cc")}
        first = (plugin.add, {"path": roots["aa"]})
        cases = {
            "add": (plugin.add, {"path": roots["bb"]}, lambda held: roots["bb"] in held["plugins"]),
            "remove": (plugin.plugin_remove, {"name": roots["cc"]}, lambda held: roots["cc"] not in held["plugins"]),
            "config set": (config.config_set, {"key": "cc.zone", "value": "UTC"},
                           lambda held: held["config"]["cc"]["zone"] == "UTC"),
            "config unset": (config.config_unset, {"key": "cc.city", "shared": False, "local": True},
                             lambda held: "city" not in held.get("config", {}).get("cc", {})),
        }
        real = plugin.write_config
        for name, (verb, args, landed) in cases.items():
            self.write_config({"plugins": [roots["cc"]], "plugin_prefixes": {roots["cc"]: "cc"},
                               "config": {"cc": {"city": "Oslo"}}})
            both, failed = threading.Barrier(2), []

            def held_write(body, path, both=both):
                with contextlib.suppress(threading.BrokenBarrierError):
                    both.wait(1)  # passes only when the other command also read its copy already
                real(body, path)

            def run(call, given, failed=failed):
                try:
                    call(argparse.Namespace(**given))
                except Exception as error:  # noqa: BLE001 - the main thread asserts there is none
                    failed.append(error)

            environ = {"HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.config_home)}
            with self.subTest(name), mock.patch.dict(os.environ, environ), \
                    mock.patch.object(plugin, "write_config", held_write), \
                    mock.patch.object(config, "write_config", held_write), \
                    mock.patch.object(plugin, "asked", return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                threads = [threading.Thread(target=run, args=one) for one in (first, (verb, args))]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                self.assertEqual(failed, [])
                self.assertIn(roots["aa"], self.config()["plugins"])
                self.assertTrue(landed(self.config()), self.config())


if __name__ == "__main__":
    unittest.main()
