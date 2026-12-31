"""Retired things stay gone: one denylist, one scan (sd:11316).

Each `DENIED` row is a thing the pack retired: what it was, a Python regex
for its name, the pathspec the scan reads, and an example line the regex
must match, so a planted name is proved to fail. `GONE` lists paths that
must not exist. `ALLOWED` holds the few lines that may still name a denied
thing, each as `(path, whole line stripped)`, so an edit above one does not
move it and an edit to it is not covered.

History is out of every scope: `docs/work` and `CHANGELOG.md` record what
was, and `tests/governed.py` derives the governed tree that leaves them out.
To retire something, add a row; to reinstate it, delete the row.
"""

# This module reads the whole checkout, so no changed-files fast path may
# narrow it away. `.github/scripts/select-tests.py` greps for the line below.
# select-tests: always-run

from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.clean_env import clean_environment  # noqa: E402
from tests.governed import GOVERNED  # noqa: E402

SELF = "tests/test_retired.py"

#: Every tracked file but history.
ALL = (".", ":(exclude)docs/work", ":(exclude)CHANGELOG.md")
#: The governed tree, less the copies of system code that name their own
#: flags (`lib/sd_db/`, `tests/sd_db/`, `dashboard/`; sd:3278, sd:5987).
#: `lib/sd_pack/` stays in: the helpers moved there from bin/ (sd:11310).
CODE = (*GOVERNED, ":(exclude)lib/sd_db", ":(exclude)lib/_build.py", ":(exclude)lib/pyproject.toml",
        ":(exclude)lib/.gitignore", ":(exclude)tests/sd_db", ":(exclude)dashboard")
#: The live prose: the design pages, skills and top-level documents, less history.
PROSE = ("docs", "skills", "*.md", ":(exclude)docs/work", ":(exclude)CHANGELOG.md")
#: The pages that once prescribed a gate run before review (sd:5800, sd:8843).
GATE_PAGES = ("WORKFLOW.md", "skills/sd-review/references/procedure.md",
              "skills/sd-ship/references/procedure.md", "skills/sd-check/references/procedure.md")

#: Skills retired in sd:8286, sd:9062 and sd:10156; git history keeps them.
RETIRED_SKILLS = (
    "sd-presentation", "sd-publish", "sd-action-inbox", "sd-adr-review",
    "sd-agenda", "sd-ask-me", "sd-bookmark-triage", "sd-capture",
    "sd-checklist", "sd-coherence-audit", "sd-compare", "sd-continuity-packet",
    "sd-docs-bustest", "sd-draft", "sd-draft-review", "sd-evaluate",
    "sd-feedback", "sd-grill", "sd-knowledge-gap", "sd-learn",
    "sd-literature-map", "sd-meeting-follow-through", "sd-meeting-prep",
    "sd-monitor", "sd-objective-plan", "sd-paper", "sd-postmortem",
    "sd-premortem", "sd-profile", "sd-propose-skills", "sd-publish-drive",
    "sd-rebase-hygiene", "sd-red-team", "sd-retro", "sd-runbook",
    "sd-rust-async", "sd-rust-design", "sd-rust-modules", "sd-rust-quality",
    "sd-rust-review", "sd-scan", "sd-skill-retro", "sd-socratic-review",
    "sd-sop", "sd-stakeholder-map", "sd-status-update", "sd-study-guide",
    "sd-tdd", "sd-thread-digest", "sd-tips", "sd-topic-radar", "sd-tutorial",
    "sd-typed-holes", "sd-video-notes", "sd-weekly-review", "sd-author",
    "sd-brief", "sd-decide", "sd-digest", "sd-explain", "sd-plan",
    "sd-proposal", "sd-prose-lint", "sd-receive-review", "sd-spec",
    "sd-technical-editor",
)


def phrase(text: str) -> str:
    """A literal phrase that may wrap: any run of whitespace matches."""
    return r"\s+".join(re.escape(word) for word in text.split())


