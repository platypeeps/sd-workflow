"""The database a preview dashboard reads: a copy that follows the newest backup (sd:15925)."""

from __future__ import annotations

import sqlite3
import tempfile
from collections.abc import Sequence
from pathlib import Path

from .backup import (
    Newest,
    _check_restore,
    _install_newest,
    _install_restore,
    _stage_candidate,
)
from .database import connect, is_live
from .errors import BackupError, SdDbError


def refresh_copy(roots: Sequence[Path | str], target: Path | str, *, report=None) -> Newest:
    """Replace the database at `target`, a preview's copy, with the newest verified snapshot under `roots` (sd:15925).

    Only the database: no journal, configuration, lease or `restore` row, as
    a copy runs nothing. The snapshot is checked and migrated in a private
    file, so a failure before the install leaves the old copy. The install is
    one SQLite transaction and not a rename: a running preview holds the file
    open, and a renamed one would meet the old copy's WAL.
    """
    target = Path(target).expanduser()

    def install(local: Path, _origin: Path) -> Path:
        with tempfile.TemporaryDirectory(prefix="sd-refresh-") as stage:
            candidate = _stage_candidate(local, Path(stage))
            connection = connect(candidate, write=False)
            try:
                expected = _check_restore(connection)
            finally:
                connection.close()
            # Before the check: a path past a missing folder names no file until the folder is there (sd:16585).
            target.parent.mkdir(parents=True, exist_ok=True)
            # Last, as a link can change while the snapshot is read.
            if is_live(target):
                raise BackupError(f"{target} is the live database; name the preview's own copy")
            _install_restore(candidate, target, expected)
        return target

    try:
        return _install_newest(roots, report, install)
    except (sqlite3.Error, OSError, SdDbError, ValueError) as error:
        if isinstance(error, BackupError):
            raise
        raise BackupError(f"refresh refused, the old copy stays: {error}") from error
