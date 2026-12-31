"""What each scheduled job states about itself, for Jobs > Facets (sd:16400): the ROCKETS seven (responsibility,
operations, cadence, key result, engagement, term, status), then failure handling, spend limits and proof.

Read from the job's file alone (`sd_db.job_file`); cadence and status are launchd's, and the page words them. A facet is
`{state, short, sub, text, sort}`: `ok` states it, `gap` does not, `caution` states something to look at, `unknown` was not
read. Counts and MCP server names stand for the scope: no prompt, command or tool rule leaves here.
"""

from __future__ import annotations

import datetime as dt
import re

from sd_db.job_file import MANY, ONE, RUN, JobFile, commands

IDS = ("owns", "scope", "result", "speaks", "term", "fails", "spend", "proof")
#: The programs that run an agent, and the words that make one run unattended.
AGENTS = {"claude": ("-p", "--print"), "codex": ("exec", "e"), "gemini": ("-p", "--prompt"), "opencode": ("run",)}
RUNS = {word for words in AGENTS.values() for word in words}
SHELLS = {"sh", "bash", "dash", "ksh", "zsh"}
STARTS = {*AGENTS, *SHELLS, "eval"}
#: What may stand before a program: shell words, and programs that run the command they are given.
LEADS = {"if", "then", "elif", "else", "while", "until", "do", "{", "!"}
#: Each program has the options whose value is the next word: the short ones' letters, then the long ones.
WRAPPERS: dict[str, tuple[str, tuple[str, ...]]] = {
    "caffeinate": ("tw", ()), "command": ("", ()), "env": ("uCPa", ("--unset", "--chdir", "--argv0")), "exec": ("a", ()),
    "nice": ("n", ("--adjustment",)), "nohup": ("", ()), "time": ("fo", ("--format", "--output")),
    **dict.fromkeys(("gtimeout", "timeout"), ("ks", ("--kill-after", "--signal")))}
#: xargs runs its words too; `_agent` judges it apart.
_LEADERS = {**WRAPPERS, "xargs": ("EIJLPRSadns", ("--arg-file", "--delimiter", "--max-args", "--max-chars", "--max-procs", "--process-slot-var"))}
#: claude's flags that name its tools.
TOOL_FLAGS = ("--allowedTools", "--allowed-tools", "--tools")
_ASSIGNED = re.compile(r"[A-Za-z_]\w*\+?=")
_OWN = re.compile(rf"(?:-(?![A-Za-z0-9]*S|-split)|[A-Za-z_]\w*=)[^{MANY}]*$|[\d.]+[smhd]?$")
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


def unread(why: str) -> dict:
    return {name: _facet("unknown", "not read", f"Not read: {why}.") for name in IDS}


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
    torn = False
    try:
        commands(args)
    except ValueError:
        torn = True
    checks = (
        (not values.get("JOB_SCHEDULE"), "it sets no JOB_SCHEDULE"),
        (rules and free and rules != "$JOB_ALLOWED_TOOLS" and free != "$JOB_UNRESTRICTED", "it sets both JOB_ALLOWED_TOOLS and JOB_UNRESTRICTED"),
        (tools is None, "JOB_ALLOWED_TOOLS has a parenthesis or a quote with no partner"),
        ("Skill" in (tools or ()), "JOB_ALLOWED_TOOLS names Skill, and a job with a tool list loads no skills"),
        (free not in ("", "1") and "$" not in free, "JOB_UNRESTRICTED may only be 1"),
        ("$" not in grace and not (seconds and not seconds[2] and int(seconds[1]) <= 3600),
         "CRON_JOBS_TIMEOUT_GRACE is not a whole number of seconds from 0 to 3600"),
        (limit and "$" not in limit and not _LIMIT.fullmatch(limit), "JOB_TIMEOUT is not N, Ns, Nm or Nh"),
        (not re.search(r"[$`]", args) and re.search(r"[;&|<>()#]", args), "JOB_CLAUDE_ARGS holds one of ; & | < > ( ) #"),
        (not re.search(r"[$`]", args) and torn, "JOB_CLAUDE_ARGS has a quote with no partner"),
        (values.get("JOB_PROMPT") and not all(re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in servers), "JOB_MCP_SERVERS holds a name that is no server's"),
        (values.get("JOB_PROMPT") and lone, "JOB_MCP_SERVERS names a server that no mcp__ rule in JOB_ALLOWED_TOOLS allows"),
    )
    return next((why for bad, why in checks if bad), "")


