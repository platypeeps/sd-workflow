"""What each scheduled job states about itself, for Jobs > Facets (sd:16400): the ROCKETS seven (responsibility,
operations, cadence, key result, engagement, term, status), then failure handling, spend limits and proof.

Read from the job's file alone (`sd_db.job_file`); cadence and status are launchd's, and the page words them. A facet is
`{state, short, sub, text}`: `ok` states it, `gap` does not, `caution` states something to look at, `unknown` was not
read. Counts and MCP server names stand for the scope: no prompt, command or tool rule leaves here.
"""

from __future__ import annotations

import datetime as dt
import re
from textwrap import shorten

from sd_db.job_file import JobFile

IDS = ("owns", "scope", "result", "speaks", "term", "fails", "spend", "proof")
#: A command that runs an agent. One inside a script the command starts does not show in the file.
AGENT = re.compile(r"\b(?:claude\b[^;&|\n]*?\s(?:-p|--print)|codex\s+exec|opencode\s+run|gemini\s+-p)\b")
_GROUP = re.compile(r'\((?:\\.|"(?:\\.|[^"\\])*"|[^()"\\])*\)', re.S)
#: A job file's comment can be a page long; Details show its start.
ABOUT = 400
_UNITS = {"": "s", "s": "s", "m": "min", "h": "h"}


def _facet(state: str, short: str, text: str, sub: str = "") -> dict:
    return {"state": state, "short": short, "sub": sub, "text": text}


def unread(why: str) -> dict:
    return {name: _facet("unknown", "not read", f"Not read: {why}.") for name in IDS}


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _tools(rules: str) -> set[str]:
    """The tool names in a rule list, as `cron-jobs.sh` splits it: `Bash(gh pr view:*) Read` is Bash and Read."""
    while (bare := _GROUP.sub(" ", rules)) != rules:
        rules = bare
    return {name for name in re.split(r"[\s,]+", rules) if name}


def _flag(text: str, name: str) -> list[str]:
    """Each value `text` gives the flag `name`, once, in order."""
    found = re.findall(rf"""--{name}(?:=|\s+)(?:"([^"]*)"|'([^']*)'|([^\s"';&|)]+))""", text)
    return list(dict.fromkeys(filter(None, map("".join, found))))


def _scope(values: dict[str, str], kind: str, args: str) -> dict:
    where = f" It starts in {values.get('JOB_DIR') or '$HOME'}."
    if kind == "script":
        return _facet("ok", "script", "A plain command, run as you. The runner limits nothing it touches." + where)
    if kind == "command":
        allowed, mode = _flag(args, "allowed-?[tT]ools"), _flag(args, "permission-mode")
        if "--dangerously-skip-permissions" in args or "bypassPermissions" in mode:
            return _facet("caution", "all tools", "A command that runs an agent with every permission check off." + where, "AI command")
        if allowed:
            count = _plural(len(set().union(*map(_tools, allowed))), "tool")
            return _facet("ok", count, f"A command that runs an agent, which may use {count} unasked." + where, "AI command")
        if mode:
            return _facet("ok", f"mode {mode[0]}", f"A command that runs an agent in permission mode {', '.join(mode)}; it names no tool list." + where, "AI command")
        return _facet("gap", "no limit", "A command that runs an agent and states no tool list and no permission mode." + where, "AI command")
    denied = _tools(values.get("JOB_DISALLOWED_TOOLS", ""))
    named = {tool for tool in denied if not tool.startswith("$")}
    also = f" It blocks rules of {_plural(len(named), 'tool')}{' and a shared list' if named != denied else ''}." if denied else ""
    if values.get("JOB_ALLOWED_TOOLS"):
        count, servers = _plural(len(_tools(values["JOB_ALLOWED_TOOLS"])), "tool"), values.get("JOB_MCP_SERVERS", "").split()
        return _facet("ok", count, f"An AI prompt that may use {count} and nothing else. MCP servers: {', '.join(servers) or 'none'}.{also}{where}",
                      _plural(len(servers), "MCP server") if servers else "AI prompt")
    if values.get("JOB_UNRESTRICTED") == "1":
        return _facet("caution", "all tools", f"An AI prompt with every permission check off, by choice (JOB_UNRESTRICTED=1).{also}{where}", "AI prompt")
    return _facet("gap", "no limit", f"An AI prompt with no JOB_ALLOWED_TOOLS, so it runs with every permission check off.{also}{where}", "AI prompt")


def _term(review: str, today: str) -> dict:
    if not review:
        return _facet("gap", "no date", "No “# Review by:” line: nothing says when to ask if this job should still run.")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", review):
            raise ValueError
        day = dt.date.fromisoformat(review)
    except ValueError:
        return _facet("caution", "bad date", f"“# Review by: {review}” is not a date. Write it as YYYY-MM-DD.")
    if review < today:
        return _facet("caution", "passed", f"The review date passed: {review}. Keep the job with a new date, or remove it.", review)
    return _facet("ok", f"{day.day} {day:%b}", f"Review it by {review}.", str(day.year))


