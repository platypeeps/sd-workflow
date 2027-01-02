"""Build run core: the run's constants, prompts, exceptions and tools, and the module-level helpers
the supervisors read.

Part of `build_run`, split by verb (pack sd:11310); it imports `build_run_judge` and
`build_run_dispatch`, and the supervisor step modules import from here.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import build, remote
from .build_run_dispatch import PACK, RESUME_ENV, resume_state
from .build_run_judge import READ_SECONDS
from .config import system_checkout
from .errors import SchemaTooNew

#: A child past this many seconds is ended: TERM to its group, `GRACE_SECONDS`, KILL. The floor; a supervisor
#: reads the budget its claim fixed (`build.budget_minutes`, sd:9109).
TIMEOUT_SECONDS = build.BUDGET_MINUTES * 60
GRACE_SECONDS = 20
BEAT_SECONDS = 30
#: Reviews with blockers a plain fix follows: 2, then one ruling round (`RULING`, sd:10286), so a park
#: comes after 4 reviews (operator 2026-11-23, sd:10128; sd:10111 had set 4).
REVIEW_ROUNDS = 2
#: An item's blocking review rounds, over all its build runs and lane passes (`reads.review_costs`): its round
#: `ITEM_ROUNDS` is the ruling round, and past it the item ships (operator ruling, fleet sd:14514): a blocker on
#: no data-loss or secret-leak path is filed, and one on such a path asks the lead to rule it. `REVIEW_ROUNDS`
#: reset with each run, so sd:13543 reached 17 rounds over 4 runs (pack sd:13825).
ITEM_ROUNDS = 3
#: The words after `Build run <id>: ` that open the round cap's question on the lead (pack sd:13825): the next
#: run finds the question, and the lead's answer to it, by them (`cap_answer`).
CAP_ASKED = "past the cap of "
#: Fix rounds past this many blocked reviews run on the strongest model (operator
#: 2026-11-23, sd:10192); the park stays.
ESCALATE_AFTER = 1  # with REVIEW_ROUNDS 2, the second fix escalates (sd:10128)
STRONGEST = "fable"
#: A builder call's effort, whatever its model (operator 2026-12-17, sd:14540): without the flag a build inherits
#: the machine's own setting. An all-mechanical bundle runs at the second until its fixes escalate (sd:16452).
EFFORT, MECHANICAL_EFFORT = "high", "medium"
#: A rate-limited review waits this long, beating, then asks again, up to `RATE_LIMIT_WAITS` times before it
#: blocks: a quota window passes, and a block parked the item for a manual Retry (sd:9882).
RATE_LIMIT_WAIT_SECONDS = 900
RATE_LIMIT_WAITS = 4
MAX_TURNS = 300
#: The registry entry `Tools.claude` runs (`claude -p`): the provider a builder or draft cost row names.
PROVIDER = "claude"
TITLE_MAX = 63

#: The blocker classes the brief checks a change against (sd:9770): a pattern over one recorded blocker, the
#: checklist line. The brief shows the `CHECKLIST_TOP` that recorded rounds (`build.ROUND_BLOCKERS`) of the last
#: `CHECKLIST_DAYS` days matched most, so the list follows the reviews; a blocker no pattern names counts nowhere.
BLOCKER_CLASSES = (
    (re.compile(r"\b(race|concurren\w*|lock\w*|atomic\w*|toctou|interleav\w*)\b", re.I),
     "two writers or a read-then-write that another process can interleave"),
    (re.compile(r"\b(crash\w*|interrupt\w*|replay\w*|resum\w*|idempoten\w*|partial\w*|half)\b", re.I),
     "a step interrupted halfway: what state it leaves and what recovers it"),
    (re.compile(r"\b(retr(y|ies|ied)|again|twice|duplicate\w*|repeat\w*)\b", re.I),
     "a step run twice: a retry or replay that writes or charges again"),
    (re.compile(r"\b(stale|moved|outdated|newer|older)\b", re.I),
     "a value read once and used after it went stale (a head, a row, a revision)"),
    (re.compile(r"\b(untracked|ignored|uncommitted|staged|dirty)\b", re.I),
     "untracked, ignored or uncommitted files a git check does not see"),
    (re.compile(r"\b(swallow\w*|silent\w*|ignores? (the )?(error|failure|exit)|masks?|hides?)\b", re.I),
     "an error swallowed or reported as success, or as another stage's"),
    (re.compile(r"\b(json|narrow\w*|isinstance|malformed|unvalidated|type)\b", re.I),
     "external input used before its type and shape are checked"),
    (re.compile(r"\b(substring|prefix|suffix|token boundar\w*|startswith|regex|pattern)\b", re.I),
     "names matched by substring or loose pattern, not exactly"),
    (re.compile(r"\b(empty|unicode|non-ascii|escap\w*|quot\w*|newline|markup|long)\b", re.I),
     "input that is empty, long, non-ASCII or carries markup or newlines"),
    (re.compile(r"\b(clock|timestamp\w*|timezone|utc|deadline|timeout\w*)\b", re.I),
     "time: clock skew, time zones, deadlines and timeouts"),
    (re.compile(r"\b(pid|process group|pgid|kill\w*|orphan\w*|child(ren)?|signal\w*)\b", re.I),
     "processes: a kill that misses children or ends another's process"),
    (re.compile(r"\b(no test|untested|test (does not|doesn't|never)|fail-first|not (covered|tested))\b", re.I),
     "a fix or branch with no test that failed before it"),
    (re.compile(r"\b(path|symlink|outside|traversal|home directory)\b", re.I),
     "paths: symlinks, relative paths, and writes outside the intended root"),
    (re.compile(r"\b(cancel\w*|closed|reopen\w*|requeu\w*|revert\w*|disabled|upgrade\w*|legacy)\b", re.I),
     "a state a stored row can hold that the change does not handle: cancelled, closed, reverted, pre-upgrade"),
)
CHECKLIST_TOP = 10
CHECKLIST_DAYS = 30
#: One recorded blocker, as `summary` writes it: its path, then its text without the class and instances (sd:16454).
BLOCKER_LINE = re.compile(r"- (\S.*?):(?:[0-9]+|\?|None) (.*?)(?: \(class [^()]*; instances: .*)?$")
#: The brief's lines for blocker classes that came back on a file its items name, and the longest one (sd:16454).
LESSONS_TOP = 5
LESSON_CHARS = 300
#: The columns a failure table's header names, in order (sd:9770).
FAILURE_COLUMNS = ("step", "state", "failure", "recovery", "test")
#: A table's header separator row, `| --- | :-: |`: no data.
TABLE_SEPARATOR = re.compile(r"[\s|:-]+")
#: The rule the precheck names when a state-moving change has no failure table (sd:9584, sd:9770).
FAILURE_TABLE_RULE = ("the sd-ship skill's references/lane-rules.md, Review rounds: a change that moves state in "
                      "steps carries a failure table (step, state moved, failure, recovery, test) in its design.md "
                      "or the PR body before review round 1 (sd:9584)")

#: The builder's pre-approved calls: the brief's two commit forms (pack sd:6723). A prefix rule cannot pin
#: the -F file inside the worktree; the brief does.
ALLOWED = ("Bash(git commit -m:*)", "Bash(git commit -F:*)")

#: `sd_gate_slots.NOT_STARTED`: the gate's last stderr line when it started nothing; a check's own 125 lacks it.
GATE_NOT_STARTED = "sd gate run: the command did not start (exit 125)"

#: What a hub session can raise, or the hub's configuration refuse: gone, restarting, fenced, refusing this
#: process's build, serving a database newer than it, or a write whose answer was lost. None says the run moved,
#: so a supervisor keeps its child, then walks on (pack sd:8182). One that never clears stops at the child's
#: budget and `settle_seconds`. A write whose answer was lost is the hub's to say (`once`); the compare-and-sets
#: find the rest, as a retried run's do.
HUB_FAULTS = (remote.RemoteError, SchemaTooNew)
#: The `sd-ship lane enqueue` refusal code of a hub that did not answer (`sd_ship_workflow.HUB_UNAVAILABLE`).
HUB_UNAVAILABLE = "hub_unavailable"
#: The refusal code of an enqueue whose head conflicts with main (`sd_lane.MERGE_CONFLICT`, sd:12837): the
#: builder merges main in a fix round, as a lane conflict's rebuild would have it do.
MERGE_CONFLICT = "merge_conflict"
#: How the lead's note for one such fix round starts: the count of them has a bound of its own,
#: `CONFLICT_FIXES`; it spends no review round.
CONFLICT_FIX = "Enqueue conflict fix: "
CONFLICT_FIXES = 2
#: How the lead's note for one fix round of an enqueue check starts, the run's id next: no review ran, so it
#: spends no review round (sd:12987); its notes bound it per run.
PRECHECK_FIX = "Enqueue check fix: run "
#: How often a run asks `sd-ship lane enqueue` when each refusal is `HUB_UNAVAILABLE` (sd:11504): a hub drop
#: ended two MWS runs blocked at enqueuing with their work done.
ENQUEUE_TRIES = 3
#: The once-only writes that belong to one child; every other mark lasts the run.
CHILD_MARKS = ("cost", "report")
#: On a replay, the children that ran and passed before a held one in the same step, by name: they are not run again.
#: The review step's body lint runs before its review and checks (sd:13230).
PRECEDES = {"worktree": {"worktree"}, "checking-health": {"checking-sync"}, "review": {"lint"},
            "checks": {"lint", "review", "checks"}, "enqueue": {"lint"}, "push": {"lint"}, "pull": {"lint", "push"}}

#: The test selector's marker for a whole-tree rule module the gate runs on every change (sd:13937).
ALWAYS_RUN_MARKER = "# select-tests: always-run"

#: A Makefile's `precheck` rule whose recipe runs each module that carries that line (sd:15612).
PRECHECK_RUNNER = re.compile(r"^precheck[ \t]*:(?!=).*\n(?:\t.*\n)*?\t[^#\n]*run-precheck\.py", re.M)

#: The child waits for one byte on its pipe, written once its group is recorded, then execs the command.
GATE = ("import os, sys\n"
        "fd = int(sys.argv[1])\n"
        "go = os.read(fd, 1)\n"
        "os.close(fd)\n"
        "if go != b'1':\n"
        "    sys.exit(125)\n"
        "os.execvp(sys.argv[2], sys.argv[2:])\n")

#: `BRIEF`'s delete pass (sd:14564). It cuts what the base lacks, so a brief with no known base carries `NO_CUT`:
#: any guessed commit can put a stacked pull request's parent branch in reach (sd:15024).
CUT = """- After the tests and precheck pass, before the body: run the `ponytail:ponytail-review` skill on the diff
  against {base}, apply each cut that keeps the tests green, rerun the touched tests and `make precheck`
  (a cut moves the head the gate runs), and add one Summary line per cut, `Cut: <what>`, else `Cut: nothing found`; with no such skill, `Cut: skill not installed`.
  A docs-only or deletion-only change skips this. Never cut validation at a trust boundary, error handling
  that prevents data loss, a security check or a test (sd:14564).
