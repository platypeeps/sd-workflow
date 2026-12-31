"""One workspace-mcp tool call, through `local-mail-intake`'s client, so the dashboard holds no Google token.

The research plugin's `sd_research_slides` replaces it (sd:16369). This copy serves plugins on interface 1, which import
it or ship a research plugin without that module; it goes when `INTERFACE_OLDEST` passes 1.
"""

from __future__ import annotations

from pathlib import Path

from . import notes_screen

__all__ = ["SLIDES_TIMEOUT", "attachments", "call"]

SLIDES_TIMEOUT = 120


def attachments() -> Path:
    """The folder workspace-mcp reads a `file_path` from: its attachment folder, at its default `WORKSPACE_ATTACHMENT_DIR`."""
    return Path.home() / ".workspace-mcp" / "attachments"


def call(url: str, tool: str, arguments: dict, what: str) -> str:
    """The tool's answer; `ConnectionError` when it did nothing, `LookupError` when whether it did is not known."""
    mi = notes_screen.mail_intake()
    client = mi.Mcp(url, timeout=SLIDES_TIMEOUT)
    try:
        try:
            client.connect()
        except Exception as error:  # noqa: BLE001 - nothing was sent, whatever broke
            raise ConnectionError(f"workspace-mcp at {url}: {error}") from None
        try:
            return client.call(tool, arguments)
        except mi.McpError as error:
            if str(error).startswith(f"{tool}: ") and "unparseable" not in str(error):
                raise ConnectionError(f"workspace-mcp refused {what}: {error}") from None
            raise LookupError(str(error)) from None
        except Exception as error:  # noqa: BLE001 - the call left; its answer did not come back
            raise LookupError(f"{error.__class__.__name__}: {error}") from None
    finally:
        notes_screen.close_session(url, client)
