"""What a plugin imports from the pack stays importable (sd:15864).

A plugin's pages and code run in the dashboard and import the pack's own modules. A rename here broke one with no
failing pack test: the plugin repository's tests run in its own gate, against whichever pack is installed. The lists
below are what the plugin repository imports, read from its files; a name that leaves a list leaves a plugin broken,
so a rename adds the new name here and keeps the old one importable until the plugins moved.
`docs/plugins.md` lists the same names.
"""

from __future__ import annotations

import dataclasses
import importlib
import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sd_dashboard

#: What plugin code imports, by module: its pages, their `lib/` and a plugin's own commands.
CODE = {
    "sd_dashboard": ("adversarial", "designs", "documents", "fix_session", "notes_screen", "pack_bin", "pack_call",
                     "pack_library", "pack_module", "realm_sweep", "runner_environment",
                     "setting_rows", "source_intake", "sweep", "v2"),
    "sd_dashboard.adversarial": ("source_reviews",),
    "sd_dashboard.claude_env": ("SHELL_ENV",),
    "sd_dashboard.command_journal": ("UNKNOWN", "Command", "Settle", "holder_item", "key", "moment", "tail"),
    "sd_dashboard.designs": ("SEGMENT", "resolve"),
    "sd_dashboard.documents": ("PUBLISHED", "REPO_ROOT", "config_dir", "pipe_lines", "roots", "within"),
    "sd_dashboard.documents_screen": ("views",),
    "sd_dashboard.management_screen": ("LOG_BYTES", "job_log", "log_tail", "unreadable"),
    "sd_dashboard.notes_screen": ("close_session", "mail_intake", "workspace"),
    "sd_dashboard.operations_screen": ("one_snapshot",),
    # `place_views` reads `briefs`, `reports` and `tasks` by name.
    "sd_dashboard.places": ("area_of", "area_types", "briefs", "checkout", "placer", "realm_of", "realms", "reports", "task_rows",
                            "tasks"),
    "sd_dashboard.publish_drain": ("alive", "iso", "write_json"),
    "sd_dashboard.queue_screen": ("command",),
    "sd_dashboard.realm_sweep": ("ACCOUNT", "DENIED", "EXIT_ERROR", "EXIT_OK", "REAP_SECONDS", "RULE", "WITH_TOKEN",
                                 "account", "alive", "ask", "claude_binary", "held", "write_record"),
    "sd_dashboard.run_actions": ("Step",),
    "sd_dashboard.setting_rows": ("text",),
    "sd_dashboard.source_intake": ("SHA", "STAGE_BYTES", "SUFFIXES", "TITLE_SECONDS", "repo_root",
                                   "research_checkout", "state_dir", "stored_name"),
    "sd_dashboard.sweep": ("DASHBOARD", "judged", "lock_held", "since", "spawn", "state_dir"),
    "sd_dashboard.tasks_screen": ("has_lead", "owed_by", "repo_labels"),
    "sd_dashboard.v2": ("github_routes", "sessions"),
    "sd_dashboard.v2.github_routes": ("read_contributions",),
    "sd_dashboard.v2.pages": ("Action", "Api", "Area", "Page", "Setting", "Upload", "attention", "place_views"),
    "sd_db": ("SdDbError", "channels", "config", "connect", "database", "hub", "operations", "pack", "paths", "projection",
              "reads", "records", "registry", "repos", "runner", "runner_exec", "workflow", "writes", "writing"),
    "sd_db.channels": ("drop_url", "outbound", "record_url"),
    "sd_db.config": ("SecretError", "obsidian_vault", "read_env", "secret", "setting"),
    "sd_db.database": ("default_path", "refuse_hub_only", "transaction"),
    "sd_db.errors": ("SdDbError",),
    "sd_db.hub": ("configured",),
    "sd_db.operations": ("LaunchdBackend", "job_state"),
    "sd_db.pack": ("receipt_path",),
    "sd_db.paths": ("expand",),
    "sd_db.plugin_state": ("drop_plugin_rows", "plugin_rows"),
    "sd_db.progress": ("CANCELLABLE_TASK_KINDS",),
    "sd_db.projection": ("ProjectionRefusal", "designated_rows", "mark_writing", "plan", "record_row", "request_for"),
    "sd_db.reads": ("skill_use_days",),
    "sd_db.records": ("MissingItem", "edit_row", "get_row", "list_rows", "rules_for"),
    "sd_db.registry": ("read",),
    "sd_db.repos": ("RepoRefusal", "registered", "repo_channels", "row_for", "set_declaration"),
    "sd_db.runner": ("OWNING", "enqueue", "queue_state"),
    "sd_db.runner_exec": ("open_output",),
    "sd_db.sources.frontmatter": ("split",),
    "sd_db.sources.vault": ("SOURCE",),
    "sd_db.untrusted": ("RULE", "wrap"),
    "sd_db.workflow": ("AREAS", "MissingItem", "SWEEP_WAIT_QUESTION", "StaleItem", "WorkflowError", "add_item_note",
                       "capture_task", "item_area", "item_state"),
    "sd_db.writes": ("SETTING_VALUE_LENGTH", "SettingStale", "add_note", "create_item", "now", "read_settings", "record_state",
                     "resolve_note", "set_item_fields", "set_note_body", "set_setting", "set_view", "unresolved_state"),
    "sd_db.writing": ("mirror_texts", "piece_out", "piece_parked"),
    # The pack's command modules, which a plugin's own command imports beside `bin/`.
    "sd_fleet": ("agents_placeholder", "owner_slug", "replace_whole"),
    "sd_handoff_rows": ("RowsRefusal", "connect", "library"),
    "sd_lib": ("BIN_ROOT", "GIT_TIMEOUT_SECONDS", "GroupTimeout", "git_output", "import_sd_db",
               "imports_agents", "main_worktree_root", "outside_text", "parse_frontmatter", "parse_in_directory", "registered_base",
               "repo_root", "repo_row", "run_group", "without_fsmonitor"),
    "sd_notes": ("ITEM_HELP", "item_id"),
    "sd_work": ("WorkRefusal",),
    "sd_workflow_files": ("yaml_uncommented",),
}

