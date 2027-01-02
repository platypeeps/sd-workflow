"""The v2 Help page (sd:10917).

What this slice promises: `/api/help` lists every phrase skills/sd-next/SKILL.md names, the run list's rows with
the budget each reference file states; the help.md sections carry live values read on each request from their
sources, so a changed `sd.machine_cap` shows on the next read; a value that does not read says why and is named
under `problems`; help.md uses only tokens a source reads and links only dashboard views; the rail links Help.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import help_screen, v2
from sd_db import create_item, workflow
from sd_db.paths import git_env
from support import NOW, ScreenCase
from test_v2_registry import GROUPS, Registers
from test_v2_tasks import SHELL, STAND_IN
from test_v2_today import OSASCRIPT

V2 = Path(v2.__file__).resolve().parent


def text(document) -> str:
    """Every word the page shows: the phrase rows and each section's parts."""
    rows = " ".join(" ".join(row.values()) for row in document["phrases"])
    parts = [part.get("text") or part.get("code") or part.get("value") or part.get("unknown") or ""
             for section in document["sections"] for block in section["blocks"] for part in block.get("parts", [])]
    return rows + " " + " ".join(parts)


def live(document, key):
    return next(part for section in document["sections"] for block in section["blocks"]
                for part in block.get("parts", []) if part.get("live") == key)


STUBS = {name: (lambda name=name: f"stub {name}") for name in help_screen.LIVE}


class ThePhrases(ScreenCase):
    def setUp(self):
        super().setUp()
        stubs = patch.dict(help_screen.LIVE, STUBS)
        stubs.start()
        self.addCleanup(stubs.stop)

    def test_the_page_lists_every_phrase_the_skill_names(self):
        skill = help_screen.SKILL.read_text(encoding="utf-8")
        runs = re.findall(r'"([^"]+)"', "\n".join(help_screen._runs_block(skill)))
        named = set(help_screen.described()) | set(runs)
        self.assertGreaterEqual(named, {"triage", "park review", "machine health", "check open PRs", "what next"})
        shown = text(help_screen.document(self.connection, now=NOW))
        self.assertEqual(sorted(phrase for phrase in named if f'"{phrase}"' not in shown and phrase not in shown), [])

    def test_each_run_row_carries_the_budget_its_reference_states(self):
        rows = {row["phrase"]: row for row in help_screen.phrases()}
        self.assertEqual(set(rows) >= {"triage", "park review", "machine health", "open threads", "collect followups",
                                       "check open PRs"}, True, sorted(rows))
        for row in rows.values():
            reference = help_screen._reference(row["reference"], help_screen.SKILL, help_screen.ROOT)
            self.assertIn(f"Budget: {row['budget']}", reference.read_text(encoding="utf-8"), row)
        self.assertEqual(rows["open threads"]["does"], rows["collect followups"]["does"])
        self.assertIn("queues nothing", rows["check open PRs"]["mode"])
        # sd:10917 lane review: only a run whose reference runs `sd builds build` says it queues builds.
        self.assertIn("queues builds", rows["triage"]["mode"])
        for phrase in ("machine health", "open threads"):
            self.assertNotIn("queue", rows[phrase]["mode"], phrase)

    def test_a_new_run_in_the_skill_shows_without_a_page_edit(self):
        root = Path(self.tmp.name) / "pack"
        (root / "skills" / "sd-next" / "references").mkdir(parents=True)
        (root / "skills" / "sd-next" / "references" / "sweep.md").write_text("# Sweep\n\nBudget: about 5 minutes.\n")
        skill = root / "skills" / "sd-next" / "SKILL.md"
        skill.write_text('---\nname: x\n---\n\n## Operator runs\n\n- `references/sweep.md`: "sweep" (the new run).\n\n## Never\n')
        self.assertEqual(help_screen.phrases(skill, root), [{"phrase": "sweep", "does": "the new run", "budget": "about 5 minutes",
                                                             "mode": "acts: fixes, files, rules",
                                                             "reference": "references/sweep.md"}])

    def test_a_reference_outside_the_pack_is_refused(self):
        root = Path(self.tmp.name) / "pack"
        (root / "skills" / "sd-next").mkdir(parents=True)
        skill = root / "skills" / "sd-next" / "SKILL.md"
        skill.write_text('## Operator runs\n\n- `../../../outside.md`: "leak" (out).\n')
        with self.assertRaisesRegex(ValueError, "outside the pack"):
            help_screen.phrases(skill, root)


