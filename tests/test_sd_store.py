"""`sd store`: the checks that do not need a row, and the renderers it shares with the `db` driver.

The vault driver is gone (sd:4627), so the notes it wrote and read are no longer
under test here. What stays: manifest validation, the refusals `store add` makes
before it opens the database, the vault checks `add` still makes for title
collisions, and the pure renderers (`render_value`, `render_field`,
`fill_sections`, `edit_section`) that `get`, `list --full`, `add` and `set-section`
use. The database verbs are in `test_sd_store_db.py`.

Every subprocess case runs `bin/sd` with `XDG_CONFIG_HOME` and `OBSIDIAN_VAULT`
pointed into a temporary directory, so neither the developer's machine config nor
the developer's vault is ever touched.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import itertools
import json
import pathlib
import random
import subprocess
import sys
import tempfile
import unittest

from sd_db import initialise
from sd_db.database import local_path

from tests.clean_env import clean_environment

try:                          # a probe, not a dependency; see the test that uses it
    import yaml
except ImportError:           # pragma: no cover - depends on the developer's venv
    yaml = None               # type: ignore[assignment]

try:                          # a CommonMark oracle, where the venv has one
    from markdown_it import MarkdownIt
except ImportError:           # pragma: no cover - depends on the developer's venv
    MarkdownIt = None         # type: ignore[assignment,misc]

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SD = REPO_ROOT / "bin" / "sd"

_SD_MODULE = None


def sd_module():
    """`bin/sd` imported as a module, for the cases that cannot afford a subprocess.

    Every other case in this file runs the real command, which is the point of
    them. The brute-force check renders tens of thousands of values, and a
    subprocess each would make it minutes rather than seconds.
    """

    global _SD_MODULE
    if _SD_MODULE is None:
        loader = importlib.machinery.SourceFileLoader("sd_under_test", str(SD))
        spec = importlib.util.spec_from_file_location("sd_under_test", str(SD), loader=loader)
        assert spec is not None
        _SD_MODULE = importlib.util.module_from_spec(spec)
        loader.exec_module(_SD_MODULE)
        _SD_MODULE = importlib.import_module("sd_main")  # bin/sd's body (sd:11310)
    return _SD_MODULE


TIP_KIND: dict[str, object] = {
    "fields": ["status", "score"],
    "initial-status": "inbox",
    "transitions": {"inbox": ["approved", "declined"]},
    "sections": {"order": ["Tip"], "template": "tip.md"},
}

# The shape the `store` block takes, in one place, so a case can break exactly
# one part of it.
STORE: dict[str, object] = {"driver": "db"}


def workflow_for(kinds: dict[str, dict[str, object]]) -> dict[str, object]:
    """A `workflow` map for each kind: every word of its ladder at `planning`, as the `db` driver needs."""

    declared: dict[str, object] = {}
    for name, kind in kinds.items():
        words = {str(kind["initial-status"])}
        for source, targets in (kind.get("transitions") or {}).items():  # type: ignore[attr-defined]
            words.update([source, *targets])
        declared[name] = {"status": {word: "planning" for word in sorted(words)}}
    return declared


class StoreFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.config_home = self.tmp / "config"
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        initialise(local_path(self.home))

    def run_sd(self, *args: str, vault: str | None = "") -> subprocess.CompletedProcess[str]:
        env = clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.config_home))
        # `vault=None` is "the knob is unset", which is a case with its own
        # test; the default is the fixture's own vault.
        env.pop("OBSIDIAN_VAULT", None)
        if vault is not None:
            env["OBSIDIAN_VAULT"] = vault or str(self.vault)
        return subprocess.run(
            [sys.executable, str(SD), *args], capture_output=True, text=True, env=env)

    def plugin(self, *, kinds: object = None, store: object = STORE,
               register: bool = True) -> pathlib.Path:
        """A registered plugin that keeps `tip` rows, with a template, for the fixture's vault."""

        root = self.tmp / "pack"
        root.mkdir(parents=True, exist_ok=True)
        (root / "tip.md").write_text("\n## Tip\n", encoding="utf-8")
        declared = {"tip": dict(TIP_KIND)} if kinds is None else kinds
        body: dict[str, object] = {"prefix": "pp", "interface": 1, "kinds": declared}
        if store is not None:
            body["store"] = store
            if isinstance(store, dict) and store.get("driver") == "db" and isinstance(declared, dict):
                body["workflow"] = workflow_for(declared)  # type: ignore[arg-type]
        (root / "sd-plugin.json").write_text(json.dumps(body), encoding="utf-8")
        if register:
            done = self.run_sd("plugin", "add", str(root))
            self.assertEqual(done.returncode, 0, done.stderr)
        return root

    def add(self, title: str = "T", *, vault: str | None = "") -> subprocess.CompletedProcess[str]:
        return self.run_sd("store", "add", "pp.tip", title, "--field", "score=7", vault=vault)

    def titles(self) -> list[str]:
        done = self.run_sd("store", "list", "pp.tip", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        return [row["title"] for row in json.loads(done.stdout)]


class ResolutionTests(StoreFixture):
    """The manifest lookups every verb makes."""

    def test_add_reads_no_vault(self) -> None:
        """pack sd:5133: with the base notes retired, `add` neither probes nor scans the vault."""

        self.plugin()
        (self.vault / "Learning").mkdir()
        (self.vault / "Learning" / "Shared name.md").write_text("A note.\n", encoding="utf-8")
        for title, vault in (("Unset", None), ("Absent", str(self.tmp / "absent")), ("Shared name", "")):
            done = self.add(title, vault=vault)
            self.assertEqual(done.returncode, 0, f"{title}: {done.stderr}")
        self.assertEqual(self.titles(), ["Unset", "Absent", "Shared name"])
        self.assertFalse((self.tmp / "absent").exists())

    def test_an_unknown_prefix_and_an_unknown_kind_refuse_differently(self) -> None:
        self.plugin()
        for reference, expected in (("zz.tip", "no registered plugin has prefix"),
                                    ("pp.absent", "declares no kind")):
            with self.subTest(reference=reference):
                done = self.run_sd("store", "list", reference)
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn(expected, done.stderr)

    def test_a_reference_that_is_not_prefix_dot_kind_is_a_usage_error(self) -> None:
        self.plugin()
        for reference in ("tip", "pp.tip.extra"):
            with self.subTest(reference=reference):
                done = self.run_sd("store", "list", reference)
                self.assertEqual(done.returncode, 2, done.stdout)
                self.assertIn("<prefix>.<kind>", done.stderr)

    def test_a_plugin_with_kinds_and_no_store_refuses_at_use_time(self) -> None:
        """Absent stays absent: `sys` declares no `store` and registers fine."""

        self.plugin(store=None)
        done = self.run_sd("store", "list", "pp.tip")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("declares no `store`", done.stderr)


class ManifestTests(StoreFixture):
    def refused(self, store: object, *, kinds: object = None) -> str:
        root = self.plugin(store=store, kinds=kinds, register=False)
        done = self.run_sd("plugin", "add", str(root))
        self.assertEqual(done.returncode, 1, done.stdout)
        return done.stderr

    def test_an_unknown_driver_refuses_by_name(self) -> None:
        self.assertIn("the driver(s) are db", self.refused({**STORE, "driver": "vualt"}))

    def test_the_removed_vault_driver_refuses_and_names_the_fix(self) -> None:
        """sd:4627: a manifest that still says `vault` is told, not left to a default."""

        said = self.refused({**STORE, "driver": "vault"})
        self.assertIn("'vault', which was removed", said)
        self.assertIn('to "db"', said)

    def test_a_vault_root_or_bases_on_a_db_store_refuses_with_the_new_form(self) -> None:
        """sd:11254: rows are the only home, so the vault keys refuse by name."""

        for extra in ({"root": "$OBSIDIAN_VAULT"}, {"bases": {"tip": "System/Databases/Tips"}},
                      {"root": "$OBSIDIAN_VAULT", "bases": {"tip": "Tips"}}):
            with self.subTest(keys=sorted(extra)):
                said = self.refused({**STORE, **extra})
                for key in extra:
                    self.assertIn(repr(key), said)
                self.assertIn('"store": {"driver": "db"}', said)

    def test_a_registered_manifest_with_the_vault_keys_still_reads(self) -> None:
        """sd:11254: a manifest registered before the upgrade keeps working.

        `plugin add` refuses `root` and `bases`; every read path ignores
        them, so an upgrade does not lock a store out until its manifest
        is edited.
        """

        root = self.plugin()
        manifest = json.loads((root / "sd-plugin.json").read_text(encoding="utf-8"))
        manifest["store"] = {**STORE, "root": "$OBSIDIAN_VAULT", "bases": {"tip": "Tips"}}
        (root / "sd-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        listed = self.run_sd("plugin", "list", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        entry = json.loads(listed.stdout)[0]
        self.assertNotIn("manifestError", entry)
        self.assertEqual(entry["store"], {"driver": "db"})
        self.assertEqual(self.add("Kept").returncode, 0)
        self.assertEqual(self.titles(), ["Kept"])

    def test_a_driver_that_is_not_a_string_refuses_by_name(self) -> None:
        """Lane review of sd:11254: a list or object driver crashed the set
        lookup with a TypeError; a manifest from another repo is refused."""

        for driver in ([], {}, ["db"], 1, None):
            with self.subTest(driver=driver):
                said = self.refused({**STORE, "driver": driver})
                self.assertIn("`store.driver` is not a string", said)
                self.assertNotIn("Traceback", said)

    def test_the_driver_is_required(self) -> None:
        self.assertIn("declares no 'driver'", self.refused({}))

    def test_an_unknown_key_refuses(self) -> None:
        self.assertIn("unknown key(s): cache", self.refused({**STORE, "cache": True}))

    def test_a_store_with_no_kinds_refuses(self) -> None:
        root = self.tmp / "pack"
        root.mkdir(parents=True, exist_ok=True)
        (root / "sd-plugin.json").write_text(
            json.dumps({"prefix": "pp", "interface": 1, "store": STORE}), encoding="utf-8")
        done = self.run_sd("plugin", "add", str(root))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("declares no `kinds` to keep", done.stderr)

    def test_a_registered_store_is_reported_by_plugin_list(self) -> None:
        self.plugin()
        done = self.run_sd("plugin", "list")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("store: db", done.stdout)
        self.assertNotIn("OBSIDIAN_VAULT", done.stdout)


class DeclarationTests(StoreFixture):
    """The 8-i gap 8-iv closes: a key that governs nothing registers clean."""

    def test_transitions_without_a_status_field_refuses_at_registration(self) -> None:
        root = self.plugin(
            kinds={"tip": {"fields": ["score"], "initial-status": "inbox",
                           "transitions": {"inbox": ["approved"]}}},
            register=False)
        done = self.run_sd("plugin", "add", str(root))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("transitions", done.stderr)

    def test_human_only_without_a_status_field_refuses_at_registration(self) -> None:
        root = self.plugin(
            kinds={"tip": {"fields": ["score"], "initial-status": "inbox",
                           "human-only": {"publish": "published"}}},
            register=False)
        done = self.run_sd("plugin", "add", str(root))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("human-only", done.stderr)

    def test_a_statusless_kind_is_still_registerable(self) -> None:
        """`initial-status` is deliberately not part of the tightening.

        It is required of every kind, so requiring a `status` field for it
        would make a statusless kind unregisterable and `status_filter`'s
        refusal unreachable -- the case
        `test_status_on_a_kind_without_one_refuses_instead_of_matching_nothing`
        exists to cover.
        """

        root = self.plugin(
            kinds={"tip": {"fields": ["score"], "initial-status": "inbox"}}, register=False)
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)


class AddRefusalTests(StoreFixture):
    """What `add` refuses before it opens the database: the shared arguments, templates and sections."""

    def setUp(self) -> None:
        super().setUp()
        self.kind: dict[str, object] = {
            "fields": ["status", "score", "contexts"],
            "initial-status": "inbox",
            "transitions": {"inbox": ["approved", "declined"]},
            "sections": {"order": ["Tip", "Score"], "template": "tip.md"},
        }

    def build(self, template: str = "\n## Tip\n\n## Score\n") -> None:
        root = self.plugin(kinds={"tip": self.kind}, register=False)
        (root / "tip.md").write_text(template, encoding="utf-8")
        self.assertEqual(self.run_sd("plugin", "add", str(root)).returncode, 0)

    def file(self, name: str, text: str) -> str:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_a_field_given_twice_with_plain_equals_is_still_a_mistake(self) -> None:
        """`+=` exists so this stays an error. Folding every duplicate into a
        list would make `--field score=7 --field score=8` a two-item list."""

        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=7", "--field", "score=8")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("given twice", done.stderr)

    def test_mixing_the_two_spellings_on_one_field_is_refused(self) -> None:
        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "contexts=Personal",
            "--field", "contexts+=Work")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("given twice", done.stderr)

    def test_a_list_is_refused_on_a_field_something_compares_as_one_value(self) -> None:
        """`status`, `floor` and `unique-fields` all read a field as a scalar.
        Without this the list reached them where a string was expected."""

        self.kind["floor"] = {"score": 6}
        self.build()
        for field in ("status", "score"):
            with self.subTest(field=field):
                # `score` is given once, as a list. Adding a scalar `score=9`
                # alongside would trip the duplicate guard first and the case
                # would pass without ever reaching what it is about.
                extra = [] if field == "score" else ["--field", "score=9"]
                done = self.run_sd(
                    "store", "add", "pp.tip", f"T-{field}",
                    *extra, "--field", f"{field}+=x")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("single value", done.stderr)

    def test_a_section_the_template_does_not_render_is_refused(self) -> None:
        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=9",
            "--section", "Provenance=Nowhere to go.")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("renders no `## Provenance`", done.stderr)

    def test_an_indented_heading_is_refused_too(self) -> None:
        """CommonMark renders a heading indented by up to three spaces, so
        `   ## Score` reaches Obsidian as one while `body_headings`, which reads
        column 0, does not see it."""

        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=9",
            "--section", "Tip=text\n   ## Score\nsmuggled")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("its own `## ` heading", done.stderr)

    def test_a_heading_after_a_list_items_fence_counts_in_the_order_check(self) -> None:
        """Review of sd:10784: a fence opened in a list item ends with the item, so `## Extra` below it
        renders as a heading; read as fenced, the order check passed a note with a heading it omits."""

        self.build(template="\n# {{title}}\n\n## Tip\n\n- x\n  ```\n## Extra\n  ```\n\n## Score\n")
        done = self.run_sd("store", "add", "pp.tip", "T", "--field", "score=9")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("but the template renders ['Tip', 'Extra', 'Score']", done.stderr)

    def test_a_heading_after_an_indented_closer_counts_in_the_order_check(self) -> None:
        """Last-round class pass on sd:10784: ` ``` ` closes a fence, so `## Extra` below it renders as a
        heading; with indented fence lines read as text the order check took it for code."""

        self.build(template="\n# {{title}}\n\n## Tip\n\n```\n ```\n## Extra\n```\n\n## Score\n")
        done = self.run_sd("store", "add", "pp.tip", "T", "--field", "score=9")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("but the template renders ['Tip', 'Extra', 'Score']", done.stderr)

    def test_a_misspelled_placeholder_is_refused_rather_than_shipped(self) -> None:
        """Left in place it would reach every note written from that template
        as literal text, and be noticed by a reader rather than an author."""

        self.build(template="\n# {{titel}}\n\n## Tip\n\n## Score\n")
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=9")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("{{titel}}", done.stderr)

    def test_section_text_carrying_its_own_heading_is_refused(self) -> None:
        """Otherwise the note is written with a heading outside
        `sections.order`, which the order check has just approved."""

        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=9",
            "--section", "Tip=text\n## Score\nsmuggled")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("its own `## ` heading", done.stderr)

    @unittest.skipUnless(yaml is not None, "PyYAML is not installed")
    def test_an_empty_list_renders_bare_and_reads_back_as_none(self) -> None:
        """`key:` and `key: []` are different values, not two spellings of one.

        Called directly: `parse_fields` appends a value for every `+=`, so
        no CLI input builds an empty list. This pins `render_field`'s contract,
        and the reason the bare form is written anyway -- it is what the corpus
        carries for an unfilled list, as `used-by:` and `my-rating:` show.
        """

        rendered = sd_module().render_field("used-by", [])
        self.assertEqual(rendered, "used-by:\n")
        assert yaml is not None
        self.assertIsNone(yaml.safe_load(rendered)["used-by"])
        self.assertEqual(yaml.safe_load("used-by: []")["used-by"], [])

    def test_fill_sections_takes_the_headings_own_line_ending(self) -> None:
        """Called directly, because `read_template` normalises the only input
        the CLI has. Hardcoding "\\n" here put two endings in one file, and
        would do so again the day a template is read with `newline=""`."""

        filled = sd_module().fill_sections(
            "\r\n## Tip\r\n\r\n## Score\r\n", {"Tip": "one\ntwo"})
        self.assertEqual(filled, "\r\n## Tip\r\n\r\none\r\ntwo\r\n\r\n## Score\r\n")
        self.assertNotIn("\n", filled.replace("\r\n", ""))

    def test_a_field_the_kind_does_not_declare_is_refused_from_a_file_too(self) -> None:
        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T",
            "--field-file", f"nope={self.file('v.txt', 'x')}")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("declares no field", done.stderr)

    def test_a_missing_file_refuses_rather_than_writing_an_empty_value(self) -> None:
        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=9",
            "--section-file", f"Tip={self.tmp / 'absent.txt'}")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("cannot read", done.stderr)

    def test_an_empty_file_refuses(self) -> None:
        """`pack.py`'s rule, kept: a note written from an empty file is a note
        nobody meant to write, and it is written silently."""

        self.build()
        tip = self.file("tip.txt", "   \n\n")
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=9",
            "--section-file", f"Tip={tip}")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("is empty", done.stderr)

    def test_a_file_that_is_not_utf8_refuses(self) -> None:
        path = self.tmp / "tip.bin"
        path.write_bytes(b"\xff\xfe\x00")
        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=9",
            "--section-file", f"Tip={path}")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("cannot read", done.stderr)

    def test_a_pair_with_no_separator_is_a_usage_error(self) -> None:
        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T", "--field", "score=9",
            "--section-file", str(self.file("tip.txt", "text")))
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("is not name=path", done.stderr)

    def test_a_pair_with_a_separator_and_no_path_is_a_usage_error(self) -> None:
        """`--field-file score=` is a different mistake from `--field-file
        score`, and says so rather than failing later as an unreadable ''."""

        self.build()
        done = self.run_sd("store", "add", "pp.tip", "T", "--field-file", "score=")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("no path after the separator", done.stderr)

    def test_both_spellings_of_one_field_is_the_error_a_repeat_already_was(self) -> None:
        self.build()
        done = self.run_sd(
            "store", "add", "pp.tip", "T",
            "--field", "score=9",
            "--field-file", f"score={self.file('score.txt', '8')}")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("given twice", done.stderr)

    def test_set_refuses_the_positional_and_the_flag_together(self) -> None:
        """10b-iv gave `set` the file spellings; mixing them is still wrong.

        `--field-file` is on `set` now, because the `pack.py` verbs it replaces
        moved several keys in one write. What is refused is no longer the flag
        but the *mix*: `set k t score --field-file x=y` has one field named
        positionally and another named by flag, and no reading of that is
        obviously right. Exit 2 rather than 1, and it is checked before the
        path is opened -- a wrong invocation should be told so, not told that
        the file it should not have named is missing.
        """

        self.build()
        done = self.run_sd("store", "set", "pp.tip", "T", "score", "--field-file", "x=y")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("not both", done.stderr)

    def test_a_title_cannot_walk_out_of_the_kind_directory(self) -> None:
        """Containment does the work rather than a forbidden-character list."""

        self.build()
        for title in ("../escaped", "..", ".", "", "a/b", "sub/../../out"):
            done = self.run_sd("store", "add", "pp.tip", title, "--field", "score=9")
            self.assertEqual(done.returncode, 2, f"{title!r} accepted: {done.stdout}")