"""
NO_CUT = """- Run no `ponytail:ponytail-review` pass: the open pull requests were not listed, so the base it
  cuts against is not known. Add the Summary line `Cut: base not known`.
"""

BRIEF = """You are a headless builder run by the build dispatcher (pack sd:6094).

Build these items, one commit per item, in the worktree {worktree} on branch {branch}:
{items}
{findings}{checklist}{denied}
Rules:
- Work only in {worktree}. Read each item with `sd task show N` and the repository's CLAUDE.md first.
- Write no file outside the worktree but the title and body below, not even in /tmp. Commit with
  `git commit -m` or `git commit -F <file inside the worktree>`; add new commits and never amend.
- The dispatcher owns every item's status: never run `sd task status`, never push, never open a pull request.
- Write a test that fails before each fix, then make it pass; skip no test.
- Start no test run on more threads than `$CARGO_BUILD_JOBS`, which the dispatcher sets from the machine's
  load: `cargo -j`, `pytest -n`, Unity's `-job-worker-count`. Builders' own runs drove the load to 104.
- Run tests in the foreground, focused on the modules you touch, 10 minutes or less: give each Bash call
  `timeout: 600000` and never `run_in_background`. Past its timeout (120 s by default) a call moves to
  the background, and no exit wakes you (sd:9183). The lane runs the full gate.
