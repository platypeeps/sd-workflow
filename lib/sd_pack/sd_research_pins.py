#!/usr/bin/env python3
"""Report whether the commits a research repo pins are still the commits upstream has.

A research document states what it was read from: ``owner/repo`` @ ``sha``. That pin is
typed by hand and nothing watches it, so a document can go on asserting a commit for weeks
after the source moved. This reads the pins back out of the markdown, finds each source's
checkout, and says which ones have drifted.

The list is never maintained anywhere: it is enumerated from the documents on every run,
so a source added to a brief shows up here without anyone remembering to register it.
Checkouts are matched by git remote URL rather than by directory name, because a vendored
clone is routinely named for its subject and not for its repository.

    sd-research-kit pins        # from inside the research repo

`pins` takes no argument: it reads the repository you are standing in
(R10-D6). Exit 0 always. This reports; it does not gate.
"""

import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# `owner/name` @ `sha`  or  `name` @ `sha`
PIN = re.compile(r"`([A-Za-z0-9._/-]+)`\s*@\s*`([0-9a-f]{7,40})`")
FENCE = re.compile(r"^\s*```")
REMOTE = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$")

SKIP_DIRS = {"build", ".git", "node_modules", "__pycache__"}
FILE_SUFFIXES = {".md", ".py", ".rs", ".ts", ".js", ".json", ".toml", ".yaml", ".yml"}


def search_root() -> Path:
    """`~/repos` -- the same directory, resolved when it is asked for.

    This was a module constant, and the home it named was frozen into the
    import. A run never noticed: one process, one home, and the answer is the
    same either way. What could not be done was to ask the question of any
    other directory. `build_index` takes no argument for the sibling side, so
    the only tree it would ever walk was whatever the developer happened to
    have cloned, and no test could exercise it against a tree it controls.

    A function is the whole fix. `pins` still reaches the real `~/repos`, and
    a caller that has its own tree can name it.
    """
    return Path(os.path.expanduser("~/repos"))


def checkouts(root):
    """Every git checkout under `root`, one and two levels deep.

    Not `*/*`. Checkouts sit at both depths -- `~/repos/system` is one level,
    `~/repos/<org>/<name>` is two -- and a `*/*` glob alone silently omits the
    first. That omission is not hypothetical: `system` is one of the two
    repositories the fleet pins by SHA, so a walk that cannot see it reports
    every pin of it as having no checkout to check against.
    """
    root = Path(root)
    found = []
    for path in sorted(root.glob("*")):
        if not path.is_dir():
            continue
        if (path / ".git").exists():
            found.append(path)
            continue
        found += [p for p in sorted(path.glob("*")) if (p / ".git").exists()]
    return found


_SD_LIB = None


def _sd_lib():
    """`sd_lib` out of this file's own `bin/`, loaded once and cached."""
    global _SD_LIB
    if _SD_LIB is None:
        # This folder and the pack's `bin/`, whichever holds `sd_lib` (sd:11310).
        sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[2] / "bin")]
        import sd_lib  # noqa: PLC0415 - only this helper needs it
        _SD_LIB = sd_lib
    return _SD_LIB


def git(repo, *args):
    """Run git in repo, returning stripped stdout, or None if the command failed.

    `sd_lib.git_output` does the running. This file used to carry its own
    `subprocess.run` with its own 20-second timeout, which is a second
    subprocess policy for the same job: a timeout somebody has to remember to
    keep in step, and `git -C` where the shared one uses `cwd=`. The name
    stays because four call sites below read better with it, and because the
    argument order here is `(repo, *args)` rather than `(args, root)`.

    `bin/` is not a package and `sd-research-kit` deliberately keeps it off
    `sys.path`, so the module is borrowed by path the way `bin/sd_install.py`
    borrows it -- the same reason, a rule `sd_lib` owns.
    """
    return _sd_lib().git_output(list(args), Path(repo))


def slug(checkout):
    """owner/name for a checkout, from its origin URL. Falls back to the directory name."""
    url = git(checkout, "remote", "get-url", "origin")
    if url:
        m = REMOTE.search(url.strip())
        if m:
            return m.group(1).lower()
    return Path(checkout).name.lower()


