"""Where the dashboard's Feedback link goes (sd:15772): the forge a checkout's origin names. The provider's class in
`sd_db.forge.PROVIDERS` holds the address (sd:15845)."""

from __future__ import annotations

import functools
import subprocess

#: What the page prefills: the dashboard page alone. The shell puts the page's name where `PAGE` stands.
PAGE = "__PAGE__"
BODY = f"Dashboard page: {PAGE}\n\nWhat happened:\n\nWhat I expected:\n"


@functools.lru_cache(maxsize=64)
def feedback_url(checkout: str) -> str | None:
    """Where feedback about the code in `checkout` goes: its origin's new-issue page, or None for no origin or a
    provider with no class. Read once per checkout: an origin does not move while the dashboard runs."""
    from sd_db import forge, repos

    try:
        done = subprocess.run(["git", "-C", checkout, "config", "--get", "remote.origin.url"],
                              capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = repos.parse_remote(done.stdout.strip() or None)
    provider = forge.PROVIDERS.get(found.kind)
    return provider().new_issue_url(f"{found.owner}/{found.name}", BODY) if provider else None
