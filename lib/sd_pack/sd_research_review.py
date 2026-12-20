#!/usr/bin/env python3
"""The mechanical half of the pre-publication adversarial review.

This checks the things a script can decide: that every rendered document carries
a provenance block, closes with a Status section separating what was verified
from what was not, and is rendered from a source no newer than its build; that
exactly one configured document carries the `START HERE — ` title; that the
repository's `CLAUDE.md` has not drifted from the pack's template; that each
map under `20-map/` carries stable row IDs and a gaps section; and that the
project has an architecture overview under `05-architecture/` that the config
renders. The last two warn rather than fail. It also checks that the render hook
is installed and current under every trigger, so renders and mirrors cannot go
stale unseen. It cannot
judge whether a claim is true — that is the other half, and it is printed as a
checklist rather than pretending the green ticks cover it.

Deliberately not checked: citations of `90-scratch/`. The first cut flagged
them, and every hit was correct work — layout tables describing the folder, and
a registry entry naming a superseded pass *as* superseded, which the
conventions ask for. "Cites as evidence" and "names as superseded" are not
mechanically separable, and a check that fires on correct behaviour teaches
people to ignore the output.

Checked here but owned elsewhere: work items under `docs/work/`. They follow
the workflow's work-item rules, not the research conventions, and `sd-docs-lint` is their linter —
but a repository following both standards used to get "Mechanical checks pass"
from this tool while the other one was failing, so the lint is run when the
directory exists.

Usage:  sd-research-kit review        # from inside the research repo

`review` takes no argument: it checks the repository you are standing in
(R10-D6, the same move `render` made). Exit 1 if any check fails; exit 2 when
there is no `research.conf.py`, in which case nothing here is checked, the work
items included.
"""
import datetime
import difflib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from sd_lib import git_output, imports_agents

# Imported, not spelled again: the two spellings split once already.
from sd_research_publish import DASHBOARD_DIR, execute_conf
from sd_research_publish_hook import HOOK, HOOK_TRIGGERS


def load_docs(repo):
    """The DOCS list out of research.conf.py, read the way `render` reads it."""
    ns = execute_conf(Path(repo), "review")
    if ns is None:
        return None
    return ns.get("DOCS") or []


def provenance(text):
    """H1, then a non-empty paragraph, then `---`.

    The renderer strips everything above the rule, so this block exists only for
    readers of the markdown — which is exactly why it rots unnoticed.
    """
    lines = text.split("\n")
    if not lines or not lines[0].startswith("# "):
        return False, "no H1 on the first line"
    try:
        rule = next(i for i, line in enumerate(lines) if line.strip() == "---")
    except StopIteration:
        return False, "no `---` after the provenance block"
    body = [line for line in lines[1:rule] if line.strip()]
    if not body:
        return False, "provenance block is empty"
    return True, " ".join(body)[:80]


def status_section(text):
    """A closing section that says what is *not* settled.

    Heading names vary honestly — `## Status`, `## 9. Status`,
    `## Status and confidence`, `## 8. Evidence status` all do the same job — so
    the heading match is on the word anywhere in the title, not a prefix. It is
    the word `status` and nothing else: matching `evidence` or `confidence` too
    caught prose headings like "Evidence the thesis is landing" and reported
    them as defective Status sections, which is a worse error than missing one.

    The gate inside is one-sided on purpose. A document can express *verified* in
    a dozen ways ("read directly", "probed 2026-08-26", "first-party"), so
    requiring the word would fail good sections; but stating a limit takes a
    negative term, and the failure this check exists to catch is the section that
    only lists what went right. Whether the split is honest is the reader's job —
    this only asks that the other side is on the page at all.
    """
    HEAD = re.compile(r"^(#{2,3})\s+(?:\d+\.\s*)?(.+)$", re.M)
    NAME = re.compile(r"\bstatus\b", re.I)
    LIMIT = re.compile(r"\bnot verified\b|\bunverified\b|\buntested\b|"
                       r"\bunquantified\b|\bunproven\b|\bnot measured\b|"
                       r"\bnot replicated\b|\bmodelled\b|\bmodeled\b|"
                       r"\bassumed\b|\bnot confirmed\b|\bopen question", re.I)
    heads = [(m.start(), m.end(), len(m.group(1)), m.group(2).strip()) for m in HEAD.finditer(text)]
    found = None
    for i, (_, hend, level, title) in enumerate(heads):
        if not NAME.search(title):
            continue
        found = title
        # Bound the section, so a later section's caveats cannot vouch for this one.
        stop = next((s0 for s0, _, lv, _ in heads[i + 1:] if lv <= level), len(text))
        if LIMIT.search(text[hend:stop]):
            return True, title
    if found:
        return False, f"`{found}` does not say what is *not* settled"
    return False, "no Status section"


def render_hook(repo):
    """sd:14940: the re-render hook, current, under every trigger git runs it on.

    Without it a commit, pull or checkout leaves `docs/dashboard/` and the
    mirrors stale, and nothing says so: 11 of 17 checkouts lacked it unseen.
    `--git-path hooks` is the directory git runs hooks from, so a
    `core.hooksPath` elsewhere fails as a missing hook does. Outside git no
    hook can run, so that only warns.
    """
    hooks = git_output(["rev-parse", "--path-format=absolute", "--git-path", "hooks"], Path(repo))
    if not hooks:
        print("  WARN not a git repository: no render hook keeps docs/dashboard/ current")
        return 0
    stale = []
    for name in HOOK_TRIGGERS:
        hook = Path(hooks) / name
        try:
            current = hook.read_text(encoding="utf-8", errors="replace") == HOOK and os.access(hook, os.X_OK)
        except OSError:
            current = False
        if not current:
            stale.append(name)
    if not stale:
        return 0
    print(f"  FAIL render hook missing, older or not this kit's on {', '.join(stale)} in {hooks}: "
          "renders and mirrors go stale unseen; run `sd-research-kit init-hook`")
    return 1