- Run a test module too long for that in the gate's shards, where the Makefile's `test` takes `SUITE`:
  `sd gate run --max-wait 240 -- env -u TEST_WORKERS make test SUITE=<module>`, one module a run. The gate
  slot it holds sets its worker count in place of the thread cap above, which would leave one shard.
  Exit 75 means no slot came free and no test ran: run it again (sd:16620).
- Before your report, run `make precheck` in the worktree, the same way, when its Makefile has that
  target, else `make lint`; precheck runs `make lint`, the mypy ratchet included. Fix each failure it
  names: the review's gate runs it at your head and sends a failure back as a blocker (sd:12840).
{rules}- End the commit that delivers a whole item with a `Closes: sd:N` trailer: an item no trailer names
  stays open and is not delivered, and `sd-ship prepare` refuses a commit below the tip that names no
  item, as a rebase lands it as it is (sd:14753). Add no attribution lines.
- End a commit that builds only part of an item, one slice of a larger one, with a `Refs: sd:N` trailer
  in place of `Closes:`: it lands, and the merge returns the item to ready (sd:16349).
- Give each later fix-up of a delivered item that item's `Closes: sd:N` trailer again: a bundle drop
  reads whose a commit is from that trailer alone, and refuses a commit that cites no item (sd:10319).
