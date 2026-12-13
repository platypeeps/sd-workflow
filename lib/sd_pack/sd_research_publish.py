"""Register a research repo with the dashboard, and queue its outward mirrors.

The publication contract is
`skills/_shared/references/publication-contract.md`; this is the half of it a
script can carry out. Two jobs, both run at the end of `render`:

1. **Register.** Write a `root|key|label|directory` line to the dashboard's
   `documents.conf` for a directory the dashboard cannot find on disk. The
   file is in the machine's config directory, not the dashboard checkout;
   `dashboard_config` says where. The dashboard finds `docs/dashboard/` by
   itself and takes its name from the workflow database, so that default
   location gets no line. The dashboard reads that file and never writes it,
   so nothing here touches the dashboard's own source.

2. **Enqueue.** For each document designated for a destination in
   `DESTINATIONS`, write a sync request naming the document, its container, the
   page or file to update and the source revision. Rendering runs in a git hook
   and in CI, neither of which can reach an MCP server, and the pack holds no
   credential for any destination -- so a render never calls one and does not
   try. An agent session drains the queue.

One queue for every destination rather than one queue each, and one request
file per document *per destination*: a document designated for two places is
two independent pieces of outstanding work, and either can drain while the
other waits. The filename carries the repo, the document and the destination,
so a re-render overwrites the pending request rather than queueing a second --
and a re-render of an unchanged document writes nothing at all, pending or
drained, because a receipt beside the queue remembers what was last queued.

A request that is never drained stays on disk: the queue does not expire,
because an expiring queue reports a mirror as done that was never written.

The verbs live in the `sd_research_publish_*` modules beside this one
(pack sd:11310); this module keeps `publish_main`.
"""

from __future__ import annotations

import contextlib as contextlib
import fcntl as fcntl
import hashlib as hashlib
import html as html
import json as json
import os as os
import re as re
import shutil as shutil
import subprocess as subprocess
import sys
import tempfile as tempfile
import urllib.request  # noqa: F401 - callers reach and patch `urllib.request` through this module
import uuid as uuid
from collections.abc import Callable as Callable
from collections.abc import Iterator as Iterator
from collections.abc import Mapping as Mapping
from pathlib import Path
from typing import Any as Any
from typing import NamedTuple as NamedTuple
from urllib.parse import quote as quote
from urllib.parse import unquote as unquote
from urllib.parse import urlsplit as urlsplit