def _agent(words: list[str]) -> list[str] | None:
    """The agent this simple command runs unattended, as its program's name and arguments; None where it runs none.
    Unread where it may run one that the words do not show."""
    while words and (words[0] in LEADS or _ASSIGNED.match(words[0])):
        words = words[1:]
    names = [word.rsplit("/", 1)[-1] for word in words]
    if not words:
        return None
    # A wrapper's own words are flags, numbers, and `NAME=` words; the first other word is its program or not known.
    at = next((i for i, name in enumerate(names) if name not in WRAPPERS and not _OWN.match(words[i])), 0) if names[0] in WRAPPERS else 0
    valued = at and re.fullmatch("-[^=]*", words[at - 1]) and words[at - 1] != "-i" and words[at + 1:]  # the word may be the flag's value
    if at and (valued or MANY in words[at] or re.search(rf"^-|[\s{ONE}]", names[at])):
        raise Unread("the command starts a program that the file does not name")
    if names[at] in STARTS:
        words, names = words[at:], names[at:]
    program, given = names[0], words[1:]
    if program == "eval" or program in SHELLS and any(re.fullmatch(r"-\w*c\w*", word) for word in given):
        # Which word is the script depends on the shell's flags, so a value in any word may be shell code that runs an agent.
        if any(re.search(f"[{ONE}{MANY}]", word) or agents(word) for word in ([" ".join(given)] if program == "eval" else given)):
            raise Unread(f"the command may start an agent inside {'eval' if program == 'eval' else f'{program} -c'}")
        return None
    if program in AGENTS:
        starts = AGENTS[program]
        if any(word.split("=", 1)[0] in starts or "-p" in starts and re.fullmatch(r"-[a-z]*p", word) for word in given):
            return [program, *given]
        if any(MANY in word for word in given):
            raise Unread("the agent's arguments come from a value the file does not set")
        return None
    # Any other word after a wrapper may be a flag's value, so a later one that is hidden or starts a command may be the program.
    hides = names if program in {*WRAPPERS, "xargs"} else names[:1]
    if any(MANY in words[i] or name in STARTS and i and program not in STARTS for i, name in enumerate(hides)) or any(
            any(word.split("=", 1)[0] in RUNS or re.fullmatch(r"-[a-z]*p", word) for word in words[i + 1:]) for i, name in enumerate(names) if name in AGENTS or {ONE, MANY} & set(name) and i < len(hides)):
        raise Unread("the command starts its agent through another program or a variable")
    return None


def agents(command: str) -> list[list[str]]:
    """Each agent the shell `command` runs unattended."""
    try:
        return [agent for words in commands(command) if (agent := _agent(words))]
    except Unread:
        raise
    except ValueError as failure:
        raise Unread(f"the command may run an agent, but {failure}") from failure


def _arguments(agent: list[str]) -> list[str]:
    """The arguments of a claude run, up to `--`; Unread where one of them may be a flag that does not show."""
    if agent[0] != "claude":
        raise Unread(f"the command runs {agent[0]}, whose flags this page does not know")
    given = agent[1:agent.index("--")] if "--" in agent else agent[1:]
    last = len(given) - 1
    # A quoted value is one word: a flag's value or the prompt, which follows -p or ends the command.
    if any(MANY in word or word.startswith(ONE) and i < last and not (i and given[i - 1].startswith("-")) for i, word in enumerate(given)):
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
        if not rest[:end] or any(re.search(f"[${ONE}{MANY}]", one) for one in rest[:end]):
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


def _led(words: list[str]) -> list[str]:
    """The words from the program on that shell words and wrappers lead to. A first word ONE or MANY says that the file does
    not name the program: each word after it may be the program. A word that only holds one is a path or a setting."""
    while words:
        name = words[0].rsplit("/", 1)[-1]
        if name not in _LEADERS and name not in LEADS and not _ASSIGNED.match(words[0]):
            break
        words = words[1:]
        if name not in _LEADERS:
            continue
        short, long = _LEADERS[name]
        while words and words[0].startswith("-") and words[0] != "--":
            if name == "env" and re.match(rf"--s|-(?!-)[^{short}]*S", words[0]):
                return [MANY, *words]
            valued = words[0] in long or short and re.fullmatch(rf"-(?!-)[^{short}]*[{short}]", words[0])
            words = words[2 if valued else 1:]
        words = words[1:] if words[:1] == ["--"] else words
        if words[:1] == [MANY]:  # options, a time limit or the program
            break
        words = words[1:] if name.endswith("timeout") else words  # its time limit
    return words


def _said(command: str) -> tuple[str, str]:
    """The words the shell `command` prints or gives an agent, and those it runs or gives one: `cat notify.sh` does neither."""
    says: list[str] = []
    runs: list[str] = []
    for words in map(_led, commands(command)):
        program, line = words[0].rsplit("/", 1)[-1] if words else "", " ".join(words)
        if program in ("eval", "trap") or program in SHELLS and any(re.fullmatch(r"-\w*c\w*", word) for word in words):
            for inner in [" ".join(words[1:])] if program == "eval" else words[1:]:  # a signal's name runs nothing
                said, ran = _said(inner)
                says, runs = [*says, said], [*runs, ran]
            continue
        hidden = program in (ONE, MANY)
        says += [line] if hidden or program in AGENTS or program in ("echo", "printf") else []
        runs += [line] if hidden or program in AGENTS or program in SHELLS or program in (".", "source") else words[:1]
    return "\n".join(says), "\n".join(runs)