def work_items(repo):
    """Work items belong to `sd-docs-lint`; saying nothing about them is the bug.

    A repository can follow both standards at once: `sd-research-repo` governs
    the documents named in `research.conf.py`, the workflow governs the items under
    `docs/work/`. Nothing connected the two linters, so `review` could print
    "Mechanical checks pass" in a repository whose work items were failing
    `sd-docs-lint` — a sentence true about this tool's own scope and false about
    the repository the reader is standing in. That is the shape of failure this
    file exists to prevent, so it should not ship one.

    The lint is run rather than merely advertised, because a gate nobody invokes
    is not a gate. A repository with no `docs/work/` never pays for it.

    Only a tracked `docs/work/` counts (sd:3705): an ignored one held local
    items, so the lint failed a developer checkout and passed its clean
    worktree. Outside git the folder on disk answers, and the lint says why.
    """
    work = os.path.join(repo, "docs", "work")
    tracked = git_output(["ls-files", "--deduplicate", "-z", "--", "docs/work"], Path(repo))
    if not (tracked if tracked is not None else os.path.isdir(work)):
        return 0
    lint = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "bin", "sd-docs-lint")
    if not os.path.exists(lint):
        # A gate that cannot run is not a gate that passed. Reporting this as a
        # warning and returning 0 would reproduce the exact defect this function
        # exists to fix, one level down: the repository would print a clean
        # review because the linter was missing, which is the least trustworthy
        # moment to claim cleanliness. Partial installs are the likely cause, so
        # the message names the remedy rather than only the symptom.
        print("  FAIL docs/work/ exists, but sd-docs-lint is not beside this "
              f"script ({os.path.dirname(lint)}) — install it alongside "
              "sd-research-kit, or the work items go unchecked")
        return 1
    done = subprocess.run(
        [sys.executable, lint], cwd=repo, capture_output=True, text=True
    )
    if done.returncode == 0:
        print("  ok   docs/work/: sd-docs-lint clean")
        return 0
    # Exit 2 is "not a git repository", which is the caller's situation rather
    # than a defect in the documents — report it, do not count it as a failure.
    if done.returncode != 1:
        detail = (done.stderr or done.stdout).strip().splitlines()
        print(f"  WARN docs/work/: sd-docs-lint exited {done.returncode}"
              f"{': ' + detail[-1] if detail else ''}")
        return 0
    failures = [
        line[len("FAIL "):] for line in done.stderr.splitlines()
        if line.startswith("FAIL ")
    ]
    # sd-docs-lint reports absolute paths; this output is read next to
    # repo-relative document names, so make the two agree. The lint resolves its
    # root through git, which returns the real path, while `repo` came from the
    # caller's cwd -- on macOS those differ for anything under /tmp (/var vs
    # /private/var) and they differ for any symlinked checkout, so a plain prefix
    # strip silently does nothing. Try the resolved prefix as well; failing to
    # shorten a path is cosmetic, so an unrecognised one is printed whole.
    prefixes = {repo + os.sep, os.path.realpath(repo) + os.sep}
    for failure in failures:
        for prefix in prefixes:
            if failure.startswith(prefix):
                failure = failure[len(prefix):]
                break
        print("  FAIL " + failure)
    return len(failures) or 1


TEMPLATE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "skills", "sd-research-repo", "templates", "CLAUDE.md",
)

#: The per-path rules laid beside `CLAUDE.md` as `.claude/rules/<name>` (sd:11321): sections a reader needs
#: only while touching those paths, so the always-loaded file stays short.
RULES = os.path.join(os.path.dirname(TEMPLATE), "claude-rules")
REPO_RULES = os.path.join(".claude", "rules")


def rule_names():
    """The template's rule files, by name; none when the folder is missing."""
    try:
        return sorted(name for name in os.listdir(RULES) if name.endswith(".md"))
    except OSError:
        return []


def without_front_matter(text):
    """`text` past a leading `---` block, the `paths:` a rule loads by; the rest is compared."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + 5:]
    return text


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def with_rules(text, folder):
    """`text` and the body of each template rule file found in `folder`: what the drift check compares.

    A repo that still states a rule's section in its `CLAUDE.md` carries it as well as one that moved
    it, so the move itself is no drift; a section in neither is."""
    parts = [text]
    for name in rule_names():
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            parts.append(without_front_matter(read_text(path)))
    return "\n".join(parts)


#: A `CLAUDE.md` that is only this import loads `AGENTS.md` (sd:11325): that file holds the instructions.
AGENTS_IMPORT = "@AGENTS.md"


def instructions_file(repo):
    """The file that holds `repo`'s instructions: `AGENTS.md` when `CLAUDE.md` is only its import."""
    claude = os.path.join(repo, "CLAUDE.md")
    if os.path.isfile(claude) and imports_agents(read_text(claude)):
        return os.path.join(repo, "AGENTS.md")
    return claude


def template_text():
    """The template `CLAUDE.md` with its rule files, as one text."""
    return with_rules(read_text(TEMPLATE), RULES)


def rule_heads():
    """Each section the template keeps in a rule file, with that file's name."""
    return {head: name for name in rule_names()
            for head, _ in sections(without_front_matter(read_text(os.path.join(RULES, name)))) if head}


# The template's own substitution marker. It survives inside fenced examples, so
# a repo that filled one in and a repo that kept the placeholder both match.
SLOT = re.compile(r"<[^<>\n]+>")

# What a repo legitimately writes where the template describes a value: the
# mirror folder URL, the absolute path of a document, a `file:///` link. These
# are the only substitutions the template invites that are not `<...>` slots,
# and they are recognisable as values rather than as prose.
LOCAL_VALUE = re.compile(r"https?://\S+|file:///\S+|/(?:Users|home|opt|srv|var|mnt)/\S+")

FENCE_LINE = re.compile(r"^\s*```")

