"""Chat (sd:5294): the right pane's question, answered by one bounded, read-only `claude -p`.

Every page's Chat tab posts `/api/chat` with `{scope, page, selected, text}`; `request` checks the body before the
server opens a connection, and `answer` runs in three steps:

1. `ASKING` is taken without waiting: a question while another runs answers 409, and the running one goes on.
2. The context: `PROMPT`, the page, the scope, the selected row as the page put it and, when that row has an item, the
   item as the adversarial review reads it, read here and not taken from the page. The run's directory is
   `checkout`'s: the item's repo, else the scope's checkout, else this one.
3. `claude -p` answers on stdout. The line is `claude_env.command` with the read tools only (`TOOLS`) and its runner
   is `claude_env.model`, so the prompt goes on stdin, the token comes from `~/.config/shell/env.sh`, and the
   process group is killed past `claude_env.MODEL_TIMEOUT`. The line carries its own alarm (`GRACE` past that bound), so a run the
   dashboard stopped watching, after a restart, still ends.

The run reads files in one checkout and in the pack's `docs/` (`DOCS`, sd:16197), so a setup question is answered from
the documentation in any scope, and does nothing else: `--restricted` drops the user, project and local settings files and
keeps the file tools in the working directory and the one `--add-dir` folder, `--strict-mcp-config` loads no MCP server, and `--tools`
names only Read, Grep and Glob. It writes, sends and merges nothing; the workflow database is only read.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path

from sd_db import paths, repos, workflow
from sd_db.config import system_checkout

from . import claude_env
from .help_screen import DOCS_SITE, ROOT

__all__ = ["ANSWER_MAX", "DOCS", "GRACE", "PROMPT", "TEXT_MAX", "TOOLS", "answer", "checkout", "line", "request"]

#: The system checkout (`SYSTEM_TOOLS_ROOT`, sd:5987): the fleet scope's, and any scope's with no checkout of its own.
CHECKOUT = system_checkout()
#: The built-in tools the run has: reads only.
TOOLS = "Read,Grep,Glob"
#: The pack's documentation, the one folder a run reads outside its checkout.
DOCS = ROOT / "docs"
#: The run's own alarm, past the runner's bound, so the runner's kill comes first while the dashboard waits.
GRACE = 10
TEXT_MAX = 4000
LABEL_MAX = 300
ITEM_MAX = 16000
ANSWER_MAX = 20000
FIELDS = {"scope", "page", "selected", "text"}
SELECTED = {"id", "type", "label", "item"}
ASKING = threading.Lock()

PROMPT = ("You answer one question the operator typed in the chat pane of their sd workflow dashboard. You may read "
          "files in the working directory with Read, Grep and Glob. You cannot run commands or change anything, so "
          "never say you did. Answer in plain text, briefly, and say what you do not know.\n"
          "For a question on setup, advice or a fault of the sd framework, first read its documentation in "
          f"{DOCS}: start from troubleshooting.md, then the page it links. Answer from it and name the address of each "
          f"page you used, {DOCS_SITE}<page>.html#<heading>. When they do not cover it, say so.")


def line() -> str:
    """The run's `sh -c` line; its alarm is `GRACE` seconds past the runner's bound as it is now."""
    return claude_env.command(TOOLS, bound=claude_env.MODEL_TIMEOUT + GRACE, reads=DOCS)


def _short(value, name: str, limit: int) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"The chat's {name} is text of at most {limit} characters.")
    return value


def request(values: dict):
    """The POST's checks, before the server opens a connection; the answer as `action_route` returns one."""
    if set(values) - FIELDS or "text" not in values:
        raise ValueError("Chat takes scope, page, selected and text.")
    text = values["text"]
    if not isinstance(text, str) or not text.strip() or len(text) > TEXT_MAX:
        raise ValueError(f"Ask a question of 1 to {TEXT_MAX} characters.")
    scope = values.get("scope", "fleet")
    if not isinstance(scope, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", scope):
        raise ValueError("The chat's scope is a lower-case name.")
    page = _short(values.get("page") or "", "page", 40)
    selected = values.get("selected")
    if selected is not None:
        if not isinstance(selected, dict) or set(selected) - SELECTED:
            raise ValueError("The selected row takes id, type, label and item.")
        item = selected.get("item")
        if item is not None and (type(item) is not int or not 1 <= item <= 9223372036854775807):
            raise ValueError("The selected row's item is a positive integer.")
        selected = {**{key: _short(selected.get(key) or "", key, LABEL_MAX) for key in ("id", "type", "label")},
                    "item": item}
    return lambda connection: answer(connection, text.strip(), scope=scope, page=page, selected=selected)


def checkout(connection, scope: str, row: dict | None) -> Path:
    """The run's directory, or `OSError` naming why there is none.

    An item that names a repo gets that checkout or nothing: answering from another repo would answer about the wrong
    code. Scope `pack` is the command pack's checkout; an area's id is the one registered checkout its repo
    list names (`places.realms`), this one when it names none or several, and nothing when that list did not read;
    any other scope is this one.
    """
    if row is not None and row.get("repo"):
        directory = paths.expand(row["repo"])
        if not directory.is_dir():
            raise FileNotFoundError(f"sd:{row['id']} names {row['repo']}, which is not a directory on this machine")
        return directory
    if scope == "pack":
        from . import pack_library

        directory = pack_library().parent
    else:
        from . import places

        directory = CHECKOUT
        if scope in places.plugin_areas():
            found = places.realms(connection)
            unread = places.repos_unread(scope)
            # A skipped line may be this area's own, so it counts while no line that read names the area.
            if not unread and found["problems"] and all(realm["id"] != scope for realm in found["list"]):
                unread = f"{found['source']}: {found['problems'][0]}"
            if unread:
                raise OSError(f"the {scope} scope's checkout is not known: {unread}")
            held = [each["path"] for each in repos.registered(connection)
                    if places.realm_of(each["path"], "chat", found["list"]) == scope]
            directory = paths.expand(held[0]) if len(held) == 1 else CHECKOUT
    if not directory.is_dir():
        raise FileNotFoundError(f"the {scope} scope's checkout {directory} is not a directory on this machine")
    return directory


def _context(state: dict | None, *, scope: str, page: str, selected: dict | None, where: Path, text: str) -> str:
    """What the model reads on stdin: `PROMPT`, the page and its selection, the item when there is one, the question."""
    from .adversarial import _cut, _item_text

    lines = [PROMPT, "", "---", f"Page: {page or 'unknown'} (scope: {scope})", f"Working directory: {where}"]
    if selected:
        lines.append(f"Selected row: {selected['type'] or 'row'} {selected['label']} (id {selected['id']})")
    if state is not None:
        lines += ["", _cut(_item_text(state, heading="Selected item", extra=[]), ITEM_MAX)]
    return "\n".join(lines + ["---", "", "Question:", text, ""])


#: A quote mark that opens or closes a string on a line; an apostrophe inside a word (`it's`) is none.
_QUOTE = re.compile(r"""(?<!\\)"|(?<![\w\\])'|(?<!\\)'(?!\w)""")


def _tilde(text: str) -> str:
    """`text` with each path under HOME as `~` (sd:14379), only where a shell expands `~` to it.

    HOME is rewritten when it starts a word (the text's start, or after whitespace, a backtick or `(`), ends as a
    path part does (`/`, whitespace, the end, a closing bracket or quote, or `.,;:` that ends a sentence) and sits
    in no quoted string on its line. So a sibling folder (`<home>.old`), a path after `=` or `:`, and a path
    anywhere inside quotes stay as written: pasted, `~` there names another folder or none. An odd count of quote
    marks before it on the line is a string still open; unsure, the path stays."""
    home = str(Path.home()).rstrip("/")
    if not home:
        return text

    def shorten(found: re.Match) -> str:
        line = text[text.rfind("\n", 0, found.start()) + 1:found.start()]
        marks = [mark[-1] for mark in _QUOTE.findall(line)]
        return found[0] if marks.count('"') % 2 or marks.count("'") % 2 else "~"

    return re.sub(rf"(?:(?<=\A)|(?<=[\s`(])){re.escape(home)}(?=/|\s|\Z|[)\]'\"`]|[.,;:](?:\s|\Z))", shorten, text)


def answer(connection, text: str, *, scope: str, page: str, selected: dict | None):
    """Steps 1 to 3 above: `{answer, where}`, or `(status, {"error"})` saying why there is no answer."""
    if not ASKING.acquire(blocking=False):
        return 409, {"error": "A chat answer is still running; ask again when it is shown."}
    try:
        item = selected and selected["item"]
        state = workflow.item_state(connection, item) if item else None
        try:
            where = checkout(connection, scope, state["item"] if state else None)
        except OSError as problem:
            return 503, {"error": f"No answer: {problem}."}
        prompt = _context(state, scope=scope, page=page, selected=selected, where=where, text=text)
        try:
            said = claude_env.model(prompt, line(), cwd=where).strip()
        except TimeoutError as error:
            return 504, {"error": f"No answer: {error}."}
        except (OSError, RuntimeError) as error:
            return 503, {"error": f"No answer: {error}."}
        said = _tilde(said)
        if not said:
            return 503, {"error": "No answer: claude -p answered nothing."}
        return {"answer": said if len(said) <= ANSWER_MAX else said[:ANSWER_MAX - 1].rstrip() + "…",
                "where": str(where)}
    finally:
        ASKING.release()