def _speaks(text: str, prompt: bool) -> dict:
    """Each failed run speaks the same way; `sub` is what this job adds to that, where it prints the line or runs the tool."""
    each = "A failed run files a report on Today, and pushes to your phone once unless it says its data is safe."
    try:
        says, runs = (text, text) if prompt else _said(text)
    except ValueError:
        return _facet("ok", "on failure", each + " What else the command says was not read.")
    if re.search(r"(?<![\w./-])SD_REPORT_ATTENTION(?![\w/-]|\.\w)", says):
        return _facet("ok", "on failure", each + " This job can also print SD_REPORT_ATTENTION, which files a report.", "or if it asks")
    if re.search(r"(?<![\w.-])notify\.sh(?![\w-]|\.\w)", runs):
        return _facet("ok", "on failure", each + " This job also names notify.sh, which can notify you.", "can notify")
    if re.search(f"^[{ONE}{MANY}]( |$)", runs, re.M):  # a program the file does not name, and no word after it is the tool
        return _facet("ok", "on failure", each + " What else the command says was not read.")
    return _facet("ok", "on failure", each)


def _each(read, runs: list) -> dict:
    """One facet over every agent the job runs: the one they share, else the first that is not stated."""
    found = []
    for run in runs:
        try:
            found.append(read(run))
        except Unread as why:
            found.append(_facet("unknown", "not read", f"Not read: {why}."))
    if all(facet == found[0] for facet in found):
        return found[0]
    return next((facet for state in ("caution", "unknown", "gap") for facet in found if facet["state"] == state),
                _facet("unknown", "not read", f"Not read: the command runs {len(found)} agents, and each states its own."))


def facets(job: JobFile, today: str) -> tuple[bool | None, dict]:
    """Whether the job runs an agent (None where the file does not say it for sure), and its facets by id; `today` is the reader's local day, YYYY-MM-DD."""
    prompt, command = job.values.get("JOB_PROMPT"), job.values.get("JOB_COMMAND")
    # A variable set in some cases only holds its own name.
    maybe = next((name for name in ("JOB_PROMPT", "JOB_COMMAND") if job.values.get(name) == f"${name}"), "")
    if bool(prompt) == bool(command) and not maybe:
        return None, unread(f"the file sets {'both' if prompt else 'neither'} JOB_PROMPT {'and' if prompt else 'nor'} JOB_COMMAND, and the runner refuses it")
    values, refused, result = job.values, _refused(job.values), job.headers.get("Done when")
    text, unsure, runs = command or "", "", []
    try:
        if agents(job.own):
            raise Unread("the file itself may start an agent when the runner reads it, outside the job's limits")
        if maybe:
            raise Unread(f"the file sets {maybe} in some cases only, and a run decides which")
        if prompt:
            text = "\n".join(values.get(name, "") for name in ("JOB_PROMPT", "JOB_CLAUDE_ARGS", "JOB_ALLOWED_TOOLS"))
            runs = [["claude", *(word for words in commands(values.get("JOB_CLAUDE_ARGS", "")) for word in words)]]
        elif RUN in text:  # the file runs a program to build the command; its output may name an agent, or it may be one
            raise Unread("the command holds the output of a program, which only a run knows")
        else:
            runs = agents(text)
    except ValueError as why:
        unsure = str(why)
    if unsure:
        scope = spend = proof = _facet("unknown", "not read", f"Not read: {unsure}.")
    elif runs:
        limits, model = _prompt_scope if prompt else _command_scope, values.get("JOB_MODEL", "") if prompt else ""
        scope = _each(lambda run: limits(values, _arguments(run)), runs)
        spend = _each(lambda run: _spend(model, _arguments(run)), runs)
        if len(runs) > 1 and spend["state"] == "ok":  # one budget holds one agent, not the job
            spend = {**spend, "short": f"{spend['short']} each", "text": f"{spend['text']} The job runs {len(runs)} agents, and each has that limit."}
        proof = _proof(bool(prompt), values.get("JOB_RESULT_OK", ""))
    else:
        scope = _facet("ok", "script", "A plain command, run as you. The runner limits nothing it touches." + _where(values))
        spend = _facet("ok", "no model", "The file names no model, so it spends nothing on one. A model that its script starts does not show here.")
        proof = _facet("ok", "exit code", "The command's exit code is the proof: any but 0 is a failed run.")
    if refused:
        scope = _facet("caution", "refused", f"The runner refuses this file, so the job does not run: {refused}.")
    return True if prompt and not maybe or runs else None if unsure else False, {
        "owns": _facet("ok", "stated", job.about) if job.about else _facet("gap", "no owner text", "The file has no comment that says what the job owns."),
        "scope": scope,
        "result": _facet("ok", result, result) if result else _facet("gap", "unstated", "No “# Done when:” line: nothing says what a good run leaves behind."),
        "speaks": _speaks(text, bool(prompt)),
        "term": _term(job.headers.get("Review by", ""), today),
        "fails": _fails(values.get("JOB_TIMEOUT", "")),
        "spend": spend,
        "proof": proof,
    }
