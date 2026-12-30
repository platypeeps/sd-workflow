"""Notes (sd:2120): the last week, a day at a time: merges and items done and opened, from the records Activity reads,
and each day's daily note from the Obsidian vault (sd:3426). The inbox mail and the runner runs left the page (sd:5289).
Quick notes (sd:2549) are store items of the writing plugin's `quick-note` kind, listed and kept through `sd store`
(notes_screen); with no plugin that declares it the page offers none (sd:16366).
The daily note comes with the built-in Vault plugin (sd:15850): with Vault off no day carries one and the vault is not read.

A built-in plugin since sd:16346. `sd_dashboard.notes_screen` stays in the core, as `run_actions` and other plugins import it."""

from __future__ import annotations

from sd_dashboard.v2.pages import Api, Page


def _read(read):
    from sd_dashboard import notes_screen, v2

    return notes_screen.document(read.connection, now=read.now, vault=v2.SECTIONS.get("Learning") == "/vault/learning")


def _quick(read):
    from sd_dashboard import notes_screen

    try:
        return {"notes": notes_screen.quick_notes()}
    except notes_screen.KindMissing as problem:
        return {"notes": [], "unknown": str(problem)}
    except ValueError as problem:
        return 503, {"error": str(problem)}


def _keep(payload, principal):
    from sd_dashboard import notes_screen

    # The rules are checked here, before the server opens the database, so a refused note never starts sd.
    if set(payload) != {"text"}:
        raise ValueError("Send the quick note's text only.")
    text = notes_screen.quick_text(payload["text"])
    return lambda connection: notes_screen.quick_add(text)


PAGE = Page(
    section="Notes",
    routes=("/notes",),
    html="notes.html",
    item="sd:2120",
    api=(Api("/api/notes", _read), Api("/api/notes/quick", _quick), Api("/api/notes/quick/add", write=_keep)),
)
