"""What each scheduled job states about itself, for Jobs > Facets (sd:16400): the ROCKETS seven (responsibility,
operations, cadence, key result, engagement, term, status), then failure handling, spend limits and proof.

Read from the job's file alone (`sd_db.job_file`); cadence and status are launchd's, and the page words them. A facet is
`{state, short, sub, text, sort}`: `ok` states it, `gap` does not, `caution` states something to look at, `unknown` was not
read. Counts and MCP server names stand for the scope: no prompt, command or tool rule leaves here.
"""

from __future__ import annotations

import datetime as dt
import re

from sd_db.job_file import ONE, JobFile, words

IDS = ("owns", "scope", "result", "speaks", "term", "fails", "spend", "proof")
#: The programs that run an agent, and the words that make one run unattended.
AGENTS = {"claude": ("-p", "--print"), "codex": ("exec", "e"), "gemini": ("-p", "--prompt"), "opencode": ("run",)}
SHELLS = {"sh", "bash", "dash", "ksh", "zsh"}
#: Shell words and programs that run the command they are given; what such a command does is not read.
RUNNERS = {"!", ".", "source", "eval", "exec", "command", "builtin", "coproc", "time", "trap", "xargs", "env", "nohup", "nice", "timeout", "gtimeout",
           "caffeinate", "sudo", "doas", "setsid", "stdbuf", "gstdbuf", "flock", "ionice", "arch"}
#: claude's flags that name its tools.
TOOL_FLAGS = ("--allowedTools", "--allowed-tools", "--tools")
_ASSIGNED = re.compile(r"[A-Za-z_]\w*(?:\[[^]]*\])?\+?=")
#: Text whose quotes pair.
_PAIRED = re.compile(r"""(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|[^'"])*+""", re.S)
_GROUP = re.compile(r'\((?:\\.|"(?:\\.|[^"\\])*"|[^()"\\])*\)', re.S)
#: A time limit as the runner takes it: N, Ns, Nm or Nh, nine digits at most.
_LIMIT = re.compile(r"0*([0-9]{1,9})([smh]?)")
_UNITS = {"": "s", "s": "s", "m": "min", "h": "h"}


class Unread(ValueError):
    """The file does not say it for sure; the text is the reason."""


def _facet(state: str, short: str, text: str, sub: str = "", sort: str | None = None) -> dict:
    """`sort` is the column's sort value where `short` does not sort as what it means; "" sorts last, as
    what is not known does."""
    return {"state": state, "short": short, "sub": sub, "text": text, "sort": "" if state == "unknown" else sort}


def _unknown(why: object) -> dict:
    return _facet("unknown", "not read", f"Not read: {why}.")


def unread(why: str) -> dict:
    return {name: _unknown(why) for name in IDS}


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _tools(rules: str) -> set[str] | None:
    """The tool names in a rule list, as `cron-jobs.sh` splits it: `Bash(gh pr view:*) Read` is Bash and Read. None for
    a list it cannot read."""
    while (bare := _GROUP.sub(" ", rules)) != rules:
        rules = bare
    return None if re.search(r"[()]", rules) else {name for name in re.split(r"[\s,]+", rules) if name}


