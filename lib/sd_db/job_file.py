"""What a cron job's file (`<name>.job`) states, read as text: the file is shell, and nothing here runs it.

`cron-jobs.sh` sources the file. This reads the same words: its comment lines, the two header lines
`# Done when: <text>` and `# Review by: YYYY-MM-DD`, and each variable it sets as bash unquotes it, with a `$NAME` in it left
as written. Stdlib only: `dashboard/collectors.py` loads it by path, without the rest of `sd_db`.
"""

from __future__ import annotations

import re
from typing import NamedTuple

_WORD = r"""(?:\\.|'[^']*'|"(?:\\.|[^"\\])*"|[^\s;&|<>()'"\\])*"""
#: Strings are matched whole, so a `#` or a `NAME=` inside one is its text. `open` is a quote with no end.
_PARTS = re.compile(rf"""(?<![^\s;&|()])(?:(?P<comment>\#[^\n]*)|(?P<name>[A-Za-z_]\w*)=(?P<word>{_WORD}))
                         |\\.|'[^']*'|"(?:\\.|[^"\\])*"|(?P<open>['"])""", re.S | re.X)
_PIECES = re.compile(r"""'([^']*)'|"((?:\\.|[^"\\])*)"|\\(.)|([^'"\\]+)""", re.S)
_HEADER = re.compile(r"#\s*(Done when|Review by):(.*)")


class JobFile(NamedTuple):
    about: str               # the other comment lines, as one
    headers: dict[str, str]  # "Done when" and "Review by", as far as the file has them; the last of two wins
    values: dict[str, str]   # each variable the file sets; the last of two wins, as in bash


def _unquoted(word: str) -> str:
    def piece(found: re.Match[str]) -> str:
        single, double, escaped, bare = found.groups()
        if double is not None:
            return re.sub(r'\\([$`"\\\n])', lambda one: one[1].strip("\n"), double)
        return single if single is not None else bare if bare is not None else escaped.strip("\n")
    return _PIECES.sub(piece, word)


def read(text: str) -> JobFile:
    """`text` as a `JobFile`; ValueError for a quote left open, which bash refuses too."""
    about, headers, values = [], {}, {}
    for part in _PARTS.finditer(text):
        if part["open"]:
            raise ValueError(f"a quote opened on line {text.count(chr(10), 0, part.start()) + 1} is never closed")
        if part["name"]:
            values[part["name"]] = _unquoted(part["word"])
        elif part["comment"] and text[part.start() - 1:part.start()] in ("", "\n"):
            header = _HEADER.match(part["comment"])
            if header:
                headers[header[1]] = header[2].strip()
            else:
                about.append(part["comment"].lstrip("# ").strip())
    return JobFile(" ".join(filter(None, about)), headers, values)
