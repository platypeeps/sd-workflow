"""What each scheduled job states about itself, for Jobs > Facets (sd:16400): the ROCKETS seven (responsibility,
operations, cadence, key result, engagement, term, status), then failure handling, spend limits and proof.

Read from the job's file alone (`sd_db.job_file`); cadence and status are launchd's, and the page words them. A facet is
`{state, short, sub, text, sort}`: `ok` states it, `gap` does not, `caution` states something to look at, `unknown` was not
read. Counts and MCP server names stand for the scope: no prompt, command or tool rule leaves here.
"""

from __future__ import annotations

import datetime as dt
import re

from sd_db.job_file import JobFile

IDS = ("owns", "scope", "result", "speaks", "term", "fails", "spend", "proof")
#: A command that runs an agent. One inside a script the command starts does not show in the file.
AGENT = re.compile(r"\b(?:claude\b[^;&|\n]*?\s(?:-p|--print)|codex\s+exec|opencode\s+run|gemini\s+-p)\b")
#: The runner reads these for a JOB_PROMPT only (docs/design/jobs.md), so none says what a JOB_COMMAND does.
PROMPT_ONLY = {"JOB_CLAUDE_ARGS", "JOB_MODEL", "JOB_ALLOWED_TOOLS", "JOB_DISALLOWED_TOOLS", "JOB_MCP_SERVERS", "JOB_UNRESTRICTED", "JOB_RESULT_OK"}
_GROUP = re.compile(r'\((?:\\.|"(?:\\.|[^"\\])*"|[^()"\\])*\)', re.S)
_UNITS = {"": "s", "s": "s", "m": "min", "h": "h"}


def _facet(state: str, short: str, text: str, sub: str = "", sort: str | None = None) -> dict:
    """`sort` is the column's sort value where `short` does not sort as what it means; "" sorts last."""
    return {"state": state, "short": short, "sub": sub, "text": text, "sort": sort}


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
    allowlist, unrestricted = values.get("JOB_ALLOWED_TOOLS", ""), values.get("JOB_UNRESTRICTED", "")
    if unrestricted and (allowlist or unrestricted != "1"):
        return _facet("caution", "refused", "The runner refuses this file, so the job does not run: JOB_UNRESTRICTED may only be 1, and never beside JOB_ALLOWED_TOOLS.")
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
    if allowlist:
        count, servers = _plural(len(_tools(allowlist)), "tool"), values.get("JOB_MCP_SERVERS", "").split()
        return _facet("ok", count, f"An AI prompt that may use {count} and nothing else. MCP servers: {', '.join(servers) or 'none'}.{also}{where}",
                      _plural(len(servers), "MCP server") if servers else "AI prompt")
    if unrestricted:
        return _facet("caution", "all tools", f"An AI prompt with every permission check off, by choice (JOB_UNRESTRICTED=1).{also}{where}", "AI prompt")
    return _facet("gap", "no limit", f"An AI prompt with no JOB_ALLOWED_TOOLS, so it runs with every permission check off.{also}{where}", "AI prompt")


def _term(review: str, today: str) -> dict:
    if not review:
        return _facet("gap", "no date", "No “# Review by:” line: nothing says when to ask if this job should still run.", sort="")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", review):
            raise ValueError
        day = dt.date.fromisoformat(review)
    except ValueError:
        return _facet("caution", "bad date", f"“# Review by: {review}” is not a date. Write it as YYYY-MM-DD.", sort="")
    if review < today:
        return _facet("caution", "passed", f"The review date passed: {review}. Keep the job with a new date, or remove it.", review, review)
    return _facet("ok", f"{day.day} {day:%b}", f"Review it by {review}.", str(day.year), review)


def _fails(limit: str) -> dict:
    found = re.fullmatch(r"(\d{1,9})([smh]?)", limit)
    if limit and not found:
        return _facet("unknown", "not read", f"JOB_TIMEOUT is “{limit}”, which this page cannot read as a time.", sort="")
    if found and int(found[1]) == 0:
        return _facet("caution", "no limit", "JOB_TIMEOUT=0: a run that hangs is never stopped, and holds the job's next runs.", sort="999999999")
    then = " Past it a run is stopped with exit 124. Three in a row pause the schedule, with one try every 30 minutes."
    if not found:
        return _facet("ok", "2 h", "No JOB_TIMEOUT: the runner's 2 hours hold, or its CRON_JOBS_JOB_TIMEOUT." + then, "default", "7200")
    short = f"{int(found[1])} {_UNITS[found[2]]}"
    return _facet("ok", short, f"One run may take {short}.{then}", sort=str(int(found[1]) * {"m": 60, "h": 3600}.get(found[2], 1)))


def _spend(values: dict[str, str], kind: str, args: str) -> dict:
    if kind == "script":
        return _facet("ok", "no model", "The file names no model, so it spends nothing on one. A model that its script starts does not show here.")
    models = ([values["JOB_MODEL"]] if kind == "prompt" and values.get("JOB_MODEL") else []) or _flag(args, "model")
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


def _speaks(every: str) -> dict:
    """Each failed run speaks the same way; `sub` is what this file adds to that, where it names the line or the tool."""
    text = "A failed run files a report on Today, and pushes to your phone once unless it says its data is safe."
    if re.search(r"\bSD_REPORT_ATTENTION\b", every):
        return _facet("ok", "on failure", text + " This job can also print SD_REPORT_ATTENTION, which files a report.", "or if it asks")
    if re.search(r"(?<![\w.-])notify\.sh(?![\w-]|\.\w)", every):
        return _facet("ok", "on failure", text + " This job also names notify.sh, which can notify you.", "can notify")
    return _facet("ok", "on failure", text)


def facets(job: JobFile, today: str) -> tuple[bool | None, dict]:
    """Whether the job runs an agent (None for a file the runner refuses), and its facets by id; `today` is the reader's local day, YYYY-MM-DD."""
    prompt, command = job.values.get("JOB_PROMPT"), job.values.get("JOB_COMMAND")
    if bool(prompt) == bool(command):
        return None, unread(f"the file sets {'both' if prompt else 'neither'} JOB_PROMPT {'and' if prompt else 'nor'} JOB_COMMAND, and the runner refuses it")
    # A command may be put together from the file's other variables, so each value counts that the runner reads for this
    # verb. A tool the job is denied is no tool it uses.
    every = "\n".join(value for name, value in job.values.items() if name not in (PROMPT_ONLY if command else {"JOB_DISALLOWED_TOOLS"}))
    args = job.values.get("JOB_CLAUDE_ARGS", "") if prompt else every
    kind = "prompt" if prompt else "command" if AGENT.search(args) else "script"
    result = job.headers.get("Done when")
    return kind != "script", {
        "owns": _facet("ok", "stated", job.about) if job.about else _facet("gap", "no owner text", "The file has no comment that says what the job owns."),
        "scope": _scope(job.values, kind, args),
        "result": _facet("ok", result, result) if result else _facet("gap", "unstated", "No “# Done when:” line: nothing says what a good run leaves behind."),
        "speaks": _speaks(every),
        "term": _term(job.headers.get("Review by", ""), today),
        "fails": _fails(job.values.get("JOB_TIMEOUT", "")),
        "spend": _spend(job.values, kind, args),
        "proof": _proof(job.values, kind, args),
    }