def _refused(values: dict[str, str]) -> str:
    """Why `load_job` in `cron-jobs.sh` refuses the file, or "". A value that keeps a `$` is only known when the job runs,
    so only the checks it cannot change are made. The last two are `mcp_servers.py`'s, for a prompt."""
    rules, free, args = (values.get(name, "") for name in ("JOB_ALLOWED_TOOLS", "JOB_UNRESTRICTED", "JOB_CLAUDE_ARGS"))
    limit, grace = values.get("JOB_TIMEOUT", ""), values.get("CRON_JOBS_TIMEOUT_GRACE", "")
    seconds, tools, given = _LIMIT.fullmatch(grace or "30"), _tools(rules), re.split(r"[\s,]+", rules)
    servers = [name for name in values.get("JOB_MCP_SERVERS", "").split() if "$" not in name + rules]
    lone = [name for name in servers if not any(rule == f"mcp__{name}" or rule.startswith(f"mcp__{name}__") for rule in given)]
    checks = (
        (not values.get("JOB_SCHEDULE"), "it sets no JOB_SCHEDULE"),
        (rules and free, "it sets both JOB_ALLOWED_TOOLS and JOB_UNRESTRICTED"),
        (tools is None, "JOB_ALLOWED_TOOLS has a parenthesis or a quote with no partner"),
        ("Skill" in (tools or ()), "JOB_ALLOWED_TOOLS names Skill, and a job with a tool list loads no skills"),
        (free not in ("", "1") and "$" not in free, "JOB_UNRESTRICTED may only be 1"),
        ("$" not in grace and not (seconds and not seconds[2] and int(seconds[1]) <= 3600),
         "CRON_JOBS_TIMEOUT_GRACE is not a whole number of seconds from 0 to 3600"),
        (limit and "$" not in limit and not _LIMIT.fullmatch(limit), "JOB_TIMEOUT is not N, Ns, Nm or Nh"),
        (not re.search(r"[$`]", args) and re.search(r"[;&|<>()#]", args), "JOB_CLAUDE_ARGS holds one of ; & | < > ( ) #"),
        (not re.search(r"[$`]", args) and not _PAIRED.fullmatch(args), "JOB_CLAUDE_ARGS has a quote with no partner"),
        (values.get("JOB_PROMPT") and not all(re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in servers), "JOB_MCP_SERVERS holds a name that is no server's"),
        (values.get("JOB_PROMPT") and lone, "JOB_MCP_SERVERS names a server that no mcp__ rule in JOB_ALLOWED_TOOLS allows"),
    )
    return next((why for bad, why in checks if bad), "")


def _agent(given: list[str]) -> list[str] | None:
    """The agent this command runs unattended, as its program's name and arguments; None where it runs none. Unread where
    it may run one that the words do not show."""
    names = [word.rsplit("/", 1)[-1] for word in given]
    if not names:
        return None
    program, given = names[0], given[1:]
    if ONE in program or program in RUNNERS or program in SHELLS and any(re.fullmatch(r"-\w*c\w*", word) for word in given):
        raise Unread("the command starts its program through another program or a variable")
    if program not in AGENTS:
        if any(name in AGENTS for name in names[1:]):
            raise Unread("the command names an agent for another program")
        return None
    starts = AGENTS[program]
    if any(word.split("=", 1)[0] in starts or "-p" in starts and re.fullmatch(r"-[a-z]*p", word) for word in given):
        return [program, *given]
    if any(word.startswith(ONE) for word in given):
        raise Unread("the agent's arguments come from a value the file does not set")
    return None


def _arguments(agent: list[str]) -> list[str]:
    """The arguments of a claude run, up to `--`; Unread where one of them may be a flag that does not show."""
    if agent[0] != "claude":
        raise Unread(f"the command runs {agent[0]}, whose flags this page does not know")
    given = agent[1:agent.index("--")] if "--" in agent else agent[1:]
    last = len(given) - 1
    # A quoted value is one word: a flag's value or the prompt, which follows -p or ends the command.
    if any(word.startswith(ONE) and i < last and not (i and given[i - 1].startswith("-")) for i, word in enumerate(given)):
        raise Unread("the agent's arguments come from a value the file does not set")
    return given


def _flag(given: list[str], *names: str, many: bool = False) -> list[str]:
    """What the arguments give the flag, as its own word or as `--flag=value`: the last value, or with `many` each word up
    to the next flag. Unread where a value is not in the file."""
    found: list[str] = []
    for i, word in enumerate(given):
        name, equals, value = word.partition("=")
        if name not in names:
            continue
        rest = [value] if equals else given[i + 1:]
        end = next((j for j, one in enumerate(rest) if one.startswith("-")), len(rest)) if many and not equals else 1
        found = (found if many else []) + rest[:end]
        if not rest[:end] or any(re.search(f"[${ONE}]", one) for one in rest[:end]):
            raise Unread(f"the value of {name} is not in the file")
    return found


def _open(given: list[str]) -> bool:
    return "--dangerously-skip-permissions" in given or _flag(given, "--permission-mode") == ["bypassPermissions"]


def _where(values: dict[str, str]) -> str:
    return f" It starts in {values.get('JOB_DIR') or '$HOME'}."


