"""What a cron job's file (`<name>.job`) states, read as text: the file is shell, and nothing here runs it.

`cron-jobs.sh` sources the file. This reads the same words: its comment lines, the two header lines
`# Done when: <text>` and `# Review by: YYYY-MM-DD`, and each variable it sets as bash unquotes it, with a `$NAME` that the
file sets above filled in, any other left as written, and `$_` for the output of a `$( )`. `commands` splits a shell
command into words. Stdlib only: `dashboard/collectors.py` loads it by path, without the rest of `sd_db`.
"""

from __future__ import annotations

import re
from typing import NamedTuple


def _nested() -> tuple[str, str]:
    """The patterns of a string and of a substitution, `$( )` or a pair of backticks, each in the other as bash pairs them,
    four deep. A deeper one, or one with no end, matches neither."""
    string, substitution = r"""\\.|'[^']*'|"(?:\\.|[^"\\$`])*\"""", r"`(?:\\.|[^`\\])*`"
    for _ in range(4):
        plain = rf"""{string}|{substitution}|\$(?!\()|[^()'"\\$`#]|(?<![\s;&|()])\#|(?<=[\s;&|()])\#[^\n]*(?=\n)"""  # a comment runs to its line's end
        substitution = rf"""\$\((?:{plain}|\((?:{plain})*+\))*+\)|`(?:\\.|[^`\\])*`"""
        string = rf"""\\.|'[^']*'|"(?:\\.|{substitution}|\$(?!\()|[^"\\$`])*\""""
    return string, substitution


_STRING, _SUBSTITUTION = _nested()
_WORD = rf"""(?:{_STRING}|{_SUBSTITUTION}|\$(?!\()|[^\s;&|<>()'"\\$`])*"""
#: Strings and substitutions are matched whole, so a `#` or a `NAME=` inside one is its text; the last part is the empty end. `open` is a quote with no end, `lost` a substitution.
_PARTS = re.compile(rf"""(?<![^\s;&|()])(?:(?P<comment>\#[^\n]*)|(?P<name>[A-Za-z_]\w*)(?P<more>\+?)=(?P<word>{_WORD}))
                         |{_STRING}|(?:{_SUBSTITUTION})[^\s;&|<>()'"\\$`]*|(?P<open>['"])|(?P<lost>\$\(|`)|(?<!<)<<(?!<)|\Z""", re.S | re.X)
_NESTED, _HEREDOC = re.compile(r"\$\(|`"), re.compile(r"(?<!<)<<(?!<)")
_PIECES = re.compile(rf"""'(?P<single>[^']*)'|\\(?P<escaped>.)|(?P<double>"(?:\\.|{_SUBSTITUTION}|[^"\\])*")|(?P<bare>(?:{_SUBSTITUTION}|[^'"\\])+)""", re.S)
#: Inside double quotes: an escaped character, a substitution, else a variable's name. Bare text holds no backslash of its own.
_FILLED = re.compile(rf"""\\(?P<escaped>[$`"\\\n])|(?P<run>{_SUBSTITUTION})|\$(?:(?P<name>[A-Za-z_]\w*)|\{{(?P<braced>[A-Za-z_]\w*)\}})""", re.S)
#: What `read` leaves for the output of a substitution: a variable that no file sets.
RUN = "$_"
#: What `commands` puts for a value only a run knows: within one word (quoted), or as any number of words (not quoted).
ONE, MANY = "\0", "\1"
_VARIABLE = re.compile(r"""\$(?:\w+|[?$!#*@-]|\{(?:[^{}"'`$\\]|\$\w+|"(?:[^"`$\\]|\$\w+)*")*\})""")
_REDIRECT = re.compile(r"&>>?|<<<|<<|<>|>>|>\||>&|<&|<|>")
#: The words that open and close a branch, a loop, a group or a function, in the text between `_PARTS`, and each `unset`.
_FLOW = re.compile(r"""(?P<opens>(?<![^\s;&|()])(?:if|for|while|until|case|select|\{)(?![^\s;&|()])|\()
                       |(?P<closes>(?:\A|[\n;])[ \t]*(?:fi|done|esac|\})(?![^\s;&|()])|\))
                       |(?P<unset>(?<![^\s;&|()])unset(?![^\s;&|()]))""", re.X)
#: The words after an `unset`, over continued lines.
_NAMES = re.compile(r"(?:(?:[ \t]|\\\n)+-?\w+)*")
#: In a substitution, the word may start a `case`, and the `)` of its pattern reads as the substitution's end.
_CASE = re.compile(r"(?<![\w-])case(?![\w-])")
_HEADER = re.compile(r"#\s*(Done when|Review by):(.*)")


