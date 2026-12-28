"""Where this machine's private config lives.

The installed twin of the checkout's `lib/system_tools_config.py`: an
installed package cannot import `lib/`, so it carries the same resolution
rule here. Private, per-machine values live in

    ${SYSTEM_TOOLS_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/system}/<tool>/

one subfolder per tool, named after the folder minus `local-`
(`repo-sync`, `cron-jobs`). The repository keeps only the `.example` files.

The dashboard reads its config here since it moved into the pack (sd:5987),
so `shared`, `label_prefix`, `obsidian_vault` and `setting` are here as the
checkout's twin has them, and `system_checkout` names that checkout.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def root(environ: dict[str, str] | None = None) -> Path:
    """The config root. It may not exist."""
    env = os.environ if environ is None else environ
    named = env.get("SYSTEM_TOOLS_CONFIG")
    if named:
        return Path(os.path.expanduser(named))
    base = env.get("XDG_CONFIG_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".config")
    return Path(os.path.expanduser(base)) / "system"


def system_checkout(environ: dict[str, str] | None = None) -> Path:
    """The system checkout, which holds the machine tools (`local-cron-jobs`
    and the rest): `$SYSTEM_TOOLS_ROOT`, else `~/repos/system`, as
    `operations.Cron` reads it. It may not exist."""
    env = os.environ if environ is None else environ
    named = env.get("SYSTEM_TOOLS_ROOT") or os.path.join(env.get("HOME") or os.path.expanduser("~"), "repos/system")
    return Path(os.path.expanduser(named))


def cron_logs_dir(cron_root: Path) -> Path:
    """The folder `cron-jobs.sh` writes each job's log, stamp and run record in:
    under HOME, never XDG_STATE_HOME (system sd:13544). `<cron_root>/logs` is
    read only while that folder does not exist, on a machine not yet moved."""
    # shortcut: a job whose run held its files in the checkout at the move (system sd:14065) reads as not logged
    # until its next run moves them; resolve per job, as `job_files_dir` does, if that wait ever lasts.
    moved = Path.home() / ".local/state/system/cron-jobs/logs"
    return moved if moved.is_dir() else cron_root / "logs"


def shared(name: str, environ: dict[str, str] | None = None) -> str:
    """A name every tool shares, kept once in <config>/shared.env (sd:3990).

    `st_shared` in config.sh. A variable that is set wins, an empty one too;
    else the file; else `""`. A tool's own .env still overrides the file where
    `st_source_env` loads it into the environment.
    """
    env = os.environ if environ is None else environ
    if name in env:
        return env[name]
    return read_env_file(root(environ) / "shared.env", env).get(name, "")


def label_prefix(environ: dict[str, str] | None = None) -> str:
    """The launchd label prefix of every job and agent; `st_label_prefix` in config.sh."""
    return shared("SYSTEM_TOOLS_LABEL_PREFIX", environ) or "local.system-tools"


def obsidian_vault(environ: dict[str, str] | None = None) -> Path:
    """The Obsidian vault of every tool that reads one; `st_obsidian_vault` in config.sh."""
    env = os.environ if environ is None else environ
    home = env.get("HOME") or os.path.expanduser("~")
    named = shared("OBSIDIAN_VAULT", environ) or "~/Documents/Obsidian Vault"
    return Path(home + named[1:] if named == "~" or named.startswith("~/") else named)


def config_dir(tool: str, environ: dict[str, str] | None = None) -> Path:
    """The tool's config directory. It may not exist."""
    return root(environ) / tool


def missing(what: str, tool: str, file: str, folder: str | None = None,
            environ: dict[str, str] | None = None) -> str:
    """The standard remedy for a missing value or file, as one message."""
    folder = folder or f"local-{tool}"
    return (f"{what} is not set. Export it, or copy {folder}/{file}.example to "
            f"{config_dir(tool, environ) / file} and fill it in.")


_HOME = re.compile(r"\$\{HOME\}|\$HOME(?![A-Za-z0-9_])")