#: The section where a repo declares the template blocks it deliberately states
#: differently. Without it the detector has no word for a *substitution*: it can
#: tell an addition (local content, left alone) from a deletion (drift), but a
#: repo that replaces a template block with a better one for its situation looks
#: exactly like a repo that fell behind. Two of the five research repos do
#: exactly that -- they publish to a team Notion space, so the template's
#: personal `file:///` Source header would put an absolute path on a page read by
#: people who have no such checkout -- and they had no way to say so. A detector
#: that reports a repo forever for doing the right thing is a detector that gets
#: switched off, which is the failure this whole check exists to prevent.
OVERRIDES_HEADING = "Local overrides of the shared template"

#: Each entry names an H2 section or the opening, followed by its reason.
OVERRIDE_ENTRY = re.compile(
    r"^-\s+`(?:##\s+(?P<head>[^`\s][^`\n]*)|the opening)`\s*(?P<reason>.*)$", re.S
)


def sections(text):
    """(heading, body) pairs, split on `##` headings outside code fences.

    The fence tracking is not decoration: both files carry fenced markdown
    examples whose content begins `## 1. First section`, and splitting on those
    invents a section that exists in neither document.
    """
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    head, fence = "", False
    for line in text.split("\n"):
        if FENCE_LINE.match(line):
            fence = not fence
        elif not fence and line.startswith("## "):
            out.append((head, "\n".join(buf)))
            head, buf = line[3:].strip(), []
            continue
        buf.append(line)
    out.append((head, "\n".join(buf)))
    return out


def blocks(body):
    """Blank-line-separated blocks, with fenced code kept whole."""
    out: list[str] = []
    buf: list[str] = []
    fence = False
    for line in body.split("\n"):
        if FENCE_LINE.match(line):
            fence = not fence
            buf.append(line)
            continue
        if not line.strip() and not fence:
            if buf:
                out.append("\n".join(buf).strip())
            buf = []
            continue
        buf.append(line)
    if buf:
        out.append("\n".join(buf).strip())
    return [b for b in out if b.strip()]


def flat(block):
    return re.sub(r"\s+", " ", block).strip()


def fills_a_slot(template_block, repo_block):
    """True if the repo block is the template block with its `<...>` slots filled."""
    if not SLOT.search(template_block):
        return False
    pattern = ".+?".join(re.escape(part) for part in SLOT.split(template_block))
    return re.fullmatch(pattern, repo_block, re.S) is not None


def only_a_local_value(template_block, repo_block):
    """True if the two differ only where the repo wrote a local value.

    This is the line between template drift and intended local content inside a
    section both files carry. Every span where the repo departs from the
    template is looked at: if what the repo put there is a URL or an absolute
    path — a Notion folder, a `file:///` document link — the departure is the
    repo filling in its own identity, which is what the template asks for. If
    what the repo put there is prose, the repo is carrying a wording the
    template no longer has, which is drift.
    """
    left, right = template_block.split(), repo_block.split()
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if not LOCAL_VALUE.search(" ".join(right[j1:j2])):
            return False
    return True


def words(text):
    """The block's words in order, lower-cased, with markup and punctuation gone."""
    return " " + " ".join(re.findall(r"\w+", text.lower())) + " "


def said_within(template_block, repo_block):
    """True if the repo block says the whole template block, and possibly more.

    The template shrank on 2026-09-24, and several of its blocks became a run of
    words inside a longer block the research repos already carried. A repo
    that still says the longer form says everything the template says, so it
    has not fallen behind: the template is a floor. Markup and punctuation are
    ignored, because the shorter form may end a sentence where the longer one
    continued it.
    """
    want = words(template_block)
    return bool(want.strip()) and want in words(repo_block)


def carried_by(want, candidates):
    """The repo block that carries this template block, and the best ratio seen.

    The carrier is None when no block does. The ratio only picks the wording of
    the finding, `reworded` or `gone`.
    """
    best, ratio = "", 0.0
    for candidate in candidates:
        score = difflib.SequenceMatcher(None, want, candidate).ratio()
        if score > ratio:
            best, ratio = candidate, score
    if best and (
        best == want
        or fills_a_slot(want, best)
        or only_a_local_value(want, best)
    ):
        return best, ratio
    wider = [c for c in candidates if said_within(want, c)]
    return (wider[0] if wider else None), ratio


# Below this, the nearest repo block is a different block rather than an edited
# one, so the template block is reported as gone instead of as reworded. It
# changes the wording of a finding, never whether one is reported.
REWORDED_FLOOR = 0.40


def section_name(head):
    """Use one label for drift findings and override reports."""
    return f"`## {head}`" if head else "the opening"


def drift(template_text, repo_text):
    """Template-owned blocks this repo no longer carries.

    One-directional on purpose. The template is a floor, not a ceiling: what it
    states, the repo should state. What the repo adds — whole local sections,
    local paragraphs inside a shared section — is the repo doing its job, and is
    counted but never reported as a defect. A detector that called every
    difference drift would fire on all five research repos forever and be
    switched off within a week.
    """
    findings: list[tuple[str, str, str]] = []
    local = 0
    repo_sections: dict[str, str] = {}
    for head, body in sections(repo_text):
        repo_sections.setdefault(head, body)
    seen = set()

    for head, body in sections(template_text):
        seen.add(head)
        name = section_name(head)
        if head not in repo_sections:
            findings.append((name, "section is missing", ""))
            continue
        candidates = [flat(b) for b in blocks(repo_sections[head])]
        matched = set()
        for block in blocks(body):
            want = flat(block)
            carrier, ratio = carried_by(want, candidates)
            if carrier is not None:
                matched.add(carrier)
                continue
            how = "reworded" if ratio >= REWORDED_FLOOR else "gone"
            findings.append((name, how, want))
        local += len([c for c in candidates if c not in matched])

    local += len([h for h, _ in sections(repo_text) if h not in seen])
    return findings, local