- Keep every commit line, and every body line, at 72 characters or less outside a code fence:
  `sd-ship lane enqueue` refuses a longer one.
- Write the pull-request title, a Conventional Commit of {title_max} characters or less, alone to {title}.
{cut}- Write the pull-request body, with `## Summary` and `## Test plan`, to {body}; quote each fail-first line.
  The body is public, so it names no local path (the worktree, a home directory): use repo-relative paths.
{jira}  The body carries no `Closes:` line: enqueue takes items by `--item` and refuses one (sd:3704).
- A change that moves state in steps, or adds a parser, a journal or event matching, carries a failure
  table in the body before review: step, state moved, failure, recovery, test (sd:9584).
- Fence each failure table and any other line over 72 characters in the body in a code block.
- Use synthetic names in tests and commits (`operator`, `example.test`), never a real person, host or path:
  the pre-push leak guard refuses them.
- Before your report, check the commits since {base} and the body for both: the supervisor runs
  the enqueue's line check and the leak guard after you, and sends each failure back to fix.
- Name a pinned or cited source by its role (the memory service pin <sha>), not as `<org>/<repo>`: the
  body lint's privacy patterns refuse a private repository's name (sd:11664). Run the supervisor's body
  lint, with enqueue's title, body and commit checks, before your report, and fix each FAIL it prints
  (sd:12839): {lint}
- Leave the worktree clean, with your commits on the branch.
- End only a process you started, by its pid: never `pkill` or `killall`, which end other sessions'
  gates too (sd:6815).
- An item that needs the operator: record it with `sd task note N $'<question>\\nOption: <a> (Recommended)\\nOption: <b>'
  --kind question` and skip it. Offer `Option: Park it` where an answer may keep it out of the build queue:
  that answer parks it, so auto-pickup does not build it again (sd:15300).
- You have no connected services (Slack, mail, Jira, any MCP server): for an item that needs one, record a question and skip it.
- An item that needs no change, as {base} already does what it asks or its premise is wrong: make no commit
  for it, and give it one line of its own in your report, `No change needed: sd:N - <reason>`. A run with no
  commit then ends each such item done with that reason, not blocked (sd:16345).

Your final message is your report: the commits, the tests run with their result lines, and anything not done.
"""

#: The report line that ends an item with no commit, whole on its line: the item, the reason (sd:16345).
#: One with a NUL is no such line: the close refuses that reason, and the run could not end.
UNCHANGED = re.compile(r"^No change needed: sd:([0-9]{1,18}) - ([^\s\0][^\n\0]*)$", re.MULTILINE)

#: A sent finding that rejects a review finding: the lane's prepare refuses its blocker until a disposition is
#: recorded at the reviewed head, so the builder records it (sd:10010). Prepare alone checks it, at the final
#: head its catch-up merge may move (lane review of build/sd-1557).
ADJUDICATE = """A finding that rejects a review finding adds no commit; record its disposition instead, at the
reviewed head: `sd-ship -C {worktree} adjudicate --item {item} --expected-head <HEAD> --json` prints the
template; set each rejected row's `response_disposition` to `rebutted` and `reason` to the ruling's reason,
and its `test` to the argv of a test for it that runs and passes at that head, one committed there or an inline
`python3 -c` script: a failing one reproduces the finding, so fix it instead (sd:10893). Then record it with the same command plus `--dispositions-file /dev/stdin`, the filled JSON on stdin.
"""

#: What a ruling marked `carried` rules (ruling #138947 on sd:13852): the answer to a whole bundle's question,
#: which each of its items carries into the build that holds it next (`build.carried_rulings`), or to a question
#: on a design one of them names (sd:16479).
CARRIED = """A carried ruling answered the question of a bundle an item of this build rode in before, or one on a design an
item of it names. The run asked it on its lead for every item it concerns, so part of it may rule another item's work: carry out only what
rules the work of this build's items, and leave the rest to the build that holds that work.
"""

# Operator ruling, fleet sd:14514: a fix covers the reported instance; the class pass is gone.
FIX = """The review of branch {branch} found these blockers. Fix each one, the instance reported, fail-first
as a new commit in {worktree}, its item's `Closes: sd:N` trailer on it, or `Refs: sd:N` when the branch's
commits only refer to that item. Then update the body at {body}.
Never push. Your final message is your report: each blocker, its fix and its test.