#: What the plugin repository's tests import or patch beside those: the pack's names, then its test helpers, which
#: those tests import from `dashboard/tests/` by name. A name with an underscore here is one a test patches, or one the
#: writing plugin's Run actions call until it has a public name (sd:16366): `_launch` and `_title`.
TESTS = {
    "sd_dashboard": ("PACK_MODULES", "PLUGIN_MODULE", "command_journal", "places", "server", "settings_screen", "v2"),
    "sd_dashboard.command_journal": ("COMMANDS", "HOLDER", "command", "settle", "watch"),
    "sd_dashboard.documents": ("CONFIG",),
    "sd_dashboard.fix_session": ("_launch",),
    "sd_dashboard.server": ("CSP", "Dashboard"),
    "sd_dashboard.settings_screen": ("request_row", "rows"),
    "sd_dashboard.source_intake": ("_bulk_root", "_title", "stage"),
    "sd_dashboard.sweep": ("_now",),
    "sd_dashboard.v2": ("ASSETS", "CORE", "PLUGIN_ASSETS", "SECTIONS", "TYPES", "action", "api", "extend", "plugins",
                        "registry", "sections"),
    "sd_dashboard.v2.pages": ("PAGES", "Read"),
    "sd_dashboard.v2.plugins": ("SKIPPED", "install", "load", "menu"),
    "sd_db": ("initialise", "reads", "routine_briefs", "untrusted", "upsert_repo"),
    "sd_db.channels": ("ChannelRefusal", "UrlRefusal"),
    "sd_db.config": ("system_checkout",),
    "sd_db.database": ("local_path",),
    "sd_db.migrate": ("initialise",),
    "sd_db.projection": ("_store",),
    "sd_db.reads": ("item_notes",),
    "sd_db.remote": ("RemoteError",),
    "sd_db.repos": ("DECLARATION_KINDS", "declarations", "set_channels"),
    "sd_db.routine_briefs": ("add",),
    "sd_db.runner_exec": ("read_execution",),
    "sd_db.testing": ("patience",),
    "sd_db.testing.family": ("FAMILIES", "patch_family", "patch_family_multiple"),
    "sd_db.untrusted": ("contained",),
    "sd_db.writes": ("create_item", "item_by_external", "park", "record_state", "transition", "upsert_repo",
                     "upsert_shadow", "views"),
    "sd_db.writing": ("import_piece",),
    "sd_review_lenses": ("REVIEW_LENSES",),
    "support": ("NOW", "ScreenCase", "before_5648", "bound_from"),
    "test_v2_commands": ("WORDS",),
    "test_v2_notes": ("FakeWorkspace",),
    "test_v2_read": ("READ_SHELL",),
    "test_v2_registry": ("api_paths",),
    "test_v2_tasks": ("MARKUP_JS", "SHELL", "STAND_IN"),
    "test_v2_today": ("OSASCRIPT", "Refused"),
    "test_workflow_actions": ("BrowserSession",),
}

