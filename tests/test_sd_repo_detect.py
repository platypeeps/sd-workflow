"""`sd repo detect` (sd:12017): propose a policy from a repository's own files; write nothing."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

BIN = pathlib.Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))
sys.path.insert(1, str(BIN.parent / "lib" / "sd_pack"))
import sd_repo_detect  # noqa: E402
import sd_repo_policy  # noqa: E402

from tests.clean_env import clean_environment  # noqa: E402


def tree(files: dict[str, str]) -> tempfile.TemporaryDirectory:
    held = tempfile.TemporaryDirectory()
    for name, text in files.items():
        path = pathlib.Path(held.name, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return held


class Detect(unittest.TestCase):

    def test_detect_reads_commitlint_types(self):
        config = ("module.exports = {\n  extends: ['@commitlint/config-conventional'],\n  rules: {\n"
                  "    'type-enum': [2, 'always', ['feat', 'fix', \"doc\", 'chore', 'pkg', 'svc']],\n"
                  "    'header-max-length': [2, 'always', 63],\n    'body-empty': [2, 'never'],\n  },\n};\n")
        with tree({"commitlint.config.js": config}) as root:
            found = sd_repo_detect.detect(pathlib.Path(root))
        convention = found["proposed"]["commit_convention"]
        self.assertEqual(convention["types"], ["feat", "fix", "doc", "chore", "pkg", "svc"])
        self.assertEqual(convention["title_max"], 63)
        self.assertEqual(convention["body"], "required")
        self.assertEqual(sd_repo_policy.problems(found["proposed"]), [])

    def test_a_json_config_and_package_json(self):
        rc = {"rules": {"type-enum": [2, "always", ["feat", "fix"]], "body-max-line-length": [2, "always", 100]}}
        with tree({".commitlintrc.json": json.dumps(rc)}) as root:
            convention = sd_repo_detect.detect(pathlib.Path(root))["proposed"]["commit_convention"]
        self.assertEqual(convention, {"types": ["feat", "fix"], "line_max": 100})
        package = {"name": "x", "commitlint": {"extends": ["@commitlint/config-conventional"]}}
        with tree({"package.json": json.dumps(package)}) as root:
            convention = sd_repo_detect.detect(pathlib.Path(root))["proposed"]["commit_convention"]
        self.assertEqual(convention["types"], list(sd_repo_detect.CONVENTIONAL))

    def test_a_disabled_rule_proposes_nothing(self):
        rc = {"rules": {"type-enum": [0, "always", ["feat"]]}}
        with tree({".commitlintrc": json.dumps(rc)}) as root:
            self.assertEqual(sd_repo_detect.detect(pathlib.Path(root))["proposed"], {})

    def test_an_unreadable_config_is_named_and_proposes_nothing(self):
        with tree({".commitlintrc.json": "{not json", "package.json": "[]"}) as root:
            found = sd_repo_detect.detect(pathlib.Path(root))
        self.assertEqual(found["proposed"], {})
        self.assertTrue(any(note.startswith(".commitlintrc.json: not read") for note in found["notes"]),
                        found["notes"])

    def test_a_symlink_out_of_the_tree_is_not_read(self):
        with tree({"outside.json": json.dumps({"rules": {"type-enum": [2, "always", ["feat"]]}})}) as outside, \
                tree({}) as root:
            os.symlink(pathlib.Path(outside, "outside.json"), pathlib.Path(root, ".commitlintrc.json"))
            found = sd_repo_detect.detect(pathlib.Path(root))
        self.assertEqual(found["proposed"], {})
        self.assertIn(".commitlintrc.json: not read: it leads outside the repository", found["notes"])

    def test_an_odd_extends_or_rule_is_named_and_proposes_nothing(self):
        """Review of sd:12017: each config field's shape is checked before use; an odd one is a note."""
        odd = {"a number extends": {"extends": 7},
               "an extends of objects": {"extends": [{"x": 1}]},
               "a type-enum of non-types": {"rules": {"type-enum": [2, "always", ["feat", 3]]}},
               "a true severity": {"rules": {"type-enum": [True, "always", ["feat"]]}}}
        for label, rc in odd.items():
            with self.subTest(label), tree({".commitlintrc.json": json.dumps(rc)}) as root:
                found = sd_repo_detect.detect(pathlib.Path(root))
                self.assertEqual(found["proposed"], {})
                self.assertTrue(any(note.startswith(".commitlintrc.json: not read") for note in found["notes"]),
                                found["notes"])

    def test_a_string_extends_is_one_name_matched_exactly(self):
        for extends, types in (("@commitlint/config-conventional", list(sd_repo_detect.CONVENTIONAL)),
                               ("@commitlint/config-conventional-plus", None)):
            with self.subTest(extends), tree({".commitlintrc.json": json.dumps({"extends": extends})}) as root:
                found = sd_repo_detect.detect(pathlib.Path(root))
                self.assertEqual(found["proposed"].get("commit_convention", {}).get("types"), types)

    def test_a_script_reads_no_comment_and_no_computed_list(self):
        """Review of sd:12017: a pattern read took a commented-out rule, a mention, and half a spread list."""
        commented = ("// extends: ['@commitlint/config-conventional'],\n"
                     "/* 'type-enum': [2, 'always', ['old']], */\n"
                     "module.exports = { rules: { 'type-enum': [2, 'always', ['feat', 'fix']] } };\n")
        with tree({"commitlint.config.js": commented}) as root:
            convention = sd_repo_detect.detect(pathlib.Path(root))["proposed"]["commit_convention"]
        self.assertEqual(convention, {"types": ["feat", "fix"]})
        mention = "// based on '@commitlint/config-conventional'\nmodule.exports = { extends: ['./local'] };\n"
        with tree({"commitlint.config.js": mention}) as root:
            self.assertEqual(sd_repo_detect.detect(pathlib.Path(root))["proposed"], {})
        for label, text in (("a spread", "const base = ['a'];\nmodule.exports = { rules: "
                                         "{ 'type-enum': [2, 'always', [...base, 'feat']] } };\n"),
                            ("two rules", "module.exports = { rules: { 'type-enum': [2, 'always', ['feat']] } };\n"
                                          "module.exports.rules['type-enum'] = [2, 'always', ['fix']];\n"
                                          "x = { 'type-enum': [2, 'always', ['fix']] };\n")):
            with self.subTest(label), tree({"commitlint.config.js": text}) as root:
                found = sd_repo_detect.detect(pathlib.Path(root))
                self.assertEqual(found["proposed"], {})
                self.assertTrue(any(note.startswith("commitlint.config.js: not read") for note in found["notes"]),
                                found["notes"])

    def test_the_config_commitlint_picks_is_the_only_one_read(self):
        """Review of sd:12017, round 3: the answer is commitlint's own. The first config that exists is the
        config; one that does not read proposes nothing, and no lower-priority file answers for it."""
        lower = "module.exports = { rules: { 'type-enum': [2, 'always', ['lower']] } };\n"
        cases = {
            "a quoted extends key": ({".commitlintrc.js": "module.exports = { 'extends': "
                                      "[\"@commitlint/config-conventional\"] };\n",
                                      "commitlint.config.js": lower}, list(sd_repo_detect.CONVENTIONAL)),
            "a computed list": ({".commitlintrc.js": "module.exports = { rules: { 'type-enum': "
                                 "[2, 'always', [...base]] } };\n", "commitlint.config.js": lower}, None),
            "bad JSON": ({".commitlintrc.json": "{not json", "commitlint.config.js": lower}, None),
            "a YAML config": ({".commitlintrc.yml": "rules: {}\n", "commitlint.config.js": lower}, None),
            "package.json first": ({"package.json": json.dumps({"commitlint": {"rules": {
                "type-enum": [2, "always", ["feat"]]}}}), "commitlint.config.js": lower}, ["feat"]),
            "a package.json with no config": ({"package.json": json.dumps({"name": "x"}),
                                               "commitlint.config.js": lower}, ["lower"]),
            "a cts config": ({"commitlint.config.cts": lower}, ["lower"]),
        }
        for label, (files, types) in cases.items():
            with self.subTest(label), tree(files) as root:
                found = sd_repo_detect.detect(pathlib.Path(root))
                self.assertEqual(found["proposed"].get("commit_convention", {}).get("types"), types, found["notes"])
                self.assertEqual(sum(": read as the commitlint config" in note for note in found["notes"]),
                                 1 if types else 0, found["notes"])

    def test_a_script_key_is_a_key_and_a_rule_sits_in_rules(self):
        typed = ("import type { UserConfig } from '@commitlint/types';\n"
                 "interface Mine extends UserConfig { extra?: string }\n"
                 "const config: Mine = { extends: ['@commitlint/config-conventional'] };\nexport default config;\n")
        with tree({"commitlint.config.ts": typed}) as root:
            convention = sd_repo_detect.detect(pathlib.Path(root))["proposed"]["commit_convention"]
        self.assertEqual(convention["types"], list(sd_repo_detect.CONVENTIONAL))
        stray = "const prompt = { 'type-enum': [2, 'always', ['x']] };\nmodule.exports = { prompt };\n"
        with tree({"commitlint.config.js": stray}) as root:
            found = sd_repo_detect.detect(pathlib.Path(root))
        self.assertEqual(found["proposed"], {})
        self.assertTrue(any(note.startswith("commitlint.config.js: not read") for note in found["notes"]),
                        found["notes"])

    def test_jenkins_dco_template_and_codeowners_are_named(self):
        files = {"Jenkinsfile": "@Library('ci') _\ncommitlint()\n", ".github/dco.yml": "require: {}\n",
                 ".github/pull_request_template.md": "## Summary\n", ".github/CODEOWNERS": "* @example\n",
                 "CONTRIBUTING.md": "Sign the Contributor License Agreement first.\n"}
        with tree(files) as root:
            found = sd_repo_detect.detect(pathlib.Path(root))
        self.assertEqual(found["proposed"], {"ci": {"provider": "jenkins"},
                                             "commit_convention": {"trailers": ["Signed-off-by: {author}"]}})
        notes = "\n".join(found["notes"])
        for word in ("ci.url and ci.job", "commitlint()", ".github/pull_request_template.md",
                     ".github/CODEOWNERS", "CONTRIBUTING.md: names a CLA"):
            self.assertIn(word, notes)

    def test_the_verb_prints_both_and_writes_no_row(self):
        files = {".commitlintrc.json": json.dumps({"rules": {"type-enum": [2, "always", ["feat", "fix"]]}})}
        with tree(files) as root, tempfile.TemporaryDirectory() as home:
            subprocess.run(["git", "init", "-q", root], check=True, env=clean_environment())
            before = sorted(pathlib.Path(home).rglob("*"))
            done = subprocess.run([sys.executable, str(BIN / "sd"), "-C", root, "repo", "detect"], capture_output=True,
                                  text=True, env={**clean_environment(), "HOME": home}, check=False)
            after = sorted(pathlib.Path(home).rglob("*"))
        self.assertEqual(done.returncode, 0, done.stderr)
        printed = json.loads(done.stdout)
        self.assertEqual(printed["proposed"]["commit_convention"]["types"], ["feat", "fix"])
        self.assertEqual(printed["effective"]["mode"], "managed")
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
