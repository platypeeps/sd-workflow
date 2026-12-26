"""The forge a checkout's origin names (sd:15772): the one table of a provider's addresses. GitHub is the first
provider; another forge is one more row (operator 2026-12-24: the framework must be able to change provider)."""

from __future__ import annotations

import functools
import subprocess
from urllib.parse import quote

#: Each provider's new-issue page, by `sd_db.repos.RemoteIdentity.kind`; `{body}` is the prefilled text.
NEW_ISSUE = {"github": "https://github.com/{owner}/{name}/issues/new?body={body}"}
#: What the page prefills: the dashboard page alone. The shell puts the page's name where `PAGE` stands.
PAGE = "__PAGE__"
BODY = f"Dashboard page: {PAGE}\n\nWhat happened:\n\nWhat I expected:\n"


@functools.lru_cache(maxsize=64)
def feedback_url(checkout: str) -> str | None:
    """Where feedback about the code in `checkout` goes: its origin's new-issue page, or None for no origin or a
    provider with no row. Read once per checkout: an origin does not move while the dashboard runs."""
    from sd_db import repos

    try:
        done = subprocess.run(["git", "-C", checkout, "config", "--get", "remote.origin.url"],
                              capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = repos.parse_remote(done.stdout.strip() or None)
    page = NEW_ISSUE.get(found.kind)
    if not (page and getattr(found, "owner", None) and getattr(found, "name", None)):
        return None
    return page.format(owner=quote(found.owner), name=quote(found.name), body=quote(BODY))