class TheLiveValues(ScreenCase):
    def cap(self, value):
        config = Path(self.tmp.name) / "xdg-config" / "sd-ai-command-pack" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"config": {"sd": {"machine_cap": value}}}))

    def test_a_changed_machine_cap_shows_on_the_next_read(self):
        with patch.dict(help_screen.LIVE, {name: STUBS[name] for name in help_screen.LIVE if name != "machine_cap"}):
            self.cap("3")
            self.assertIn("3 builders at once", live(help_screen.document(self.connection, now=NOW), "live:machine_cap")["value"])
            self.cap("5")
            self.assertIn("5 builders at once", live(help_screen.document(self.connection, now=NOW), "live:machine_cap")["value"])

    def test_the_pause_item_reads_from_the_database(self):
        number = create_item(self.connection, kind="task", title="Resume builds", status="planning")
        with patch.object(help_screen, "HELP", Path(self.tmp.name) / "help.md"), patch.dict(help_screen.LIVE, STUBS):
            help_screen.HELP.write_text(f"## Pause\n\nThe pause: {{item:{number}}}.\n")
            document = help_screen.document(self.connection, now=NOW)
            self.assertEqual(live(document, f"item:{number}")["value"], f"sd:{number} is planning: Resume builds")
            self.assertEqual(document["problems"], [])
            self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (number,))
            self.assertEqual(live(help_screen.document(self.connection, now=NOW), f"item:{number}")["value"],
                             f"sd:{number} is done: Resume builds")

    def test_a_source_that_fails_says_why_and_is_named(self):
        def broken():
            raise ValueError("no gate answered")

        with patch.dict(help_screen.LIVE, {**STUBS, "gate_slots": broken}):
            document = help_screen.document(self.connection, now=NOW)
        self.assertEqual(live(document, "live:gate_slots"), {"live": "live:gate_slots", "unknown": "no gate answered"})
        self.assertIn("live:gate_slots did not read: no gate answered", document["problems"])

    def test_hub_and_satellites_names_the_jev_switch_off(self):
        # A satellite whose profile does not opt in has Jev switched off
        # by machine-setup; Help says so and how to opt in (sd:11766).
        body = help_screen.text()
        section = body.split("## Hub and satellites", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`jev off`", section)
        self.assertIn("`.optional`", section)

    def test_help_md_uses_only_tokens_a_source_reads(self):
        seen = []
        help_screen.sections(help_screen.text(),
                             lambda token, name: seen.append((token, name)) or {"live": f"{token}:{name}", "value": "x"})
        self.assertTrue(seen)
        self.assertEqual([pair for pair in seen if pair[0] == "live" and pair[1] not in help_screen.LIVE], [])

    def test_an_unknown_token_is_a_named_problem(self):
        with patch.object(help_screen, "HELP", Path(self.tmp.name) / "help.md"), patch.dict(help_screen.LIVE, STUBS):
            help_screen.HELP.write_text("## A\n\nThe cap is {live:no_such_value}.\n")
            document = help_screen.document(self.connection, now=NOW)
        self.assertIn("live:no_such_value did not read: help.md names live:no_such_value, which no source reads",
                      document["problems"])

    def test_a_link_off_the_server_or_text_before_a_section_is_refused(self):
        for body, why in (("## A\n\n[x](javascript:alert(1))\n", "dashboard view"), ("loose\n## A\n", "before the first")):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, why):
                help_screen.sections(body, lambda token, name: {})

    def test_the_documentation_site_is_the_one_address_off_the_server_a_link_may_open(self):
        # Operator 2026-12-25 (sd:15785): the docs site is published at the landing and Help links it.
        site = help_screen.DOCS_SITE
        found = help_screen.sections(f"## A\n\n- read [the tour]({site}dashboard-tour.html#views) and [Today](/today)\n",
                                     lambda token, name: {})
        self.assertEqual(found[0]["blocks"][0]["parts"], [
            {"text": "read "}, {"text": "the tour", "href": site + "dashboard-tour.html#views"}, {"text": " and "},
            {"text": "Today", "href": "/today"}])
        for href in ("https://example.test/", site.replace("https:", "http:"), site.rstrip("/") + ".example.test/",
                     site + "a?next=//example.test", site + "../other/"):
            with self.subTest(href=href), self.assertRaisesRegex(ValueError, "dashboard view"):
                help_screen.sections(f"## A\n\n[x]({href})\n", lambda token, name: {})

    def test_help_md_links_the_documentation_site(self):
        body = help_screen.text()
        self.assertIn(f"]({help_screen.DOCS_SITE})", body)

    def test_markup_and_non_ascii_stay_text(self):
        found = help_screen.sections("## Ü <b>\n\n- one <i>é</i>\n  two `a<b`\n", lambda token, name: {})
        self.assertEqual(found, [{"title": "Ü <b>", "blocks": [
            {"kind": "li", "parts": [{"text": "one <i>é</i> two "}, {"code": "a<b"}]}]}])


DOCS = help_screen.HELP.parents[3] / "docs"
#: The site pages that took Help's reference sections (sd:15970).
MOVED = [DOCS / f"{name}.md" for name in ("installation", "configuration", "providers", "current-architecture",
                                         "tasks")]


def source(page: Path) -> str:
    """A page as its reader gets it: Help with its lists put in."""
    return help_screen.text() if page == help_screen.HELP else page.read_text(encoding="utf-8")


def reference() -> str:
    """Help and the pages its sections moved to, without fenced blocks, whose fences would shift code spans."""
    return "\n".join(re.sub(r"(?ms)^```.*?^```$", "", source(page))
                     for page in [help_screen.HELP, *MOVED])


def section(title: str, page: Path = help_screen.HELP) -> str:
    return source(page).split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]


