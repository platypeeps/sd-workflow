"""A stand-in for the research plugin's `sd_research_publish` (sd:13594): what `sd_dashboard.publishing` reads and calls.

The engine ships with the plugin and is tested there. Core's tests load this instead, so they need no plugin.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

QUEUE = Path("/nonexistent/pending-mirror-syncs")
IMAGE_MARKER = "{{archify-image}}"


def loaded():
    """A patcher that answers `import sd_research_publish` with this module."""
    return mock.patch.dict(sys.modules, {"sd_research_publish": sys.modules[__name__]})


def receipts() -> Path:
    return QUEUE.with_name(QUEUE.name + "-receipts")


def _record(repo: Path) -> Path:
    done = subprocess.run(["git", "rev-parse", "--git-path", "sd-research-conf.sha256"], cwd=repo,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True)
    return Path(repo) / done.stdout.strip()


def conf_trusted(repo: Path, source: bytes) -> bool:
    record = _record(repo)
    return record.is_file() and record.read_text(encoding="utf-8") == hashlib.sha256(source).hexdigest()


def trust_conf(repo: Path, source: bytes) -> None:
    _record(repo).write_text(hashlib.sha256(source).hexdigest(), encoding="utf-8")


def enqueue_trash(repo: Path, document: str, destination: str, *, designated: str = "", item=None, url: str = ""):
    """The engine's three answers: refused on an unreadable request, nothing to trash, or the trash queued."""
    path = QUEUE / f"{Path(repo).name}.{document}.{destination}.json"
    if path.exists():
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return "", f"trash: {path} is not a readable request, so whether a copy exists is not known; nothing queued"
    if not (designated or url or path.exists()):
        return "nothing", f"trash: {document}: nothing to trash"
    QUEUE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"action": "trash", "page": designated, "url": url, "item": item}), encoding="utf-8")
    return "queued", f"trash: queued {document}"


def enqueue_briefs(connection, items=None) -> list[str]:
    return []


def enqueue_pieces(connection, items=None) -> list[str]:
    return []