class JobFile(NamedTuple):
    about: str               # the other comment lines, as one
    headers: dict[str, str]  # "Done when" and "Review by", as far as the file has them; the last of two wins
    values: dict[str, str]   # each variable the file sets, the last of two; "$NAME" for one set where it may not run
    own: str = ""            # the shell that runs when the file is sourced: no comment, and an `x` for a prompt or a command that runs nothing


def _unquoted(word: str, values: dict[str, str]) -> str:
    def plain(found: re.Match[str]) -> str:
        if found["escaped"]:
            return found["escaped"].strip("\n")
        return RUN if found["run"] else values.get(found["name"] or found["braced"], found[0])

    def piece(found: re.Match[str]) -> str:
        if found["single"] is not None:
            return found["single"]
        if found["escaped"] is not None:
            return found["escaped"].strip("\n")
        return _FILLED.sub(plain, found["bare"] or found["double"][1:-1])
    return _PIECES.sub(piece, word)


def _case_inside(part: str) -> bool:
    """Whether a `$( )` that bash runs in `part` holds the word `case`."""
    return any(run["run"] and _CASE.search(run["run"].replace("\\\n", "")) for piece in _PIECES.finditer(part)
               for run in _FILLED.finditer(piece["bare"] or piece["double"] or ""))


def read(text: str) -> JobFile:
    """`text` as a `JobFile`; ValueError for a quote left open, which bash refuses too, for a file with a heredoc,
    whose text is not told from the file's own lines, and for a value whose end is not told."""
    about, headers = [], {}
    values: dict[str, str] = {}
    own, last, code = "", 0, ""  # `code` is the command so far: comments left out, an `x` for each string and setting
    opened: list[str] = []  # the words of `_FLOW` still open

    def command(so_far: str) -> str:
        """The command `so_far` ends in; a line that ends in `&&` or `|` goes on in the next one."""
        return re.split(r"[;\n]", re.sub(r"(&&|\|&?)\s+", r"\1 ", so_far))[-1]

    def sure(before: str, end: int) -> bool:
        """Whether the words up to `end` run each time: outside each branch, and a command of their own."""
        return not opened and before.strip() in ("", "export") and text[end:].partition("\n")[0].strip()[:1] in ("", "#", ";")

    def refuse(at: int, why: str) -> None:
        raise ValueError("it has a heredoc, which this page does not read" if _HEREDOC.search(text[at:].split("\n", 1)[0]) else why)

    for part in _PARTS.finditer(text):
        for word in _FLOW.finditer(text, last, part.start()):
            if word["opens"]:
                opened.append(word["opens"])
            elif word["closes"]:
                if opened and (word["closes"] != ")" or opened[-1] == "("):  # else it ends the pattern of a `case`
                    opened.pop()
            elif (names := _NAMES.match(text, word.end())) and "-f" not in names[0].split():
                if re.match(r"#|[ \t]*[^\s;&|()<>#]", text[names.end():]):  # a # that touches a name is part of it
                    refuse(word.start(), f"the names of an unset on line {text.count(chr(10), 0, word.start()) + 1} are not told")
                runs = sure(command(code + text[last:word.start()]), names.end())
                for name in set(re.findall(r"(?<![\w-])\w+", names[0])) & set(values):
                    if runs:
                        del values[name]
                    else:
                        values[name] = f"${name}"
        between = text[last:part.start()]
        code, last = command(code + between), part.end()
        before = code
        code += "" if part["comment"] or part[0] == "\\\n" else "x"
        bare = "" if part["comment"] else re.sub(r"\\.", "", part[0], flags=re.S)
        own += between + ("" if part["comment"] else f"{part['name']}=x" if part["name"] in ("JOB_PROMPT", "JOB_COMMAND") and not _NESTED.search(bare) else part[0])
        if bare == "<<" or _NESTED.search(bare) and _HEREDOC.search(bare):
            raise ValueError("it has a heredoc, which this page does not read")
        if part[0] == "\\\n" and re.match(r"\w\\\n\w", text[max(0, part.start() - 1):]):  # it may be a word of `_FLOW`
            refuse(part.start(), f"a word on line {text.count(chr(10), 0, part.start()) + 1} is split over two lines")
        if part["open"]:
            refuse(part.start(), f"a quote opened on line {text.count(chr(10), 0, part.start()) + 1} is never closed")
        if part["lost"] or not part["comment"] and _case_inside(part[0]):
            refuse(part.start(), f"the end of a substitution on line {text.count(chr(10), 0, part.start()) + 1} is not told")
        if part["name"]:
            if text[part.end():part.end() + 1] in tuple("($`"):
                refuse(part.start(), f"the end of the value of {part['name']} is not told")
            if not sure(before, part.end()):  # only a run knows its value
                values[part["name"]] = f"${part['name']}"
                continue
            values[part["name"]] = (values.get(part["name"], "") if part["more"] else "") + _unquoted(part["word"], values)
        elif part["comment"] and text[part.start() - 1:part.start()] in ("", "\n"):
            header = _HEADER.match(part["comment"])
            if header:
                headers[header[1]] = header[2].strip()
            else:
                about.append(part["comment"].lstrip("# ").strip())
    return JobFile(" ".join(filter(None, about)), headers, values, own)