class TheSetup(unittest.TestCase):
    """sd:13918: Help names each repository a full install uses, the config folder, and the controls."""

    def test_each_repository_has_a_role_a_clone_path_and_an_update_path(self):
        text = section("The repositories")
        for name in ("`sd-workflow`", "`system`", "`sd-plugins`", "`sd-writing`", "`ui-design`",
                     "`SYSTEM_TOOLS_CONFIG`"):
            line = next((line for line in text.splitlines() if name in line), "")
            self.assertIn("cloned", line, name)
            self.assertIn("moves", line, name)
        for word in ("`.env`", "cron", "profiles", "`agent-prompt/local.md`", "repo-sync", "push",
                     "machine-setup's repos stage", "~/.local/share/sd-ai-command-pack", "hub-pin"):
            self.assertIn(word, text, word)

    def test_no_account_or_host_names_the_setup(self):
        body = reference()
        self.assertIsNone(re.search(r"/Users/|\bsol\b", body))

    def test_pauses_name_the_repo_pause_and_the_global_switch_not_a_done_item(self):
        text = section("Pauses and exemptions")
        self.assertNotIn("{item:10848}", text)
        # Review advisory of sd:12628: a pause or resume takes --reason, so the page's commands carry it.
        self.assertIn("`sd builds pickup off --belongs-to PATH --reason TEXT`", text)
        self.assertIn("`sd builds pickup on --belongs-to PATH --reason TEXT`", text)
        self.assertIn("`sd builds pickup off --reason TEXT`", text)
        self.assertNotRegex(text, r"`sd builds pickup (on|off)( --belongs-to PATH)?`")
        # Both sides of a merge rewrote this bullet: the reason forms and the hover line stay together.
        self.assertIn("Resume builds says on hover who paused the repository, since when and why.", text)
        load = section("Load and capacity")
        self.assertIn("`sd builds pickup on|off --reason TEXT`", load)
        self.assertIn("bare `sd builds pickup`", load.lower())

    def test_the_global_switch_is_not_called_a_pause_of_queued_builds(self):
        # Review of sd:13918: `pickup` (build_claim) only queues ready items while on; the claim still starts
        # queued builds with it off. Only a repository pause holds queued builds (`is_paused` in the claim).
        for title in ("Pauses and exemptions", "Load and capacity"):
            text = section(title)
            self.assertNotIn("Pause every repository", text, title)
            self.assertNotIn("claims ready items", text, title)
        self.assertIn("builds already queued still start", section("Pauses and exemptions"))
        self.assertIn("queues ready items", section("Load and capacity"))

    def test_the_lane_names_precheck_and_the_teammate_run(self):
        text = section("The lane and gates", DOCS / "current-architecture.md")
        for word in ("`make precheck`", "`sd builds beat --start", "--worktree PATH", "--branch NAME",
                     "--budget MINUTES", "`teammate_held`", "--end`"):
            self.assertIn(word, text, word)

    def test_a_cap_answer_rules_every_blocker(self):
        self.assertIn("partial answer is refused", section("What blocks a review, what is advisory"))

    def test_hub_and_satellites_names_the_prompt_and_the_failover(self):
        text = section("Hub and satellites")
        for word in ("`agent-prompt.sh`", "`prompt/shared.md`", "`agent-prompt/local.md`", "`sd db fence`",
                     "promote --undo`"):
            self.assertIn(word, text, word)

    def test_hub_and_satellites_says_the_hub_follows_too(self):
        # sd:13683: the hub runs repo-sync-follow as well, not only satellites.
        text = section("Hub and satellites")
        self.assertIn("The hub and each satellite run repo-sync-follow", text)
        self.assertNotIn("Each satellite runs repo-sync-follow", text)
        # The active hub is the `sd.hub_name` setting; a local fence answers for its own machine.
        self.assertIn("`sd config get sd.hub_name`", text)

    def test_hub_and_satellites_says_the_pin_moves_plugin_checkouts(self):
        # sd:16252: the hub-pin tag names plugin commits as well, and a satellite follows them.
        self.assertIn("The hub-pin tag also moves a satellite's plugin checkouts", section("Hub and satellites"))

    def test_local_models_name_each_server_its_setup_and_what_the_workflow_uses(self):
        # sd:12653: what runs locally, how to set it up, and what the workflow can and cannot use.
        text = section("Local models", DOCS / "configuration.md")
        for word in ("`brew install ollama`", "`ollama serve`", "`ollama pull", "http://127.0.0.1:11434/v1",
                     "`omlx serve", "http://127.0.0.1:8000/v1", "`llama-server", "--port",
                     "~/.cache/huggingface/hub", "`url` entry", "`env`", "`local`", "reviewer", "fallback",
                     "author", "machine-setup", "`sd providers list`"):
            self.assertIn(word, text, word)

    def registry_text(self, entry: str, lists: dict[str, list[str]], bills: list[str]) -> str:
        """A registry holding `entry` beside an author, the `bills` lines and the role `lists`."""
        roles = "".join(f"  {role}: [{', '.join(names)}]\n" for role, names in lists.items())
        return ("bills:\n  anthropic: { cost: subscription }\n" + "".join(f"  {bill}\n" for bill in bills)
                + f"providers:\n  {entry}\n"
                "  claude: { start: \"claude -p\", vendor: anthropic, bill: anthropic, roles: [author],"
                " reader: claude-json, env: [] }\n"
                "roles:\n  author: [claude]\n" + roles)

    def readers(self):
        import importlib
        import sys
        sys.path.insert(0, str(help_screen.HELP.parents[3] / "lib" / "sd_pack"))
        from sd_db import registry
        return importlib.import_module("sd_registry").parse, registry.parse

    def test_every_setup_local_models_describes_reads_in_both_readers(self):
        # Reviews of sd:12653, class: a setup Help describes yields a registry a reader refuses. Round 1: the
        # recipe left out `vendor`. Round 2: the examples declared `roles: [reviewer]`, and the section also says
        # to list an entry under fallback, which a reader refuses for an entry that does not declare that role.
        # Each example entry, with the bill lines the section gives, reads on each list the section names.
        text = section("Local models", DOCS / "configuration.md")
        found = re.findall(r"`([a-z][a-z0-9-]*: \{.*?\})`", text)
        entries = [entry for entry in found if "url:" in entry]
        bills = [line for line in found if "cost:" in line]
        self.assertEqual(len(entries), 2, "a loopback and a remote example")
        self.assertEqual([line.split(":", 1)[0] for line in bills], ["local", "example"], "each example's bill")
        for entry in entries:
            name = entry.split(":", 1)[0]
            for lists in ({"reviewer": [name], "fallback": []}, {"reviewer": [], "fallback": [name]},
                          {"reviewer": [name], "fallback": [name]}):
                for reader in self.readers():
                    with self.subTest(entry=name, lists=lists, reader=reader.__module__):
                        read = reader(self.registry_text(entry, lists, bills)).providers[name]
                        self.assertEqual({"reviewer", "fallback"}, set(read.roles))

    def test_local_models_names_what_a_reader_refuses(self):
        # The same class from the refusal side: each thing the section says a reader refuses, it refuses, so
        # the section's warnings are the readers' own rules and not prose beside them.
        text = section("Local models", DOCS / "configuration.md")
        found = re.findall(r"`([a-z][a-z0-9-]*: \{.*?\})`", text)
        entry = next(entry for entry in found if "url:" in entry and "bill: local" in entry)
        name, bills = entry.split(":", 1)[0], [line for line in found if "cost:" in line]
        lists = {"reviewer": [name], "fallback": []}
        cases = {"vendor": (re.sub(r" vendor: [a-z]+,", "", entry), lists, bills, "has no 'vendor'"),
                 "bill": (entry, lists, [], "'bills' section does not name"),
                 "roles": (entry.replace("roles: [reviewer, fallback]", "roles: [reviewer]"),
                           {"reviewer": [], "fallback": [name]}, bills, "do not declare that role")}
        for word, phrase in (("vendor", "`vendor`"), ("bill", "add that line to the bills section"),
                             ("roles", "`roles` names each list")):
            self.assertIn(phrase, text, word)
        for word, (changed, listed, lines, why) in cases.items():
            self.assertNotEqual(changed, entry if word != "bill" else "", word)
            for reader in self.readers():
                with self.subTest(case=word, reader=reader.__module__), self.assertRaisesRegex(Exception, why):
                    reader(self.registry_text(changed, listed, lines))

    def test_auto_pickup_stop_counts_only_its_own_builds(self):
        # sd:13683: hand-queued builds do not count toward the two blocked in a row.
        self.assertIn("hand-queued builds do not count", section("Load and capacity"))

    def test_auto_pickup_stop_says_what_ends_and_what_skips_the_count(self):
        # sd:14105: `stop_on_blocks` reads the last two picked runs ended since On was written; a cancel and a
        # build refused before it started are no build failure, and a run that reached the lane ends the count.
        text = section("Load and capacity")
        for word in ("the last two of its own build runs", "since it was turned on", "reached the lane",
                     "a cancelled build", "refused before it started", "notes why"):
            self.assertIn(word, text, word)

    def test_every_pickup_write_help_names_carries_its_reason(self):
        # sd:14105: on or off without --reason is refused (sd:12628), so a command Help gives must carry it.
        body = reference()
        writes = [span for span in re.findall(r"`(sd builds pickup [^`]*)`", body) if re.search(r"\bon\b|\boff\b|\bstop\b|\bresume\b", span)]
        self.assertGreaterEqual(len(writes), 7, writes)
        self.assertEqual([span for span in writes if "--reason TEXT" not in span], [])

    def test_the_cap_counts_builders_and_a_lane_step_run_lists_as_landing(self):
        # sd:14105: a run at a lane step holds no builder slot and `sd builds list` shows it as landing (sd:13980).
        from sd_db import build
        text = section("Load and capacity")
        self.assertIn("`landing`, not `running`", text)
        for step in build.LANE_STEPS:
            self.assertIn(step, text, step)

    def test_the_pass_cap_names_restart_review(self):
        # sd:14105: passes a --restart-review set aside still count toward the cap (`ReviewHistory.spent`).
        text = section("What blocks a review, what is advisory")
        self.assertIn("`--restart-review REASON`", text)
        self.assertIn("still count toward the cap", text)

    def test_plugins_says_which_plugin_serves_writing_watches_and_studio(self):
        # sd:14105: the core holds no copy of those pages (sd:11262); the sdw plugin serves Writing and Watches under /sdw.
        # sd:15772: Studio is the Studio plugin's, under /songs, as the Pages list says.
        text = section("Plugins")
        for word in ("Writing and Watches pages come from the sdw plugin", "`/sdw`", "Studio from the Studio plugin", "`/songs`"):
            self.assertIn(word, text, word)
        self.assertEqual([name for name in ("writing", "watches", "studio") if (V2 / f"{name}.html").exists()], [])

    def test_every_command_help_names_takes_its_verbs_and_flags(self):
        # sd:14105: Help named commands the CLI had moved past. Each `sd`, `sd-ship`, `sd-review` line
        # help.md gives parses to its verbs, and each flag it names is one that command's --help lists.
        body, bin_ = reference(), help_screen.HELP.parents[3] / "bin"
        spans = sorted({span for span in re.findall(r"`([^`]+)`", body)
                        if re.match(r"(sd|sd-ship|sd-review)( |$)", span)})
        self.assertGreater(len(spans), 30, spans)
        for span in spans:
            words = span.split()
            verbs = list(itertools.takewhile(lambda word: re.fullmatch(r"[a-z][a-z-]*", word), words[1:]))
            with self.subTest(command=span):
                shown = subprocess.run([sys.executable, str(bin_ / words[0]), *verbs, "--help"], capture_output=True,
                                       text=True, timeout=60, check=False)
                if re.search(r"ships with the (?:skills|hoa) plugin, which is not registered here", shown.stderr):
                    continue  # the plugin's own tests hold its verbs and flags (sd:16812)
                self.assertEqual(shown.returncode, 0, shown.stderr[-300:])
                self.assertEqual([flag for flag in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", span)
                                  if flag not in shown.stdout], [])


