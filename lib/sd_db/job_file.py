"""What a cron job's file (`<name>.job`) states, read as text: the file is shell, and nothing here runs it.

`cron-jobs.sh` sources the file. This reads the same words: its comment lines, the two header lines
`# Done when: <text>` and `# Review by: YYYY-MM-DD`, and each variable it sets as bash unquotes it, with a `$NAME` that the
file sets above filled in and any other left as written. `commands` splits a shell command into words. Stdlib only:
`dashboard/collectors.py` loads it by path, without the rest of `sd_db`.
"""

from __future__ import annotations

import re
from typing import NamedTuple

_STRING = r"""\\.|'[^']*'|"(?:\\.|[^"\\])*\""""
#: What stands in a `$( )`, parentheses four deep.
_INSIDE = rf"""(?:{_STRING}|[^()'"\\])*"""
for _ in range(4):
    _INSIDE = rf"""(?:{_STRING}|[^()'"\\]|\({_INSIDE}\))*"""
_WORD = rf"""(?:{_STRING}|\$\({_INSIDE}\)|[^\s;&|<>()'"\\])*"""
#: Strings are matched whole, so a `#` or a `NAME=` inside one is its text. `open` is a quote with no end.
_PARTS = re.compile(rf"""(?<![^\s;&|()])(?:(?P<comment>\#[^\n]*)|(?P<name>[A-Za-z_]\w*)(?P<more>\+?)=(?P<word>{_WORD}))
                         |\\.|'[^']*'|"(?:\\.|[^"\\])*"|(?P<open>['"])|(?<!<)<<(?!<)""", re.S | re.X)
#: A string with a command in it; from there on quotes may not pair as they look, so `<<` in any string counts.
_NESTED, _HEREDOC = re.compile(r"\$\(|`"), re.compile(r"(?<!<)<<(?!<)")
_PIECES = re.compile(r"""'([^']*)'|"((?:\\.|[^"\\])*)"|\\(.)|([^'"\\]+)""", re.S)
#: Inside double quotes: an escaped character, else a variable's name. Bare text holds no backslash.
_FILLED = re.compile(r'''\\([$`"\\\n])|\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)\})''')
#: What `commands` puts for a value only a run knows: within one word (quoted), or as any number of words (not quoted).
ONE, MANY = "\0", "\1"
_VARIABLE = re.compile(r"""\$(?:\w+|[?$!#*@-]|\{(?:[^{}"'`$\\]|\$\w+)*\}|\(\([^()]*\)\))""")
_REDIRECT = re.compile(r"&>>?|<<<|<<|<>|>>|>\||>&|<&|<|>")
_HEADER = re.compile(r"#\s*(Done when|Review by):(.*)")


class JobFile(NamedTuple):
    about: str               # the other comment lines, as one
    headers: dict[str, str]  # "Done when" and "Review by", as far as the file has them; the last of two wins
    values: dict[str, str]   # each variable the file sets; the last of two wins, as in bash


def _unquoted(word: str, values: dict[str, str]) -> str:
    def plain(found: re.Match[str]) -> str:
        return found[1].strip("\n") if found[1] else values.get(found[2] or found[3], found[0])

    def piece(found: re.Match[str]) -> str:
        single, double, escaped, bare = found.groups()
        if single is not None:
            return single
        return escaped.strip("\n") if escaped is not None else _FILLED.sub(plain, bare if double is None else double)
    return _PIECES.sub(piece, word)


def read(text: str) -> JobFile:
    """`text` as a `JobFile`; ValueError for a quote left open, which bash refuses too, and for a file with a heredoc,
    whose text is not told from the file's own lines."""
    about, headers, nested = [], {}, False
    values: dict[str, str] = {}
    for part in _PARTS.finditer(text):
        bare = "" if part["comment"] else re.sub(r"\\.", "", part[0], flags=re.S)
        nested = nested or bool(_NESTED.search(bare))
        if _HEREDOC.search(bare) and (nested or bare == "<<"):
            raise ValueError("it has a heredoc, which this page does not read")
        if part["open"]:
            raise ValueError(f"a quote opened on line {text.count(chr(10), 0, part.start()) + 1} is never closed")
        if part["name"]:
            if text[part.end():part.end() + 1] == "(" or "`" in re.sub(_STRING, "", part["word"], flags=re.S):
                raise ValueError(f"the value of {part['name']} uses a shell form this page does not read")
            values[part["name"]] = (values.get(part["name"], "") if part["more"] else "") + _unquoted(part["word"], values)
        elif part["comment"] and text[part.start() - 1:part.start()] in ("", "\n"):
            header = _HEADER.match(part["comment"])
            if header:
                headers[header[1]] = header[2].strip()
            else:
                about.append(part["comment"].lstrip("# ").strip())
    return JobFile(" ".join(filter(None, about)), headers, values)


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
                    found.append(words)
                    words = []
                if char == "(":
                    at = script(at + 1, ")")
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
