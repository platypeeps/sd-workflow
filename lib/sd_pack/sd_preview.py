"""What a repository's `preview` declaration may say (sd:15925).

`served`: `start`, the argument list that serves the preview, and `address`, where the operator opens it.
`none`: nothing runs. Both take `trains`: a preview item's id, then this repository's item its slices name.
The kinds `static` and `command` are not built.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

FIELDS = {"served": {"kind", "start", "address", "trains"}, "none": {"kind", "trains"}}
#: Bounds: arguments in `start`, characters in one argument or in `address`.
ARGUMENTS, TEXT = 64, 2000
#: `address`: a host name or a bracketed IPv6 address, then a port and a path; never a user name.
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
ADDRESS = (rf"https?://(?:\[(?P<six>[0-9A-Fa-f:.]+)\]|(?P<host>{LABEL}(?:\.{LABEL})*)\.?)"
           r"(?::(?P<port>[0-9]{1,5}))?(?:[/?#]\S*)?")
#: An item id as a key spells it, and the largest one a value holds.
ITEM, LARGEST = r"[1-9][0-9]{0,17}", 10**18 - 1


def _text(value: Any) -> bool:
    """A string the row can store: a surrogate does not encode as UTF-8."""
    return isinstance(value, str) and len(value) <= TEXT and not re.search(r"[\x00\ud800-\udfff]", value)


def _openable(address: Any) -> bool:
    """A URL whose host and port a browser can open."""
    if not (isinstance(address, str) and _text(address) and address.isprintable()):
        return False
    found = re.fullmatch(ADDRESS, address)
    if not found:
        return False
    try:
        if found["six"]:
            ipaddress.IPv6Address(found["six"])
        elif found["host"].rsplit(".", 1)[-1].isdigit():  # a number last is an IPv4 address or nothing
            ipaddress.IPv4Address(found["host"])
    except ValueError:
        return False
    return found["port"] is None or 0 < int(found["port"]) <= 65535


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
    if extra := sorted(str(key)[:40].encode(errors="backslashreplace").decode() for key in set(value) - FIELDS[kind]):
        found.append(f"{where}: a {kind} preview takes no {', '.join(extra)}")
    if kind == "served":
        start = value.get("start")
        if not (isinstance(start, list) and 0 < len(start) <= ARGUMENTS and all(map(_text, start)) and start[0]):
            found.append(f"{where}: start is a list of 1 to {ARGUMENTS} arguments, each UTF-8 text of at most {TEXT} characters")
        if not _openable(value.get("address")):
            found.append(f"{where}: address is an http or https URL of at most {TEXT} characters, "
                         "with a host, any port from 1 to 65535 and no user name")
    if not _train_ids(value.get("trains", {})):
        found.append(f"{where}: trains maps a preview item id to this repository's item id")
    return found