class TheSecurity(unittest.TestCase):
    """Help's Security section: the one store, the read order, the target selectors and a worked example."""

    def test_security_names_the_store_the_read_order_and_the_selectors(self):
        text = section("Security", DOCS / "configuration.md")
        for word in ("1Password is the one store", "`VAR=@secret:NAME`", "`st_secret`", "environment variable first",
                     "hidden prompt", "`<SYSTEM>_TARGET`", "`AWS_PROFILE`", "Production is never a default",
                     "`<system>-<target>-<purpose>[-<access>]`", "`credential_process`", "`secrets cache`",
                     "`scan-for-secrets mask --apply`", "`critical`", "rotate-by", "What an agent can still read"):
            self.assertIn(word, text, word)

    def test_security_works_the_purpose_user_example_through(self):
        # The test-dev owner signing in headless: why its own user, where the password lives, how the browser
        # gets it, the mailed code, the saved session and how to add another.
        text = section("Security", DOCS / "configuration.md")
        example = text.split("A worked example", 1)[1].split("Rotation, leaks and scans", 1)[0]
        for word in ("`test-dev` owner", "headless Chromium", "Playwright", "`<system>-test-dev-password`",
                     "never an argument", "6-digit code", "mode 0600", "Delete the file", "To add another"):
            self.assertIn(word, example, word)

    def test_security_names_no_account_address_or_employer(self):
        # The page is generic: ids, addresses and the demo target's name come from the config repository.
        text = section("Security", DOCS / "configuration.md")
        self.assertIsNone(re.search(r"@[a-z0-9-]+\.[a-z]|\b[0-9a-f]{10}\b|-demo\b", text), text)


