"""What a headless `claude -p` run started from the dashboard shares, whoever starts it.

The Work and Personal sweeps this module ran live in the mail plugin (`sd_mail_realm_sweep`, sd:13652). It keeps its
name because `research_experiments`, `research_slides`, `sd_research_publish_queue` and the hoa, research and mail plugins import
these parts by it:

- `ask`, the bounded run and the judging of its reply; `claude_binary`, `write_record` and `alive`, around it;
- `DENIED` and `RULE`, what a run may not call and the outside-text rule;
- `held` and `account`, a realm's Google account, and `SETTINGS`, the sweep rows Settings edits (sd:5109).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

try:
    from sd_db.untrusted import RULE as RULE
except ModuleNotFoundError:  # a runner started by hand: the pack's lib/ is not on the path yet
    from . import pack_library

    sys.path.insert(0, str(pack_library()))
    from sd_db.untrusted import RULE as RULE

from .claude_env import SHELL_ENV

EXIT_OK, EXIT_ERROR = 0, 1
#: How long a stopped run's pipes are read once it is killed: a grandchild a refused group kill left can hold
#: them open (sd:7910).
REAP_SECONDS = 5
#: The sweep settings (sd:5109) and what each holds, as Settings lists them. The mail plugin
#: reads them; they stay here because their rows are the core's and Settings edits them with no plugin registered.
SETTINGS = {
    "sweep.personal.mail_query": "The Personal sweep's Gmail search. Leave out the HOA aliases (-to:, -from:): the HOA sweep reads them, and the sent-mail read keeps those exclusions.",
    "sweep.personal.drive_exclude": "Shared Drives the Personal sweep skips, comma-separated: the HOA Drives.",
    "sweep.work.mail_query": "The Work sweep's Gmail search. The sent-mail read keeps the terms it leaves out (-term).",
    "sweep.work.drive_exclude": "Shared Drives the Work sweep skips, comma-separated.",
    "sweep.work.notion_scope": "The Notion teamspaces or pages the Work sweep searches. Unset skips Notion.",
    "sweep.work.jira_scope": "The Jira projects the Work sweep searches, as JQL such as project in (ABC). Unset skips Jira.",
    "sweep.work.github_scope": "The GitHub owners the Work sweep searches, as qualifiers such as org:example. Unset skips GitHub.",
    "sweep.work.followups_repo": "The registered repo the Work sweep files its follow-up tasks under.",
}
ACCOUNT = "google.accounts.{realm}.email"
#: Denied by name as well: dontAsk refuses what is not allowed, and a deny wins over an allow a settings file adds.
DENIED = (
    "Edit", "NotebookEdit", "WebFetch", "WebSearch", "Agent", "Skill",
    *(f"mcp__workspace-mcp__{n}" for n in (
        "send_gmail_message", "modify_gmail_message_labels", "batch_modify_gmail_message_labels", "manage_gmail_filter",
        "manage_gmail_label", "create_drive_file", "update_drive_file", "copy_drive_file", "create_drive_folder",
        "manage_drive_access", "set_drive_file_permissions", "create_doc", "modify_doc_text", "batch_update_doc")),
    *(f"mcp__notion__notion-{n}" for n in (
        "create-pages", "update-page", "move-pages", "duplicate-page", "create-database", "update-database",
        "create-comment")),
    *(f"mcp__jira__jira_{n}" for n in (
        "create_issue", "update_issue", "transition_issue", "add_comment", "add_attachment", "delete_attachment",
        "create_subtask", "create_issue_link")),
    *(f"mcp__github__{n}" for n in (
        "add_issue_comment", "add_comment_to_pending_review", "pull_request_review_write", "create_pull_request",
        "update_pull_request", "merge_pull_request", "issue_write", "request_copilot_review", "create_or_update_file",
        "push_files")),
)
#: What the model's `sd` reads (`sd_work.NOTE_KINDS_ENV`): it writes action notes alone, so no decision and no
#: `--answers` (the word `answer`), which closes a wait (sd:13023). The runner's own `sd` calls do not carry it.
RUN_LIMITS = {"SD_HANDOFF_RESTORE": "0", "SD_NOTE_KINDS": "action"}
RUN_ENV_DEFAULTS = {"MCP_CONNECT_TIMEOUT_MS": "60000", "MCP_TOOL_TIMEOUT": "600000"}
# The dashboard server under launchd has no token. env.sh holds it as CUSTOM_CLAUDE_CODE_OAUTH_TOKEN, so SHELL_ENV
# (claude_env) sources env.sh and maps it (sd:5791). A machine without the file runs on.
WITH_TOKEN = SHELL_ENV + 'exec "$@"'
RESULT_OK = re.compile(r"^RESULT: ok\s*$")


def accounts_path() -> Path:
    """The pack's machine config, by its rule (`sd_lib.machine_config_path`)."""
    home = os.environ.get("XDG_CONFIG_HOME") or Path(os.environ.get("HOME") or Path.home()) / ".config"
    return Path(home) / "sd-ai-command-pack" / "config.json"


def held(realm: str) -> tuple[dict, str]:
    """The realm's account row: `({key: value}, "")`, or `({}, why not)`.

    A key with no row is absent, a cleared one `None` (`sd_db.writes.read_settings`). A failed open or read is named:
    it is unknown, never "unset".
    """
    try:
        from sd_db import connect, writes

        with contextlib.closing(connect(write=False)) as connection:
            return writes.read_settings(connection, [ACCOUNT.format(realm=realm)]), ""
    except Exception as error:  # noqa: BLE001 - any open or read failure is named, as sd_lib.fleet_connection does
        return {}, f"the {realm} Google account did not read from the workflow database: {type(error).__name__}: {error}"