def read_env(tool: str, environ: dict[str, str] | None = None,
             sourced: bool = True) -> dict[str, str]:
    """`KEY=value` lines from <config>/<tool>/.env; `{}` when it is absent.

    Blank lines, comments and an `export ` prefix are allowed; a value is
    read as `.` reads one word (`_shell_word`), so an inline `# comment`
    ends it. `$HOME`, `${HOME}` and a leading `~/` expand
    as they do when `st_source_env` sources the file, except inside single
    quotes; no other variable expands (sd:1868). `sourced=False` is for a
    file no shell sources: see `read_env_file`.
    A `VAR=@secret:<name>` value resolves through `secret` (sd:11398).
    On a machine with no secret reader (`NoSecretReader`: no system checkout,
    or one that predates system sd:11312) the value stays as written, as it
    read before that reader existed: such a machine has no store to resolve
    from, and raising broke every reader of the file. A reader that is there
    and fails raises `SecretError` when that key is read, so the file's other keys still read.
    """
    env = os.environ if environ is None else environ
    values = EnvValues(read_env_file(config_dir(tool, environ) / ".env", env, sourced))
    for key, value in list(dict.items(values)):
        if not value.startswith(SECRET_REF):
            continue
        # An exported value wins, an empty one too, as in st_source_env;
        # its reference is never read.
        if key in env:
            dict.__setitem__(values, key, env[key])
        else:
            values.pending[key] = env
    return values