{blockers}
"""

# sd:10286: the item's round `ITEM_ROUNDS`, once, on the strongest model: the item ships after it (operator
# ruling, fleet sd:14514). A question still parks.
RULING = """The review of branch {branch} still found blockers after {rounds} rounds. This round ships the
build. Do not fix everything: rule each numbered blocker below, then act on your rulings.
- fix: a data-loss, secret-leak or normal-path failure this change causes: a concrete failing input,
  command or interruption on a path real callers take, in code it touched or an unchanged caller it
  breaks. Fix the instance reported, once, fail-first, as a new commit in {worktree}.
- reject: it names no such input, or its claim does not hold. Give a reason a reader can check.
- file: any other real defect: a rare path, timing, an odd input or setup, or one this change does not
  cause. The supervisor files it as an item, and the build ships without it.
- ask: the ruling touches money, security or privacy risk, or a standing operator ruling. It is the
  operator's: the supervisor asks, and the build waits. Leave that blocker as it is.
Record nothing yourself: run no `sd` command for a ruling. Write them as a JSON list to `{rulings}`, the
one more file outside the worktree you may write, one object per blocker, every blocker ruled:
{{"blocker": <its number>, "ruling": "fix" | "reject" | "file" | "ask", "reason": "<one line>"}}
The supervisor reads that file after your last commit: it notes each ruling on the item, records each
reject and file as a rebuttal at the final head, files the items and asks the questions. A blocker with no
ruling it can read stays a blocker. Then update the body at {body}. Never push. Your final message is
your report: each blocker, its ruling and reason, and the test of each fix.

{blockers}
"""
# Pack sd:13825: past the item's round cap, the lead's answer to its question is the next run's ruling round, the
# rulings file `ruled` applies as it does `RULING`'s: FIX fixed here, REJECT and FILE rebutted at the head after
# the fixes, FILE filed as an item.
CAP_RULING = """
These blockers stopped the last run past the item's round cap (pack sd:13825), and the lead ruled them
in note #{answer}, the answer to question #{question}. The ruling is complete: it rules every blocker
fix, file or reject. This is a ruling round: copy the lead's ruling for each blocker, and add none.
- fix: fix it fail-first as a new commit, its item's `Closes: sd:N` trailer on it, or `Refs: sd:N` when
  the branch's commits only refer to that item.
- reject or file: add no commit; the supervisor rebuts it at your last commit, and files each file.
Record nothing yourself: run no `sd` command for a ruling. Write the rulings as a JSON list to `{rulings}`,
the one more file outside the worktree you may write, one object per blocker, every blocker ruled, the
lead's reason as each reason:
{{"blocker": <its number>, "ruling": "fix" | "reject" | "file", "reason": "<one line>"}}

The lead's ruling:
{ruling}

