"""What a cron job's file (`<name>.job`) states, read as text: the file is shell, and nothing here runs it.

`cron-jobs.sh` sources the file. This reads its comment lines, the two header lines `# Done when: <text>` and
`# Review by: YYYY-MM-DD`, and its plain settings: `NAME=value` on its own, unquoted as bash does, with a `$NAME` that the
file sets above filled in and any other left as written. Any other shell can change each setting, so with one such line no
setting is told (sd:16539). Stdlib only: `dashboard/collectors.py` loads it by path, without the rest of `sd_db`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import NamedTuple

#: What `words` puts for a value only a run knows.
ONE = "\0"
_BRACED = r"""\$\{(?!\w+:?=)[^{}"'`\\(]*\}"""  # `${NAME:=text}` sets NAME
_VARIABLE = rf"{_BRACED}|\$(?:\w+|[@*#?!$-])"
#: One part of a word whose end is sure: no substitution, and no shell sign outside a string.
_PART = rf"""(?:'[^']*'|"(?:\\.|{_BRACED}|\$(?![({{\[])|[^"\\$`])*+"|\\.|{_BRACED}|\$(?![({{\['"])|[^\s;&|<>()'"\\$`{{}}])"""
_FLAGS = re.A | re.S | re.X
_LINE = re.compile(rf"""[ \t]*(?:(?P<comment>\#[^\n]*)
                        |(?:(?:export[ \t]+)?(?P<name>[A-Za-z_]\w*)=(?P<word>{_PART}*+)|(?P<verb>export|unset)(?P<names>(?:(?:[ \t]|\\\n)+[A-Za-z_]\w*)+))(?:[ \t]+\#[^\n]*)?
                        )?[ \t]*(?:\n|\Z)""", _FLAGS)
_COMMAND = re.compile(rf"(?:[ \t]|\\\n)*+(?!\#)({_PART}++)", _FLAGS)
_PIECES = re.compile(rf"""'(?P<single>[^']*)'|\\(?P<escaped>.)|"(?P<double>(?:\\.|[^"\\])*)"|(?P<variable>{_VARIABLE})|(?P<bare>.)""", _FLAGS)
_IN_DOUBLE = re.compile(rf"""\\(?P<escaped>[$`"\\\n])|(?P<variable>{_VARIABLE})""", _FLAGS)
_HEADER = re.compile(r"#\s*(Done when|Review by):(.*)")


class JobFile(NamedTuple):
    about: str               # the other comment lines, as one
    headers: dict[str, str]  # "Done when" and "Review by", as far as the file has them; the last of two wins
    values: dict[str, str]   # each variable the file sets, the last of two; none where `unread` is set
    unread: str = ""         # why the settings are not told; the comments are those above that line


def _unquoted(word: str, variable: Callable[[str, bool], str]) -> str:
    """`word` as bash unquotes it; `variable` gives the text for a variable, told whether a string holds it."""
    def piece(found: re.Match[str]) -> str:
        if found["double"] is not None:
            return _IN_DOUBLE.sub(lambda one: variable(one[0], True) if one["variable"] else one["escaped"].strip("\n"), found["double"])
        if found["variable"]:
            return variable(found[0], False)
        return (found["escaped"] or "").strip("\n") or found["single"] or found["bare"] or ""
    return _PIECES.sub(piece, word)


def read(text: str) -> JobFile:
    """`text` as a `JobFile`."""
    about: list[str] = []
    headers: dict[str, str] = {}
    values: dict[str, str] = {}
    at = 0
    while at < len(text):
        line = _LINE.match(text, at)
        if not line:
            told = {name: value for name, value in headers.items() if f"{name}:" not in text[at:]}  # a later one may win
            return JobFile(" ".join(filter(None, about)), told, {}, f"line {text.count(chr(10), 0, at) + 1} of its file is more than a comment or a plain setting")
        if line["name"]:
            values[line["name"]] = _unquoted(line["word"], lambda name, _: values.get(name.strip("${}"), name))
        elif line["verb"] == "unset":
            for name in re.findall(r"\w+", line["names"]):
                values.pop(name, None)
        elif line["comment"] and text[at] == "#":
            if header := _HEADER.match(line["comment"]):
                headers[header[1]] = header[2].strip()
            else:
                about.append(line["comment"].lstrip("# ").strip())
        at = line.end()
    return JobFile(" ".join(filter(None, about)), headers, values)


def words(text: str) -> list[str]:
    """The words of `text`, one plain shell command; a value only a run knows is ONE. ValueError for any other shell: a
    list, a pipe, a group, a redirection, a substitution, or a variable outside a string, which may be any number of words."""
    def variable(name: str, quoted: bool) -> str:
        if not quoted:
            raise ValueError("the command has a variable outside quotes, which may be any number of words")
        return ONE

    found, at, text = [], 0, text.strip(" \t\n")
    while at < len(text):
        word = _COMMAND.match(text, at)
        if not word:
            raise ValueError("the command is more than one plain command")
        found.append(_unquoted(word[1], variable))
        at = word.end()
    return found