#: `(what, regex, pathspec, example)`. The regex runs with `re.MULTILINE`
#: over each whole file; the example is a line it must match.
DENIED = (
    ("a retired skill",
     r"(?<![-\w])(" + "|".join(re.escape(name) for name in RETIRED_SKILLS) + r")(?![-\w])",
     ALL, "run `sd-grill` weekly"),
    # sd:10 criterion 18, case-sensitive: a lower-case identifier is no claim.
    ("the Trellis framework", r"Trellis|\.trellis|task\.py", GOVERNED,
     "python3 .trellis/scripts/task.py start"),
    ("the age sweep (sd:10 31a)", r"sd_sweep", CODE, "import sd_sweep"),
    ("a read of the cut `parked` item field (sd:10 31a)",
     r"""\.parked(?![\w])|\[["']parked["']\]|\.get\(["']parked["']"""
     r"""|getattr\([^,]+,\s*["']parked["']""",
     ("bin", "lib/sd_pack"), 'if entry.get("parked"):'),
    ("sd-review-ack (sd:3098)",
     r"sd-review-ack|sd_review_ack|review_findings_open|answer_review"
     r"|merged_review_count|pr-review-unacknowledged|expired_reviews|late_reviews",
     CODE, "sd-review-ack list"),
    ("record_load (sd:10 31b1)", r"record_load", CODE, "record_load(path)"),
    ("carrier_branches (sd:10 31b1)", r"carrier_branches", CODE, "carrier_branches()"),
    ("--stash-ref (sd:10 31b1)", r"--stash-ref", CODE, "sd-ship --stash-ref x"),
    ("--push (sd:10 31b1)", r"--push", CODE, "sd-handoff --push"),
    # The Lane B flag; `sd task edit --park` (sd:5905) is live.
    ("sd-handoff --park (sd:10 31b1)",
     r"(sd-handoff|Lane B).*--park(?![a-z])|--park(?![a-z]).*(sd-handoff|Lane B)",
     CODE, "sd-handoff --park"),
    ("argument-vocabulary (sd:10 31b1)", r"argument-vocabulary", CODE,
     "see argument-vocabulary.md"),
    ("Standing rule (sd:10 31b1)", r"[Ss]tanding rule", CODE, "per standing rule 2"),
    ("five gates (sd:10 31b1)", r"five gates", CODE, "the five gates run"),
    ("cron-jobs.sh (sd:10 31b1)", r"cron-jobs\.sh", CODE, "run cron-jobs.sh"),
    ("Active item: (sd:10 31b1)", r"Active item:", CODE, "Active item: sd:1"),
    ("sd-deps (sd:10 31b1)", r"sd-deps", CODE, "sd-deps check"),
    # sd:10 31b2. `"authors": "` is the one shape left: the sd-review
    # test that an old key now fails as unknown (sd:11234).
    ("the `authors` policy key (sd:10 31b2)",
     r'"authors"[^:]|"authors":\s*[^"\s]', CODE, '    "authors": [],'),
    ("the constant `posted` key (sd:10 31c)", r'"posted"', CODE, '"posted": False,'),
    # sd:3015 made a row with `sd task add`; the register verb left with it (sd:13545 review).
    ("the retired `sd work register` (sd:3015)", phrase("work register"), PROSE,
     "$SD_PACK_ROOT/bin/sd-db work register docs/work/x/prd.md"),
    # `sd db VERB` is the command; the shim is gone (sd:13764). Output prefixes (`sd-db: `) and the
    # distribution name stay: system's machine-setup parses the first.
    ("the `sd-db` command (sd:13764)", r"(?:bin/|`)sd-db(?=[ `])", (*PROSE, *CODE), "run `sd-db repo list`"),
    # The old name of `sd builds`, an alias until every caller moved (sd:11274, sd:15639).
    ("the `sd assignments` command (sd:15639)", r"\bsd assignments\b", ALL, "sd assignments list --json"),
    # CODE leaves lib/sd_db out; the schema's comments are prose a reader runs (sd:15136).
    ("the `sd-db` command in a schema comment (sd:15136)", r"(?:bin/|`)sd-db(?=[ `])",
     ("lib/sd_db/schema",), "-- stopped, after `bin/sd-db backup`."),
    # Never typed in the recorded sessions and called by nothing (sd:12589); `sd task add` files an item.
    ("the `sd suggest` group (sd:12589)", r"\bsd[ -]suggest\b|\bsd_suggest\b", ALL, "run `sd suggest add`"),
    ("the old `sd-note` name (sd:12589)", r"\bsd-note\b", ALL, "run `sd-note list 1`"),
    ("the `sd reports reopen` and `sd services get` verbs (sd:12589)",
     f"{phrase('sd reports reopen')}|{phrase('sd services get')}", ALL, "run `sd services get x`"),
    ("a directory flag of `sd-docs-lint` (sd:12589)", r"--(?:work|spec|decisions)-dir\b", ALL,
     "sd-docs-lint --work-dir docs/work"),
    # Merge permission is one setting, `repo.runner_merge` (sd:13545 review).
    ("a retired merge setting", r"merge_authorization|merge_policy", PROSE,
     "- **`repo.merge_policy`** is the runner's switch"),
    # sd:13612: no code read them; `sd.fleet_owners` names the baseline owners.
    ("a retired SD_* variable (sd:13612)", r"(?<![A-Za-z0-9_])SD_(BASELINE_OWNERS|HOME|STATE)(?![A-Za-z0-9_])",
     ALL, 'export SD_HOME="$HOME"'),
    ("a gate run before review (sd:5800, sd:8843)",
     "|".join(phrase(text) for text in (
         "--gate-check main", "gate check --base",
         "Before a head goes to the lane, run `sd gate check`",
         "`sd-review` runs it first")),
     GATE_PAGES, "run `sd gate check --base main`"),
    ("the bash test runner and its bash 3.2 lint (sd:13610)",
     r"run-tests\.sh|check-installer-coverage\.sh|check-bash32-syntax|SD_AI_COMMAND_PACK_BASH32",
     ALL, "@bash .github/scripts/check-bash32-syntax.sh"),
    # The skill trial (sd:13637): its table leaves in migration 066.
    ("the skill trial (sd:13637)",
     r"expire_trials|active_trials|start_trial|end_trial|skill_use_since"
     r"|skill_try|skills_catalog\.trial|sd skill try|FROM trial\b|'skill\.try'",
     (*ALL, ":(exclude)lib/sd_db/schema"), "sd skill try sd-example"),
)