#: sd:12649: Help's top-level groups, in order, and the sections each holds.
HELP_GROUPS = {
    "Getting started": ["Say this to a session", "Pages", "Item kinds"],
    "Installation": ["Machines", "The repositories", "Plugins"],
    "Configuration": ["Hub and satellites", "Load and capacity"],
    "Architecture": ["How work flows"],
    "Tips and tricks": ["Queue states", "Status of the fixes", "Pauses and exemptions", "Daily use", "Contributions"],
    "Troubleshooting": ["Why an item went back", "What blocks a review, what is advisory", "Recovery",
                        "Limits of the controls"],
    "References": ["Where answers live"],
}

#: sd:15970: the sections Help handed to the documentation site, by page.
MOVED_SECTIONS = {
    "installation": ["Pack design", "Skill paths and intake", "What it writes on a machine",
                     "What it writes in a repository", "Platforms it does not render to", "Installer modes",
                     "Codex invocation metadata", "What it owns, and what it will not touch", "Commands in detail",
                     "Maintaining in detail"],
    "configuration": ["Local models", "Security", "Builder sandbox", "Available controls", "Defaults", "Opt-in",
                      "No-CI mode", "Modes", "Standing authorization", "Overrides"],
    "current-architecture": ["The lane and gates", "Where artifacts live", "The path for a change", "Reviews",
                             "Advisory", "Mutation checks", "Parallel work", "Never in a shared repository",
                             "Authority and review"],
    "tasks": ["Daily workflow in detail", "Contributions"],
}


def slug(title: str) -> str:
    """The anchor kramdown's GFM input and GitHub give a heading."""
    return re.sub(r"[^a-z0-9 _-]", "", title.lower()).replace(" ", "-")


def anchors(page: Path) -> set[str]:
    return {slug(title) for title in re.findall(r"^#{1,3} (.+)$", page.read_text(encoding="utf-8"), re.M)}


#: A file of this repository that the site does not publish is linked here, on the default branch.
REPOSITORY = "https://github.com/platypeeps/sd-workflow/blob/main/"


def published(path: Path) -> bool:
    """Whether the site builds `path`: inside docs/ and under no `exclude` entry of docs/_config.yml."""
    if not path.is_relative_to(DOCS):
        return False
    config = (DOCS / "_config.yml").read_text(encoding="utf-8")
    name = path.relative_to(DOCS).as_posix()
    return not any(name == entry or entry.endswith("/") and name.startswith(entry)
                   for entry in re.findall(r"^  - (.+)$", config.split("\nexclude:\n", 1)[1], re.M))


class TheDocsPages(unittest.TestCase):
    """sd:15970: Help keeps what daily use needs; the reference sections live on the documentation site."""

    def test_each_moved_section_is_on_its_page_and_left_no_stub_in_help(self):
        kept = help_screen.text()
        for name, titles in MOVED_SECTIONS.items():
            text = (DOCS / f"{name}.md").read_text(encoding="utf-8")
            for title in titles:
                with self.subTest(page=name, title=title):
                    self.assertIn(f"\n## {title}\n", text)
                    if title != "Contributions":
                        self.assertNotIn(f"\n## {title}\n", kept)
        self.assertIn("providers", anchors(DOCS / "providers.md"))
        self.assertNotIn("\n## Providers\n", kept)

    def test_no_page_names_the_employer_product(self):
        # The site is public. Built from two parts, so this file does not hold the word either.
        for page in [help_screen.HELP, *MOVED]:
            with self.subTest(page=page.name):
                self.assertNotIn("mez" + "mo", source(page).lower())

    def test_help_links_each_page_that_took_its_text(self):
        text = section("Where answers live")
        for page in MOVED:
            with self.subTest(page=page.name):
                self.assertIn(f"]({help_screen.DOCS_SITE}{page.stem}.html)", text)

    def test_the_moved_pages_hold_nothing_only_the_help_renderer_reads(self):
        for page in MOVED:
            text = page.read_text(encoding="utf-8")
            with self.subTest(page=page.name):
                # A live token, a Liquid tag or a dashboard path reads as itself, or as a 404, on the site.
                self.assertIsNone(re.search(r"\{(live|item|count):|\{\{|\{%|\]\(/", text))

    def test_help_and_each_page_a_reader_gets_stuck_on_link_the_troubleshooting_page(self):
        first = help_screen.text().split("\n## ")[1]
        self.assertIn(f"]({help_screen.DOCS_SITE}troubleshooting.html)", first)
        for page in ("index", "quickstart", "installation", "machines", "unattended-mac", "plugins"):
            with self.subTest(page=page):
                self.assertIn("](troubleshooting.md", (DOCS / f"{page}.md").read_text(encoding="utf-8"))
        self.assertIn("- troubleshooting.md\n", (DOCS / "_config.yml").read_text(encoding="utf-8"))

    def test_the_troubleshooting_index_links_every_entry_and_each_entry_has_its_parts(self):
        index = (DOCS / "troubleshooting.md").read_text(encoding="utf-8")
        entries = [(page.name, entry) for page in sorted(DOCS.glob("troubleshooting*.md"))
                   for entry in re.split(r"^### ", page.read_text(encoding="utf-8"), flags=re.M)[1:]]
        self.assertTrue(entries)
        for page, entry in entries:
            title = entry.split("\n", 1)[0]
            with self.subTest(entry=title):
                self.assertIn(f"]({page if page != 'troubleshooting.md' else ''}#{slug(title)})", index)
                for part in ("**Why.**", "**Fix.**", "**Check.**"):
                    self.assertIn(part, entry)

    def test_each_link_on_a_published_page_opens_a_published_file_and_a_heading(self):
        # GitHub Pages builds docs/ alone: a relative link out of it, or into an excluded path, is a 404.
        for page in filter(published, sorted(DOCS.glob("*.md"))):
            for url, anchor in re.findall(r"\]\(([^)\s#]*)(?:#([^)\s]+))?\)", page.read_text(encoding="utf-8")):
                with self.subTest(page=page.name, link=f"{url}#{anchor}"):
                    if url.startswith(REPOSITORY):
                        found = DOCS.parent / url.removeprefix(REPOSITORY)
                    elif re.match(r"[a-z]+:", url):
                        continue
                    else:
                        found = (page.parent / url).resolve() if url else page
                        self.assertTrue(published(found), f"not published: {url}")
                    self.assertTrue(found.is_file(), url)
                    if anchor:
                        self.assertIn(anchor, anchors(found))


