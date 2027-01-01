"""`sd skill`, `sd skill-adopt` and `sd votes` run from the plugins that ship them (sd:16812).

The skills plugin holds `sd_skill`, `sd_skill_adopt_cli` and the catalog, the hoa plugin `sd_votes`. The plugins here
are stand-ins with the same module names, so these tests hold the core's half alone: it finds each module by prefix,
runs it, prints its refusals, and without the plugin refuses by the plugin's name. `sd skill scan` stays in the core.
"""

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.clean_env import clean_environment

ROOT = Path(__file__).resolve().parents[1]
GONE = ("sd_skill", "sd_skill_adopt_cli", "sd_skill_docs", "sd_skill_eval", "sd_skill_intake", "sd_skill_study", "sd_votes",
        "skills_catalog", "votes", "skills_screen", "skill_intake")

SKILL = '''
class SkillRefusal(Exception):
    """As the plugin's."""


def skill_list(args):
    print(f"listed usage={args.usage}")
    return 0


def skill_promote(args):
    raise SkillRefusal(f"no contrib skill {args.name}")


skill_demote = skill_promote


def register_extra(verbs):
    intake = verbs.add_parser("intake", help="judge a GitHub skill")
    intake.add_argument("--study", action="store_true")
    intake.add_argument("--review-watched", action="store_true")
    intake.set_defaults(handler=lambda args: print(f"intake study={args.study} watched={args.review_watched}") or 0)
'''
ADOPT = '''
def main(argv):
    print(f"adopt {argv}")
    return 3
'''
VOTES = '''
from sd_work import WorkRefusal


def refuse(args):
    raise WorkRefusal("not a registered repository")


def register_votes(groups):
    verbs = groups.add_parser("votes", help="board votes").add_subparsers(dest="votes_verb", required=True)
    verbs.add_parser("list", help="every vote").set_defaults(handler=lambda args: print("no votes") or 0)
    verbs.add_parser("show", help="one vote").set_defaults(handler=refuse)
'''
PLUGINS = {"skills": {"sd_skill": SKILL, "sd_skill_adopt_cli": ADOPT}, "hoa": {"sd_votes": VOTES}}


class PluginVerbs(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def register(self, **plugins):
        roots = []
        for prefix, modules in plugins.items():
            root = self.home / "plugins" / prefix
            (root / "lib").mkdir(parents=True)
            (root / "sd-plugin.json").write_text(json.dumps({"prefix": prefix, "interface": 2}), encoding="utf-8")
            for name, text in modules.items():
                (root / "lib" / f"{name}.py").write_text(text, encoding="utf-8")
            roots.append(str(root))
        config = self.home / "config" / "sd-ai-command-pack" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"plugins": roots}), encoding="utf-8")

    def sd(self, *args, command="sd"):
        done = subprocess.run([sys.executable, str(ROOT / "bin" / command), *args], capture_output=True, text=True,
                              check=False, timeout=60, cwd=self.home,
                              env=clean_environment(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / "config")))
        return done.returncode, done.stdout, done.stderr

    def test_with_the_plugins_each_verb_runs_from_its_plugin(self):
        self.register(**PLUGINS)
        for args, expected in {
            ("skill", "list"): (0, "listed usage=False\n", ""),
            ("skill", "list", "--usage"): (0, "listed usage=True\n", ""),
            ("-C", ".", "skill", "list"): (0, "listed usage=False\n", ""),
            # The weekly jobs' two commands (sd:13302, sd:14595).
            ("skill", "intake", "--review-watched"): (0, "intake study=False watched=True\n", ""),
            ("skill", "intake", "--study"): (0, "intake study=True watched=False\n", ""),
            ("skill-adopt", "a/b"): (3, "adopt ['a/b']\n", ""),
            ("votes", "list"): (0, "no votes\n", ""),
            ("skill", "promote", "sd-x", "--path", "act"): (1, "", "sd: no contrib skill sd-x\n"),
            ("votes", "show"): (1, "", "sd: not a registered repository\n"),
        }.items():
            with self.subTest(args=args):
                self.assertEqual(self.sd(*args), expected)
        self.assertEqual(self.sd("a/b", command="sd-skill-adopt"), (3, "adopt ['a/b']\n", ""))
        for args, words in {("skill", "--help"): ("list", "promote", "scan", "intake"), ("votes", "--help"): ("show",),
                            ("skill", "intake", "--help"): ("--study",)}.items():
            with self.subTest(args=args):
                code, out, err = self.sd(*args)
                self.assertEqual((code, err, [word for word in words if word not in out]), (0, "", []))

    def test_without_the_plugin_each_verb_refuses_and_names_it(self):
        for args, prefix in {("skill", "list"): "skills", ("skill", "intake", "--help"): "skills",
                             ("skill", "intake", "--study"): "skills", ("skill", "promote", "sd-x", "--path", "act"): "skills",
                             ("skill-adopt", "--help"): "skills", ("skill-adopt", "a/b"): "skills",
                             ("votes", "list"): "hoa", ("votes", "--help"): "hoa", ("votes",): "hoa"}.items():
            with self.subTest(args=args):
                code, out, err = self.sd(*args)
                self.assertEqual((code, out), (1, ""), err)
                self.assertRegex(err, rf"\Asd: \w+ ships with the {prefix} plugin, which is not registered here "
                                      r"\(sd plugin add\)\n\Z")

    def test_a_plugin_that_ships_no_such_module_is_named(self):
        self.register(skills={})
        code, _, err = self.sd("skill", "list")
        self.assertEqual(code, 1)
        self.assertIn("ships no lib/sd_skill.py", err)

    def test_the_scan_and_the_help_need_no_plugin(self):
        """The nightly scan writes the core's `skill_use` rows, so it stays in the core."""
        for args in (("skill", "scan", "--help"), ("skill", "--help"), ("--help",)):
            with self.subTest(args=args):
                code, out, err = self.sd(*args)
                self.assertEqual((code, err), (0, ""))
        self.assertIn("skills plugin", self.sd("skill", "--help")[1])
        self.assertRegex(out, r"(?m)^ +votes +\S")
        self.assertRegex(out, r"(?m)^ +skill +\S")

    def test_another_verb_reads_no_plugin_module(self):
        """Only these verbs load a plugin's code: one that breaks stops no other command."""
        self.register(skills={"sd_skill": "raise RuntimeError('broken')\n"}, hoa={"sd_votes": "raise RuntimeError('broken')\n"})
        code, out, err = self.sd("plugin", "list")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("skills", out)


class TheCore(unittest.TestCase):
    def test_no_core_file_outside_the_tests_imports_a_module_that_left(self):
        names = "|".join(GONE)
        statement = re.compile(rf"^\s*(?:import (?:{names})\b|from (?:{names}) import|from (?:sd_db|sd_dashboard|\.+)\s*"
                               rf"import .*\b(?:{names})\b|from (?:sd_db|sd_dashboard)?\.*(?:{names}) import)", re.MULTILINE)
        tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--deduplicate", "bin", "lib", "dashboard", "plugins",
                                  "hooks"], capture_output=True, text=True, check=True, env=clean_environment()).stdout.split("\0")
        files = [ROOT / name for name in tracked if name and "/tests/" not in name and (name.endswith(".py") or name.startswith("bin/"))]
        self.assertGreater(len(files), 200)
        found = [str(path.relative_to(ROOT)) for path in files
                 if path.is_file() and (path.stem in GONE or statement.search(path.read_text(encoding="utf-8")))]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