def commands(text: str) -> list[list[str]]:
    """The words of each simple command in shell `text`, those of its `$( )` and `( )` included, in the order they end.
    A redirection is left out; a value only a run knows is ONE or MANY. ValueError where the words cannot be told."""
    found: list[list[str]] = []

    def expansion(at: int, mark: str) -> tuple[str, int]:
        variable, after = _VARIABLE.match(text, at), text[at + 1:at + 2]
        if text[at] == "$" and (after in " \t\r\n" or mark == ONE and after in "\"'"):
            return "$", at + 1  # a lone $ is itself
        if variable:
            return MANY if re.match(r"\$\{?[@*]|\$\{\w+\[[@*]\]", variable[0]) else mark, variable.end()
        if text.startswith("$((", at):  # arithmetic, whose two last `)` touch; else a substitution that starts with a `( )`
            end, depth = at + 3, 2
            while depth and text[end:end + 1] not in ("", '"', "'") and (depth > 1 or text[end] == ")"):
                if text[end] in "$`":
                    end = expansion(end, ONE)[1]
                else:
                    depth, end = depth + {"(": 1, ")": -1}.get(text[end], 0), end + 1
            if not depth:
                return mark, end
        if text.startswith("$(", at):
            return mark, script(at + 2, ")")
        raise ValueError(f"its shell uses {'a backtick' if text[at] == '`' else 'a $ form'} this page does not read")

    def quoted(at: int) -> tuple[str, int]:
        out = ""
        while at < len(text) and text[at] != '"':
            if text[at] == "\\" and text[at + 1:at + 2] in tuple('$`"\\\n'):
                piece, at = text[at + 1].strip("\n"), at + 2
            elif text[at] in "$`":
                piece, at = expansion(at, ONE)
            else:
                piece, at = text[at], at + 1
            out += piece
        if at >= len(text):
            raise ValueError("a quote in its command is never closed")
        return out, at + 1

    def script(at: int, end: str) -> int:
        words: list[str] = []
        cases = 0                # the `case` still open here: a `)` ends a pattern
        word: str | None = None  # None between words: '' is a word
        target = False           # the next word is a redirection's
        while True:
            char = text[at:at + 1]
            redirect = _REDIRECT.match(text, at)
            if not char or char in " \t\r\n;&|()" or redirect:
                # Digits that touch a redirection are its file descriptor.
                if word is not None and not target and not (redirect and char in "<>" and word.isdigit()):
                    words.append(word)
                target, word = target and word is None, None
            if redirect:
                if redirect[0] == "<<":
                    raise ValueError("its shell has a heredoc, which this page does not read")
                target, at = True, redirect.end()
            elif not char or char in "\n;&|()":
                if target or char == "(" and text[at - 1:at] in ("<", ">"):
                    raise ValueError("its shell has a redirection this page does not read")
                if words:
                    if words[0] == "esac":
                        cases = max(0, cases - 1)
                    elif "case" in words and "in" in words:
                        cases += 1
                    found.append(words)
                    words = []
                if char == "(":
                    at = script(at + 1, ")")
                elif char == ")" and cases:
                    at += 1
                elif char in ("", ")"):
                    if char != end:
                        raise ValueError("its shell has a parenthesis with no partner")
                    return at + 1
                else:
                    at += 1
            elif char in " \t\r":
                at += 1
            elif char == "#" and word is None:
                at = text.find("\n", at) if "\n" in text[at:] else len(text)
            elif text.startswith("\\\n", at):
                at += 2
            else:
                if char == "'":
                    close = text.find("'", at + 1)
                    if close < 0:
                        raise ValueError("a quote in its command is never closed")
                    piece, at = text[at + 1:close], close + 1
                elif char == '"':
                    piece, at = quoted(at + 1)
                elif char in "$`":
                    piece, at = expansion(at, MANY)
                elif char == "\\":
                    piece, at = text[at + 1:at + 2], at + 2
                else:
                    piece, at = char, at + 1
                word = (word or "") + piece

    try:
        script(0, "")
    except RecursionError:
        raise ValueError("its shell nests too deep to read") from None
    return found
