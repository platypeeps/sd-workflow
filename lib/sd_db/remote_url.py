"""An origin URL less the credentials it carries (sd:15360): what a repo row stores and lists.

`repos.add` and `repos.detect` store an origin through `without_credentials`, and
`repos.parse_remote` reads one through it, so a checkout's origin with a token
names the row stored without it. Migration 066 applies the same rule to the rows
stored before.
"""

from __future__ import annotations

import re

#: `scheme://` and what follows it: the URL form whose authority can carry credentials.
_URL_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)(.*)$", re.DOTALL)


def without_credentials(remote: str | None) -> str | None:
    """`remote` with the credentials its URL form carries removed (sd:15360).

    An http(s) URL loses its whole user part: a token rides there as the
    user (`https://TOKEN@host/o/r`) or as the password, and the server, not
    the user, names the repository. Any other scheme keeps its user, which
    ssh needs, and loses a password. The scp-like form and a path carry
    none. The authority ends at the first `/`, `?` or `#`, and its last `@`
    ends the user part. Migration 066 applies the same rule to stored rows.
    """
    found = _URL_SCHEME.match(remote or "")
    if found is None:
        return remote
    head, rest = found.groups()
    end = min((at for at in (rest.find(char) for char in "/?#") if at >= 0), default=len(rest))
    userinfo, at, host = rest[:end].rpartition("@")
    if not at:
        return remote
    user = "" if head.lower() in ("http://", "https://") else userinfo.partition(":")[0]
    if user == userinfo:
        return remote
    return head + (f"{user}@" if user else "") + host + rest[end:]