def _fails(limit: str) -> dict:
    found = re.fullmatch(r"(\d{1,9})([smh]?)", limit)
    if limit and not found:
        return _facet("unknown", "not read", f"JOB_TIMEOUT is “{limit}”, which this page cannot read as a time.")
    if found and int(found[1]) == 0:
        return _facet("caution", "no limit", "JOB_TIMEOUT=0: a run that hangs is never stopped, and holds the job's next runs.")
    then = (" A run past it is stopped and exits 124. After three such runs in a row the runner pauses the schedule and"
            " tries one run every 30 minutes until one ends another way.")
    if not found:
        return _facet("ok", "2 h", "No JOB_TIMEOUT, so the runner's own limit holds: 2 hours, unless CRON_JOBS_JOB_TIMEOUT says otherwise." + then, "default")
    short = f"{int(found[1])} {_UNITS[found[2]]}"
    return _facet("ok", short, f"One run may take {short}.{then}")


def _spend(values: dict[str, str], kind: str, args: str) -> dict:
    if kind == "script":
        return _facet("ok", "no model", "The file names no model, so it spends nothing on one. A model that its script starts does not show here.")
    models = ([values["JOB_MODEL"]] if values.get("JOB_MODEL") else []) or _flag(args, "model")
    model, caps = ", ".join(models) or "default", _flag(args, "max-budget-usd")
    if caps:
        return _facet("ok", f"${caps[0]}", f"Model: {model}. A run stops at ${caps[0]} (--max-budget-usd).", model)
    return _facet("gap", "no cap", f"Model: {model}. Nothing caps what a run may spend; only its time limit ends it.", model)


def _proof(values: dict[str, str], kind: str, args: str) -> dict:
    wanted = values.get("JOB_RESULT_OK")
    if kind == "script":
        return _facet("ok", "exit code", "The command's exit code is the proof: any but 0 is a failed run.")
    if kind == "prompt" and wanted:
        return _facet("ok", "RESULT line", f"The reply's last RESULT: line must match {wanted} or the run fails.")
    if kind == "command" and re.search(r"\bgrep\b[^;]*RESULT:", args):
        return _facet("ok", "own check", "The command reads the reply's RESULT: line itself.")
    if wanted:
        return _facet("caution", "not checked", "JOB_RESULT_OK is set, but the runner checks it for a JOB_PROMPT only, and this job is a JOB_COMMAND.")
    return _facet("gap", "no proof", "The agent exits 0 whatever it concluded, and nothing checks its RESULT: line"
                  + (" (JOB_RESULT_OK)." if kind == "prompt" else "."))


def facets(job: JobFile, today: str) -> tuple[bool | None, dict]:
    """Whether the job runs an agent (None for a file the runner refuses), and its facets by id; `today` is the reader's local day, YYYY-MM-DD."""
    prompt, command = job.values.get("JOB_PROMPT"), job.values.get("JOB_COMMAND")
    if bool(prompt) == bool(command):
        return None, unread(f"the file sets {'both' if prompt else 'neither'} JOB_PROMPT {'and' if prompt else 'nor'} JOB_COMMAND, and the runner refuses it")
    # A command may be put together from the file's other variables, so each value counts.
    every = "\n".join(job.values.values())
    args = job.values.get("JOB_CLAUDE_ARGS", "") if prompt else every
    kind = "prompt" if prompt else "command" if AGENT.search(args) else "script"
    result, asks = job.headers.get("Done when"), "SD_REPORT_ATTENTION" in every
    return kind != "script", {
        "owns": _facet("ok", "stated", shorten(job.about, ABOUT, placeholder=" …")) if job.about else _facet("gap", "no owner text", "The file has no comment that says what the job owns."),
        "scope": _scope(job.values, kind, args),
        "result": _facet("ok", "stated", result) if result else _facet("gap", "unstated", "No “# Done when:” line: nothing says what a good run leaves behind."),
        "speaks": _facet("ok", "on failure", "A run that fails, or prints an SD_REPORT_ATTENTION line, files a report that Today lists until you acknowledge it."
                         " A failed run that does not say its data is safe also pushes to your phone, once until a good run. A clean run says nothing." + (" This job's file can print that line." if asks else ""), "or if it asks" if asks else ""),
        "term": _term(job.headers.get("Review by", ""), today),
        "fails": _fails(job.values.get("JOB_TIMEOUT", "")),
        "spend": _spend(job.values, kind, args),
        "proof": _proof(job.values, kind, args),
    }
