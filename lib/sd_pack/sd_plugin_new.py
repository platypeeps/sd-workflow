"""`sd plugin new PATH`: a starter plugin, ready to register (sd:15772).

It writes four files: the manifest, one dashboard page module, its HTML and its script. The page reads one setting of
the plugin's own and draws it, so a new plugin shows something the moment it is registered. Nothing is registered and
no existing file is replaced: the last line it prints is the `sd plugin add` to run.
"""

from __future__ import annotations

import html
import json
import pathlib
import re
import shlex
import sys
import tempfile
from typing import Any

import sd_lib
import sd_main_plugin
from sd_main_base import INTERFACE, RESERVED_PREFIXES, Refusal
from sd_main_manifest import NAME_LIMIT, validate_name

PREFIX = re.compile(r"[a-z]{2,8}")

PAGE = '''"""{name}, at /{prefix}: the plugin's one page. `_read` builds the document the page draws: put your own read there."""

from __future__ import annotations

from sd_dashboard.v2.pages import Api, Area, Page
from sd_db import writes


def _read(read):
    held = writes.read_settings(read.connection, ["{prefix}.greeting"])
    return {{"read": read.now, "greeting": held.get("{prefix}.greeting") or "Hello from {name}."}}


# `area` puts the page in the sidebar: a group (Now, Work, Knowledge or Fleet), or `after="<entry>"` to follow one.
PAGE = Page(section="{name}", routes=("/{prefix}",), html="{prefix}.html", item="plugin",
            api=(Api("/api/{prefix}/page", _read),), area=Area("package", group="Work"))
'''

HTML = '''<!doctype html>
<!-- {name}, at /{prefix}: the plugin's one page. {prefix}.js draws /api/{prefix}/page. -->
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{name} · system</title>
<link rel="stylesheet" href="/ui/fonts.css">
<link rel="stylesheet" href="/ui/tokens.css">
<script src="/ui/theme.js"></script>
<script src="/ui/markup.js"></script>
<link rel="stylesheet" href="/ui/shell.css">
</head>
<body data-page="{name}">
<script src="/ui/icons.js"></script>
<div class="shell">
  <main>
    <header class="head"><div>
      <h1>{name}</h1>
      <p id="subhead">Reading…</p>
    </div></header>
    <p id="greeting"></p>
  </main>
</div>
<script src="/ui/sections.js"></script>
<script src="/ui/{prefix}/{prefix}.js"></script>
<script src="/ui/shell.js"></script>
</body>
</html>
'''

SCRIPT = '''// {name}: draws /api/{prefix}/page. Each value is set as text, never as markup.
(() => {{
  const $ = id => document.getElementById(id);
  async function load() {{
    try {{
      const r = await fetch('/api/{prefix}/page', {{ headers: {{ Accept: 'application/json' }} }});
      const doc = await r.json().catch(() => null);
      if (!r.ok || !doc) throw new Error((doc && doc.error) || `HTTP ${{r.status}}`);
      $('subhead').textContent = 'The {name} plugin is installed.';
      $('greeting').textContent = doc.greeting;
    }} catch (err) {{
      $('subhead').textContent = `{name} did not read: ${{err.message}}`;
    }}
  }}
  document.addEventListener('DOMContentLoaded', load);
}})();
'''


def _put(root: pathlib.Path, relative: str, text: str) -> pathlib.Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _skipped(files: dict[str, str]) -> str:
    """Why the dashboard would skip the starter `files` make, or "" (sd:15862): its loader's own check of this
    plugin, built in a temporary folder, after the ones that are on here, as they hold their pages' names (sd:16346).
    Nothing is at the target yet, and the core's page addresses and section names are listed nowhere but in the core."""
    import importlib

    import sd_handoff_rows

    sd_handoff_rows.library()
    dashboard = str(pathlib.Path(__file__).resolve().parents[2] / "dashboard")
    sys.path.insert(0, dashboard)
    try:
        pages = importlib.import_module("sd_dashboard.v2.plugins")
        with tempfile.TemporaryDirectory() as built:
            for relative, text in files.items():
                _put(pathlib.Path(built), relative, text)
            on = sd_main_plugin.described(sd_main_plugin.registry(sd_lib.machine_config()))
            pages.install([*on, sd_main_plugin.describe(built)])
        return next((str(row["why"]) for row in pages.SKIPPED if row["root"] == built), "")
    finally:
        sys.path.remove(dashboard)


def plugin_new(args: Any) -> int:
    root = pathlib.Path(args.path).expanduser().resolve()
    prefix = args.prefix or re.sub(r"[^a-z]", "", root.name.lower())[:8]
    name = (args.name or root.name.replace("-", " ").replace("_", " ").strip().title() or prefix).strip()
    if not PREFIX.fullmatch(prefix):
        print(f"sd plugin new: {prefix!r} is not a prefix: 2 to 8 lower-case letters; pass --prefix", file=sys.stderr)
        return 2
    if prefix in RESERVED_PREFIXES:  # `sd plugin add` refuses these, so the starter could never be registered
        print(f"sd plugin new: {prefix!r} is reserved by the backbone; pass --prefix", file=sys.stderr)
        return 2
    held = sd_main_plugin.scan(sd_main_plugin.registry(sd_lib.machine_config()), prefix)
    if prefix in held:  # `add` refuses it too, a built-in's while that is on (sd:16346)
        print(f"sd plugin new: prefix {prefix!r} is already registered by {held[prefix][0].parent}; pass --prefix", file=sys.stderr)
        return 2
    # Every quote: the script holds the name in a '...' string and in a `...` template, the page module in a "..." one.
    # The rest is the manifest's own rule for a name (sd:15862): what `sd plugin add` refuses is not written here.
    refused = any(mark in name for mark in '"\'`\\{}')
    try:
        validate_name({"name": name})
    except Refusal:
        refused = True
    if refused:
        print(f"sd plugin new: the name is one line of up to {NAME_LIMIT} characters, with no quote, backslash, brace or "
              "control character; pass --name", file=sys.stderr)
        return 2
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        print(f"sd plugin new: {root} exists and is not an empty folder; nothing was written", file=sys.stderr)
        return 2
    manifest = {"prefix": prefix, "interface": INTERFACE, "name": name,
                "description": f"Adds the {name} page. Replace this line: say what the plugin adds and who it is for.",
                "dashboard": {"pages": "pages"},
                "config": {"greeting": {"description": f"The line the {name} page shows: one line, 80 characters at most",
                                        "pattern": "[^\\u0000-\\u001f\\u007f]{1,80}"}}}
    files = {"sd-plugin.json": json.dumps(manifest, indent=2) + "\n",
             f"pages/{prefix}.py": PAGE.format(name=name, prefix=prefix),
             f"pages/{prefix}.html": HTML.format(name=html.escape(name), prefix=prefix),  # `<` in a name is text
             f"pages/static/{prefix}.js": SCRIPT.format(name=name, prefix=prefix)}
    try:
        why = _skipped(files)
    except Exception as error:  # noqa: BLE001 - a machine with no dashboard to ask still gets its starter
        print(f"sd plugin new: the dashboard's loader did not check this plugin: {type(error).__name__}: {error}",
              file=sys.stderr)
        why = ""
    if why:  # as a reserved prefix: the starter could never show, so nothing is written
        print(f"sd plugin new: the dashboard would skip this plugin: {why}; pass --prefix or --name", file=sys.stderr)
        return 2
    for relative, text in files.items():
        print(f"wrote {_put(root, relative, text)}")
    print(f"Next: sd plugin add {shlex.quote(str(root))}, restart the dashboard, then open /{prefix}.")
    return 0