def override_entries(repo_text):
    """Each bullet under the overrides heading, outside fences, continuation kept."""

    body = next((text for head, text in sections(repo_text)
                 if head == OVERRIDES_HEADING), "")
    # Examples must not authorize overrides, including fences next to prose.
    lines, fence = [], False
    for line in body.splitlines():
        if FENCE_LINE.match(line):
            fence = not fence
        elif not fence:
            lines.append(line)
    # Split the bullet list back into bullets, keeping each entry's
    # continuation lines with it: a reason wraps, and the wrapped half is the
    # half that says why.
    return [entry.strip() for block in blocks("\n".join(lines))
            for entry in re.split(r"\n(?=\s*-\s)", block)]


def declared_overrides(repo_text):
    """Return declared reasons by heading; the empty heading denotes the opening."""

    found: dict[str, str] = {}
    for entry in override_entries(repo_text):
        match = OVERRIDE_ENTRY.match(entry)
        if match:
            reason = flat(match.group("reason")).strip(" —-:")
            found[(match.group("head") or "").strip()] = reason
    return found


def override_faults(declared, template_heads):
    """The override entries that cannot be honoured, as printable failures.

    A stale entry is worth catching for the same reason the drift check is: it
    is a claim about the template that nothing re-reads. An override naming a
    section the template no longer has is silently covering nothing, and the day
    the template grows a section by that name it would start covering it.
    """

    faults = []
    for head in sorted(declared):
        if head not in template_heads:
            faults.append(
                f"  FAIL CLAUDE.md {section_name(head)}: declared a local override of a "
                "section the template does not have — fix the name, or drop the "
                "entry now that the template has moved on")
        elif not declared[head]:
            faults.append(
                f"  FAIL CLAUDE.md {section_name(head)}: declared a local override with "
                "no reason — say why this repo states it differently, or delete "
                "the entry and re-sync the section")
    return faults


def apply_overrides(findings, repo_text, template_text):
    """Drop the findings this repo has declared, print those and any faults.

    Returns the findings that survive and how many declared entries could not be
    honoured. Split out of `template_drift` rather than written inline: the
    decision about which findings count is one thing, and printing the report is
    another, and holding both in one function put it over the complexity
    ceiling. The ceiling was right — this is easier to read apart.
    """

    declared = declared_overrides(repo_text)
    template_heads = {head for head, _ in sections(template_text)}
    faults = override_faults(declared, template_heads)
    honoured = {head for head in declared if head in template_heads and declared[head]}

    # The cost of an override is that the template's blocks in that section stop
    # being compared, so a later change to the template lands there unseen. That
    # cost is printed on every run, with the count, rather than being paid
    # quietly: an override is a standing decision and should keep asking to be
    # re-read, not disappear into a clean report.
    for head in sorted(honoured):
        name = section_name(head)
        skipped = len([f for f in findings if f[0] == name])
        print(f"  ok   CLAUDE.md {name}: overridden locally "
              f"({skipped} template block(s) not compared) — {declared[head]}")
    for line in faults:
        print(line)

    silenced = {section_name(head) for head in honoured}
    return [f for f in findings if f[0] not in silenced], len(faults)


def template_drift(repo):
    """Report where this repo's `CLAUDE.md` has fallen behind the pack's template.

    Nothing looked before. Three findings in the 2026-09-10 fleet review were
    all one divergence between this template and the copies in the research
    repos, and it had been there six weeks because the only thing that would
    have caught it was a person reading two files side by side.
    """
    local_copy = instructions_file(repo)
    if not os.path.exists(TEMPLATE):
        # Same reasoning as `work_items`: a gate that cannot run has not passed.
        # `sd-research-kit conventions` already assumes `skills/` sits beside
        # `bin/`, so a missing template means a partial install, and the message
        # names that rather than only the symptom.
        print(f"  FAIL CLAUDE.md: the template is not at {TEMPLATE} — install "
              "the pack's skills/ alongside its bin/, or drift goes unchecked")
        return 1
    if not os.path.isfile(local_copy):
        print(f"  FAIL {os.path.basename(local_copy)}: missing — every research repo carries one, "
              f"descended from {os.path.relpath(TEMPLATE, os.path.dirname(os.path.dirname(TEMPLATE)))}")
        return 1

    template = template_text()
    own = read_text(local_copy)
    repo_text = with_rules(own, os.path.join(repo, REPO_RULES))
    findings, local = drift(template, repo_text)
    findings, faults = apply_overrides(findings, repo_text, template)
    moved = rule_heads()
    for head, _ in sections(own):
        if head in moved:
            print(f"  note CLAUDE.md {section_name(head)}: the template keeps it in "
                  f"{REPO_RULES}/{moved[head]}; move it there (sd:11321)")

    if not findings and not faults:
        print(f"  ok   CLAUDE.md: in sync with the template"
              f"{f'; {local} local block(s)/section(s) left alone' if local else ''}")
        return 0
    for where, how, excerpt in findings:
        detail = f": {excerpt[:72]}…" if excerpt else ""
        print(f"  FAIL CLAUDE.md {where}: {how}{detail}")
    if findings:
        print(f"  ---- {len(findings)} template block(s) drifted; {local} local "
              "block(s)/section(s) were left alone. Re-sync from "
              "skills/sd-research-repo/templates/CLAUDE.md keeping the local "
              "ones, or — if this repo states a section differently on purpose "
              f"— say so under `## {OVERRIDES_HEADING}`.")
    return len(findings) + faults


#: The marker `references/conventions.md` puts on the one document a reader
#: enters a research project through, under **Main document — START HERE**.
#: The rule is stated there and nowhere else; this is the marker itself, not a
#: second statement of the rule.
MAIN_TITLE = "START HERE — "


def h1(text):
    """The document's `# ` heading, or None. A fenced `# ` is a comment."""
    fenced = False
    for line in text.splitlines():
        if FENCE_LINE.match(line):
            fenced = not fenced
        elif not fenced and line.startswith("# "):
            return line[2:].strip()
    return None


