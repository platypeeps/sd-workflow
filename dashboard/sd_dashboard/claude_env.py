"""The start of every dashboard `claude` line: the token from env.sh (sd:5791); and the one line Chat and File issue run.

The dashboard under launchd has no token, and Claude Code strips it from a session's shell. env.sh holds it as
CUSTOM_CLAUDE_CODE_OAUTH_TOKEN, so a day-to-day claude keeps its own login (sd:5786). `SHELL_ENV` sources env.sh
quietly when it exists, then exports CLAUDE_CODE_OAUTH_TOKEN from that name when it is unset or empty: the mapping the
shell tools get from the repository's lib/. It names no path outside this package, so an installed copy maps it too,
and the token goes in no argv, file or log. A machine without env.sh runs on.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
from pathlib import Path

#: How long `model` waits for a reply.
MODEL_TIMEOUT = 120
#: After a kill, how long the run's pipes are read before they are closed unread.
REAP_TIMEOUT = 5
SHELL_ENV = ('f="$HOME/.config/shell/env.sh"; [ ! -f "$f" ] || . "$f" >/dev/null 2>&1; '
             '[ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || [ -z "${CUSTOM_CLAUDE_CODE_OAUTH_TOKEN:-}" ] || '
             'export CLAUDE_CODE_OAUTH_TOKEN="$CUSTOM_CLAUDE_CODE_OAUTH_TOKEN"; ')


def command(tools: str, *, bound: int | None = None, reads: Path | None = None) -> str:
    """The `sh -c` line of one `claude -p` whose only built-in tools are `tools` (`'""'` for none).

    launchd gives the dashboard 256 open files, and claude aborts below that need (local-cron-jobs raises it too);
    the LaunchAgent's PATH lacks ~/.local/bin, where the native installer puts claude. With `bound`, the run carries
    its own alarm, which survives the exec: it ends after `bound` seconds even when no dashboard is waiting for it.
    `SHELL_ENV` sources ~/.config/shell/env.sh and maps its CUSTOM_ token (sd:5791). `reads` is one folder more that
    the file tools reach under `--restricted`; with write tools in `tools`, they would write there too.
    """
    alarm = f"perl -e 'alarm shift; exec @ARGV' {int(bound)} " if bound else ""
    folder = f"--add-dir {shlex.quote(str(reads))} " if reads else ""
    return (SHELL_ENV + 'ulimit -S -n 65536 2>/dev/null; '
            f'exec {alarm}"${{CLAUDE_BIN:-$(command -v claude || echo "$HOME/.local/bin/claude")}}" -p --model sonnet '
            f'--restricted --strict-mcp-config --tools {tools} {folder}--no-session-persistence')


CLAUDE = command('""')


def model(text: str, line: str | None = None, *, cwd=None) -> str:
    """The reply of one bounded `claude -p` run of `line` (`CLAUDE` by default) in `cwd`; `TimeoutError` or
    `RuntimeError` saying why there is none."""
    child = subprocess.Popen(["sh", "-c", line or CLAUDE], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True, cwd=cwd)
    try:
        out, err = child.communicate(text, timeout=MODEL_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:  # EPERM: macOS for an exiting group, or a sandbox (sd:7900)
            child.kill()
        try:
            child.communicate(timeout=REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            # A descendant that left the group still holds the pipes; the run is dead, so stop reading them.
            child.stdout.close()
            child.stderr.close()
            child.wait()
        raise TimeoutError(f"claude -p gave no answer in {MODEL_TIMEOUT} s") from None
    if child.returncode != 0:
        said = (err.strip() or out.strip() or "no output").splitlines()[-1]
        raise RuntimeError(f"claude -p exited {child.returncode}: {said}")
    return out