class TheGroups(unittest.TestCase):
    """sd:12649: help.md groups its sections under seven standard headings; every section survives in one."""

    def test_help_md_groups_every_section_under_the_standard_headings_in_order(self):
        text = help_screen.text()
        self.assertEqual([line[2:] for line in text.splitlines() if line.startswith("# ")], list(HELP_GROUPS))
        found = help_screen.sections(text, lambda token, name: {"live": f"{token}:{name}", "value": "x"})
        self.assertEqual([(section.get("group"), section["title"]) for section in found],
                         [(group, title) for group, titles in HELP_GROUPS.items() for title in titles])

    def test_a_group_heading_names_the_group_of_each_section_under_it(self):
        found = help_screen.sections("## Loose\n\nw\n\n# G\n\n## A\n\nx\n\n## B\n\ny\n", lambda token, name: {})
        self.assertEqual([(section.get("group"), section["title"]) for section in found],
                         [(None, "Loose"), ("G", "A"), ("G", "B")])


class TheLinks(unittest.TestCase):
    def test_each_help_md_link_opens_a_registered_page(self):
        # Lane review: a link to /health opened the server's probe, not a page.
        body = help_screen.text()
        links = re.findall(r"(?<!!)\[[^\]]+\]\((/[^)\s]*)\)", body)
        self.assertIn("/tasks", links)
        self.assertEqual([link for link in links if re.split(r"[?#]", link)[0] not in v2.PAGES], [])

    def test_the_workflow_rules_live_on_the_docs_pages_and_each_doc_link_names_a_section(self):
        # sd:13612, sd:15970: WORKFLOW.md's "Full section" links and the README's land on a docs page section,
        # and no link names a retired reference page.
        root = help_screen.HELP.parents[3]
        workflow = (root / "WORKFLOW.md").read_text(encoding="utf-8")
        full = re.findall(r"^Full section: \[[^\]]+\]\(([^)]+)\)", workflow, re.M)
        self.assertGreater(len(full), 10, full)
        for page in ("WORKFLOW.md", "README.md", "docs/advanced.md", "docs/providers.md"):
            text = (root / page).read_text(encoding="utf-8")
            with self.subTest(page=page):
                self.assertEqual(re.findall(r"\]\(\S*(?:workflow|pack)-reference\.md[^)]*\)", text), [])
                # A link into a docs page or Help names a heading that page holds.
                links = re.findall(r"\]\(([^)\s:]*(?:help|docs/[a-z-]+|configuration|providers)\.md)#([^)]+)\)", text)
                self.assertEqual([(target, anchor) for target, anchor in links
                                  if anchor not in anchors((root / page).parent / target)], [])
        self.assertEqual([link for link in full if not link.startswith("docs/")], [])
        self.assertEqual([link for link in full if link.split("#")[1] not in anchors(root / link.split("#")[0])], [])

    def test_a_link_to_a_route_no_page_serves_is_refused(self):
        with self.assertRaisesRegex(ValueError, "no dashboard page"):
            help_screen.sections("## A\n\n[Health](/fleet-health)\n", lambda token, name: {})


DOC = {"phrases": [{"phrase": "triage", "does": "d", "budget": "b", "mode": "acts"}],
       "sections": [{"title": "Load and capacity", "group": "Configuration", "blocks": [{"kind": "p", "parts": [{"text": "words"}]},
                                                             {"kind": "img", "src": "/ui/help/lane-gates.svg",
                                                              "alt": "The lane <b>"}]}],
       "problems": [], "read": "2026-11-26T00:00:00Z"}