class EnvValues(dict):
    """A `read_env` result: a `@secret` key resolves when read, so a locked or stalled store
    delays or fails only that key's reader, never the file's other keys (bundle 2573 review)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.pending: dict[str, Mapping[str, str]] = {}
        self.failed: dict[str, SecretError] = {}

    def __getitem__(self, key: str) -> str:
        return self.within(key, SECRET_SECONDS)

    def within(self, key: str, timeout: float) -> str:
        """`self[key]`, a pending `@secret` looked up within `timeout` s (sd:11642)."""
        if key in self.pending:
            env, value = self.pending.pop(key), super().__getitem__(key)
            try:
                super().__setitem__(key, secret(value[len(SECRET_REF):], key, env, timeout))
            except NoSecretReader:
                pass  # no reader on this machine: the value as written, as before sd:11398
            except SecretError as error:  # kept, so a second read does not wait on the store again
                self.failed[key] = error
        if key in self.failed:
            raise self.failed[key]
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self else default

    def items(self) -> Any:
        return [(key, self[key]) for key in self]

    def values(self) -> Any:
        return [self[key] for key in self]

    def __eq__(self, other: object) -> bool:
        return dict(self.items()) == other

    __hash__ = None


SECRET_REF = "@secret:"


class SecretError(ValueError):
    """A `@secret:<name>` reference that did not resolve; names no value.

    A `ValueError`, as `EnvFileError` is, so a caller that catches a bad
    .env catches this too; the system twin raises a `RuntimeError`."""


class NoSecretReader(SecretError):
    """This machine has no `st_secret`: no system checkout, or one older than system sd:11312."""


#: How long one `st_secret` lookup may take; dashboard.sh keeps the same bound.
SECRET_SECONDS = 10.0


def secret(name: str, var: str = "", environ: Mapping[str, str] | None = None,
           timeout: float = SECRET_SECONDS) -> str:
    """The secret `name`, read by `st_secret` in the system checkout's
    lib/config.sh, the one reader (system sd:11312), as the twin
    `lib/system_tools_config.secret` reads it. Raises `SecretError` with
    that reader's text: the variable, the item it looked in and both remedies;
    `NoSecretReader`, a `SecretError`, when the machine has no such reader.
    The lookup runs in its own process group, killed whole at `timeout`:
    `op` holds the output pipe, so killing the shell alone hangs (sd:11642)."""
    env = dict(os.environ if environ is None else environ)
    script = system_checkout(env) / "lib/config.sh"

    def unread(why: str, kind: type[SecretError] = SecretError) -> SecretError:
        # The reader's two remedies, for every way it did not run: no file, no function, a failed source.
        export = f"  Export {var}, or " if var else "  "
        return kind(f"{var or 'st_secret'}: secret {name} did not resolve: {why}.\n{export}"
                           "set SYSTEM_TOOLS_ROOT to a system checkout with system sd:11312.")

    if not script.is_file():
        raise unread(f"no {script} holds st_secret, the reader", NoSecretReader)
    # 90 and 91 are this wrapper's own: st_secret answers 0, 1 or 2.
    probe = '. "$1" || exit 90; command -v st_secret >/dev/null 2>&1 || exit 91; st_secret "$2" "$3"'
    try:
        child = subprocess.Popen(["/bin/sh", "-c", probe, "sh", str(script), name, var],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, start_new_session=True)
    except OSError as error:
        raise unread(f"st_secret did not start ({error.__class__.__name__})") from None
    with child:
        try:
            out, err = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:  # a group member changed its uid: kill the shell at least
                child.kill()
            try:  # a grandchild that survived holds the pipe: never wait on it unbounded
                child.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            raise unread(f"st_secret gave no answer within {timeout:g} s") from None
    if child.returncode == 91:
        raise unread(f"{script} defines no st_secret: that checkout predates system sd:11312", NoSecretReader)
    if child.returncode == 90 or (child.returncode and not err.strip()):
        raise unread(f"{script} did not run (exit {child.returncode})")
    if child.returncode:
        raise SecretError(err.strip())
    return out


def read_env_file(path: Path, env: Mapping[str, str], sourced: bool = True) -> dict[str, str]:
    """`read_env`'s parser for any env file; `{}` when it is absent.
    `env` supplies the HOME the file's `$HOME` and `~/` expand to.

    Raises `EnvFileError` for a line it will not guess at (sd:10423):
    an unquoted `<`, `>`, `|` or `&` on a line that assigns, a quote
    left open, a statement `.` continues on the next line (a trailing
    `\\` or `&&`), and a build `.` may skip: after `&&` that
    follows a command or a command substitution, or, in a file a
    shell sources, one of several unquoted words, which `.` sets for
    the second word alone. In a file a Python tool alone reads
    (`sourced=False`) any value whose shell reading differs from the
    one read before sd:10423 refuses, since that was its only reading."""
    home = env.get("HOME") or os.path.expanduser("~")
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    lines = path.read_text(encoding="utf-8").splitlines()
    for number, line in enumerate(lines, 1):
        may_skip = False  # the statement follows `&&` after one that may fail
        while line := line.strip():  # one pass per `;` or `&&` statement
            if line.startswith("#"):
                break
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            key, sep, raw = line.partition("=")
            key = key.strip()
            assigns = bool(sep) and key.isidentifier()
            # Only a name sh assigns at a statement's start is named.
            name = key if assigns and _NAME.fullmatch(key) else ""
            text = raw if assigns else line
            try:
                value, line, several, op = _shell_word(text, home)
            except _Operator as e:
                if not sep:
                    break  # the rest of the line assigns nothing
                raise _refused(path, number, name, _OPERATOR % str(e)) from None
            except _Joined:
                raise _refused(path, number, name, _JOINED) from None
            if value is None:
                # The next lines would be read from inside the quote.
                raise _refused(path, number, name, _UNCLOSED)
            if op == "&&" and (not line.strip() or line.lstrip().startswith("#")):
                # `.` reads the next line as this `&&`'s right side.
                raise _refused(path, number, name, _JOINED)
            if assigns and may_skip:
                raise _refused(path, number, name, _SKIPPED)
            if assigns and several and sourced:
                # `.` runs the second word with the value set for it alone.
                raise _refused(path, number, name, _SKIPPED)
            consumed = text[:len(text) - len(line)]
            may_skip = op == "&&" and (
                may_skip or not assigns or "$(" in consumed or "`" in consumed)
            if not assigns:
                continue
            if not sourced and value != _legacy_value(raw, home):
                raise _refused(path, number, name, _TWO_WAYS)
            values[key] = value
    return values


class EnvFileError(ValueError):
    """An env file line `.` would read past what this parser models."""


class _Operator(Exception):
    pass


class _Joined(Exception):
    """An unquoted trailing backslash: `.` joins the next line."""


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_OPERATOR = ("an unquoted %r (redirection, pipe, || or background job) "
             "is not read; quote it or drop it")
_UNCLOSED = "an unclosed quote is not read; close it on this line"
_JOINED = ("a statement continued on the next line is not read; "
           "put it on one line")
_SKIPPED = ("a build `.` may skip (after a failing && or before a "
            "command word) is not read; give it a line of its own, quoted")
_TWO_WAYS = ("an unquoted or partly quoted value reads two ways (a comment, "
             "operator, quote or backslash in it); quote the whole value")


def _refused(path: Path, number: int, name: str, reason: str) -> EnvFileError:
    # Names no value and no text but a variable name sh assigns: an env
    # file may hold a secret.
    return EnvFileError(f"{path}:{number}: {name + ': ' if name else ''}{reason}")


def _legacy_value(text: str, home: str) -> str:
    """The value read_env read before sd:10423: the rest of the line,
    stripped, one pair of matching outer quotes dropped, `$HOME` and a
    leading `~/` expanded outside single quotes."""
    value = text.strip()
    quote = value[0] if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"" else ""
    if quote:
        value = value[1:-1]
    if quote != "'":
        value = _HOME.sub(lambda _: home, value)
        if not quote and (value == "~" or value.startswith("~/")):
            value = home + value[1:]
    return value


_BLANK = " \t"
#: Unquoted operators that end a value; the next statement is read too.
_ENDS = (";", "&&")
#: Unquoted characters read_env_file refuses rather than model: a
#: redirection, a pipe, a skipped `||` branch or a background job.
_REFUSED = "<>|&"


def _operator(text: str, i: int) -> str:
    """The operator at `i`; raises `_Operator` for a refused one."""
    op = next((op for op in _ENDS if text.startswith(op, i)), "")
    if not op and text[i:i + 1] and text[i] in _REFUSED:
        raise _Operator(text[i:i + 2] if text.startswith("||", i) else text[i])
    return op


def _shell_word(text: str, home: str) -> tuple[str | None, str, bool, str]:
    """The value `.` assigns from `text`, the part after `=`, the text
    of the line's next statement, `""` when none (sd:10423), and
    whether an unquoted inner blank made it several words, and the
    operator that ended it (`;`, `&&` or `""`). A trailing unquoted
    backslash raises `_Joined`.

    An unquoted `;` or `&&` ends the value, and so does an unquoted blank
    before one of them, `# comment` or the line end; an unquoted `<`,
    `>`, `|` or `&` raises `_Operator` (refused, not modelled). Any other
    unquoted blank stays, and leading blanks drop, as read_env did
    before: `.` assigns nothing from such a line, nor from one with a
    parenthesis, so only a Python reader sees it and its path may hold a
    space; read_env_file refuses such a value in a sourced file, and
    elsewhere unless it reads as it did before sd:10423. Quotes join and are removed, a backslash
    escapes one character (inside double quotes only `$`, `` ` ``, `"`,
    `\\`), and `$HOME`, `${HOME}` and a leading unquoted `~/` expand
    outside single quotes. A None value for an unclosed quote, which `.`
    refuses."""
    if text[:1] in tuple(_BLANK):
        text = text.lstrip(_BLANK)
        if text.startswith("#"):
            return "", "", False, ""
    out: list[str] = []
    several = False
    if text == "~" or text.startswith(("~/", "~ ", "~\t", "~;")):
        out.append(home)
        text = text[1:]
    i, quote = 0, ""
    while i < len(text):
        char = text[i]
        if quote == "'":
            if char == "'":
                quote = ""
            else:
                out.append(char)
        elif char == "\\" and i + 1 == len(text):
            raise _Joined
        elif char == "\\" and i + 1 < len(text):
            following = text[i + 1]
            if quote and following not in '$`"\\':
                out.append(char)
            else:
                out.append(following)
            i += 1
        elif char == "$" and (match := _HOME.match(text, i)):
            out.append(home)
            i = match.end()
            continue
        elif char == '"':
            quote = "" if quote else '"'
        elif quote:
            out.append(char)
        elif char == "'":
            quote = "'"
        elif op := _operator(text, i):
            return "".join(out), text[i + len(op):], several, op
        elif char in _BLANK:
            rest = text[i:].lstrip(_BLANK)
            if not rest or rest.startswith("#"):
                break
            if not _operator(rest, 0):
                out.append(char)
                several = True
        else:
            out.append(char)
        i += 1
    return (None if quote else "".join(out)), "", several, ""


def setting(name: str, saved: dict[str, str], environ: dict[str, str] | None = None,
            timeout: float = SECRET_SECONDS) -> str | None:
    """`name` as `st_source_env` leaves it: exported, an empty value too, else
    from `saved` (a `read_env` result); None when neither has it (sd:3964).
    A saved `@secret:<name>` resolves as `read_env` says, within `timeout`
    (sd:11642)."""
    env = os.environ if environ is None else environ
    if name in env:
        return env[name]
    if isinstance(saved, EnvValues):
        return saved.within(name, timeout) if name in saved else None
    return saved.get(name)


def cron_job_dirs(environ: dict[str, str] | None = None) -> list[Path]:
    """Where `cron-jobs.sh` finds a job file, in its lookup order.

    Each `CRON_JOBS_EXTRA_DIRS` entry (colon-separated) first, then this
    host's `<config>/cron-jobs/jobs/<host>`, then the shared
    `<config>/cron-jobs/jobs`; the first directory holding `<job>.job` defines
    it. `<host>` is `CRON_JOBS_HOST`, else the short host name, lower-cased;
    other hosts' folders are never listed. Both variables come from the
    environment, an exported empty value too, else from
    `<config>/cron-jobs/.env`, as `st_source_env` leaves them (sd:3970).
    Change this, its twin in the checkout's `lib/system_tools_config.py` and `job_dirs` in
    `local-cron-jobs/cron-jobs.sh` together.
    """
    env = os.environ if environ is None else environ
    saved = read_env("cron-jobs", env)
    def setting(name: str) -> str | None:
        return env[name] if name in env else saved.get(name)

    extra = setting("CRON_JOBS_EXTRA_DIRS") or ""
    host = (setting("CRON_JOBS_HOST") or socket.gethostname().split(".")[0]).lower()
    jobs = config_dir("cron-jobs", env) / "jobs"
    return ([Path(os.path.expanduser(d)) for d in extra.split(":") if d]
            + ([jobs / host] if host else []) + [jobs])