#: Paths that must not exist, tracked or on disk.
GONE = (
    *(f"{folder}/{name}" for name in RETIRED_SKILLS for folder in ("skills", "contrib")),
    "bin/sd_sweep.py", "tests/test_sd_sweep.py",
    # The bash test runner, its installer gate and the bash 3.2 lint that held them (sd:13610).
    *(f".github/scripts/{name}.sh" for name in ("run-tests", "check-installer-coverage", "check-bash32-syntax")),
    "bin/sd-review-ack", "tests/test_sd_review_ack.py",
    # The old name of `sd db`, a shim until every caller moved (sd:11278, sd:13764).
    "bin/sd-db",
    "tests/test_sd_review_ack_carried.py", "tests/test_sd_review_ack_hub.py",
    # The old pack dashboard (sd:719); `dashboard/` itself is back (sd:5987).
    "bin/sd-dashboard", "bin/sd-trackers", "tests/test_sd_dashboard.py",
    "tests/test_sd_trackers.py", "tests/test_sd_dashboard_index.py",
    "tests/test_dashboard_sessions.py", "tests/test_dashboard_skills.py",
    "tests/test_dashboard_now.py", "tests/test_dashboard_work.py",
    "tests/test_dashboard_deliver.py", "tests/test_dashboard_actions.py",
    # The research plugin's (sd:13594): its engine, kit, page, screens, deck fonts, skills and agents, and the docs gate
    # that ran the kit. `research_slides.py` stays for the workspace-mcp call the hoa and home plugins make through it.
    "bin/sd-research-kit", "bin/fonts", "actions/docs-gate",
    *(f"lib/sd_pack/sd_research_{name}.py" for name in (
        "checklinks", "deck", "fonts", "fonts_build", "highlight", "pins", "publish", "publish_base",
        "publish_delivery", "publish_hook", "publish_images", "publish_queue", "publish_requests",
        "publish_targets", "publish_text", "render", "review", "tokens")),
    *(f"dashboard/sd_dashboard/{name}" for name in (
        "research_deck.py", "research_experiments.py", "research_screen.py", "v2/research.html",
        "v2/pages/research.py", "v2/static/research.css", "v2/static/research.js")),
    "skills/sd-research", "skills/sd-research-repo", "agents/sd-claim-verifier.md", "agents/sd-source-reader.md",
)

#: Lines that may name a denied thing: decision note 1942 on sd:10.
ALLOWED = frozenset({
    # The upstream pull-request guard.
    ("AGENTS.md",
     "- Do not create pull requests in the upstream `Trellis` repository without"),
    ("AGENTS.md",
     "`sd-workflow` work uncovers a `Trellis`-owned change, document the"),
    ("AGENTS.md",
     "finding and provide a paste-ready handoff instead of opening a `Trellis` PR."),
    ("AGENTS.md",
     "This scope exception does not authorize unrelated work or remove specific "
     "approval requirements for destructive actions or upstream Trellis PRs."),
    # git's own flag, not the retired handoff one: fork discovery reads a remote's push URLs (sd:12074).
    ("lib/sd_pack/sd_ship_cli_renewal.py",
     'return git(self.root, "remote", "get-url", "--push", "--all", name).split()'),
    # A repealed rule keeps the sentence it was ruled in, so a citation of its id still resolves.
    ("lib/sd_pack/sd_rules.py",
     'subject="the bash 3.2 gate, `check-bash32-syntax.sh`, runs in CI",'),
    # Migration 062's reverse brings the table back empty (sd:13637).
    ("tests/sd_db/test_schema.py",
     'self.assertIsNone(raw.execute("SELECT * FROM trial").fetchone())'),
})