def _command_scope(values: dict[str, str], given: list[str]) -> dict:
    where, kind = _where(values), "AI command"
    if _open(given):
        return _facet("caution", "all tools", "A command that runs an agent with every permission check off." + where, kind)
    listed, mode = _flag(given, *TOOL_FLAGS, many=True), _flag(given, "--permission-mode")
    tools = _tools(" ".join(listed))
    if tools is None or listed and not tools:
        raise Unread(f"the agent's tool list {'is empty' if tools is not None else 'has a parenthesis with no partner'}")
    if tools:
        count = _plural(len(tools), "tool")
        return _facet("ok", count, f"A command that runs an agent, with a list of {count}." + where, kind)
    if mode:
        return _facet("ok", f"mode {mode[0]}", f"A command that runs an agent in permission mode {mode[0]}; it names no tool list." + where, kind)
    return _facet("gap", "no limit", "A command that runs an agent and states no tool list and no permission mode." + where, kind)


def _prompt_scope(values: dict[str, str], given: list[str]) -> dict:
    where, rules = _where(values), values.get("JOB_ALLOWED_TOOLS", "")
    if "$" in values.get("JOB_UNRESTRICTED", ""):
        raise Unread("only a run knows if JOB_UNRESTRICTED is set")
    denied = _tools(values.get("JOB_DISALLOWED_TOOLS", "")) or set()
    named = {tool for tool in denied if not tool.startswith("$")}
    also = f" It blocks rules of {_plural(len(named), 'tool')}{' and a shared list' if named != denied else ''}." if denied else ""
    every = _open(given)
    if not every and _flag(given, "--permission-mode", *TOOL_FLAGS, many=True):
        raise Unread("JOB_CLAUDE_ARGS changes the permissions that the runner sets")
    if rules and not every:
        tools, servers = _tools(rules) or set(), values.get("JOB_MCP_SERVERS", "").split()
        if any("$" in name for name in [*tools, *servers]):
            raise Unread("its tool list comes from a value the file does not set")
        count = _plural(len(tools), "tool")
        return _facet("ok", count, f"An AI prompt that may use {count} and nothing else. MCP servers: {', '.join(servers) or 'none'}.{also}{where}",
                      _plural(len(servers), "MCP server") if servers else "AI prompt")
    if values.get("JOB_UNRESTRICTED") or every:
        how = "JOB_CLAUDE_ARGS" if every else "JOB_UNRESTRICTED=1"
        return _facet("caution", "all tools", f"An AI prompt with every permission check off, by choice ({how}).{also}{where}", "AI prompt")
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
    found = _LIMIT.fullmatch(limit)
    if limit and not found:
        return _facet("unknown", "not read", f"JOB_TIMEOUT is “{limit}”, which this page cannot read as a time.")
    if found and int(found[1]) == 0:
        return _facet("caution", "no limit", "JOB_TIMEOUT=0: a run that hangs is never stopped, and holds the job's next runs.", sort="999999999")
    then = " Past it a run is stopped with exit 124. Three in a row pause the schedule, with one try every 30 minutes."
    if not found:
        return _facet("ok", "2 h", "No JOB_TIMEOUT: the runner's 2 hours hold, or its CRON_JOBS_JOB_TIMEOUT." + then, "default", "7200")
    short = f"{int(found[1])} {_UNITS[found[2]]}"
    return _facet("ok", short, f"One run may take {short}.{then}", sort=str(int(found[1]) * {"m": 60, "h": 3600}.get(found[2], 1)))


def _spend(model: str, given: list[str]) -> dict:
    model, caps = (_flag(given, "--model") or [model or "default"])[0], _flag(given, "--max-budget-usd")
    if "$" in model:
        raise Unread("the value of JOB_MODEL is not in the file")
    if not caps:
        return _facet("gap", "no cap", f"Model: {model}. Nothing caps what a run may spend; only its time limit ends it.", model)
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", caps[0]):
        raise Unread("the value of --max-budget-usd is not an amount")
    return _facet("ok", f"${caps[0]}", f"Model: {model}. The agent stops at ${caps[0]} (--max-budget-usd).", model)


def _proof(prompt: bool, wanted: str) -> dict:
    """What JOB_RESULT_OK states. Whether a command tests its agent's reply is not guessed from the command."""
    if re.search(r"\$[\w{@*#?!$-]", wanted):  # an end-of-line $ has none of these after it
        return _facet("unknown", "not known", "JOB_RESULT_OK comes from a value the file does not set for sure.")
    if wanted and prompt:
        return _facet("ok", "RESULT line", f"The reply's last RESULT: line must match {wanted} or the run fails.")
    if wanted:
        return _facet("caution", "not checked", "JOB_RESULT_OK is set, but the runner checks it for a JOB_PROMPT only, and this job is a JOB_COMMAND.")
    if prompt:
        return _facet("gap", "no proof", "The agent exits 0 whatever it concluded, and nothing checks its RESULT: line (JOB_RESULT_OK).")
    return _facet("unknown", "not known", "Not known: the agent exits 0 whatever it concluded, and this page does not judge what the command does with the reply.")