def main_document(repo, docs):
    """Exactly one configured document carries the `START HERE — ` title.

    This checks the half of the convention that is inside the checkout: the
    Markdown H1, and the `title`/`h1` the config renders it under. The README's
    entry link and the title of any designated mirror, Notion or Drive, are the
    other half, they are in no file this kit reads, and they stay in the
    checklist -- which is why the ok
    line names what it covered instead of reporting a bare pass. A check that
    printed `ok` after reading two of the four surfaces would manufacture the
    confidence it exists to earn.

    Scope is the configured documents, not the tree. `90-scratch/` holds
    superseded drafts that are never cited and never mirrored, so one still
    carrying an old marker is not a duplicate -- and it is not configured.
    """
    if not docs:
        # A repo that configures no documents has no main document to name, and
        # `init-claude-md` lays the standard into exactly that repo. Demanding
        # one before there is anything to title would fail every repo on the
        # day it is set up, which is the day the standard is meant to arrive.
        return 0
    carriers, bad = [], 0
    for cfg in docs:
        src = os.path.join(repo, cfg["src"])
        if not os.path.exists(src):
            continue
        with open(src, encoding="utf-8", errors="replace") as handle:
            title = h1(handle.read())
        if title is None or not title.startswith(MAIN_TITLE):
            continue
        carriers.append(cfg["src"])
        for key in ("title", "h1"):
            rendered = str(cfg.get(key, title)).strip()
            if rendered != title:
                print(f"  FAIL {cfg['src']}: H1 is {title!r} but `{key}` renders "
                      f"it as {rendered!r} -- the standard is one title across "
                      "the H1, `title` and `h1`")
                bad += 1
    if not carriers:
        print("  FAIL main document: no configured document's H1 starts with "
              f"`{MAIN_TITLE}` -- every project has exactly one")
        return bad + 1
    if len(carriers) > 1:
        print(f"  FAIL main document: {len(carriers)} carry `{MAIN_TITLE}` "
              f"({', '.join(sorted(carriers))}) -- exactly one may")
        return bad + 1
    print(f"  ok   main document: {carriers[0]}, H1 and rendered title. Its "
          "README link and any mirror title are the checklist's half")
    return bad


#: Where `references/conventions.md` puts maps: the structured ledgers.
MAP_DIR = "20-map"

#: A stable row ID: a short capital prefix and a number, `C01`, `G-3`, `I1.2`.
ROW_ID = re.compile(r"[A-Z]{1,4}-?\d+(?:\.\d+)*")

#: A heading that names the map's gaps: `## Gaps`, `## 6. Gaps between ...`.
GAPS_HEADING = re.compile(r"#{2,6}\s.*\bgaps?\b", re.I)

TABLE_RULE = re.compile(r"\s*\|?\s*:?-{3,}")


def unfenced(text):
    """The lines outside code fences; a fenced line reads as blank."""
    out, fence = [], False
    for line in text.split("\n"):
        if FENCE_LINE.match(line):
            fence = not fence
            line = ""
        out.append("" if fence else line)
    return out


def first_columns(lines):
    """The first-column cells of each table body, markup stripped."""
    tables: list[list[str]] = []
    body: list[str] | None = None
    for i, line in enumerate(lines):
        previous = lines[i - 1] if i else ""
        if body is not None and line.lstrip().startswith("|"):
            body.append(line.split("|")[1].strip(" *`"))
            continue
        body = None
        if TABLE_RULE.match(line) and previous.lstrip().startswith("|"):
            body = []
            tables.append(body)
    return tables


def map_ledgers(repo):
    """Each map under `20-map/` keys a ledger by stable row IDs and names its gaps.

    sd:1835 and sd:1836, rulings #6985 and #6986. A ledger whose rows have IDs
    is one later documents can cite row by row; a map that names its gaps has
    checked its own completeness. Which table is the ledger is not mechanical,
    so one table keyed by IDs satisfies the first half.

    Warnings, not failures: the rulings make both required without saying they
    fail the review, and every research repo predates them. So this returns 0.
    """
    folder = os.path.join(repo, MAP_DIR)
    if not os.path.isdir(folder):
        return 0
    maps = sorted(name for name in os.listdir(folder) if name.endswith(".md"))
    clean = True
    for name in maps:
        with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as handle:
            lines = unfenced(handle.read())
        label = f"{MAP_DIR}/{name}"
        if not any(cells and all(ROW_ID.fullmatch(c) for c in cells)
                   for cells in first_columns(lines)):
            clean = False
            print(f"  WARN {label}: no table keyed by stable row IDs (C01, C02, ...)"
                  " -- number the ledger's rows so other documents can cite them")
        if not any(GAPS_HEADING.match(line) for line in lines):
            clean = False
            print(f"  WARN {label}: no gaps section -- name what the map does not"
                  " cover under a heading with the word `Gaps`")
    if maps and clean:
        print(f"  ok   {MAP_DIR}/: {len(maps)} map(s), each with stable row IDs "
              "and a gaps section")
    return 0


#: Where `references/conventions.md` puts the project's architecture overview.
ARCHITECTURE_DOC = "05-architecture/architecture.md"


#: An overrides entry that omits the overview: its path, or its folder, in
#: backticks, then the reason. Exact, like a section entry: prose that only
#: mentions the path declares nothing.
ARCHITECTURE_OVERRIDE = re.compile(
    r"^-\s+`05-architecture/(?:architecture\.md)?`\s*(?P<reason>.*)$", re.S)


def architecture_omitted(repo):
    """The reason this repo's overrides give for having no overview, or ""."""

    path = instructions_file(repo)
    if not os.path.isfile(path):
        return ""
    for entry in override_entries(read_text(path)):
        if match := ARCHITECTURE_OVERRIDE.match(entry):
            if reason := flat(match.group("reason")).strip(" —-:"):
                return reason
    return ""