The blockers:
{blockers}
"""
#: The checkpoint key prefix of a blocker a REJECT or FILE ruling cleared, by run, head and number.
RULED = "build-run-ruled:"
#: The checkpoint key prefix of a blocker filed as a follow-up item, by build and item (sd:16832).
FILED = "build-run-filed:"
# `sd-review`'s REPEAT_NOTE and RULED_NOTE: the end of a repeat's summary that it held back as advisory.
HELD_NOTES = ("[downgraded: repeats a rebutted finding, no evidence cited]",
              "[downgraded: repeats a blocker a build ruling rejected]")
#: The checkpoint key prefix of the head a blocking round found its blockers at, by build.
ROUND_HEAD = "build-round-head:"
#: The checkpoint key prefix of the round head whose rulings `ruled` applied, by build (sd:10913).
RULINGS_APPLIED = "build-rulings-applied:"
#: The rulings `RULING` asks for, and the longest reason kept.
RULINGS = ("fix", "reject", "file", "ask")
REASON_MAX = 500
#: What opens the lapse in a ruling's note, after its reason (`rule`): `older_cap_answers` reads it there.
NOT_APPLIED = "; not applied: "
#: The longest evidence the ruling brief quotes per blocker.
EVIDENCE_MAX = 1500

DRAFT = """You are the headless lead, run by the build dispatcher (pack sd:6361). Draft the spec for one
captured item. You hold the read tools only: read the repository in the current directory, its CLAUDE.md
and AGENTS.md, and the code the item touches. You write nothing; the dispatcher writes your reply.

The item is sd:{item}, in {repo}:
Title: {title}
{body}

