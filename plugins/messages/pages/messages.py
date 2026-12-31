"""Messages (sd:11382): the watchers' original messages, one group per watcher, each with the summary the watcher keeps.

The page is the framework's (operator 2026-12-24, sd:15772), as the first built-in plugin (sd:16113). Each part that
declares `messages` feeds it, as Slack does (sd:15850): this read joins their answers, and Mark read posts to the source's
own `/api/<prefix>/read`. Each group carries its `source`, and its `area`, the owning plugin's, else Personal."""

from __future__ import annotations

from sd_dashboard.v2.pages import Api, Page


def _rows(value) -> bool:
    return isinstance(value, list) and all(isinstance(row, dict) for row in value)


def _fault(doc) -> str:
    """What the page could not draw of a source's answer, or ""."""
    if not isinstance(doc, dict) or not _rows(doc.get("watchers")):
        return "its answer has no list of watchers"
    for group in doc["watchers"]:
        if not (isinstance(group.get("watcher"), str) and type(group.get("unread")) is int
                and all(_rows(group.get(key)) for key in ("messages", "mentioned", "attention", "recent"))):
            return "a watcher of its answer has no name, no count or no list of messages"
    mentions, digest = doc.get("mentions"), doc.get("digest")
    if not (isinstance(doc.get("problems", []), list) and (digest is None or isinstance(digest, dict)) and (
            mentions is None or isinstance(mentions, dict) and isinstance(mentions.get("problems"), list))):
        return "its problems, mentions or digest are not in the form Messages reads"
    return ""


def _read(read):
    from sd_dashboard.places import owner_areas
    from sd_dashboard.v2 import CORE
    from sd_dashboard.v2 import pages as registry

    feeds = [(page, page.messages) for page in (*registry.PAGES[len(CORE):], *registry.PARTS) if page.messages is not None]
    areas = owner_areas()  # the one rule Tickets reads too (sd:15863)
    watchers, sources, failed = [], [], []
    for page, answer in feeds:
        try:
            doc = answer(read)
            if fault := _fault(doc):
                raise ValueError(fault)
            groups = [{**group, "source": page.prefix, "area": areas.get(group.get("owner"), "personal")} for group in doc["watchers"]]
        except Exception as error:  # noqa: BLE001 - one source's failure is said on the page and leaves the others
            failed.append(f"{page.section}: {type(error).__name__}: {error}")
            continue
        watchers += groups
        sources.append({"name": page.section, "problems": doc.get("problems", []),
                        **{key: doc.get(key) for key in ("list", "mentions", "digest")}})
    state, reason = "read", ""
    if not feeds:
        state, reason = "unset", "Nothing feeds Messages. Turn on Slack in Settings, under Plugins, then restart the dashboard."
    elif failed:
        state, reason = "partial" if sources else "down", "; ".join(failed)
    return {"state": state, "reason": reason, "watchers": watchers, "sources": sources}


PAGE = Page(
    section="Messages",
    routes=("/messages",),
    html="messages.html",
    item="sd:11382",
    api=(Api("/api/messages", _read),),
)