#: How each failed run speaks.
EACH = "A failed run files a report on Today, and pushes to your phone once unless it says its data is safe."


def _speaks(given: list[str]) -> dict:
    """`sub` is what this job adds to EACH, where its words print the line or run the tool; an agent's prompt does both."""
    program, line = given[0].rsplit("/", 1)[-1] if given else "", " ".join(given)
    says = line if program in AGENTS or program in ("echo", "printf") else ""
    runs = line if program in AGENTS or program in SHELLS else program
    if re.search(r"(?<![\w./-])SD_REPORT_ATTENTION(?![\w/-]|\.\w)", says):
        return _facet("ok", "on failure", EACH + " This job can also print SD_REPORT_ATTENTION, which files a report.", "or if it asks")
    if re.search(r"(?<![\w.-])notify\.sh(?![\w-]|\.\w)", runs):
        return _facet("ok", "on failure", EACH + " This job also names notify.sh, which can notify you.", "can notify")
    return _facet("ok", "on failure", EACH)


def _told(read) -> dict:
    try:
        return read()
    except Unread as why:
        return _unknown(why)


def facets(job: JobFile, today: str) -> tuple[bool | None, dict]:
    """Whether the job runs an agent (None where the file does not say it for sure), and its facets by id; `today` is the reader's local day, YYYY-MM-DD."""
    values, why = job.values, job.unread
    prompt, command = values.get("JOB_PROMPT"), values.get("JOB_COMMAND", "")
    if bool(prompt) == bool(command) and not why:
        return None, unread(f"the file sets {'both' if prompt else 'neither'} JOB_PROMPT {'and' if prompt else 'nor'} JOB_COMMAND, and the runner refuses it")
    run, speaks = None, _facet("ok", "on failure", EACH + " What else the job says was not read.")
    try:
        if why:
            raise Unread(why)
        if prompt:
            speaks = _speaks(["claude", *(values.get(name, "") for name in ("JOB_PROMPT", "JOB_CLAUDE_ARGS", "JOB_ALLOWED_TOOLS"))])
            run = ["claude", *words(values.get("JOB_CLAUDE_ARGS", "").replace("\n", " "))]
        else:
            given = words(command)
            while given and _ASSIGNED.match(given[0]):
                del given[0]
            run = _agent(given)
            speaks = _speaks(given)
    except ValueError as failure:
        scope = spend = proof = _unknown(failure)
    else:
        if run:
            limits, model = _prompt_scope if prompt else _command_scope, values.get("JOB_MODEL", "") if prompt else ""
            scope, spend = _told(lambda: limits(values, _arguments(run))), _told(lambda: _spend(model, _arguments(run)))
            proof = _proof(bool(prompt), values.get("JOB_RESULT_OK", ""))
        else:
            scope = _facet("ok", "script", "A plain command, run as you. The runner limits nothing it touches." + _where(values))
            spend = _facet("ok", "no model", "The file names no model, so it spends nothing on one. A model that its script starts does not show here.")
            proof = _facet("ok", "exit code", "The command's exit code is the proof: any but 0 is a failed run.")
    refused, result = "" if why else _refused(values), job.headers.get("Done when")
    if refused:
        scope = _facet("caution", "refused", f"The runner refuses this file, so the job does not run: {refused}.")
    found = {
        "owns": _facet("ok", "stated", job.about) if job.about else _facet("gap", "no owner text", "The file has no comment that says what the job owns."),
        "scope": scope,
        "result": _facet("ok", result, result) if result else _facet("gap", "unstated", "No “# Done when:” line: nothing says what a good run leaves behind."),
        "speaks": speaks,
        "term": _term(job.headers.get("Review by", ""), today),
        "fails": _unknown(why) if why else _fails(values.get("JOB_TIMEOUT", "")),
        "spend": spend,
        "proof": proof,
    }
    if why:  # what the lines above it do not state may stand below
        found = {name: _unknown(why) if facet["state"] == "gap" else facet for name, facet in found.items()}
    return True if run or prompt else None if spend["state"] == "unknown" else False, found