Use the existing context: the item, the repository and its rules. Ask only what would change the work and
the repository cannot answer. State the problem as an outsider would recognise it, and keep requirements
apart from assumptions. Each acceptance criterion names a check and its result ("`make test` passes with 0
failures"), never an intention. When the shape needs a design page before code, say so in the approach.

Your final message is the reply, in exactly this form and nothing else:

## Spec

Problem: <what is wrong today>
Approach: <the shape of the change, and the alternative you rejected with the reason>
Acceptance criteria:
- <a check and its result>
Risks: <what could make this wrong>

## Questions

<At most {questions}, only those whose answer changes the work. Each is its text, then two or more lines
that start "Option:", the recommended one first, ending " (Recommended)". Leave the section out when there
is none.>
"""

DESIGN = """You are the headless lead, run by the build dispatcher (sd:10096). Write the design page for one
design-only item. You hold the read tools only: read the repository in the current directory, its CLAUDE.md
and AGENTS.md, its `templates/design.md` when it has one, and the code the item touches. You write nothing;
the dispatcher writes your reply on the item, and the repository's next code bundle commits it as
`docs/work/<date>-<slug>/design.md`.

The item is sd:{item}, in {repo}:
Title: {title}
{body}

Ask only what would change the design and the repository cannot answer. Keep requirements apart from
assumptions; each acceptance criterion names a check and its result. A design that moves state in steps
carries a failure table: step, state moved, failure, recovery, test.

Your final message is the reply, in exactly this form and nothing else:

## Spec

<the design page's text, its sections as `###` headings>

## Questions

<At most {questions}, only those whose answer changes the design. Each is its text, then two or more lines
that start "Option:", the recommended one first, ending " (Recommended)". Leave the section out when there
is none.>
"""

#: sd:16453: the brief of the read-only agent that reads a written design before its first build. Its reply has the
#: draft's form, which `draft.parse` reads.
DESIGN_CHECK = """You are a fresh reader, run by the build dispatcher (sd:16453). A builder starts on this design next.
Say what you would still ask before you build it. You hold the read tools only: read `{design}`, the
repository's CLAUDE.md and AGENTS.md, and the code the item touches. You write nothing; the dispatcher
writes your reply on the item.

The item is sd:{item}, in {repo}:
Title: {title}
{body}

Rulings already made on it, never to be asked again:
{rulings}

Ask only what would change the build and what the design, the rulings and the repository cannot answer. This
is the one round of questions. Each question stops the build until the operator answers it.

Your final message is the reply, in exactly this form and nothing else:

## Spec

<what you would build, in a few lines, then each point the design leaves open that you would settle yourself,
with your choice>

## Questions

<At most {questions}, only those whose answer changes the build. Each is its text, then two or more lines
that start "Option:", the recommended one first, ending " (Recommended)". Leave the section out when there
is none.>
"""
#: How the note of a design's one check starts, the design's folder and a colon next: no later build checks it.
DESIGN_CHECKED = "Design check of "

#: Added to a bundle's brief for each design item it carries (sd:10096).
DESIGNS = """
Each design below is a design item's whole work, written by its design run. Commit it, with the rulings
under it applied, as `docs/work/<date>-<slug>/design.md` in your first commit, `<date>` today's and
`<slug>` from the item's title, with a `Closes: sd:N` trailer for its item. Each design gets a directory
of its own, even when two titles match, and its front matter names its item alone: `item: sd:N`. Change
no word of it but its headings and what a ruling changes.
{designs}
"""

#: sd:15443: the one round a passing builder gets when it left its worktree dirty, on its own session, before the
#: run blocks the whole bundle for a hand Retry. It runs only when the worktree was clean before the builder's
#: child (`left_over`), so it names only what that child left, and only when each member has a citation
#: (`all_cited`, sd:15465). It may close no item no earlier commit closed (`tidy_closed`).
TIDY = """Your worktree {worktree} is not clean. Your run left these `git status --porcelain` lines:
{status}
For each: commit it only when it is finished work of an item one of your earlier commits already closes,
with that item's `Closes: sd:N` trailer; delete it only when it is a file you created that is no work (a
scratch file, a log, a build output). Leave any other change, and every file not listed, as it is: the run
then waits on the operator. Close no other item, stash nothing and never push. Your final message is your
report: each line and what you did with it.
"""
#: The mark of a tidy round, the head it started at next: it lasts the run, so a replay runs no second one.
TIDIED = "tidied:"
#: The mark that the tidy round's commits were checked (`tidy_closed`), once: a later round's are not its.
TIDY_CHECKED = "tidy-checked"
#: The most status lines the tidy brief lists.
TIDY_LINES = 40

#: Carries the base and cut rule anew: the branch may have become stacked since the session's brief (sd:15381).
RESUME = """Your run was interrupted. Continue the brief in {worktree}: finish the items, commit, write the
title to {title} and the body to {body}, and leave the worktree clean. Your final message is your report.
From here on these two rules replace the brief's:
- Before your report, check the commits since {base} for the line lengths and names the brief sets.
{cut}{denied}"""


def exec_in_place(state: dict) -> None:
    """Replace this process with the pack now on disk, handing it `state` (pack sd:8182); return if it cannot.

    The hub refuses the build this process loaded for the rest of its life, and no retry inside it can pass
    (`follow`, sd:3359). `exec` keeps the pid and the process start `build.alive` reads, and the child stays this
    process's child. A new image that does not load would strand that child, so a child process proves the
    entrypoint loads first; one that fails leaves this image waiting for its next beat.
    """
    try:
        probe = subprocess.run([sys.executable, sys.argv[0], "builds", "dispatch", "--help"], check=False,
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=READ_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return
    if probe.returncode != 0:
        return
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execve(sys.executable, [sys.executable, *sys.argv], {**os.environ, RESUME_ENV: json.dumps(state)})
    except OSError:
        return


def start_again(ident: str, start: Callable[[], Any], *, bound: float = build.STALE_SECONDS) -> Any:
    """`start()`, tried until `bound` while this process holds a child an earlier image kept (pack sd:8182).

    `start` is every hub read from the connection to the supervisor; `run()`'s own loop takes over from there.
    Without a handed-over state it is one try. A mismatch this image cannot pass follows the build. The wait
    comes off the child's budget. Past `bound` the kept child is ended, so none outlives its supervisor, and
    the failure stands: the reap owns the run.
    """
    state = resume_state(ident)
    if state is None:
        return start()
    child = state.get("child") or {}
    begun, budget = time.monotonic(), child.get("left")
    while True:
        if budget is not None:
            child["left"] = max(budget - (time.monotonic() - begun), 0.0)
            os.environ[RESUME_ENV] = json.dumps(state)
        try:
            return start()
        except Exception as fault:
            if isinstance(fault, remote.BuildMismatch) and remote.disk_holds(fault):
                exec_in_place(state)
            if time.monotonic() - begun < bound:
                time.sleep(5.0)
                continue
            if child.get("pid") and child.get("exit") is None:
                build.kill_group(child["pid"])
            raise


class Adopted:
    """`subprocess.Popen`'s wait and poll for a child an earlier image of this process started."""

    def __init__(self, pid: int) -> None:
        self.pid: int = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None:
            try:
                reaped, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                self.returncode = -1  # no longer a child of this process: a read's unknown, not a pass
            else:
                if reaped:
                    self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        stop = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if stop is not None and time.monotonic() >= stop:
                raise subprocess.TimeoutExpired(str(self.pid), timeout or 0.0)
            time.sleep(0.05)
        code = self.returncode
        assert code is not None
        return code