class RenderTests(unittest.TestCase):
    """The pure renderers `get`, `list --full`, `add` and `set-section` share."""

    @unittest.skipUnless(yaml is not None, "PyYAML absent; the concrete cases above still run")
    def test_no_short_value_over_the_yaml_indicators_breaks_a_real_parser(self) -> None:
        """The rule `NEEDS_QUOTING` encodes, derived rather than recalled.

        Two hand-written enumerations of the indicator set were each
        incomplete. The first missed the five values that open `- `, `? `,
        `,`, `]` and `}`. The second, written *after* that lesson and believed
        to be the whole class, still missed a leading `'` -- which opens a
        single-quoted scalar and swallows the rest of the block -- along with a
        trailing `:` (`note: See also:` is an unterminated mapping key) and an
        embedded tab, which `render_value` lets past its control-character
        check on purpose.

        So this does not check a list. It renders every string up to length
        three over the alphabet of YAML indicators, plus a random sample of
        longer ones, and requires that a real parser reads back what was
        written. A future edit to `NEEDS_QUOTING` that reopens any hole fails
        here without anyone having to have thought of the case.

        `render_value` is called in process rather than through `sd store set`
        because the subprocess cost is per value and there are tens of
        thousands of them; the end-to-end path is covered by the two cases
        above.
        """

        alphabet = list("-?:,[]{}>|&*!%@`#'\"= \tab1.~")
        values = ["".join(p) for n in (1, 2, 3) for p in itertools.product(alphabet, repeat=n)]
        rng = random.Random(11)
        values += ["".join(rng.choice(alphabet) for _ in range(rng.randint(4, 9)))
                   for _ in range(4000)]
        broken = []
        for value in values:
            try:
                rendered = sd_module().render_value(value)
            except Exception:
                continue          # refused outright, which is a valid answer
            try:
                read_back = yaml.safe_load(f"k: {rendered}\n")["k"]
            except Exception as error:
                broken.append((value, rendered, type(error).__name__))
                continue
            if isinstance(read_back, str) and read_back != value:
                broken.append((value, rendered, f"read back as {read_back!r}"))
        self.assertEqual(broken[:10], [], f"{len(broken)} of {len(values)} values do not survive")

    def test_edit_section_takes_the_headings_own_line_ending(self) -> None:
        """Called directly, because the CLI normalises the only input it has.

        Hardcoding a newline here is what put two endings in one file when
        `fill_sections` did it. This is one of three sites, which is why
        `line_ending` is a named helper rather than a fourth copy of the
        expression.
        """

        edit_section = sd_module().edit_section
        note = "---\r\nstatus: inbox\r\n---\r\n\r\n## Tip\r\n\r\nold\r\n"
        replaced = edit_section(note, "Tip", "one\ntwo", ["Tip", "Score"])
        self.assertEqual(
            replaced, "---\r\nstatus: inbox\r\n---\r\n\r\n## Tip\r\n\r\none\r\ntwo\r\n")
        self.assertNotIn("\n", replaced.replace("\r\n", ""))

        created = edit_section(note, "Score", "s", ["Tip", "Score"])
        self.assertNotIn("\n", created.replace("\r\n", ""))
        self.assertIn("## Score\r\n\r\ns\r\n", created)