def account(realm: str, rows: dict) -> tuple[str, str]:
    """`(address, "")`, or `("", why not)`: the `google.accounts.<realm>.email` row, else that key in config.json."""
    key = ACCOUNT.format(realm=realm)
    if key in rows:
        found, where = rows[key], f"the workflow database's {key} setting"
        if found is None:
            return "", f"{where} is unset"
    else:
        path = accounts_path()
        where = str(path)
        try:
            found = json.loads(path.read_text(encoding="utf-8"))["google"]["accounts"][realm]["email"]
        except FileNotFoundError:
            return "", f"no {key} setting, and {path} is missing"
        except (OSError, ValueError, KeyError, TypeError) as error:
            return "", f"no {key} setting, and {path} holds none ({error.__class__.__name__})"
    if not isinstance(found, str) or "@" not in found:
        return "", f"{where}: {key} is not an address"
    return found, ""


def claude_binary() -> str:
    """CLAUDE_BIN, then `claude` on PATH, then ~/.local/bin/claude, as local-cron-jobs does."""
    return os.environ.get("CLAUDE_BIN") or shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")


def ask(argv: list[str], cwd: Path, timeout: int, out, keep: tuple[int, ...] = (),
        plugin: str | None = None) -> tuple[int, str, list[str]]:
    """Run claude headless, its reply to `out`, and judge the reply's last line: `RESULT: ok` is 0, anything else 1,
    so a malformed failure after an earlier ok fails the run.

    The third value is always empty: the research plugin unpacks three. The mail plugin's own copy reads sources there.

    `claude -p` exits 0 whatever the prompt concluded. The run gets its own process group, so a timeout stops its MCP
    children too. SD_HANDOFF_RESTORE=0: an unattended run must not consume a handoff written for a person's session.
    `keep` are descriptors the run inherits, such as the lock its caller holds.

    `plugin` is the prefix of the plugin whose run it is (sd:15847). At or over its budget, or when the budget does not
    read, no run starts. A run that starts leaves one cost row; one killed or with no cost in its reply leaves its
    dollars unknown.
    """
    if plugin is not None:
        if refused := _refused(plugin):
            return EXIT_ERROR, refused, []
        argv = [argv[0], "--output-format", "json", *argv[1:]]
    env = {**RUN_ENV_DEFAULTS, **os.environ, **RUN_LIMITS}
    try:
        proc = subprocess.Popen(["sh", "-c", WITH_TOKEN, "claude-run", *argv], cwd=cwd, env=env, text=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, pass_fds=keep)
    except OSError as error:
        return EXIT_ERROR, f"cannot start {argv[0]}: {error}", []
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:  # EPERM: macOS for an exiting group, or a sandbox (sd:7900)
            proc.kill()
        try:
            proc.communicate(timeout=REAP_SECONDS)
        except subprocess.TimeoutExpired:
            # A grandchild the group kill missed holds the pipes; the run is dead, so stop reading them.
            proc.stdout.close()
            proc.stderr.close()
            proc.wait()
        if plugin is not None:
            _charge(plugin, {}, out)
        return EXIT_ERROR, f"the run passed {timeout}s and was stopped", []
    if plugin is not None and proc.returncode not in (126, 127):  # those are the shell's: claude did not start
        final = _result(stdout)
        _charge(plugin, final, out)
        if isinstance(final.get("result"), str):
            stdout = final["result"]
    print(stdout.rstrip(), file=out)
    if proc.returncode != 0:
        tail = (stderr or stdout).strip().splitlines()[-1:] or [""]
        return EXIT_ERROR, f"claude exited {proc.returncode}: {tail[0][:200]}", []
    last = (stdout.strip().splitlines() or [""])[-1]
    return (EXIT_OK, last, []) if RESULT_OK.match(last) else (
        EXIT_ERROR, last if last.startswith("RESULT: ") else f"the reply's last line is no RESULT: line: {last[:200]!r}", [])


def _refused(plugin: str) -> str:
    """Why `plugin` may start no run now, "" when it may; a budget that does not read is unknown, so it refuses."""
    try:
        from sd_db import connect

        from . import plugin_budget

        with contextlib.closing(connect(write=False)) as connection:
            return plugin_budget.refusal(connection, plugin)
    except Exception as error:  # noqa: BLE001 - any failure to read is named, as `held` does
        return f"the {plugin} plugin's budget did not read, so no run started: {type(error).__name__}: {error}"


def _result(stdout: str) -> dict:
    """The result object `--output-format json` prints, or the list's `result` entry where `verbose` is on; {} for a
    reply that holds neither."""
    try:
        said = json.loads(stdout)
    except (ValueError, RecursionError):
        return {}
    return next((entry for entry in (said if isinstance(said, list) else [said])
                 if isinstance(entry, dict) and entry.get("type") == "result"), {})


def _charge(plugin: str, final: dict, out) -> None:
    """The run's one cost row. A failed write is not tried again and does not change the verdict: `out` says it."""
    try:
        from sd_db import build_run, connect

        with contextlib.closing(connect()) as connection:
            build_run.record_claude(connection, final, plugin=plugin)
    except Exception as error:  # noqa: BLE001 - the run is done: its verdict outranks its cost row
        print(f"the {plugin} run's cost, {final.get('total_cost_usd', 'unknown')} dollars, was not recorded: "
              f"{type(error).__name__}: {error}", file=out)


def write_record(path: Path, record: dict) -> None:
    """Replace the record whole, so a reader never sees half of one."""
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(partial, path)


def alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


if __name__ == "__main__":  # the command this module was: refuse, so an old caller does not read success
    sys.exit("the Work and Personal sweeps moved to the mail plugin: run its lib/sd_mail_realm_sweep.py, "
             "or Run sweep on Tasks")