class TheScript(unittest.TestCase):
    """help.js under JavaScriptCore against the tasks stand-in, the shell's nav already drawn."""

    def test_help_draws_into_the_page_body_and_keeps_the_nav(self):
        # Lane review: help.js drew into #sections, the id of the shell's nav, so opening Help replaced the nav.
        script = (STAND_IN + (V2 / "static" / "markup.js").read_text(encoding="utf-8") + "\nconst mk = window.markup.html;\n"
                  + SHELL + f"\nANSWER = () => [200, {json.dumps(DOC)}];\n"
                  + "ELS.sections = El('sections'); ELS.sections.html = 'NAV';\n"
                  + (V2 / "static" / "help.js").read_text(encoding="utf-8")
                  + "\n(async () => { try { (DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f()); await flush(); }"
                  + " catch (e) { OUT.error = String(e); } })();\n"
                  + "function run() { OUT.html = Object.fromEntries(Object.entries(ELS).map(([k, e]) => [k, e.html]));"
                  + " return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script], capture_output=True, text=True,
                                timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        self.assertEqual(out["html"]["sections"], "NAV", out)
        drawn = [key for key, value in out["html"].items() if value and "Load and capacity" in value]
        self.assertEqual(len(drawn), 1, drawn)
        self.assertIn(f'id="{drawn[0]}"', (V2 / "help.html").read_text(encoding="utf-8"))
        # sd:12649: a group is the h2 over its sections' h3s.
        self.assertRegex(out["html"][drawn[0]], r"<h2[^>]*>Configuration</h2>.*<h3[^>]*>Load and capacity</h3>")
        # sd:11226: a figure draws as an image with its caption; the caption stays text.
        self.assertIn('<figure class="help-figure"><img src="/ui/help/lane-gates.svg" alt="The lane &lt;b&gt;">'
                      '<figcaption>The lane &lt;b&gt;</figcaption></figure>', out["html"][drawn[0]])


FIGURE = re.compile(r"^!\[([^\]]*)\]\(([^)\s]*)\)$", re.M)


class TheFigures(unittest.TestCase):
    """sd:11226: Help shows its diagrams, each an SVG the dashboard serves, each with a caption."""

    def test_a_figure_line_is_an_img_block(self):
        found = help_screen.sections("## A\n\nWords.\n\n![The lane, step by step](/ui/help/lane-gates.svg)\n",
                                     lambda token, name: {})
        self.assertEqual(found[0]["blocks"][1],
                         {"kind": "img", "src": "/ui/help/lane-gates.svg", "alt": "The lane, step by step"})

    def test_a_figure_off_the_help_folder_or_without_a_caption_is_refused(self):
        for line in ("![x](/ui/other.svg)", "![x](/ui/help/../tokens.svg)", "![x](https://example.test/a.svg)",
                     "![](/ui/help/a.svg)", "![x](/ui/help/a.png)"):
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, "figure"):
                help_screen.sections(f"## A\n\n{line}\n", lambda token, name: {})

    def parses(self, svg: Path):
        body = svg.read_text(encoding="utf-8")
        # An <img> loads the file as XML: one HTML-only attribute without a value blanks the whole figure.
        self.assertEqual(ElementTree.fromstring(body).tag, "{http://www.w3.org/2000/svg}svg")
        self.assertNotIn("<script", body)
        self.assertIsNone(re.search(r"\son[a-z]+=", body))

    def test_each_figure_help_md_shows_is_a_served_svg_that_parses(self):
        figures = FIGURE.findall(help_screen.text())
        self.assertEqual(len(figures), 3, figures)
        for alt, src in figures:
            with self.subTest(src=src):
                self.assertTrue(alt.strip())
                name = src.removeprefix("/ui/")
                self.assertEqual(v2.ASSETS.get(name), "image/svg+xml; charset=utf-8", name)
                self.parses(V2 / "static" / name)

    def test_each_figure_a_moved_page_shows_is_an_svg_in_the_site_that_parses(self):
        figures = [(page, *figure) for page in MOVED for figure in FIGURE.findall(page.read_text(encoding="utf-8"))]
        self.assertEqual([src for _, _, src in figures], ["images/lane-gates.svg"])
        for page, alt, src in figures:
            with self.subTest(src=src):
                self.assertTrue(alt.strip())
                self.parses(page.parent / src)


class TheQueueStates(unittest.TestCase):
    """sd:14105: Help explains each Queue box and each move between them, beside a figure that draws them."""

    #: The Queue boxes, from the page that draws them: a new box fails here until Help explains it.
    BOXES = [name.capitalize() for name in re.findall(r"'([a-z]+)'", (V2 / "static" / "today.js").read_text(
        encoding="utf-8").split("const BOXES = [", 1)[1].split("]", 1)[0])]

    def test_each_box_has_a_state_line_and_the_figure_draws_it(self):
        text = section("Queue states")
        self.assertEqual(len(self.BOXES), 9, self.BOXES)
        self.assertEqual([box for box in self.BOXES if f"\n  - {box}: " not in text], [])
        self.assertIn("](/ui/help/queue-states.svg)", text)
        drawn = (V2 / "static" / "help" / "queue-states.svg").read_text(encoding="utf-8")
        self.assertEqual([box for box in self.BOXES if f'data-node-label="{box}"' not in drawn], [])

    def test_each_move_the_figure_draws_has_a_line(self):
        # The figure's spec names each transition by its two states; Help names the same move in words.
        text = section("Queue states")
        spec = json.loads((V2 / "help-diagrams" / "queue-states.lifecycle.json").read_text(encoding="utf-8"))
        named = {state["id"]: state["label"] for state in spec["states"]}
        moves = text.split("- Each move:\n", 1)[1]
        for move in spec["transitions"]:
            start, end = named[move["from"]], named[move["to"]]
            with self.subTest(move=move["id"]):
                lines = [line for line in moves.splitlines() if start in line.split(":")[0]
                         and (end in line.split(":")[0] or end.lower() in line.split(":")[0])]
                self.assertTrue(lines, f"no move line names {start} and {end}")

    def test_the_box_list_stays_with_the_states(self):
        # The nine label lines (test_v2_queue's FLOW) sit in this section, above the figure.
        text = section("Queue states")
        self.assertLess(text.index("  - `mrg` Merging:"), text.index("![The Queue"))
        self.assertNotIn("`mrg` Merging:", section("Status of the fixes"))


