"""The `agents/` tree and how the installer renders it.

Agents are the taxonomy's third kind: a bounded worker with context isolation
and a declared tool set. The declaration is the whole governance mechanism --
an agent whose prose says "read-only" and whose frontmatter says nothing is an
agent the platform will hand every tool it has -- so the contract is asserted
here rather than trusted.

The fold that brought these five in is exactly where that could have been lost.
Their upstream templates carried no `tools:` at all for two of the five; the
governed versions existed only as files somebody had edited in place under
`~/.claude/agents`, which the next install from upstream would have overwritten.
These tests are what makes that a red check instead of a quiet regression.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTS = REPO_ROOT / "agents"


def load_module():
    spec = importlib.util.spec_from_file_location(
        "sd_install_agents", REPO_ROOT / "bin" / "sd_install.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sd_install = load_module()

# Tools that can change the working tree. An agent describing itself as
# read-only must not hold one; `Bash` is deliberately not in this set, because
# it is how a reviewer runs `cargo check` and excluding it would either fail a
# correct agent or push the check into prose.
WRITE_TOOLS = frozenset({"Edit", "Write", "NotebookEdit"})


def frontmatter(text: str) -> tuple[dict[str, str], list[str]]:
    """The leading `---` block as scalars plus the `tools:` list.

    The same flat-scalar subset the rest of the pack parses (D-C1), with one
    addition: `tools:` is the one list-valued key an agent carries, so it is
    read as a list here rather than pretending the file is flat.
    """

    lines = text.splitlines()
    assert lines and lines[0].strip() == "---", "no frontmatter"
    fields: dict[str, str] = {}
    tools: list[str] = []
    in_tools = False
    for line in lines[1:]:
        if line.strip() == "---":
            return fields, tools
        if in_tools and line.lstrip().startswith("- "):
            tools.append(line.split("- ", 1)[1].strip())
            continue
        in_tools = False
        key, separator, value = line.partition(":")
        if separator and not key.startswith((" ", "\t")):
            fields[key.strip()] = value.strip()
            in_tools = key.strip() == "tools"
    raise AssertionError("unterminated frontmatter")


def agent_files() -> list[Path]:
    return sorted(AGENTS.glob("sd-*.md")) if AGENTS.is_dir() else []


VERIFIER = AGENTS / "sd-claim-verifier.md"
FACT_CHECK = REPO_ROOT / "skills" / "sd-fact-check" / "SKILL.md"

#: `- **name** -- meaning`, the shape both pages write each verdict in.
VERDICT_RE = re.compile(r"^[ \t]*-[ \t]+\*\*([a-z ]+)\*\*[ \t]+\u2014[ \t]+(.+?)(?=\n[ \t]*-[ \t]+\*\*|\n[ \t]*\n|\Z)",
                        re.MULTILINE | re.DOTALL)


def verdicts(page: Path, first: str, last: str) -> dict[str, str]:
    """The verdict definitions `page` writes between `first` and `last`.

    Whitespace is flattened: the two pages wrap at different indents, and a
    line break is not a difference in meaning. Everything else is compared
    byte for byte, trailing `;` and `.` included.
    """
    body = page.read_text(encoding="utf-8")
    window = body[body.index(first):body.index(last, body.index(first))]
    return {name: " ".join(text.split()) for name, text in VERDICT_RE.findall(window)}


def skill_verdicts() -> dict[str, str]:
    return verdicts(FACT_CHECK, "Assign exactly one verdict", "Do not remove an audited claim")


def agent_verdicts() -> dict[str, str]:
    return verdicts(VERIFIER, "Exactly one verdict for this claim", "defines the same five")


class TheVerdictVocabularyIsOne(unittest.TestCase):
    """Requirement 13: the agent emits the five verdicts the skill requires.

    Nothing parsed either list, which is exactly why they drifted: the agent
    carried `supported`, `refuted`, `uncertain` and the skill carried five
    names sharing only `supported` with it. A parent running both over one
    claim set had to translate, and a translation nobody wrote down is where
    `refuted` and `contradicted` quietly stop meaning the same thing.

    The agent spells the definitions out instead of citing the skill. The
    installer copies `agents/**` verbatim into `~/.claude/agents`, and a
    worker started from there runs against another project with no
    `skills/sd-fact-check/` in it -- a citation resolves to nothing and the
    worker guesses. So this compares the meanings and not only the names: a
    copy that nothing checks is the drift this test exists to catch.

    Both sides are read from the pages. A third copy here would only move the
    drift, from between the two documents to between them and the test.
    """

    def test_the_skill_defines_five_verdicts(self) -> None:
        """The bound that keeps the equality below from passing on nothing."""
        self.assertEqual(len(skill_verdicts()), 5, sorted(skill_verdicts()))

    def test_the_agent_returns_exactly_the_skill_s_verdicts(self) -> None:
        self.assertEqual(agent_verdicts(), skill_verdicts())

    def test_the_agent_cites_no_path_for_the_meanings(self) -> None:
        """An installed copy cannot open a path relative to this checkout."""
        page = VERIFIER.read_text(encoding="utf-8")
        start = page.index("Exactly one verdict for this claim")
        # The list itself, not the paragraph under it: that paragraph names
        # the skill on purpose, as provenance. What must not appear is a path
        # a reader of the list has to open to know what a verdict means.
        window = page[start:page.index("\n\n", page.index("- **outdated**", start))]
        self.assertIn("**partially supported**", window)
        self.assertNotIn("skills/", window)


class ContractTests(unittest.TestCase):
    def test_there_are_agents_to_check(self) -> None:
        # Without this every assertion below passes over an empty list. The
        # bound is zero, not the count of the day: one agent is a legitimate
        # tree, and a test that fails on it would be asserting a roster.
        self.assertGreater(len(agent_files()), 0, "agents/ enumerated to nothing")

    def test_the_name_matches_the_file(self) -> None:
        for path in agent_files():
            with self.subTest(agent=path.name):
                fields, _ = frontmatter(path.read_text(encoding="utf-8"))
                self.assertEqual(fields.get("name"), path.stem)

    def test_every_agent_declares_tools(self) -> None:
        """The taxonomy's marker for this kind, and the reason for the fold's care."""

        for path in agent_files():
            with self.subTest(agent=path.name):
                _, tools = frontmatter(path.read_text(encoding="utf-8"))
                self.assertTrue(tools, f"{path.name} declares no tools")

    def test_a_read_only_agent_holds_no_write_tool(self) -> None:
        """Prose and frontmatter must agree about authority.

        Scoped to agents that say "read-only" about themselves, so it checks a
        claim the file makes rather than imposing one it never made.
        """

        checked = 0
        for path in agent_files():
            text = path.read_text(encoding="utf-8")
            fields, tools = frontmatter(text)
            if "read-only" not in fields.get("description", "").lower():
                continue
            checked += 1
            with self.subTest(agent=path.name):
                self.assertEqual(
                    sorted(WRITE_TOOLS & set(tools)),
                    [],
                    f"{path.name} calls itself read-only and can write",
                )
        self.assertGreater(checked, 0, "no read-only agent found to check")

    def test_no_agent_carries_the_command_marker(self) -> None:
        """`disable-model-invocation` is a command's key; an agent is dispatched."""

        for path in agent_files():
            with self.subTest(agent=path.name):
                fields, _ = frontmatter(path.read_text(encoding="utf-8"))
                self.assertNotIn("disable-model-invocation", fields)


