"""What a repository's `preview` declaration may say (sd:15925).

`served`: `start`, the argument list that serves the preview, and `address`, where the operator opens it.
`none`: nothing runs. Both take `trains`: a preview item's id, then this repository's item its slices name.
The kinds `static` and `command` are not built.
"""

from __future__ import annotations

import re
from typing import Any

FIELDS = {"served": {"kind", "start", "address", "trains"}, "none": {"kind", "trains"}}
#: Bounds: arguments in `start`, characters in one argument or in `address`.
ARGUMENTS, TEXT = 64, 2000
ADDRESS = r"https?://[^\s/?#]+(?:[/?#]\S*)?"
#: An item id as a key spells it, and the largest one a value holds.
ITEM, LARGEST = r"[1-9][0-9]{0,17}", 10**18 - 1


def _text(value: Any) -> bool:
    return isinstance(value, str) and len(value) <= TEXT and "\x00" not in value


def _train_ids(trains: Any) -> bool:
    return isinstance(trains, dict) and all(
        isinstance(key, str) and re.fullmatch(ITEM, key) and type(item) is int and 0 < item <= LARGEST
        for key, item in trains.items())


def preview_problems(value: Any) -> list[str]:
    """Why `value` is not a `preview` declaration; empty when it is one."""
    where = "the preview declaration"
    if not isinstance(value, dict):
        return [f"{where} is a JSON object, not {type(value).__name__}"]
    kind = value.get("kind")
    if not isinstance(kind, str) or kind not in FIELDS:
        return [f"{where}: kind is served or none"]
    found = []
    if extra := sorted(str(key)[:40] for key in set(value) - FIELDS[kind]):
        found.append(f"{where}: a {kind} preview takes no {', '.join(extra)}")
    if kind == "served":
        start, address = value.get("start"), value.get("address")
        if not (isinstance(start, list) and 0 < len(start) <= ARGUMENTS and all(map(_text, start)) and start[0]):
            found.append(f"{where}: start is a list of 1 to {ARGUMENTS} arguments of at most {TEXT} characters")
        if not (isinstance(address, str) and _text(address) and address.isprintable() and re.fullmatch(ADDRESS, address)):
            found.append(f"{where}: address is an http or https URL of at most {TEXT} characters")
    if not _train_ids(value.get("trains", {})):
        found.append(f"{where}: trains maps a preview item id to this repository's item id")
    return found