#: `sd-review`'s bound on a prior report (its MAX_OUTPUT_BYTES); a larger one it refuses (pack sd:9769).
PRIOR_REPORT_BYTES = 2_000_000


#: The line `refresh_drain.py` ends on when a refresh outwaited `REPO_SYNC_DRAIN_WAIT` behind a lane or the gate
#: (system local-repo-sync): nothing moved, so the refresh has no answer yet, not a failed one (sd:11068).
REFRESH_BUSY = "repo-sync.sh refresh: refused, nothing moved: still waiting for "


def _busy_refusal(errors: Path, offset: int) -> str | None:
    """What a refresh waited on, when the stderr it wrote past `offset` ends on `REFRESH_BUSY`; else None.

    The last line alone: a busy line followed by anything else is not this refusal. A log that does not read is
    None, so the exit stays a failure."""
    try:
        with open(errors, "rb") as handle:
            handle.seek(offset)
            tail = handle.read().decode("utf-8", "replace")
    except OSError:
        return None
    lines = [line for line in tail.splitlines() if line.strip()]
    if not lines or not lines[-1].startswith(REFRESH_BUSY):
        return None
    return lines[-1][len(REFRESH_BUSY):].strip()[:300]


class Lost(Exception):
    """The run ended or moved under this supervisor; it writes nothing more."""


class Cancelled(Exception):
    """A cancel was asked; the active group is gone."""


class TimedOut(Exception):
    """A child ran past its timeout; its group is gone."""


class Survivor(Exception):
    """A process group still had a process after SIGKILL."""


@dataclass
class Tools:
    """The commands a supervisor runs, each an argv prefix: the seams a test fills with fakes."""
    claude: list[str]
    review: list[str]
    ship: list[str]
    lint: list[str]
    git: list[str] = field(default_factory=lambda: ["git"])
    #: `checking`'s two steps after an auto-pickup merge: `<sync> refresh <repo>`, then `<health> health`.
    sync: list[str] = field(default_factory=lambda: [str(system_checkout() / "local-repo-sync" / "repo-sync.sh")])
    health: list[str] = field(default_factory=lambda: [str(PACK / "dashboard" / "dashboard.sh")])
    #: An unmanaged repository's run (pack sd:7868): its own checks wait for a gate slot through `<gate>`,
    #: and its draft pull request opens through `<gh>`.
    gate: list[str] = field(default_factory=lambda: [sys.executable, str(PACK / "lib" / "sd_pack" / "sd_gate_slots.py"), "run"])
    #: A managed repository's gate, `sd gate check`: the lane's own check, for a pass `sd-review` ran none on.
    check: list[str] = field(default_factory=lambda: [sys.executable, str(PACK / "bin" / "sd"), "gate", "check"])
    gh: list[str] = field(default_factory=lambda: ["gh"])
    #: Before that push, `<guard>` reads the title, body and commits on stdin: `leak-guard.sh scan`, run whatever
    #: pre-push hook the repository has, since an unmanaged one normally has none (review of pack sd:7868).
    guard: list[str] = field(default_factory=lambda: ["sh", str(system_checkout() / "local-leak-guard" / "leak-guard.sh"),
                                                      "scan"])


def failure_table(text: str) -> bool:
    """Whether `text` holds a failure table (sd:9770): a header line whose `|`-separated cells begin with the five
    `FAILURE_COLUMNS` in order, then at least one data row in the lines of `|` right below it, with a cell for
    each column (pack sd:9866). Prose naming the words, or a header with only its separator, is no table."""
    lines = text.splitlines()
    for at, line in enumerate(lines):
        cells = [cell.strip().lower() for cell in line.strip().strip("|").split("|")]
        if len(cells) < len(FAILURE_COLUMNS) or not all(map(str.startswith, cells, FAILURE_COLUMNS, strict=False)):
            continue
        for row in lines[at + 1:]:
            if "|" not in row:
                break
            if (not TABLE_SEPARATOR.fullmatch(row.strip())
                    and len(row.strip().strip("|").split("|")) >= len(FAILURE_COLUMNS)):
                return True
    return False
