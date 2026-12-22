"""The workflow database one command reads: its `--database`, else the machine's own (sd:14565).

`sd_lib.fleet_connection` opens it for each repository declaration and fleet
setting, so a command given `--database` reads its repository row from that
store alone, as it reads its ci and merge mode.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
from collections.abc import Iterator

_opened: pathlib.Path | None = None


def machine_store(database: pathlib.Path | str) -> bool:
    """Whether `database` names the machine's own store, which a caller may pass by its path."""
    import sd_lib  # noqa: PLC0415 - it imports this module

    library = sd_lib.import_sd_db().module
    return library is not None and os.path.realpath(database) == os.path.realpath(library.default_path())


def opened_database() -> pathlib.Path | None:
    """The store the running command opened, None for the machine's own."""
    return _opened


@contextlib.contextmanager
def opened(database: pathlib.Path | str | None) -> Iterator[None]:
    """Every read in the block asks `database`, a command's `--database`; None leaves the machine's own store."""
    global _opened
    before, _opened = _opened, pathlib.Path(database).absolute() if database and not machine_store(database) else None
    try:
        yield
    finally:
        _opened = before


def store_argv() -> list[str]:
    """What a child command takes to read the same store; nothing for the machine's own."""
    return ["--database", str(_opened)] if _opened else []