DOC = Path(__file__).resolve().parents[2] / "docs" / "plugins.md"


def module(name: str):
    """The module a plugin imports as `name`: a command module is the pack's, found as the dashboard finds it."""
    if name.startswith("sd_") and name.split(".")[0] not in ("sd_dashboard", "sd_db"):
        sd_dashboard.pack_module("sd_lib")  # puts the pack's `bin/` and `lib/sd_pack/` last on the path
    return importlib.import_module(name)


def missing(names: dict) -> list[str]:
    """Each `module.name` of `names` that does not import: an attribute, or a module of that package."""
    gone = []
    for where, wanted in names.items():
        found = module(where)
        for name in wanted:
            if hasattr(found, name):
                continue
            try:
                importlib.import_module(f"{where}.{name}")
            except ImportError:
                gone.append(f"{where}.{name}")
    return gone


class TheSurface(unittest.TestCase):
    def test_every_name_plugin_code_imports_is_there(self):
        self.assertEqual(missing(CODE), [], "a plugin imports each of these: keep the name, or keep it as an "
                                             "alias; a removed one raises INTERFACE_OLDEST")

    def test_every_name_the_plugin_tests_import_is_there(self):
        self.assertEqual(missing(TESTS), [], "the plugin repository's tests import or patch each of these")

    def test_no_name_plugin_code_imports_starts_with_an_underscore(self):
        private = [f"{where}.{name}" for where, wanted in CODE.items() for name in wanted if name.startswith("_")]
        self.assertEqual(private, [], "give it a public name")

    def test_a_patch_of_the_staging_name_moves_what_the_pack_stages(self):
        """The plugin tests patch `source_intake.state_dir` and stage a file through the pack's `stage`. The pack's own
        code follows the patch; else such a test stages in the real state folder."""
        from sd_dashboard import source_intake

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(Path(tmp) / "real")}), \
                mock.patch.object(source_intake, "state_dir", lambda: Path(tmp) / "patched"):
            status, staged = source_intake.stage("a.md", "4", io.BytesIO(b"text"))
            self.assertEqual(status, 200, staged)
            self.assertEqual(sorted(str(path.relative_to(tmp)) for path in Path(tmp).rglob("*") if path.is_file()),
                             [f"patched/staged/{staged['sha256']}"])

    def test_the_guide_names_each_field_a_page_takes(self):
        """sd:16126: a plugin's `PAGE` passes these by name, so a renamed field breaks it as a renamed import does."""
        from sd_dashboard.v2.pages import Page

        text = DOC.read_text(encoding="utf-8")
        fields = [field.name for field in dataclasses.fields(Page)]
        self.assertIn("events", fields)
        self.assertEqual([name for name in fields if f"`{name}`" not in text], [])

    def test_the_guide_lists_every_name_plugin_code_imports(self):
        """`docs/plugins.md` lists what a plugin may import: one table row for each module of `CODE`, with its names."""
        rows = dict(re.findall(r"^\| `([\w.]+)` \| (.*) \|$", DOC.read_text(encoding="utf-8"), re.MULTILINE))
        for where, wanted in CODE.items():
            with self.subTest(module=where):
                self.assertEqual(sorted(re.findall(r"`(\w+)`", rows.get(where, ""))), sorted(wanted))


if __name__ == "__main__":
    unittest.main()