def architecture_overview(repo, docs):
    """The project has one architecture overview, and the config renders it.

    pack sd:5660: the stage joined the layout on 2026-10-21, after every
    research repo was laid out. So a missing overview, or one no `DOCS` entry
    renders, warns and never fails; this returns 0. A repo with no system to
    draw declares that under its overrides heading, and the warning stops
    (sd:12316).
    """
    rendered = {os.path.normpath(cfg.get("src", "")) for cfg in docs}
    omitted = architecture_omitted(repo)
    exists = os.path.isfile(os.path.join(repo, ARCHITECTURE_DOC))
    if omitted and not exists:
        print(f"  ok   {ARCHITECTURE_DOC}: omitted by a local override -- {omitted}")
        return 0
    if omitted:
        print(f"  WARN {ARCHITECTURE_DOC}: the local override omits it, but it "
              "exists -- drop the override entry")
    if not exists:
        print(f"  WARN {ARCHITECTURE_DOC}: missing -- copy it from the pack's "
              "skills/sd-research-repo/templates/ and draw the project's parts")
    elif os.path.normpath(ARCHITECTURE_DOC) not in rendered:
        print(f"  WARN {ARCHITECTURE_DOC}: not in research.conf.py DOCS -- "
              "render does not publish it")
    else:
        print(f"  ok   {ARCHITECTURE_DOC}: present and configured")
    return 0


NOT_A_RESEARCH_REPO = 2
"""`main()`'s exit when the cwd has no `research.conf.py` (sd:10 requirement 13).

Distinct from 1, the exit for a failed mechanical check, so a caller can tell
"this is not a research repo" from "this one has findings". `check()` returns
None for it rather than a count: `main()` prints the count it returns as
"N mechanical check(s) failed", and a 2 there would read as two failures.
"""


def check(repo):
    """The count of failed mechanical checks, or None outside a research repo."""

    repo = os.path.abspath(repo)
    name = os.path.basename(repo)
    docs = load_docs(repo)
    if docs is None:
        # The refusal goes to stderr, where `init_main`'s refusals go. The
        # checklist and the pass/fail line are for a research repo, and
        # `main()` prints neither.
        print(f"{name}: no research.conf.py — not a research repo", file=sys.stderr)
        return None
    bad = 0
    print(f"\n== {name}")
    for cfg in docs:
        src = os.path.join(repo, cfg["src"])
        label = cfg["src"]
        if not os.path.exists(src):
            print(f"  FAIL {label}: source is missing")
            bad += 1
            continue
        text = open(src, encoding="utf-8", errors="replace").read()

        ok, detail = provenance(text)
        if not ok:
            print(f"  FAIL {label}: {detail}")
            bad += 1

        ok, detail = status_section(text)
        if not ok:
            print(f"  FAIL {label}: {detail}")
            bad += 1

        out = os.path.join(repo, DASHBOARD_DIR, cfg.get("out", "") + ".html")
        if not os.path.exists(out):
            print(f"  WARN {label}: not rendered yet")
        elif os.path.getmtime(src) > os.path.getmtime(out):
            when = datetime.date.fromtimestamp(os.path.getmtime(src)).isoformat()
            print(f"  FAIL {label}: edited {when}, newer than its build — re-render")
            bad += 1

    if not bad:
        print(f"  ok   {len(docs)} document(s): provenance, Status, build freshness")
    return (bad + main_document(repo, docs) + template_drift(repo)
            + map_ledgers(repo) + architecture_overview(repo, docs) + work_items(repo)
            + render_hook(repo))


CHECKLIST = """
The half no script can do — work it before publishing, per document:

  The information
    1. List the load-bearing claims. If the conclusion survives without a claim,
       it is not load-bearing; if it does not, that claim carries the document.
    2. For each, open the cited source again and read it. Default to refuted:
       a claim stands only if the source actually says it, not merely that it
       is consistent with it.
    3. Numbers: check the unit, the date and the denominator, not the digits.
       A rate without its base has not been checked.
    4. A claim no source supports is cut, or moved to Status as explicitly
       unverified. It never stays in the body, where a reader will assume it
       was checked.
    5. Say what you could not check and why. A stated gap is useful; a silent
       one is a defect.

  The product
    6. Read the rendered page as someone who has not seen the source material.
       Does the conclusion follow from what is on the page, or only from what
       you happen to know?
    7. Look for the load-bearing thing left implicit — the assumption doing the
       work that the document never states.
    8. Check each drained mirror matches the source, and that handling
       restrictions survived the mirror. A document with no `notion=` or
       `drive=` key has no mirror to check, and neither has one whose key is
       `None` or `False` -- the off position, which designates nothing rather
       than designating a default. Include the main document's
       other two surfaces, which no check above reaches: the README's entry
       link and table, and any mirror's title and container. `review` read its
       H1 and rendered title and said so; these two nothing read.

  The second reader
    9. Run the independent pass through `sd-review`, from the repo. It takes
       one reader, the first ready one in the provider registry's reviewer
       order, with this repo's consent (`reviewers:` in CLAUDE.local.md),
       vendor independence
       and fallback: a reviewer that fails or is disabled hands the pass to
       the next enabled one instead of blocking it. `--lens research-brief`
       keeps the research framing -- the prompt says this is a markdown
       brief, not code, and attacks the argument: load-bearing claims,
       citation strength, numbers missing a unit, date or denominator, the
       assumption the document never states.

       The document still UNCOMMITTED:

         mkdir -p 90-scratch && sd-review --scope worktree --lens research-brief \
           > 90-scratch/second-reader.txt 2>&1

       Already committed on a branch:

         mkdir -p 90-scratch && sd-review --scope branch --lens research-brief \
           > 90-scratch/second-reader.txt 2>&1

       `--scope worktree` reviews the uncommitted change; `--scope branch`
       reviews what is committed.
       The lens pass attacks the argument; it is not the lane's review, and
       the lane does not reuse it. Before enqueue, also run a plain
       `sd-review --scope branch`: the lane reuses that pass at the same
       head, and a blocker it raises costs no lane round.
       Add `--explain` to see which readers the chain would pick, and why,
       without running one. It runs the repository's own check first, as for
       any change. Exit 0 is clean and 1 is findings; any other exit means no
       reviewer completed or the run was refused, and the output says which
       reviewers were tried and why. `90-scratch/` is never cited or
       published, and the `mkdir -p` is there because git keeps no empty
       folder. It sees the repo, not the sources, so it does not discharge
       step 2.

       Only if `sd-review` cannot run at all -- not installed, or it exits 2
       on a usage or configuration error -- use a path that does not use the
       registry: `adversarial-gate render --lens research-brief`, from
       local-adversarial-gate in the `system` repo, prints the same framing;
       hand it to a read-only reviewer of another vendor than the author, and
       say in Status that the registry was bypassed and why. A reviewer that
       failed is not that case; the chain has already moved on. Unavailable is
       a Status line, not a silent skip.

  Then record the outcome in the Status section: what was verified and how,
  what was not, what was cut, and the second reader's pass -- which reviewer
  the chain picked, what it raised, what changed, what was rejected and why.
  A review that found nothing says so, and says what it checked.
"""