from sd_lib import git_output as git_output
from sd_lib import import_sd_db as import_sd_db
from sd_lib import main_worktree_root as main_worktree_root
from sd_research_publish_base import BY_NAME as BY_NAME
from sd_research_publish_base import CONF_DIGEST as CONF_DIGEST
from sd_research_publish_base import DASHBOARD_CONFIG as DASHBOARD_CONFIG
from sd_research_publish_base import DASHBOARD_DIR as DASHBOARD_DIR
from sd_research_publish_base import DATABASE_HOME as DATABASE_HOME
from sd_research_publish_base import DESTINATIONS as DESTINATIONS
from sd_research_publish_base import ENVIRON as ENVIRON
from sd_research_publish_base import KEY as KEY
from sd_research_publish_base import MIRROR_DRY_RUN as MIRROR_DRY_RUN
from sd_research_publish_base import NOTION_ID as NOTION_ID
from sd_research_publish_base import NOTION_SCOPES as NOTION_SCOPES
from sd_research_publish_base import QUEUE as QUEUE
from sd_research_publish_base import SETTING_VARIABLES as SETTING_VARIABLES
from sd_research_publish_base import TRIGGER_ENV as TRIGGER_ENV
from sd_research_publish_base import TRUSTED_CONF as TRUSTED_CONF
from sd_research_publish_base import _shown as _shown
from sd_research_publish_base import canonical_branch as canonical_branch
from sd_research_publish_base import conf_trusted as conf_trusted
from sd_research_publish_base import dashboard_config as dashboard_config
from sd_research_publish_base import execute_conf
from sd_research_publish_base import notion_id as notion_id
from sd_research_publish_base import project_label as project_label
from sd_research_publish_base import publish_refusal as publish_refusal
from sd_research_publish_base import register_root as register_root
from sd_research_publish_base import repo_home as repo_home
from sd_research_publish_base import repo_key as repo_key
from sd_research_publish_base import revision as revision
from sd_research_publish_base import trust_conf as trust_conf
from sd_research_publish_delivery import delivered_main as delivered_main
from sd_research_publish_delivery import enqueue_trash as enqueue_trash
from sd_research_publish_delivery import mirror_delivered as mirror_delivered
from sd_research_publish_delivery import trash_request as trash_request
from sd_research_publish_hook import HOOK as HOOK
from sd_research_publish_hook import SUPERSEDED_HOOKS as SUPERSEDED_HOOKS
from sd_research_publish_hook import init_hook_main as init_hook_main
from sd_research_publish_images import IMAGE_MARKER as IMAGE_MARKER
from sd_research_publish_images import chrome as chrome
from sd_research_publish_images import images as images
from sd_research_publish_images import render_png as render_png
from sd_research_publish_images import upload_image as upload_image
from sd_research_publish_images import upload_main as upload_main
from sd_research_publish_queue import HELD as HELD
from sd_research_publish_queue import PIECE_FOLDERS as PIECE_FOLDERS
from sd_research_publish_queue import enqueue_briefs as enqueue_briefs
from sd_research_publish_queue import enqueue_pieces as enqueue_pieces
from sd_research_publish_queue import enqueue_rows as enqueue_rows
from sd_research_publish_queue import exit_status, publish
from sd_research_publish_queue import piece_accounts as piece_accounts
from sd_research_publish_queue import read_channels as read_channels
from sd_research_publish_requests import drawn as drawn
from sd_research_publish_requests import enqueue as enqueue
from sd_research_publish_requests import plan_request as plan_request
from sd_research_publish_requests import project as project
from sd_research_publish_requests import project_main as project_main
from sd_research_publish_requests import row_request as row_request
from sd_research_publish_requests import row_request_name as row_request_name
from sd_research_publish_requests import write_request as write_request
from sd_research_publish_targets import GITHUB_ORIGIN as GITHUB_ORIGIN
from sd_research_publish_targets import TRASH as TRASH
from sd_research_publish_targets import ignore_dashboard as ignore_dashboard
from sd_research_publish_targets import load_record as load_record
from sd_research_publish_targets import mirror_fingerprint as mirror_fingerprint
from sd_research_publish_targets import mirror_targets as mirror_targets
from sd_research_publish_targets import queue_lock_path as queue_lock_path
from sd_research_publish_targets import queue_locked as queue_locked
from sd_research_publish_targets import receipts as receipts
from sd_research_publish_targets import recorded as recorded
from sd_research_publish_targets import source_url as source_url
from sd_research_publish_text import BLOCK_KINDS as BLOCK_KINDS
from sd_research_publish_text import CODE as CODE
from sd_research_publish_text import RULE as RULE
from sd_research_publish_text import item_text as item_text
from sd_research_publish_text import opens as opens
from sd_research_publish_text import soft_wraps_joined as soft_wraps_joined
from sd_research_publish_text import verbatim as verbatim


def publish_main() -> int:
    """The `publish` verb. Named like `init_hook_main` and
    `sd_research_review.init_main`, not `main`: every `bin/` module carrying a
    `main` puts one more name the dead-code check cannot speak for into
    `tests/test_code_health.py`'s ambiguous set, and that ceiling is downward
    only.
    """
    repo = Path.cwd()
    ns = execute_conf(repo, "publish")
    if ns is None:
        print("no research.conf.py in %s" % repo, file=sys.stderr)
        return 2
    reports = publish(repo, ns.get("PROJECT"), ns.get("DOCS", []))
    for line in reports:
        print(line)
    return exit_status(reports)


if __name__ == "__main__":
    sys.exit(publish_main())