def tracked(pathspec: tuple[str, ...], root: pathlib.Path = REPO_ROOT) -> list[str]:
    """Tracked regular files under `pathspec`, never this file or a symlink."""
    listed = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--deduplicate", "--",
         *pathspec, f":(exclude){SELF}"],
        capture_output=True, text=True, check=True, env=clean_environment(),
    ).stdout.split("\0")
    return [name for name in listed
            if name and not (root / name).is_symlink() and (root / name).is_file()]


def hits(files: dict[str, str], pattern: str) -> list[tuple[str, int, str]]:
    """`(path, line, stripped line)` for each match of `pattern` in `files`."""
    found = []
    for path, text in files.items():
        for match in re.finditer(pattern, text, re.MULTILINE):
            start = text.rfind("\n", 0, match.start()) + 1
            end = text.find("\n", match.start())
            line = text[start:] if end < 0 else text[start:end]
            found.append((path, text.count("\n", 0, match.start()) + 1, line.strip()))
    return found


def read(names: list[str], root: pathlib.Path = REPO_ROOT) -> dict[str, str]:
    """Each text file's content; a file with a NUL byte is binary and skipped."""
    files = {}
    for name in names:
        data = (root / name).read_bytes()
        if b"\0" not in data:
            files[name] = data.decode("utf-8", errors="replace")
    return files


def violations(root: pathlib.Path = REPO_ROOT) -> tuple[list[str], set[tuple[str, str]]]:
    """Every denied line outside `ALLOWED`, and the allowed lines still found."""
    cache: dict[tuple[str, ...], dict[str, str]] = {}
    bad, used = [], set()
    for what, pattern, pathspec, _ in DENIED:
        if pathspec not in cache:
            cache[pathspec] = read(tracked(pathspec, root), root)
        for path, number, line in hits(cache[pathspec], pattern):
            if (path, line) in ALLOWED:
                used.add((path, line))
            else:
                bad.append(f"{path}:{number}: {what}: {line}")
    return bad, used


class Retired(unittest.TestCase):
    def test_no_live_file_names_a_retired_thing(self) -> None:
        bad, _ = violations()
        self.assertEqual(bad, [], "\n".join(bad))

    def test_every_allowed_line_is_still_there(self) -> None:
        """A stale exemption is how a denylist quietly widens."""
        _, used = violations()
        self.assertEqual(sorted(ALLOWED - used), [])

    def test_retired_paths_are_gone(self) -> None:
        listed = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "--deduplicate", "--", *GONE],
            capture_output=True, text=True, check=True, env=clean_environment(),
        ).stdout.split()
        present = [path for path in GONE if (REPO_ROOT / path).exists()]
        self.assertEqual((listed, present), ([], []))

    def test_a_planted_name_fails(self) -> None:
        """The control: each row's example, planted in a file, is a hit."""
        for what, pattern, _, example in DENIED:
            with self.subTest(what=what):
                self.assertTrue(hits({"planted.md": f"intro\n{example}\n"}, pattern), example)

    def test_near_misses_pass(self) -> None:
        """Bounds the rows rely on: a longer name and a live flag are not hits."""
        rows = {what: pattern for what, pattern, _, _ in DENIED}
        for what, line in (
                ("a retired skill", "sd-publish-x and sd-planner"),
                ("sd-handoff --park (sd:10 31b1)", "sd task edit 1 --park"),
                ("sd-handoff --park (sd:10 31b1)", "sd-handoff --parked"),
                ("the `authors` policy key (sd:10 31b2)", '"authors": "retired, delete it",'),
                ("a read of the cut `parked` item field (sd:10 31a)", 'entry.get("parked_at")'),
                ("the constant `posted` key (sd:10 31c)", "findings are never posted")):
            with self.subTest(what=what, line=line):
                self.assertEqual(hits({"x": line}, rows[what]), [])

    def test_the_scan_reaches_the_tree(self) -> None:
        """A pathspec that matched nothing would pass every row."""
        for _, _, pathspec, _ in DENIED:
            with self.subTest(pathspec=pathspec[:3]):
                self.assertTrue(tracked(pathspec))


if __name__ == "__main__":
    unittest.main()