def init_main() -> int:
    """Lay the pack's `CLAUDE.md` into a research repo that has none.

    This is the whole of "install the template", and the narrowness is the
    point. The template reached five repositories by a route nobody wrote down
    (sd:518), and the tempting fix -- a verb that re-syncs an existing
    `CLAUDE.md` -- is the one that must not be built: two of those five
    deliberately replace the template's personal `file:///` Source header
    because their Notion space is read by people with no such checkout, and a
    writer that merged the template back over them would undo that silently and
    put an absolute path on a team page. Laying the *first* copy has no such
    ambiguity, because there is nothing local to lose.

    So the operation this kit supports is: create once here, and from then on
    `review` reports where the copy and the template disagree while
    `## Local overrides of the shared template` records the disagreements that
    are on purpose. Refusing to overwrite is not a missing feature.

    An existing `AGENTS.md` with text of its own is a copy too, so this verb
    refuses it and never adds to it (lead review of sd:11731). Only the fleet
    stamp's two-line placeholder is replaced with the template, and `CLAUDE.md`
    becomes the import (sd:11325).
    """

    repo = os.getcwd()
    # A `CLAUDE.md` that only imports `AGENTS.md` (sd:11325) gets the template in `AGENTS.md`.
    local_copy = instructions_file(repo)
    name = os.path.basename(local_copy)
    if not os.path.exists(TEMPLATE):
        print(f"sd-research-kit: the template is not at {TEMPLATE} — install "
              "the pack's skills/ alongside its bin/", file=sys.stderr)
        return 1
    if not os.path.exists(os.path.join(repo, "research.conf.py")):
        print("sd-research-kit: no research.conf.py here — init-claude-md "
              "writes into a research repo, and this is not one", file=sys.stderr)
        return 1
    agents = os.path.join(repo, "AGENTS.md")
    claude = os.path.join(repo, "CLAUDE.md")
    replace = False  # AGENTS.md is the fleet stamp's placeholder, which the template replaces whole
    if (ignored := agents_ignored(repo, imported=local_copy == agents)) is None:
        return 1
    beside = os.path.lexists(agents) and not ignored
    if beside:
        refused, replace = beside_agents(agents, claude)
        if refused:
            return 1
    elif os.path.lexists(local_copy):
        print(f"sd-research-kit: {name} already exists here; this verb lays "
              "the first copy and never overwrites one.\n"
              "  `sd-research-kit review` reports where it has drifted from the "
              "template, and anything\n"
              "  this repo states differently on purpose belongs under "
              f"`## {OVERRIDES_HEADING}`.", file=sys.stderr)
        return 1

    # The rules first and the instructions last, each whole or not at all (review of build/sd-2606): the
    # instructions are what make a retry refuse, so they land only once every rule has. A rule the repo has is
    # its own. Beside an AGENTS.md, AGENTS.md lands before CLAUDE.md's import: a retry finds the template there.
    folder = os.path.join(repo, REPO_RULES)
    try:
        for rule in rule_names():
            target = os.path.join(folder, rule)
            if os.path.lexists(target):
                print(f"  kept {REPO_RULES}/{rule}: it exists")
                continue
            os.makedirs(folder, exist_ok=True)
            lay_new(target, read_text(os.path.join(RULES, rule)))
            print(f"wrote {REPO_RULES}/{rule}")
        if not beside:
            lay_new(local_copy, read_text(TEMPLATE))
            print(f"wrote {name} from {TEMPLATE}")
        else:
            if replace:
                lay_over(agents, read_text(TEMPLATE))
                print(f"wrote AGENTS.md from {TEMPLATE} over the fleet stamp's placeholder")
            if not os.path.lexists(claude):
                if not replace and not committed_target(repo):
                    return 1
                lay_new(claude, AGENTS_IMPORT + "\n")
                print(f"wrote CLAUDE.md as `{AGENTS_IMPORT}`")
    except OSError as error:
        print(f"sd-research-kit: init-claude-md stopped: {error}; nothing is half laid, so run it again "
              "once the cause is fixed: it lays only what is missing", file=sys.stderr)
        return 1
    held = "AGENTS.md" if beside else name  # the file the template went into, never the import
    print(f"  Fill in the `<...>` slots, record any mirror folder URL in {held} "
          "(a Notion-only update loads no path-scoped rule), then run "
          "`sd-research-kit review`.")
    return 0


def agents_ignored(repo, *, imported):
    """Whether git ignores `AGENTS.md`, or None after a refusal printed here.

    An ignored AGENTS.md is no import target: the commit leaves it out (lead review of sd:11731). With no
    CLAUDE.md the template goes into CLAUDE.md, as before; a CLAUDE.md that imports it is refused."""
    ignored = git_ignores(repo, "AGENTS.md")
    if ignored is None:
        print("sd-research-kit: git could not say whether AGENTS.md is ignored here, so nothing is laid; "
              "run it again once `git check-ignore AGENTS.md` answers.", file=sys.stderr)
        return None
    if ignored and imported:
        print(f"sd-research-kit: AGENTS.md is ignored by git, and CLAUDE.md imports it; a commit would leave "
              f"the instructions out. Drop its ignore rule, or make CLAUDE.md the instructions, not "
              f"`{AGENTS_IMPORT}`. Nothing is laid.", file=sys.stderr)
        return None
    return ignored