def collect_pins(repo, skipped=None):
    """Every (source, sha) the markdown asserts outside code fences, and who asserts it.

    A file that cannot be read goes to `skipped` as (path, error) when the
    caller passes a list: a pin in it was not checked, which is not the same
    as no pin (sd:1000).
    """
    found: dict[tuple[str, str], set[str]] = {}
    for path in sorted(Path(repo).rglob("*.md")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            if skipped is not None:
                skipped.append((path.relative_to(repo).as_posix(), error.strerror or str(error)))
            continue
        in_fence = False
        for line in text.splitlines():
            if FENCE.match(line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for name, sha in PIN.findall(line):
                # A pin names a repository, not a path inside one.
                if (name.endswith("/") or name.count("/") > 1
                        or Path(name).suffix in FILE_SUFFIXES):
                    continue
                found.setdefault((name, sha), set()).add(
                    path.relative_to(repo).as_posix()
                )
    return found


def build_index(repo, siblings=None):
    """Map owner/name and bare name to a checkout, for vendored and sibling clones.

    `siblings` is the tree the sibling clones live under, `~/repos` when the
    caller does not say. It is a parameter so that the tree can be one a test
    built, rather than one the machine happens to carry.
    """
    index: dict[str, Path] = {}
    roots = list((Path(repo) / "vendor").glob("*"))
    outside = search_root() if siblings is None else Path(siblings)
    if outside.is_dir():
        roots += checkouts(outside)
    for path in roots:
        if not (path / ".git").exists():
            continue
        full = slug(path)
        index.setdefault(full, path)
        index.setdefault(full.split("/")[-1], path)
        index.setdefault(path.name.lower(), path)
    return index


def fetch_note(checkout):
    fh = Path(checkout) / ".git" / "FETCH_HEAD"
    if not fh.exists():
        return "never fetched"
    days = int((time.time() - fh.stat().st_mtime) // 86400)
    return "fetched today" if days == 0 else f"fetched {days}d ago"


def describe(checkout, sha):
    """Status of one pin against its checkout."""
    if checkout is None:
        return "no checkout", ""
    if git(checkout, "cat-file", "-e", f"{sha}^{{commit}}") is None:
        return "unknown commit", "not in this checkout — never fetched, or the wrong repo"

    tip = next(
        (r for r in ("origin/HEAD", "origin/main", "origin/master")
         if git(checkout, "rev-parse", "--verify", "-q", r)),
        "HEAD",
    )
    behind = git(checkout, "rev-list", "--count", f"{sha}..{tip}")
    note = f"{tip}, {fetch_note(checkout)}"
    if behind is None:
        return "unknown", note
    if behind == "0":
        return "current", note
    return f"behind {behind}", note


def print_skipped(skipped):
    """Name each file `collect_pins` could not read, so "no pins" is not read as clean."""
    for path, error in skipped:
        print(f"  unreadable, not checked: {path} ({error})")


def report(repo):
    repo = Path(repo).resolve()
    print(f"== {repo.name}")
    skipped: list[tuple[str, str]] = []
    pins = collect_pins(repo, skipped)
    print_skipped(skipped)
    if not pins:
        print("  no pinned commits found")
        return

    index = build_index(repo)

    # Collapse `ext-apps` and `modelcontextprotocol/ext-apps` onto one row.
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for (name, sha), files in pins.items():
        checkout = index.get(name.lower()) or index.get(name.split("/")[-1].lower())
        # Resolved sources key on their real repo; unresolved ones key on the bare
        # name, so `x` and `owner/x` still merge. The fuller name wins the label.
        key = slug(checkout) if checkout else name.split("/")[-1].lower()
        entry = merged.setdefault((key, sha), {"checkout": checkout, "files": set(), "label": ""})
        entry["files"] |= files
        label = slug(checkout) if checkout else name.lower()
        if len(label) > len(entry["label"]):
            entry["label"] = label

    rows = []
    for (_key, sha), entry in sorted(merged.items(), key=lambda kv: kv[1]["label"]):
        status, note = describe(entry["checkout"], sha)
        where = (
            str(entry["checkout"]).replace(os.path.expanduser("~"), "~")
            if entry["checkout"] else ""
        )
        rows.append((entry["label"], sha[:8], status, len(entry["files"]), where, note))

    w_id = max(len(r[0]) for r in rows)
    w_st = max(len(r[2]) for r in rows)
    for identity, sha, status, n, where, note in rows:
        cited = f"{n} doc" + ("s" if n != 1 else "")
        print(f"  {identity:<{w_id}}  {sha:<8}  {status:<{w_st}}  {cited:<7}  {where}")
        if note:
            print(f"  {'':<{w_id}}  {'':<8}  {'':<{w_st}}  {'':<7}  {note}")

    stale = [r for r in rows if r[2].startswith("behind")]
    missing = [r for r in rows if r[2] in ("no checkout", "unknown commit")]
    unfetched = [r for r in rows if "never fetched" in r[5]]
    if unfetched:
        print()
        print(f"  {len(unfetched)} checkout(s) have never been fetched. For those, \"current\"")
        print("  means current as of the clone, not as of upstream. Fetch before trusting it:")
        for _identity, _sha, _st, _n, where, _note in unfetched:
            print(f"    git -C {where} fetch")
    if stale:
        print()
        for identity, sha, status, _n, _w, _note in stale:
            print(f"  {identity} is {status}: documents assert {sha}, which is no longer the tip.")
        print("  Re-read the source, or say in Status that the pin is deliberate and dated.")
    if missing:
        print(f"\n  {len(missing)} pin(s) have no checkout here to check against.")


# ---------------------------------------------------------------------------
# The fleet side: the same question asked of CI, not of prose.
#
# A research document pins a source in backticks. CI pins the same way and in
# four more forms, none of which any ecosystem can see: `uses: owner/repo@sha`
# is invisible to Dependabot once the pack is told to ignore it, and `ref:`,
# `<NAME>_REVISION:` and a committed tarball's `"source_commit"` are invisible
# to every ecosystem by construction. Nothing reported staleness, and the cost
# was paid on 2026-09-11: this pack's own tests.yml pinned a companion repository at
# a commit predating a function the tests import, and CI failed on an
# ImportError that no staleness report existed to predict.
# ---------------------------------------------------------------------------

USES = re.compile(r"uses:\s*([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)(?:/\S*?)?@([0-9a-f]{7,40})\b")
REPOSITORY = re.compile(r"^\s*repository:\s*['\"]?([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)")
REF = re.compile(r"^\s*ref:\s*['\"]?([0-9a-f]{7,40})['\"]?\s*$")
REF_ENV = re.compile(r"^\s*ref:\s*\$\{\{\s*env\.([A-Za-z0-9_]+)\s*\}\}")
REVISION = re.compile(r"^\s*([A-Za-z0-9_]*REVISION):\s*['\"]?([0-9a-f]{7,40})['\"]?\s*$")
SOURCE_COMMIT = re.compile(r'"source_commit"\s*:\s*"([0-9a-f]{7,40})"')

WORKFLOW_SUFFIXES = {".yml", ".yaml"}


def workflow_sites(text):
    """(hint, sha, form, line) for every pin in one workflow file.

    `uses:` names its repository on the line. `ref:` does not — it belongs to
    the `repository:` of the same `with:` block, so the file is read in order
    and the last `repository:` seen carries the ref. A `ref:` that reads an env
    var is that link one hop further out: it says which repository the
    `<NAME>_REVISION` at the top of the file is a revision *of*, which is how
    `PACK_REVISION` resolves without anyone having written down that "PACK"
    means the command pack. The bare name is only the fallback.
    """
    sites, repository, by_env = [], None, {}
    # A commented-out `uses:` pins nothing, so comments go before matching (sd:1000).
    _sd_lib()  # puts the pack's helper folder on `sys.path`
    import sd_workflow_files  # noqa: PLC0415 - found through the path `_sd_lib` sets

    lines = [sd_workflow_files.yaml_uncommented(line) for line in text.splitlines()]
    for line in lines:
        found = REPOSITORY.match(line)
        if found:
            repository = found.group(1)
            continue
        found = REF_ENV.match(line)
        if found and repository:
            by_env[found.group(1)] = repository

    repository = None
    for number, line in enumerate(lines, 1):
        found = REPOSITORY.match(line)
        if found:
            repository = found.group(1)
        found = USES.search(line)
        if found:
            sites.append((found.group(1), found.group(2), "uses", number))
            continue
        found = REF.match(line)
        if found and repository:
            sites.append((repository, found.group(1), "ref", number))
            continue
        found = REVISION.match(line)
        if found:
            name = found.group(1)
            hint = by_env.get(name) or name[: -len("REVISION")].strip("_").lower()
            sites.append((hint, found.group(2), "env", number))
    return sites


def manifest_sites(path, text):
    """A committed tarball manifest pins its source in `"source_commit"`.

    Nothing inside the manifest says which repository it came from. The file is
    named for it -- `system-source.json` -- which is the only handle there is.
    """
    name = Path(path).stem
    for suffix in ("-source", "_source", "-manifest", "_manifest"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return [
        (name.lower(), m.group(1), "manifest", text[: m.start()].count("\n") + 1)
        for m in SOURCE_COMMIT.finditer(text)
    ]


def pin_sites(checkout, skipped=None):
    """Every pin site under one checkout's `.github/`, enumerated from disk.

    A file that cannot be read goes to `skipped` as (path, error), as in
    `collect_pins`.
    """
    sites: list[tuple[Path, int, str, str, str]] = []
    github = Path(checkout) / ".github"
    if not github.is_dir():
        return sites
    for path in sorted(github.rglob("*")):
        if not path.is_file() or any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix not in WORKFLOW_SUFFIXES and path.suffix != ".json":
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            if skipped is not None:
                skipped.append((path, error.strerror or str(error)))
            continue
        read = workflow_sites(text) if path.suffix in WORKFLOW_SUFFIXES \
            else manifest_sites(path, text)
        for hint, sha, form, number in read:
            sites.append((path, number, hint, sha, form))
    return sites


def fleet(root=None, trees=None):
    """Resolve every fleet pin site against the checkouts beside it.

    Only pins resolving to a checkout under the same root are reported. That is
    not a shortcut, it is what makes the report readable: the fleet's workflows
    carry hundreds of third-party action pins, and a report listing
    `actions/checkout` beside the pack would bury the rows anyone acts on. What
    we clone is what we own.

    `trees` is the fleet, already enumerated, for a caller that has walked it
    once and is entitled to one answer about what it contains. The fleet age
    sweep was that caller until sd:10's criterion 21 cut it; the parameter
    stays, because a second discovery here would let two halves of one report
    disagree about which repositories exist. Still enumerated from the
    filesystem either way -- what moves is *who* walked it, never whether a
    list is maintained somewhere.
    """
    if trees is None:
        trees = checkouts(search_root() if root is None else Path(root))
    else:
        trees = [Path(tree) for tree in trees]
    index: dict[str, Path] = {}
    for path in trees:
        full = slug(path)
        index.setdefault(full, path)
        index.setdefault(full.split("/")[-1], path)
        index.setdefault(path.name.lower(), path)

    rows = []
    for checkout in trees:
        skipped: list[tuple[Path, str]] = []
        for path, number, hint, sha, form in pin_sites(checkout, skipped):
            target = index.get(hint.lower()) or index.get(hint.split("/")[-1].lower())
            if target is None or Path(target).resolve() == Path(checkout).resolve():
                # Unresolved is third-party; self-pinned is not a fleet pin.
                continue
            status, note = describe(target, sha)
            rows.append({
                "repo": slug(checkout),
                "where": f"{path.relative_to(checkout).as_posix()}:{number}",
                "form": form,
                "target": slug(target),
                "sha": sha,
                "status": status,
                "note": note,
            })
        # An unreadable file is a row, so the report cannot say "no fleet pins
        # found" over a pin it never read (sd:1000).
        rows.extend({"repo": slug(checkout), "where": path.relative_to(checkout).as_posix(), "form": "-",
                     "target": "-", "sha": "-", "status": f"unreadable, not checked ({error})", "note": ""}
                    for path, error in skipped)
    return rows


def fleet_lines(rows):
    """The pin rows as lines, so the two callers cannot drift apart.

    `sd-research-kit fleet-pins` prints this. Returning lines rather than
    printing them is what makes it one renderer for any caller that appends
    the report to its own: a second copy of the column widths and the "repin
    stays a hand decision" footer would be two reports claiming to be the same
    one, and the divergence would show up first to whoever read only the other
    surface.
    """
    if not rows:
        return ["no fleet pins found"]
    width = {k: max(len(str(r[k])) for r in rows) for k in ("repo", "where", "form", "target")}
    lines = [
        f"  {row['repo']:<{width['repo']}}  {row['where']:<{width['where']}}  "
        f"{row['form']:<{width['form']}}  {row['target']:<{width['target']}}  "
        f"{row['sha'][:8]}  {row['status']}"
        for row in sorted(rows, key=lambda r: (r["repo"], r["where"]))
    ]
    behind = [r for r in rows if r["status"].startswith("behind")]
    unread = sum(r["status"].startswith("unreadable") for r in rows)
    lines.append("")
    lines.append(f"  {len(rows) - unread} pin site(s) across {len({r['repo'] for r in rows})} "
                 f"repo(s); {len(behind)} behind" + (f"; {unread} file(s) unreadable." if unread else "."))
    if behind:
        lines.append("  Report only — the repin stays a hand decision.")
    return lines


def fleet_report(root=None):
    for line in fleet_lines(fleet(root)):
        print(line)
    return 0


def main() -> int:
    # R10-D6: the repository is the one the caller is standing in. This took
    # `pins [repo_dir ...]` before the kit moved into the pack.
    report(os.getcwd())
    return 0


def fleet_main() -> int:
    """`sd-research-kit fleet-pins`. Reports; never gates."""
    fleet_report()
    return 0


if __name__ == "__main__":
    sys.exit(main())