class SliceBuilderTools(unittest.TestCase):
    """sd:2526, sd:3014. A builder runs gates that outlast one Bash call and
    skills its brief names; without `Skill` it cannot run `sd-review` as a
    skill. It runs tests in the foreground only, 10 minutes or less a run:
    `Monitor` stops at 30 minutes, builders sat idle about 3,400 minutes in
    7 days, and a `run_in_background` exit left idle builders unwoken for
    about 4 hours on 2026-10-10."""

    def test_the_slice_builder_holds_skill_and_waits_without_monitor(self) -> None:
        text = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8")
        _, tools = frontmatter(text)
        self.assertIn("Skill", tools)
        self.assertNotIn("Monitor", tools)
        _, body = text.split("\n---\n", 1)
        self.assertIn("Run tests in the foreground only, in runs of 10 minutes or less", body)
        self.assertIn("Never use Bash `run_in_background`", body)
        self.assertNotIn("with `Monitor`", body)


class SliceBuilderDiskRules(unittest.TestCase):
    """sd:1792. Three builders failed `make check` with `No space left on
    device` after eleven worktrees' `target/` filled the system disk. The
    brief carries the build-size defaults, the free-space stop and the bulk
    root, because a builder reads its brief and not WORKFLOW.md."""

    def test_the_slice_builder_keeps_builds_small_and_stops_on_a_full_disk(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        for needle in ("CARGO_INCREMENTAL=0", "cargo test -p", "df -h", "20 GiB", "sd.bulk_storage_root"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)


class SliceBuilderMergeSubject(unittest.TestCase):
    """sd:6342. Git's default merge subject names the branch and ran 77
    characters; enqueue refused it after review. The brief gives the short
    subject up front."""

    def test_the_slice_builder_merges_main_with_a_short_subject(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        self.assertIn('git merge --no-ff -m "chore: merge origin/main" origin/main', body)
        self.assertNotIn("git merge --no-edit", body)


class SliceBuilderBodyTrailer(unittest.TestCase):
    """sd:6626. Build run 137 copied its commit's `Closes:` trailer into the
    PR body; enqueue refuses a body trailer (sd:3704) and takes items by
    `--item`, so the brief says the body carries none."""

    def test_the_slice_builder_keeps_closes_lines_out_of_the_body(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        self.assertIn("No line starts with `Closes:`, `Item:` or `Delivers:`", body)


class SliceBuilderNamesAnItemOnEveryCommit(unittest.TestCase):
    """sd:14753. The agent said partial work leaves the `Closes:` trailer
    out, so a builder's commit below the tip named no item; `sd-ship
    prepare` refuses that commit on a rebase merge, and the lead squashed
    after review, which cost a review round."""

    def test_the_slice_builder_names_its_item_on_a_partial_commit(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        flat = " ".join(body.split())
        self.assertNotIn("partial work just leaves the trailer out", flat)
        self.assertIn("names its item with `Refs: sd:N`", flat)
        self.assertIn("refuses a commit below the tip that names no item", flat)


class SliceBuilderDecisionNote(unittest.TestCase):
    """sd:3112. A builder that skips an item for an operator decision writes a
    `question` note with `Option:` lines, which the dashboard shows as buttons;
    a free-text `Decision needed:` comment gave the operator nothing to click."""

    def test_the_slice_builder_records_a_decision_as_a_question_with_options(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        self.assertIn("--kind question", body)
        self.assertIn("Option: <a>", body)
        self.assertNotIn("Decision needed", body)


class SliceBuilderPageShots(unittest.TestCase):
    """sd:6007. Misaligned dropdowns, missing help icons, a missing Park and
    counts in labels passed review and tests: a builder that touches a page
    captures it dark and light, desktop and phone width, and the lead looks
    before enqueue. The command the builder is told to run must exist."""

    def test_the_slice_builder_captures_touched_pages_for_the_lead(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        for needle in ("dark and light, at desktop and phone width", "dashboard/dashboard.sh shots --out",
                       "Name each PNG in the report", "any page shots"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        launcher = (REPO_ROOT / "dashboard" / "dashboard.sh").read_text(encoding="utf-8")
        self.assertIn('  shots) shift; cmd_shots "$@" ;;', launcher)
        workflow = (REPO_ROOT / "dashboard" / "sd_dashboard" / "v2" / "help.md").read_text(encoding="utf-8")
        self.assertIn("the lead also looks at the builder's page shots", workflow)


class SliceBuilderClaimsItems(unittest.TestCase):
    """sd:5961. Items read `planning` while builders worked them: only the
    retired runner's build claim moved one to `in_progress`. A builder
    claims each item it takes, with the existing status verb."""

    def test_the_slice_builder_moves_each_item_it_takes_to_in_progress(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        self.assertIn("sd task status N in_progress --reason", body)


class SliceBuilderBeat(unittest.TestCase):
    """sd:9915. Leads spawned builders with the Agent tool and registered no
    run; each builder's beat exited 1 and the builder treated it as a failure.
    A beat with no registered run is skipped, not a stop."""

    def test_the_slice_builder_skips_the_beat_when_no_run_is_registered(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        self.assertIn("sd builds beat N", body)
        self.assertIn("no open teammate run holds item", body)
        self.assertIn("skip every later beat", body)

    def test_the_slice_builder_stops_when_the_lead_registered_no_run(self) -> None:
        """sd:12788: a builder the lead spawned with no run was missing from the Queue. Operator ruling after
        eight review rounds on self-registration: the lead registers every builder; one that finds no run
        stops before it writes anything and asks to be registered."""
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        probe = body.index("run `sd builds beat N` once for each item of your brief")
        # Review: a note is a write, so the probe precedes the question note too.
        self.assertLess(probe, body.index("--kind question"), "probe before any note")
        self.assertLess(probe, body.index("worktree add -b"), "probe before any write")
        self.assertLess(probe, body.index("sd task status N in_progress"), "probe before the claim")
        self.assertIn("stop, write nothing, and report `not verified: no run holds item N", body)
        self.assertNotIn("sd builds beat --start N [M ...]", body)
        reference = (AGENTS.parent / "dashboard" / "sd_dashboard" / "v2" / "help.md").read_text(encoding="utf-8")
        self.assertNotIn("a builder you did not register may have registered itself", reference)

class SliceBuilderChecksEnqueueRules(unittest.TestCase):
    """sd:12839: 24 lane enqueues refused a body line over 72, a title over 63 or a title that is no
    Conventional Commit. The builder runs enqueue's own check on its title, body and commits first."""

    def test_the_slice_builder_runs_the_enqueue_check_before_the_report(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        check = body.index("sd-docs-lint --pr-body <file> --pr-title <title file>")
        self.assertLess(check, body.index("## Report"))
        self.assertIn("Fix every FAIL it prints before you report", body)


    def test_the_slice_builder_runs_make_precheck_before_the_report(self) -> None:
        """sd:12840: precheck and the mypy ratchet are a required step, not an example lint target."""
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        check = body.index("`make precheck`")
        self.assertLess(check, body.index("## Report"))
        self.assertIn("mypy ratchet", body)

class SliceBuilderDeletePass(unittest.TestCase):
    """sd:14564: no step looked for code to delete before a reviewer saw a change. After the tests pass and
    before the body, the builder runs ponytail-review on its own diff and lists each cut in the Summary."""

    def test_the_slice_builder_runs_a_delete_pass_before_the_body(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        step = body.index("`ponytail:ponytail-review`")
        self.assertLess(body.index("`make precheck`"), step)
        self.assertLess(step, body.index("Write the pull-request body"))
        for needle in ("`Cut: <what>`", "`Cut: nothing found`", "`Cut: skill not installed`",
                       "docs-only or deletion-only", "trust boundary"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        # Review round 1: a cut moves the head, so precheck runs again; the diff is against the build's base.
        step_text = " ".join(body[step:body.index("Write the pull-request body")].split())
        self.assertIn("rerun step 5's tests and `make precheck`", step_text)
        self.assertIn("against your base (`origin/main`, or the base your brief names)", step_text)


class SliceBuilderTestPause(unittest.TestCase):
    """sd:3173. Lane gates timed out while builders ran their focused tests beside them;
    run through `sd gate run`, a builder's tests wait in the machine gate queue.
    sd:5409: in arrival order, bounded so the wait and the tests fit the 600 s foreground limit."""

    def test_the_slice_builder_runs_focused_tests_in_the_gate_queue(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        self.assertIn("sd gate run --max-wait 240 --label", body)
        self.assertIn("every gate slot is held", body)
        self.assertIn("exits 75", body)
        self.assertNotIn("exits 69", body)


class SliceBuilderResultNote(unittest.TestCase):
    """pack sd:5963. The retired runner wrote each run's result to its item;
    a builder's report reaches only the lead's session, so the builder notes
    each item with its head, fail-first line and result lines before it reports."""

    def test_the_slice_builder_notes_each_item_before_it_reports(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        step = body.split("\n8. ", 1)[1].split("\n\n", 1)[0]
        self.assertIn("sd task note N '<head>", step)
        for needle in ("fail-first line", "result lines", "one per item"):
            with self.subTest(needle=needle):
                self.assertIn(needle, step)
        self.assertLess(step.index("sd task note N"), step.index("Report, then freeze"))


class SliceBuilderFormatCheck(unittest.TestCase):
    """sd:11507. A builder reported "clippy clean"; the lead's review gate
    then failed on `cargo fmt --check`, costing a fix commit and a second
    review at a moved head. The builder runs the repository's cheap format
    and lint targets before its report, and the report quotes their pass."""

    def test_the_slice_builder_runs_the_format_check_before_its_report(self) -> None:
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        step = body.split("\n5. ", 1)[1].split("\n6. ", 1)[0]
        for needle in ("format check", "make fmt", "cargo fmt --check"):
            with self.subTest(needle=needle):
                self.assertIn(needle, step)
        report = body.split("## Report", 1)[1]
        self.assertIn("format check", report)

    def test_the_slice_builder_runs_the_precheck_at_its_final_head(self) -> None:
        """Pack sd:13824: the focused suites missed a file-mode failure the repository's precheck catches; the
        lead ran it by hand before each enqueue. The builder runs `make precheck` where the Makefile has one."""
        _, body = (AGENTS / "sd-slice-builder.md").read_text(encoding="utf-8").split("\n---\n", 1)
        step = body.split("\n5. ", 1)[1].split("\n6. ", 1)[0]
        self.assertIn("`make precheck`", step)
        # After the merge of origin/main, not before it: the merge moves the head the gate runs (lead review).
        merge = body.split("\n6. ", 1)[1].split("\n7. ", 1)[0]
        self.assertIn("`make precheck` at that final head", merge)
        self.assertIn("precheck", body.split("## Report", 1)[1])


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()

    def install(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        rc = sd_install.main([*args, "--home", str(self.home)], out=out)
        return rc, out.getvalue()

    @property
    def receipt(self) -> dict:
        path = self.home / ".local" / "state" / "sd-ai-command-pack" / "installed.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_agents_land_verbatim_in_the_claude_agents_home(self) -> None:
        rc, _ = self.install("--user")
        self.assertEqual(rc, 0)
        for source in agent_files():
            target = self.home / ".claude" / "agents" / source.name
            with self.subTest(agent=source.name):
                self.assertTrue(target.is_file(), f"{target} missing")
                self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_the_receipt_records_them_as_agents_not_skills(self) -> None:
        """Kind is what `--uninstall` and the drift check read; conflating the
        two would make an agent look like a skill that lost its home."""

        self.install("--user")
        kinds = {
            row["kind"]
            for row in self.receipt["owned"]
            if row["path"].endswith(tuple(f"agents/{p.name}" for p in agent_files()))
        }
        self.assertEqual(kinds, {"agent:claude"})

    def test_agents_are_not_rendered_to_codex_or_opencode(self) -> None:
        """The stated limit, pinned so it cannot erode into a half-render.

        Codex agents are TOML with the instructions embedded; producing that is
        a translation this renderer deliberately does not do.
        """

        self.install("--user")
        codex_agents = self.home / ".codex" / "agents"
        # By stem and any extension, not by filename: Codex's native agent
        # format is `.toml`, so a check for `<name>.md` would pass over
        # exactly the render this limit exists to forbid.
        landed = sorted(
            path.name
            for path in (codex_agents.glob("*") if codex_agents.is_dir() else [])
        )
        self.assertEqual(landed, [], f"agents rendered to {codex_agents}")
        # A name that is legitimately both an agent and a skill would render to
        # the skill homes on the skill's own account. None collide today; the
        # exemption is here so a future collision fails the *render*, not this.
        skills = {surface.name for surface in sd_install.discover_surfaces(REPO_ROOT)}
        roots = (
            self.home / ".codex" / "skills",
            self.home / ".config" / "opencode" / "commands",
        )
        for source in agent_files():
            if source.stem in skills:
                continue
            for root in roots:
                with self.subTest(agent=source.name, root=root.name):
                    # Both spellings: the skill homes are directory-layout, so
                    # an agent rendered through that path would land as
                    # `<name>/SKILL.md` and a file-only glob would miss it.
                    self.assertFalse((root / source.stem).exists())
                    self.assertEqual(sorted(root.glob(f"{source.stem}.*")), [])

    def test_uninstall_takes_them_with_it(self) -> None:
        self.install("--user")
        rc, _ = self.install("--uninstall")
        self.assertEqual(rc, 0)
        for name in (p.name for p in agent_files()):
            with self.subTest(agent=name):
                self.assertFalse((self.home / ".claude" / "agents" / name).exists())

    def test_a_checkout_without_agents_still_installs(self) -> None:
        """Discovery returns nothing rather than failing on an absent directory.

        The skills half of the install is what the command exists for, and a
        checkout predating `agents/` -- or a future one that retires it -- must
        converge instead of erroring.
        """

        checkout = self.home / "checkout"
        folder = checkout / "skills" / "sd-probe"
        folder.mkdir(parents=True)
        (folder / sd_install.SKILL_FILE).write_text(
            "---\nname: sd-probe\n---\n\nprobe surface\n", encoding="utf-8"
        )
        self.assertEqual(sd_install.discover_agents(checkout), [])
        # A path names it, because criterion 24 says the installer renders
        # what a path names and refuses a checkout that names nothing.
        (checkout / "skills" / sd_install.PATHS_FILE).write_text(
            json.dumps({"paths": {
                "research": {"summary": "sources to brief", "skills": ["sd-probe"]},
                "development": {"summary": "plan to ship", "skills": []},
                "act": {"summary": "brief to send", "skills": []},
            }}),
            encoding="utf-8",
        )
        context = sd_install.Context(
            checkout=checkout,
            home=self.home,
            environ={
                "XDG_STATE_HOME": str(self.home / ".local" / "state"),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
            },
        )
        out = io.StringIO()
        self.assertEqual(sd_install.cmd_user(context, out), 0)
        self.assertNotIn("agents", out.getvalue())


class TheFactCheckTakesTheShownHeadline(unittest.TestCase):
    """sd:12140: Refresh fact-check passes `headline=`, the stamp and then the
    headline a publication shows. The skill refuses an unknown argument, so it
    must name this one, audit the text as H1 and open fact-check.md with the
    stamp, whose `title=` is what `record_gate` reads."""

    def test_the_skill_names_the_argument_the_dashboard_passes(self) -> None:
        page = FACT_CHECK.read_text(encoding="utf-8")
        arguments = page[page.index("## Arguments"):page.index("## Workflow")]
        self.assertIn("- `headline=`", arguments)
        self.assertIn("claim `H1`", page)
        self.assertIn("first line of `fact-check.md`", page)
        # sd:11632: the Refresh fact-check run's brief passes it, the stamp first, JSON-quoted.
        brief = (REPO_ROOT / "dashboard" / "sd_dashboard" / "fix_session.py").read_text(encoding="utf-8")
        self.assertIn("`headline=` with this value", brief)
        self.assertIn('argument=json.dumps(f"{stamp} {headline}"', brief)

    def test_the_skill_stops_when_the_stamp_no_longer_matches_the_file(self) -> None:
        """sd:12140 review: the stamp attests the generation and the index.md
        bytes the dashboard read. The skill names both, and stops before it
        writes a report for bytes other than those `index=` names."""
        page = FACT_CHECK.read_text(encoding="utf-8")
        self.assertIn("`gen=`, `index=` and `title=`", page)
        self.assertIn("refuses a report stamped for an earlier generation", page)

    def test_the_skill_writes_only_while_the_stamp_matches_the_piece_now(self) -> None:
        """Lane review of build/sd-3065: a headline edit leaves index.md as it
        was, so a hash of the file alone let a stale copied line replace the
        current report. The skill reads the piece's gates now and compares all
        three stamp values before it writes."""
        page = FACT_CHECK.read_text(encoding="utf-8")
        self.assertIn("sd writing get --piece", page)
        self.assertIn("`generation`, `index_sha256` and `title_sha256`", page)
        self.assertNotIn("shasum -a 256", page)


if __name__ == "__main__":
    unittest.main()