class EditSectionTests(unittest.TestCase):
    """`edit_section` called directly: the db driver splices a row's body through it.

    The cases were vault-note tests until the vault driver went (sd:4627); the
    function stayed, so they now run on text, with no note or database.
    """

    ORDER = ["Tip", "Score", "Provenance"]

    def edit(self, text: str, name: str, body: str) -> str:
        return sd_module().edit_section(text, name, body, self.ORDER)

    def test_the_body_outside_the_edited_section_is_untouched(self) -> None:
        text = "## Tip\n\nkeep me\n\n## Score\n\ngone\n\n## Provenance\n\nkeep me too\n"
        self.assertEqual(
            self.edit(text, "Score", "x"),
            "## Tip\n\nkeep me\n\n## Score\n\nx\n\n## Provenance\n\nkeep me too\n")

    def test_a_section_is_not_created_inside_a_fence_the_body_leaves_open(self) -> None:
        """Ruling round: a row stored before the fence check may end inside an open fence. A section
        appended there sits in that fence, its own opener closes it, and its fenced `## ` line reads
        as the heading."""
        stored = "# T\n\n## Tip\n\n```\nopen\n"
        with self.assertRaises(sd_module().Refusal) as caught:
            sd_module().edit_sections(stored, {"Score": "Keep.\n```\n## Score\n```"}, self.ORDER)
        self.assertIn("ends inside an open code fence", str(caught.exception))
        self.assertEqual(sd_module().edit_sections(stored, {"Tip": "closed"}, self.ORDER), "# T\n\n## Tip\n\nclosed\n")

    def test_a_fenced_heading_does_not_end_the_section_it_sits_in(self) -> None:
        text = "## Tip\n\nRun it:\n\n```markdown\n## Score\nnot a heading\n```\n\n## Score\n\nreal score\n"
        after = self.edit(text, "Tip", "replaced")
        self.assertNotIn("not a heading", after)
        self.assertIn("## Score\n\nreal score\n", after)
        self.assertEqual(after.count("## Score"), 1)

    def test_a_fenced_heading_is_not_the_section_that_gets_edited(self) -> None:
        text = "## Tip\n\n```markdown\n## Score\nfenced\n```\n\n## Score\n\nreal\n"
        after = self.edit(text, "Score", "written")
        self.assertIn("```markdown\n## Score\nfenced\n```", after)
        self.assertIn("## Score\n\nwritten\n", after)

    def test_a_tilde_fence_does_not_close_a_backtick_fence(self) -> None:
        text = "## Tip\n\n```\n~~~\n## Score\nstill fenced\n```\n\n## Score\n\nreal\n"
        after = self.edit(text, "Score", "written")
        self.assertIn("## Score\nstill fenced\n", after)
        self.assertIn("## Score\n\nwritten\n", after)

    def test_a_longer_fence_is_not_closed_by_a_shorter_one(self) -> None:
        text = "## Tip\n\n````markdown\n```\n## Score\n````\n\n## Score\n\nreal score\n"
        after = self.edit(text, "Score", "written")
        self.assertIn("````markdown\n```\n## Score\n````\n", after)
        self.assertIn("## Score\n\nwritten\n", after)
        self.assertNotIn("real score", after)

    def test_an_info_string_holding_a_backtick_does_not_open_a_fence(self) -> None:
        text = "## Tip\n\n```` `x` ````\n\n## Score\n\nreal\n"
        after = self.edit(text, "Score", "written")
        self.assertEqual(after, "## Tip\n\n```` `x` ````\n\n## Score\n\nwritten\n")

    # sd:10962: where a renderer may end a fence sooner than the line scan,
    # a heading the scan reads as code would be overwritten by an edit of
    # the section above it. The scan refuses then instead of guessing.
    RISKY_FENCES = {
        "an unclosed fence in a list item, which ends with the item":
            "## Tip\n\n1. step\n   ```sh\n   run\n## Score\n\nreal\n",
        "a fence on a list marker's line, whose closer the scan reads as an opener":
            "## Tip\n\n- ```\n  code\n  ```\n\n## Score\n\nreal\n",
        "an HTML block that ends at a blank line":
            "## Tip\n\n<div>\n```\n\n## Score\n\nreal\n\n```\n",
        "a math block that holds the opener":
            "## Tip\n\n$$\n```\n$$\n\n## Score\n\nreal\n\n```\n",
        "an Obsidian comment that holds the opener":
            "## Tip\n\nsee %%\n```\n%%\n\n## Score\n\nreal\n\n```\n",
    }

    def test_a_heading_a_risky_fence_hides_refuses_the_edit(self) -> None:
        sd = sd_module()
        for why, text in self.RISKY_FENCES.items():
            with self.subTest(why):
                with self.assertRaises(sd.Refusal) as refused:
                    self.edit(text, "Tip", "replaced")
                self.assertIn("line ", str(refused.exception))
                with self.assertRaises(sd.Refusal):
                    sd.note_heading_lines(text.splitlines(keepends=True), 0)

    @unittest.skipUnless(MarkdownIt, "markdown-it-py is not installed")
    def test_every_heading_commonmark_renders_is_read_over_random_notes(self) -> None:
        """The invariant the cases below sample, over 20,000 CommonMark notes: a
        read that does not refuse finds every H2 line markdown-it renders, so
        no edit runs over a heading the scan read as code. Review of sd:10962:
        the refusal reaches no further than that, so most notes read."""
        sd = sd_module()
        pieces = ["## Score", "##\tTab", "##", "  ## Two", "text", "", "```", "~~~", "````", "   ```",
                  "- ```", "1. step", "   ```sh", "\t```", "    ```", "<div>", "</div>", "<!-- c -->",
                  "<!--", "-->", "> ```", "> code", "```md", "- item", "  code", "é ## not",
                  "```\u00a0", "   ```\u00a0", "\u00a0", "text\x0c```", "a\u2028## Score", "<div\r", "```\r"]
        renderer = MarkdownIt("commonmark")
        rng = random.Random(10963)
        refused = 0
        for _ in range(20000):
            lines = [rng.choice(pieces) + "\n" for _ in range(rng.randint(1, 9))]
            try:
                found = [i for i, _ in sd.note_heading_lines(lines, 0)]
            except sd.Refusal:
                refused += 1
                continue
            rendered = [token.map[0] for token in renderer.parse("".join(lines))
                        if token.type == "heading_open" and token.tag == "h2" and token.map]
            self.assertEqual(sorted(set(rendered) - set(found)), [], "".join(lines))
        self.assertLess(refused, 20000 // 4)

    # Review of sd:10962: a block a renderer reads as the scan does refused
    # every read beside a fenced example. One entry per instance, from the
    # code: each risky-line source, and the refusal's reach.
    CLOSED_BLOCKS = {
        "a closed HTML comment (raw_html_start)": "<!-- note -->",
        "an HTML block a blank line ends (raw_html_start)": "<div>\nx\n</div>",
        "a closed math block (MATH_OPENER)": "$$\nx = 1\n$$",
        "a closed one-line Obsidian comment (%%)": "%%c%%",
        "a closed Obsidian comment (%%)": "%%\nhidden\n%%",
        "a closed list-item fence (indented opener)": "1. step\n   ```sh\n   run\n   ```",
        "an indented closer of a column-0 fence": "```sh\nrun\n  ```",
        "a fence in a quote (NESTED_FENCE)": "> ```\n> code\n> ```",
        "a list-marker fence run inside a fence (NESTED_FENCE)": "````md\n- ```\n````",
    }

    def test_a_closed_block_beside_a_fenced_example_reads_and_edits(self) -> None:
        sd = sd_module()
        for why, block in self.CLOSED_BLOCKS.items():
            with self.subTest(why):
                text = f"## Tip\n\n{block}\n\n```md\n## Score\n```\n\n## Score\n\nold\n"
                self.assertEqual([title for _, title in sd.note_heading_lines(text.splitlines(True), 0)],
                                 ["Tip", "Score"])
                self.assertTrue(self.edit(text, "Score", "new").endswith("```\n\n## Score\n\nnew\n"))

    # Last-round class pass on sd:10962: Python's Unicode text rules where a
    # renderer uses CommonMark's ASCII ones. `strip()` and `\s` read NBSP as
    # blank, `splitlines()` breaks at a form feed or U+2028, and `$` stops
    # short of a CRLF's `\r`. One entry per instance, from the code.
    NBSP = "\u00a0"
    #: Every character `str.splitlines` breaks at that CommonMark does not.
    PYTHON_ONLY_BREAKS = ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")

    def titles(self, text: str) -> list[str]:
        lines = [line + "\n" for line in text.split("\n")[:-1]]   # at `\n` only, as a renderer
        return [title for _, title in sd_module().note_heading_lines(lines, 0)]

    def test_a_fence_marker_with_a_trailing_nbsp_closes_no_fence(self) -> None:
        """`fence_step`: a renderer ends a fence only at a run followed by spaces
        or tabs. The scan closed at the NBSP line, read the fenced `## Score`
        as the heading and hid `## Provenance`: a Score edit deleted the rest."""
        text = f"## Tip\n\n```\ncode\n```{self.NBSP}\n\n## Score\n\nfenced\n\n```\n\n## Provenance\n\np\n"
        self.assertEqual(self.titles(text), ["Tip", "Provenance"])
        self.assertTrue(self.edit(text, "Tip", "new").endswith("new\n\n## Provenance\n\np\n"))
        for space in ("\u2003", "\u3000", "\x0c"):
            with self.subTest(space=space):
                self.assertEqual(self.titles(text.replace(self.NBSP, space)), ["Tip", "Provenance"])
        # Spaces and tabs still close it, with any line ending.
        for tail in (" ", "\t ", " \r"):
            with self.subTest(tail=tail):
                self.assertEqual(self.titles(text.replace(self.NBSP, tail)), ["Tip", "Score"])

    def test_an_nbsp_line_ends_no_html_block(self) -> None:
        """`raw_block_ends`: a blank line holds spaces and tabs only."""
        sd = sd_module()
        with self.assertRaises(sd.Refusal) as refused:
            self.edit(f"## Tip\n\n<div>\n{self.NBSP}\n## Score\n</div>\n", "Score", "new")
        self.assertIn("raw", str(refused.exception))

    def test_an_nbsp_line_ends_a_list_item_fence(self) -> None:
        """`indented_fence_reads_alike`: the NBSP line is text at column 0, which
        ends the item and its fence, so the next fence line opens one and the
        `## Score` the scan read as code renders as a heading."""
        sd = sd_module()
        text = f"## Tip\n\n1. step\n   ```sh\n{self.NBSP}\n   ```\n\n```\n## Score\n```\n## Provenance\n"
        with self.assertRaises(sd.Refusal):
            self.edit(text, "Tip", "new")

    def test_a_python_only_line_break_is_no_line_end(self) -> None:
        """`splitlines`: the scan read `text<FF>```` as a fence opener, hid the
        real heading below it, and an edit of the section above deleted it."""
        for char in self.PYTHON_ONLY_BREAKS:
            with self.subTest(char=repr(char)):
                text = f"## Tip\n\ntext{char}```\n\n## Score\n\nreal\n"
                self.assertEqual(self.titles(text), ["Tip", "Score"])
                self.assertEqual(self.edit(text, "Tip", "new"), "## Tip\n\nnew\n\n## Score\n\nreal\n")
                self.assertEqual(sd_module().edit_sections(text, {"Score": "new"}, self.ORDER),
                                 f"## Tip\n\ntext{char}```\n\n## Score\n\nnew\n")
                # Section text keeps the character: it was rewritten as a line end.
                self.assertEqual(self.edit("## Tip\n\nold\n", "Tip", f"a{char}## Score"),
                                 f"## Tip\n\na{char}## Score\n")

    def test_a_crlf_line_end_is_a_line_end_to_every_opener(self) -> None:
        """`$` stops before `\n`, not `\r\n`: a bare `<div` on a CRLF line
        opened no HTML block, and the `## Score` inside read as a heading."""
        sd = sd_module()
        for opener in ("<div", "<div>", "<pre", "<my-box>", "<!--", "<?x", "<![CDATA[", "$$", "%%"):
            with self.subTest(opener=opener):
                with self.assertRaises(sd.Refusal) as refused:
                    self.edit(f"## Tip\r\n\r\n{opener}\r\n## Score\r\nx\r\n", "Score", "new")
                self.assertIn("raw", str(refused.exception))

    def test_a_risky_block_after_every_fenced_example_reads_and_edits(self) -> None:
        """The refusal's reach: a block below every heading read as code cannot
        change how that heading reads."""
        block = "1. step\n   ```sh\n   run"
        text = f"## Tip\n\n```md\n## Score\n```\n\n## Score\n\nold\n\n{block}\n"
        self.assertEqual(self.edit(text, "Tip", "new"), f"## Tip\n\nnew\n\n## Score\n\nold\n\n{block}\n")

    # sd:10962 review: the other direction. A `## ` line inside a block a
    # renderer reads as raw text was read as a heading, so an edit of that
    # "section" replaced the block's closer and hid the rest of the note.
    RAW_BLOCKS = {
        "an HTML comment": "## Tip\n\n<!--\n## Score\n-->\n\n## Provenance\n\np\n",
        "an HTML comment across a blank line": "## Tip\n\n<!-- a\n\n## Score\n-->\n",
        "an HTML block before a blank line": "## Tip\n\n<div>\n## Score\n</div>\n\n## Provenance\n\np\n",
        "a pre block across a blank line": "## Tip\n\n<pre>\n\n## Score\n</pre>\n",
        "a processing instruction": "## Tip\n\n<?x\n## Score\n?>\n",
        "a CDATA block": "## Tip\n\n<![CDATA[\n## Score\n]]>\n",
        "an Obsidian comment": "## Tip\n\n%%\n## Score\n%%\n\n## Provenance\n\np\n",
        "an Obsidian comment opened mid-line": "## Tip\n\nsee %% hidden\n## Score\n%%\n",
        "a math block": "## Tip\n\n$$\n## Score\n$$\n",
    }

    def test_a_heading_inside_a_raw_block_refuses(self) -> None:
        sd = sd_module()
        for why, text in self.RAW_BLOCKS.items():
            with self.subTest(why):
                for section in ("Tip", "Score"):
                    with self.assertRaises(sd.Refusal) as refused:
                        self.edit(text, section, "replaced")
                    self.assertIn("raw", str(refused.exception))
                # The reader (`section_of`) reads through the same scan.
                with self.assertRaises(sd.Refusal):
                    sd.note_heading_lines(text.splitlines(keepends=True), 0)

    def test_a_closed_raw_block_leaves_the_headings_after_it(self) -> None:
        for text in ("## Tip\n\n<!-- note -->\n## Score\n\nold\n",
                     "## Tip\n\n<div>x</div>\n\n## Score\n\nold\n",
                     "## Tip\n\n%%c%% and $$x$$\n## Score\n\nold\n",
                     "## Tip\n\n```\n<!--\n%%\n```\n\n## Score\n\nold\n"):
            with self.subTest(text=text):
                self.assertTrue(self.edit(text, "Score", "new").endswith("## Score\n\nnew\n"))

    # Lane review of sd:10962: inline Markdown is no raw-block opener. Each
    # entry is one opener the scan matched on inline text; the edit and the
    # risky-fence check must read past it as a renderer does.
    INLINE_NOT_OPENERS = {
        "an autolink": "<https://example.com>",
        "an email autolink": "<operator@example.test>",
        "a less-than sign": "< 5 items",
        "an inline tag with text after it": "<span>x</span> more",
        "%% inside a code span": "use `%%` here",
        "$$ inside a code span": "costs ``$$`` here",
        "a list item's inline code": "- ```x``` inline",
        "an odd $$ in prose": "pay $$ for it",
        "an even $$ in prose": "costs $$ and $$ more",
        "an escaped $$ at the line start": "\\$$ is literal",
    }

    def test_inline_markdown_opens_no_raw_block(self) -> None:
        for why, line in self.INLINE_NOT_OPENERS.items():
            with self.subTest(why):
                text = f"## Tip\n\n{line}\n## Score\n\nold\n"
                self.assertEqual(self.edit(text, "Score", "new"),
                                 f"## Tip\n\n{line}\n## Score\n\nnew\n")
                fenced = f"## Tip\n\n{line}\n\n```\n## Score\n```\n\n## Score\n\nold\n"
                self.assertTrue(self.edit(fenced, "Score", "new").endswith("## Score\n\nnew\n"))

    # The real openers the class pass keeps: an HTML block of CommonMark's
    # kind 6 or 7, and a %% or $$ outside a code span.
    REAL_OPENERS = {
        "a block tag": "<div class=\"x\">",
        "a block closing tag": "</section>",
        "any tag alone on its line": "<my-box data-x='1'/>",
        "%% after a code span": "`a` %% open",
        "a $$ line alone": "$$",
        "a $$ indented three spaces": "   $$ x = 1",
        "a $$ opener holding backticks": "$$\\text{`a`}",
    }

    def test_a_real_opener_still_hides_the_heading_after_it(self) -> None:
        sd = sd_module()
        for why, line in self.REAL_OPENERS.items():
            with self.subTest(why):
                with self.assertRaises(sd.Refusal):
                    self.edit(f"## Tip\n\n{line}\n## Score\n%%\n", "Score", "new")

    def test_a_closed_list_item_fence_edits_as_before(self) -> None:
        text = "## Tip\n\n1. step\n   ```sh\n   run\n   ```\n\n## Score\n\nreal\n"
        self.assertEqual(self.edit(text, "Tip", "replaced"), "## Tip\n\nreplaced\n\n## Score\n\nreal\n")

    def test_a_column_zero_fence_still_hides_its_heading_beside_a_list(self) -> None:
        text = "## Tip\n\n- one\n- two\n\n```\n## Score\n```\n\n## Score\n\nreal\n"
        after = self.edit(text, "Score", "written")
        self.assertIn("```\n## Score\n```\n\n## Score\n\nwritten\n", after)

    def test_a_tab_or_nothing_after_the_hashes_is_a_heading(self) -> None:
        """CommonMark ends the marker with a space, a tab or the line's end: the
        scan read `##\tScore` and a bare `##` as text, and an edit of the section
        above deleted them with everything under them."""
        for heading in ("##\tScore", "##", "##\r", " ##\t Score"):
            with self.subTest(heading=heading):
                text = f"## Tip\n\nmine\n\n{heading}\n\nkept\n"
                self.assertEqual(self.edit(text, "Tip", "replaced"),
                                 f"## Tip\n\nreplaced\n\n{heading}\n\nkept\n")

    def test_section_text_with_a_tab_or_bare_heading_is_refused(self) -> None:
        sd = sd_module()
        for line in ("##\tScore", "##", "  ##"):
            with self.subTest(line=line), self.assertRaises(sd.Refusal):
                sd.parse_sections([f"Tip=before\n{line}\nafter"])

    def test_an_indented_heading_is_the_section_it_looks_like(self) -> None:
        text = "## Tip\n\nt\n\n   ## Score\n\nindented\n"
        after = self.edit(text, "Score", "written")
        self.assertEqual(after.count("## Score"), 1, f"a second heading was created:\n{after}")
        self.assertNotIn("indented", after)
        self.assertIn("written", after)

    def test_an_indented_heading_ends_the_section_above_it(self) -> None:
        text = "## Tip\n\nmine\n\n  ## Provenance\n\nnot mine\n"
        after = self.edit(text, "Tip", "replaced")
        self.assertEqual(after, "## Tip\n\nreplaced\n\n  ## Provenance\n\nnot mine\n")

    def test_a_missing_section_is_created_in_the_declared_order(self) -> None:
        text = "## Tip\n\ntip text\n\n## Provenance\n\nwhere from\n"
        after = self.edit(text, "Score", "8/10")
        self.assertEqual(
            after, "## Tip\n\ntip text\n\n## Score\n\n8/10\n\n## Provenance\n\nwhere from\n")

    def test_a_section_with_no_later_neighbour_is_appended(self) -> None:
        after = self.edit("## Tip\n\ntip text\n", "Provenance", "a link")
        self.assertEqual(after, "## Tip\n\ntip text\n\n## Provenance\n\na link\n")

    def test_an_appended_heading_does_not_land_on_an_unterminated_last_line(self) -> None:
        after = self.edit("## Tip\n\nno newline at the end", "Score", "s")
        self.assertEqual(after, "## Tip\n\nno newline at the end\n\n## Score\n\ns\n")

    def test_an_empty_body_leaves_one_blank_line_and_no_text(self) -> None:
        after = self.edit("## Tip\n\nold\n\n## Score\n\ns\n", "Tip", "")
        self.assertEqual(after, "## Tip\n\n## Score\n\ns\n")


if __name__ == "__main__":
    unittest.main()