def committed_target(repo):
    """Whether `AGENTS.md`, which this run did not write, is in the index, so an import of it holds.

    On disk is not enough: the commit of the new CLAUDE.md would import nothing (lane review of sd:11731).
    Outside a repository nothing is tracked or committed, so the verb lays as it always did."""
    try:
        done = subprocess.run(["git", "ls-files", "-z", "--deduplicate", "--", "AGENTS.md"], cwd=repo, capture_output=True,
                              text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        done = None
    if done is not None and done.returncode == 0 and done.stdout:
        return True
    if done is not None and done.returncode != 0 and "not a git repository" in done.stderr:
        return True
    why = ("AGENTS.md is not tracked by git" if done is not None and done.returncode == 0
           else "git could not say whether AGENTS.md is tracked")
    print(f"sd-research-kit: {why}, so a CLAUDE.md importing it would import nothing once committed; commit "
          "AGENTS.md, then run it again. CLAUDE.md is not laid.", file=sys.stderr)
    return False


def git_ignores(repo, rel):
    """Whether git ignores `rel` in `repo`: True, False, or None when git could not say.

    Outside a repository nothing is ignored, so the verb lays as it always did."""
    try:
        done = subprocess.run(["git", "check-ignore", "-q", "--", rel], cwd=repo, capture_output=True,
                              text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode in (0, 1):
        return done.returncode == 0
    return False if "not a git repository" in done.stderr else None


def beside_agents(agents, claude):
    """Whether `init_main` refuses beside an existing `AGENTS.md`, and whether the template replaces it.

    `(True, False)` is a refusal, printed here; `(False, True)` replaces the fleet stamp's placeholder whole;
    and `(False, False)` finds exactly the template, laid by a run cut short, so only the import is missing.
    Text of the repo's own is never added to (lead review of sd:11731): a heading test missed renamed copies."""
    head = "sd-research-kit: AGENTS.md already exists here and holds this repo's instructions; "
    try:
        own = read_exact(claude) if os.path.lexists(claude) else None
    except (OSError, UnicodeDecodeError):
        own = ""  # unreadable is not known to be the import: the merge advice loses nothing
    if own is not None and not imports_agents(own):
        print(f"{head}CLAUDE.md holds its own text beside it: merge its text into AGENTS.md first, "
              f"and only then leave CLAUDE.md as exactly `{AGENTS_IMPORT}` and run "
              "`sd-research-kit init-claude-md` again. This verb changes neither file.", file=sys.stderr)
        return True, False
    if os.path.islink(agents):  # it may point at a shared file: never written through
        print(f"{head}it is a symbolic link, and this verb writes through none; replace it with a "
              "file, then run it again.", file=sys.stderr)
        return True, False
    try:
        mine = read_exact(agents)
    except UnicodeDecodeError:
        print(f"{head}it is not UTF-8, and this verb lays nothing beside text it cannot read exactly; save "
              "it as UTF-8, then run it again. Nothing is laid.", file=sys.stderr)
        return True, False
    except OSError as error:
        print(f"{head}it does not read ({error}), so nothing is laid.", file=sys.stderr)
        return True, False
    if mine == stamp_placeholder(os.path.dirname(agents)):
        return False, True
    if own is None and mine == read_text(TEMPLATE):
        return False, False
    print(f"{head}this verb lays the first copy and never adds to one. `sd-research-kit review` reports "
          f"where it has drifted from the template, and anything this repo states differently on purpose "
          f"belongs under `## {OVERRIDES_HEADING}`.", file=sys.stderr)
    return True, False


def stamp_placeholder(repo):
    """The exact `AGENTS.md` the fleet stamp lays in `repo`, built by the stamp's own helper (sd:11731).

    Only these bytes hold nothing of the operator's; a custom title above the stock sentence is text of its own."""
    import sd_fleet  # noqa: PLC0415 - the stamp's planner, needed only beside an existing AGENTS.md

    remote = git_output(["remote", "get-url", "origin"], Path(repo)) or ""
    return sd_fleet.agents_placeholder(sd_fleet.owner_slug(remote) or remote, repo)


def read_exact(path):
    """`path` decoded as strict UTF-8 with its line endings kept: written back, the bytes are the same."""
    with open(path, "rb") as handle:
        return handle.read().decode("utf-8")


def lay_over(target, text):
    """Replace `target` with `text`, whole or not at all, keeping its mode: a rename publishes it."""
    mode = os.stat(target).st_mode & 0o777
    handle, scratch = tempfile.mkstemp(prefix=".sd-lay-", dir=os.path.dirname(target))
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(text.encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())  # durable before the rename: a cut never leaves an empty target
        os.chmod(scratch, mode)
        os.replace(scratch, target)
    except BaseException:
        os.unlink(scratch)
        raise


def lay_new(target, text):
    """Write `text` to `target`, which must not exist, whole or not at all.

    The text goes to a scratch file beside it, and a hard link publishes it: the link refuses an existing
    `target`, and a write cut short leaves only the scratch file, which is removed."""
    handle, scratch = tempfile.mkstemp(prefix=".sd-lay-", dir=os.path.dirname(target))
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(text.encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        mask = os.umask(0)  # mkstemp's 0600 would make a tracked file private: take open()'s mode
        os.umask(mask)
        os.chmod(scratch, 0o666 & ~mask)
        os.link(scratch, target)
    finally:
        os.unlink(scratch)


def main() -> int:
    # R10-D6: the repository is the one the caller is standing in. This took
    # `review [repo_dir ...]` before the kit moved into the pack.
    bad = check(os.getcwd())
    if bad is None:
        return NOT_A_RESEARCH_REPO
    print(CHECKLIST)
    if bad:
        print(f"{bad} mechanical check(s) failed — fix before publishing.")
        return 1
    print("Mechanical checks pass. They are the floor, not the review.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