class TheCoverage(ScreenCase):
    """sd:11226: Help names every page in the rail and every item kind; a new one fails here until help.md says it."""

    #: Rail entries a plugin fills (pack sd:11262, sd:11260): help.md names their address in text, as a link to a page
    #: the plugin may not serve on this machine is refused.
    #: A built-in plugin's page says its own address, so a new one changes no line here (sd:16538).
    PLUGIN = {"Writing": "/sdw/writing", "Watches": "/sdw/watches", "Studio": "/songs/studio", "Home": "/home",
              "Research": "/research", "GitHub": "/github", "Skills": "/skills",
              **{section: route for page in sorted(help_screen.ROOT.glob("plugins/*/pages/*.py"))
                 for section, route in re.findall(r'\bsection="([^"]+)",(?:(?!section=)[\s\S])*?\broutes=\((?:"([^"]+)")?', page.read_text(encoding="utf-8"))
                 if route}}

    def test_help_md_names_each_renamed_page_by_its_new_name(self):
        """sd:15772: Issues is Tickets and Intake is Skills; GitHub is a plugin's page, so no link, and Skills (sd:16812) and Tickets (sd:16363) too."""
        body = help_screen.text()
        named = dict(re.findall(r"^- \[([^\]]+)\]\((/[^)\s]*)\)", body, re.M))
        self.assertIn("- Skills, at `/skills` from the skills plugin", body)
        self.assertIn("- Tickets, at `/issues`, built in", body)
        for gone in ("Issues", "Intake", "GitHub", "Contributions", "Tickets", "Skills"):
            self.assertNotIn(gone, named)
            self.assertNotIn(gone, v2.SECTIONS)
        self.assertIn("counted on Metrics, under Settled", body)

    def test_help_md_links_every_rail_page(self):
        body = help_screen.text()
        links = set(re.findall(r"\]\((/[^)\s]*)\)", body))
        self.assertEqual([page for page in GROUPS if page not in self.PLUGIN and v2.SECTIONS.get(page) not in links], [])
        self.assertEqual([page for page, route in self.PLUGIN.items() if page in v2.SECTIONS or f"- {page}, at `{route}`" not in body],
                         [])

    def test_help_md_counts_every_item_kind(self):
        body = help_screen.text()
        self.assertEqual([kind for kind in workflow.schema_kinds(self.connection) if f"{{count:{kind}}}" not in body], [])

    def test_a_count_token_reads_the_open_items_of_its_kind(self):
        for status in ("planning", "ready", "done"):
            create_item(self.connection, kind="task", title=f"A {status} task", status=status)
        with patch.object(help_screen, "HELP", Path(self.tmp.name) / "help.md"), patch.dict(help_screen.LIVE, STUBS):
            help_screen.HELP.write_text("## Kinds\n\n- task: {count:task}; idea: {count:idea}; {count:nothing}\n")
            document = help_screen.document(self.connection, now=NOW)
        self.assertEqual(live(document, "count:task")["value"], "2 open")
        self.assertEqual(live(document, "count:idea")["value"], "0 open")
        self.assertIn("count:nothing did not read: no item kind nothing", document["problems"])


class ThePerPageFiles(ScreenCase):
    """sd:16538: each built-in slice edited the same lines of Help and the docs, so every two of them conflicted."""

    def test_two_branches_that_each_add_a_built_in_merge_and_help_lists_both(self):
        root = Path(self.tmp.name) / "pack"
        paths = {"HELP": root / "help.md", "PAGES": root / "pages", "PARTS": root / "docs" / "_parts"}
        shutil.copytree(help_screen.PAGES, paths["PAGES"])
        shutil.copytree(help_screen.PARTS.parent, root / "docs", ignore=shutil.ignore_patterns("work", "fleet", "design", "images", "dashboard"))
        shutil.copy(help_screen.HELP, paths["HELP"])
        # A commit hook exports its index: the fixture's git must not write it.
        index = Path(self.tmp.name) / "operator-index"
        hook = patch.dict(os.environ, {"GIT_INDEX_FILE": str(index)})
        hook.start()
        self.addCleanup(hook.stop)

        def git(*args):
            done = subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
                                  capture_output=True, text=True, check=False, timeout=60, env=git_env())
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

        git("init", "-q", "-b", "main")
        git("add", ".")
        git("commit", "-q", "-m", "base")
        before = help_screen.text()
        for name in ("Alpha", "Beta"):
            git("checkout", "-q", "-b", name, "main")
            (paths["PAGES"] / f"{name.lower()}.md").write_text(f"# {name}\n\n## In Help (310)\n\n- {name}, at `/{name.lower()}`: é <b>.\n", encoding="utf-8")
            (paths["PARTS"] / f"{name.lower()}.md").write_text(
                f"---\ntitle: {name}\nbuiltin: {name.lower()}\norder: 180\nwhen_off: >-\n  With {name} off, no row.\n---\n{name} has no page.\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-q", "-m", name)
        git("merge", "-q", "--no-edit", "Alpha")
        self.assertFalse(index.exists(), "the fixture wrote the operator's index")
        with patch.multiple(help_screen, **paths):
            after = help_screen.text()
        self.assertIn("\n- Alpha, at `/alpha`: é <b>.\n- Beta, at `/beta`: é <b>.\n\n## Item kinds", after)
        self.assertIn(", Jobs, Alpha and Beta are the ", after)
        self.assertIn(" Alpha has no page. Beta has no page. In Settings, ", after)
        self.assertEqual(len(after.splitlines()), len(before.splitlines()) + 2)

    def test_a_list_with_no_file_is_a_named_problem_not_a_shorter_help(self):
        for name in ("PAGES", "PARTS"):
            with self.subTest(name=name), patch.object(help_screen, name, Path(self.tmp.name) / "gone"), patch.dict(help_screen.LIVE, STUBS):
                problems = help_screen.document(self.connection, now=NOW)["problems"]
                self.assertEqual([one for one in problems if "gone" in one],
                                 [f"help.md did not read: {Path(self.tmp.name) / 'gone'} has no entry for Help"])

    def test_each_help_heading_on_a_page_document_gives_an_entry(self):
        for page in sorted(help_screen.PAGES.glob("*.md")):
            body = page.read_text(encoding="utf-8")
            with self.subTest(page=page.name):
                self.assertEqual(len(help_screen.ENTRY.findall(body)), len(re.findall(r"(?i)^#+ *in help\b", body, re.M)))
        shown = help_screen.text()
        self.assertNotIn("{pages}", shown)
        self.assertNotIn("{parts}", shown)


class TheRail(unittest.TestCase):
    def test_the_rail_links_help(self):
        self.assertIn("Help", GROUPS)
        self.assertEqual(v2.SECTIONS["Help"], "/help")


class TheRegistration(Registers, unittest.TestCase):
    page, section, route, api = "help", "Help", "/help", ("/api/help",)


if __name__ == "__main__":
    unittest.main()
