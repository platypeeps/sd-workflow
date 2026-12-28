"""A plugin's own `state` rows, read and deleted by its prefix (sd:15994)."""

from __future__ import annotations

import re
import sqlite3

from .database import transaction
from .errors import SdDbError

#: The first word of each pack `watermark` key that holds a `:` (`today.PUSHED`, `sd_notify.UNSENT`): no plugin's rows.
PACK_ROWS = ("pushed", "unsent")


def _plugin_keys(prefix: str, under: str) -> tuple[int, str]:
    """The length and text every key of `prefix`'s rows under `under` starts with; a prefix no plugin has refuses."""
    if not isinstance(prefix, str) or not re.fullmatch(r"[a-z]{2,8}", prefix) or prefix in PACK_ROWS:
        raise SdDbError(f"{prefix!r} is not a plugin prefix: two to eight lowercase letters, and none of "
                        f"{', '.join(PACK_ROWS)}, whose rows are the pack's")
    start = f"{prefix}:{under}"
    return len(start), start


def plugin_rows(connection: sqlite3.Connection, prefix: str, under: str = "") -> list[sqlite3.Row]:
    """A plugin's own `watermark` rows, whose key starts with `<prefix>:<under>`, oldest first (sd:15994).

    `record_state(connection, "watermark", key="<prefix>:...", body=...)` writes one; `body` is the JSON it stored.
    """
    return list(connection.execute("SELECT key, timestamp, body FROM state WHERE kind = 'watermark' "
                                   "AND substr(key, 1, ?) = ? ORDER BY id", _plugin_keys(prefix, under)))


def drop_plugin_rows(connection: sqlite3.Connection, prefix: str, under: str = "") -> int:
    """Delete the rows `plugin_rows` reads for the same words, all or none, and say how many went. `under` is the
    start of a key, not a whole one: `flag:a` takes `flag:ab` too."""
    with transaction(connection):
        return connection.execute("DELETE FROM state WHERE kind = 'watermark' AND substr(key, 1, ?) = ?",
                                  _plugin_keys(prefix, under)).rowcount
