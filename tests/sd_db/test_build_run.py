"""The dispatcher's tick and the supervisor of a headless builder run (pack sd:6094).

The design's failure table names most of these tests: system
`docs/work/2026-10-24-build-dispatcher/design.md`, step 2. The supervisor
runs real git in a fixture repository with a bare origin; `claude`,
`sd-review`, `sd-ship` and `sd-docs-lint` are fakes that read their next
answer from a plan file and log each call. Each fake but `claude` first
parses its argv with the real tool's own parser, so a call the tool would
refuse fails here too.
"""
import contextlib
import dataclasses
import functools
import hashlib
import importlib
import io
import itertools
import json
import math
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from sd_db import (
    activity_reads,
    build,
    build_asked,
    build_run,
    build_run_base,
    build_run_dispatch,
    build_run_heart,
    build_run_lane,
    build_run_review,
    database,
    draft,
    follow,
    hub,
    needs_sweep,
    operations,
    paths,
    reads,
    remote,
    repos,
    runner,
    sessions,
    workflow,
    writes,
)
from sd_db.build_run_base import CAP_RULING
from sd_db.database import connect
from sd_db.errors import SdDbError
from sd_db.migrate import initialise
from sd_db.ship import this_host
from sd_db.testing.family import patch_family
from sd_db.workflow import item_state
from sd_db.writes import add_note, create_item, record_state, resolve_note, upsert_repo

from .. import git_template
from . import support
from .test_build import Probe as GoneProbe
from .test_build import held_status

BIN = Path(__file__).resolve().parents[2] / "bin"
with mock.patch("sys.path", [str(BIN), str(BIN.parent / "lib" / "sd_pack"), *sys.path]):
    #: The adapter, for its `cited`: the lane's own reader of what a branch delivers.
    ADAPTER = importlib.import_module("sd_operations")
    LANE = importlib.import_module("sd_lane")  # loaded now: `cited` imports it, and the lane's body reader, by name
    importlib.import_module("sd_ship_body")
    SD_LIB = importlib.import_module("sd_lib")  # the adapter's entrypoint detection, for its git fault

#: One fake for every tool: its role is its file name, its answers come from `<plans>/<role>.json`.
FAKE = textwrap.dedent('''
    import json, os, re, subprocess, sys, time
    from pathlib import Path
    role, plans = Path(sys.argv[0]).stem, Path(os.environ["FAKE_PLANS"])
    with open(plans / "calls.jsonl", "a") as log:
        log.write(json.dumps({"role": role, "argv": sys.argv[1:], "cwd": os.getcwd(),
                             "run": os.environ.get("SD_BUILD_RUN"),
                             "jobs": os.environ.get("CARGO_BUILD_JOBS"),
                             "xdist": os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS"),
                             "workers": os.environ.get("TEST_WORKERS"),
                             # Names, and one compare: a value would put the machine's own keys in a file.
                             "names": sorted(os.environ),
                             "login": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") == "fixture-login"}) + "\\n")
    plan = plans / f"{role}.json"
    queue = json.loads(plan.read_text()) if plan.exists() else []
    # `gh repo view` (the visibility read) takes no plan: plans/visibility.txt answers it.
    viewing = role == "gh" and sys.argv[1:3] == ["repo", "view"]
    # `gh pr list` with no `--head` (the stacked read, sd:14233) takes no plan either.
    listing = role == "gh" and sys.argv[1:3] == ["pr", "list"] and "--head" not in sys.argv
    mode = queue.pop(0) if queue and not viewing and not listing else "default"
    plan.write_text(json.dumps(queue))
    if viewing:  # `gh repo view R --json isPrivate`: public unless plans/visibility.txt says otherwise
        said = (plans / "visibility.txt").read_text().strip() if (plans / "visibility.txt").exists() else "public"
        if said == "unread":
            sys.exit("gh: HTTP 502")
        print(json.dumps({"isPrivate": said == "private"}))
        sys.exit(0)
    def git(*args):
        return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()
    def real(name):
        """The real tool's module and `sys.argv` as its own parser reads it; a parse error exits 2 as it does."""
        import argparse, importlib.machinery, importlib.util
        bin_dir = os.environ["FAKE_BIN"]
        sys.path.insert(0, bin_dir)
        loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), os.path.join(bin_dir, name))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        class Parsed(Exception):
            pass
        original = argparse.ArgumentParser.parse_args
        def parse(self, args=None, namespace=None):
            raise Parsed(original(self, args, namespace))
        argparse.ArgumentParser.parse_args = parse
        try:
            module.main(sys.argv[1:])
        except Parsed as parsed:
            return module, parsed.args[0]
        finally:
            argparse.ArgumentParser.parse_args = original
        sys.exit(f"{name} never parsed its arguments")
    def line(record):
        print(json.dumps(record), flush=True)
    if role == "claude":
        if mode == "no_sandbox":  # sd:15156: how Claude Code 2.1.355 refuses to start
            sys.exit("\\nError: sandbox required but unavailable: a fixture reason\\n  Refusing to start")
        session = "session-fixture"
        if "--resume" in sys.argv:
            session = sys.argv[sys.argv.index("--resume") + 1]
        line({"type": "system", "subtype": "init", "session_id": session})
        if mode == "hang":
            time.sleep(120)
        if mode == "hang_tool":  # pack sd:13599: a tool call that never answers, its process below the builder
            line({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "x"}}]}})
            line({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]}})
            line({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {"command": "sleep 97"}}]}})
            subprocess.Popen(["sleep", "97"])
            time.sleep(120)
        if mode.startswith("draft"):
            # A draft run's reply (pack sd:6361): no file, no commit; `draft-bad` has no `## Spec`.
            reply = ("## Spec\\n\\nProblem: x\\n\\n## Questions\\n\\nWhich?\\nOption: A (Recommended)\\nOption: B\\n"
                     if mode != "draft-bad" else "Here is the spec you asked for.")
            reply = "## Spec\\n\\nProblem: x\\n" if mode == "draft-plain" else reply
            final = {"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
                     "session_id": session, "result": reply, "total_cost_usd": 0.31,
                     "usage": {"input_tokens": 5, "output_tokens": 7}}
            if mode == "draft-deny":
                final["permission_denials"] = [{"tool_name": "Write", "tool_input": {"file_path": "x"}}]
            if mode == "draft-read-deny":  # sd:12173: a Grep outside the repository, which dontAsk refused
                final["permission_denials"] = [{"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "/"}}]
            if mode == "draft-read-deny-error":  # and a run that failed besides: still no draft
                final["permission_denials"] = [{"tool_name": "Grep", "tool_input": {"pattern": "x", "path": "/"}}]
                final.update(subtype="error_during_execution", is_error=True)
            line(final)
            sys.exit(0)
        if mode == "slow":
            time.sleep(3)
        if mode == "silent":
            sys.exit(0)
        if mode == "rule_limited":  # sd:14590: a ruling round that wrote its rulings, then met the limit
            named = re.search(r"JSON list to `([^`]+)`", sys.argv[sys.argv.index("-p") + 1])
            Path(named.group(1)).write_bytes((plans / "rulings.txt").read_bytes())
            mode = "rate_limited"
        if mode == "rate_limited":  # pack sd:9907: the account's weekly limit, as Claude Code ended two builds
            reset = int(time.time()) + 3 * 86400
            (plans / "reset.txt").write_text(str(reset))
            line({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
                  "permission_denials": [], "session_id": session,
                  "result": "You've hit your weekly limit \\u00b7 resets Nov 24 at 11am",
                  "rate_limit_info": {"rateLimitType": "seven_day", "resetsAt": reset, "overageStatus": "disabled"}})
            sys.exit(1)
        if mode == "asked-dirty":  # asked, then left an uncommitted file: a block the question did not cause
            Path("stray.txt").write_text("stray")
        if mode == "rule_none":  # sd:14779: a ruling round that rules every blocker reject or file: no commit
            named = re.search(r"JSON list to `([^`]+)`", sys.argv[sys.argv.index("-p") + 1])
            Path(named.group(1)).write_bytes((plans / "rulings.txt").read_bytes())
            mode = "unchanged"
        if mode == "tidy":  # sd:15443: the tidy round removes its stray files and commits nothing
            git("clean", "-fdq")
            mode = "unchanged"
        if mode == "tidy-close":  # sd:15443 review: a tidy round that commits the leftover under close.txt's item
            git("add", "-A")
            closes = (plans / "close.txt").read_text().strip()
            git("-c", "commit.gpgsign=false", "commit", "-qm", f"fix: the rest\\n\\nCloses: sd:{closes}")
            mode = "unchanged"
        if mode == "unread":  # sd:15482: checkout_guard could not read one command; the builder split it, no commit
            line({"type": "user", "session_id": session, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
                 "content": "PreToolUse:Bash hook error: checkout_guard cannot read this command: it nests"}]}})
            line({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
                  "session_id": session, "result": "nothing to change", "permission_denials": [
                      {"tool_name": "Bash", "tool_use_id": "toolu_1", "tool_input": {"command": "f() { :; }"}}]})
            sys.exit(0)
        if mode == "unchanged":  # sd:12837: a fix that ends well with no commit, the head unchanged
            line({"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
                  "session_id": session, "result": "nothing to change"})
            sys.exit(0)
        if mode == "report":  # sd:16345: ends well with no commit, the test's text its report
            line({"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
                  "session_id": session, "result": (plans / "report.txt").read_text()})
            sys.exit(0)
        if mode.startswith("asked"):  # skipped every item with a question: a passing reply, no commit (sd:9219)
            line({"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
                  "session_id": session, "result": "skipped (asked)"})
            sys.exit(0)
        if mode == "deny":  # denied a call, the builder stopped with its work unfinished
            line({"type": "result", "subtype": "success", "is_error": False, "session_id": session,
                  "result": "denied", "permission_denials": [{"tool_name": "Bash",
                                                              "tool_input": {"command": "git push"}}]})
            sys.exit(3)
        if mode == "rule":  # the operator rules while the builder works: plans/rule.json names the note
            import sqlite3
            from datetime import UTC, datetime
            rule = json.loads((plans / "rule.json").read_text())
            db = sqlite3.connect(os.environ["FAKE_DB"])
            db.execute("INSERT INTO note (item, timestamp, kind, body) VALUES (?, ?, 'decision', ?)",
                       (rule["item"], datetime.now(UTC).isoformat(timespec="seconds"), rule["body"]))
            db.commit()
        if mode == "stack":  # sd:14233: the builder resets its branch onto a pull request's head first
            git("reset", "-q", "--hard", (plans / "stack.txt").read_text().strip())
        # A function per round: a change outside any function holds every later blocker (sd:9769).
        added = f"def {mode}(): pass\\n"
        # `rule_apart`: a ruling round whose fix commits to a file no blocker names (sd:10286)
        # `rule_caller`: one whose fix adds, in another file, a caller of the function at work.txt:2
        if mode == "rule_caller":
            added = "def rule_caller(): fix1()\\n"
        if mode == "rule_apart":  # no `pass`: the first round's function has that name, and a call is a caller
            added = "def rule_apart(): return 0\\n"
        # `rule_config`: one whose fix changes a settings file only, as a config the code reads
        # `rule_data`: the same under a name no list of configuration kinds holds
        target = Path({"rule_apart": "apart.py", "rule_caller": "apart.py", "rule_config": "settings.json",
                       "rule_data": "limits.dat"}.get(mode, "work.txt"))
        target.write_text(target.read_text() + added if target.exists() else added)
        git("add", str(target))
        # `extra`: plans/extra.json adds files (name to hex bytes) and message lines, as a builder may write.
        extra = json.loads((plans / "extra.json").read_text()) if mode == "extra" else {}
        for name, data in extra.get("files", {}).items():
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_bytes(bytes.fromhex(data))
            git("add", "--", name)
        for name, data in extra.get("unadded", {}).items():  # written, never added: ignored or untracked
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_bytes(bytes.fromhex(data))
        for old, new in extra.get("move", {}).items():
            git("mv", old, new)
        for name in extra.get("remove", []):
            git("rm", "-q", "--", name)
        # The design file of each design the brief carries, its own, as the brief asks (sd:10096); `one-design`
        # puts every design in one file, so a single file closes them all.
        designs = re.findall(r"^- sd:(\\d+):$", sys.argv[sys.argv.index("-p") + 1], re.M)
        table = "| Step | State moved | Failure | Recovery | Test |\\n| --- | --- | --- | --- | --- |\\n| a | b | c | d | e |\\n"
        # `fenced-design` names each design only in a fenced Markdown example, with no front matter.
        for name, owners in ([("all", designs)] if mode == "one-design" else [(n, [n]) for n in designs]):
            path = Path(f"docs/work/2026-01-01-design-{name}/design.md")
            path.parent.mkdir(parents=True, exist_ok=True)
            fenced = "".join(f"Example:\\n\\n```\\nitem: sd:{n}\\n```\\n\\n" for n in owners)
            # `empty-front-design`: empty front matter, the example, then a horizontal rule.
            head = (fenced if mode == "fenced-design" else "---\\n---\\n" + fenced + "---\\n\\n"
                    if mode == "empty-front-design" else "".join(f"---\\nitem: sd:{n}\\n---\\n" for n in owners))
            path.write_text(head + table)
            git("add", "--", str(path))
        # One `Closes: sd:N` trailer per item the brief lists, as the brief asks; `skip` leaves out the last
        # one, as a builder that skips an item for the operator does, and `none` delivers nothing.
        prompt = sys.argv[sys.argv.index("-p") + 1]
        # `rule`: the ruling round's builder writes plans/rulings.txt to the file its brief names (sd:10286).
        named = re.search(r"JSON list to `([^`]+)`", prompt)
        if mode in ("rule_here", "rule_apart", "rule_caller", "rule_config", "rule_data", "own_rule") and named and (plans / "rulings.txt").exists():
            Path(named.group(1)).write_bytes((plans / "rulings.txt").read_bytes())
        items = re.findall(r"^- sd:(\\d+)", prompt, re.M)
        # The last item the brief lists once: a Retry's brief names the lead again (sd:15286).
        skip = list(dict.fromkeys(items))[:-1]
        items = [] if mode in ("none", "refs-reverted") else skip if mode in (
            "skip", "skip-partial", "skip-dirty", "mixed", "refs-partial") else items
        if mode == "skip-design":  # cites every item but the designs
            items = [item for item in items if item not in designs]
        if mode == "only-design":  # cites the designs alone, as a builder whose code lead asked a question
            items = [item for item in items if item in designs]
        if mode.startswith("own"):  # one item's work alone in work.txt; `own` commits the other's apart (sd:16342)
            other, *items = (plans / "own.txt").read_text().split()
            if mode == "own":
                Path("other.txt").write_text("other\\n")
                git("add", "other.txt")
                git("-c", "commit.gpgsign=false", "commit", "-qm", f"feat: other\\n\\nCloses: sd:{other}", "other.txt")
        # `refs`: a slice of each item, which stays open; `refs-partial`: the last item's work cites nothing (sd:16349)
        word = "Refs" if mode in ("refs", "refs-partial") else "Closes"
        trailers = "".join(f"\\n{word}: sd:{item}" for item in items)
        message = f"fix: {mode}" + "".join("\\n\\n" + text for text in extra.get("message", []))
        git("-c", "commit.gpgsign=false", "commit", "-qm", message + (f"\\n{trailers}" if items else ""))
        if mode in ("skip-dirty", "dirty"):  # the last item's edits, left unstaged after the lead's commit
            Path("partial.txt").write_text("half done\\n")
        if mode == "mixed":  # the last item gets one slice: a commit that only refers to it (sd:16349)
            last = list(dict.fromkeys(re.findall(r"^- sd:(\\d+)", prompt, re.M)))[-1]
            Path("slice.txt").write_text("one slice\\n")
            git("add", "slice.txt")
            git("-c", "commit.gpgsign=false", "commit", "-qm", f"feat: a slice\\n\\nRefs: sd:{last}")
        if mode == "refs-reverted":  # beside a commit that cites nothing: a slice, then a hand revert that names no sha
            [slice_of] = dict.fromkeys(re.findall(r"^- sd:(\\d+)", prompt, re.M))
            for text, what in (("one slice\\n", "feat: a slice"), (None, "revert: drop the slice")):
                Path("slice.txt").write_text(text) if text else Path("slice.txt").unlink()
                git("add", "-A", "slice.txt")
                git("-c", "commit.gpgsign=false", "commit", "-qm", f"{what}\\n\\nrefs : sd:{slice_of}")  # as `_REFS` reads
        if mode in ("skip-partial", "refs-partial"):  # the skipped item's unfinished work: a commit with no `Closes:` trailer
            Path("partial.txt").write_text("half done\\n")
            git("add", "partial.txt")
            git("-c", "commit.gpgsign=false", "commit", "-qm", "wip: the last item, unfinished")
        # `merge`: main moves `file` to `theirs`, and the builder merges it, resolving the conflict with
        # `resolved`: bytes that only the merge commit adds, as a conflict resolution does.
        merge = extra.get("merge")
        if merge:
            git("checkout", "-q", "-b", "sd-side", "origin/main")
            Path(merge["file"]).write_bytes(bytes.fromhex(merge["theirs"]))
            git("add", "--", merge["file"])
            git("-c", "commit.gpgsign=false", "commit", "-qm", merge.get("message", "chore: main moves on"))
            git("push", "-q", "origin", "sd-side:main")
            git("checkout", "-q", "-")
            git("branch", "-q", "-D", "sd-side")
            git("fetch", "-q", "origin")
            git("-c", "commit.gpgsign=false", "merge", "-q", "--no-edit", "origin/main")
            Path(merge["file"]).write_bytes(bytes.fromhex(merge["resolved"]))
            git("add", "--", merge["file"])
            git("-c", "commit.gpgsign=false", "commit", "-q", "--no-edit")
        final = {"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
                 "session_id": session, "result": f"built ({mode})", "total_cost_usd": 0.42,
                 "usage": {"input_tokens": 10, "output_tokens": 20},
                 "modelUsage": {"claude-small": {"costUSD": 0.02}, "claude-fixture": {"costUSD": 0.40}}}
        if mode == "deny-read":  # sd:9054: a read denied on the way, the work finished all the same
            final["permission_denials"] = [{"tool_name": "Bash", "tool_input": {"command": "rtk git show HEAD"}}]
        if mode == "max_turns":
            final.update(subtype="error_max_turns", is_error=True)
        if mode == "other":
            final["session_id"] = "session-of-another-run"
        line(final)
        sys.exit(3 if mode == "exit3" else 0)
    if role == "sd-review":
        work = sys.argv[sys.argv.index("-C") + 1]
        review, args = real("sd-review")
        assert (args.scope, args.json) == ("branch", True), args
        if mode == "cancel":
            import sqlite3
            db = sqlite3.connect(os.environ["FAKE_DB"])
            db.execute("UPDATE runner_run SET cancel_requested = 'cancelled by fixture' WHERE released_at IS NULL")
            db.commit()
            mode = "clean"
        if mode == "garbage":
            print("not json")
            sys.exit(4)
        if mode == "rate_limited":  # sd:9882: the provider's quota, which `sd-review` exits 4 on
            print(json.dumps({"status": "rate_limited", "findings": [],
                              "subject": {"head": git("-C", work, "rev-parse", "HEAD")}}))
            sys.exit(4)
        if mode == "subject_empty":  # sd:11079: readiness refuses a branch that changes no file
            print(json.dumps({"status": "refused", "findings": [],
                              "subject": {"head": git("-C", work, "rev-parse", "HEAD"), "paths": []},
                              "readiness": {"status": "blocked", "blockers": [
                                  {"code": "subject_empty", "boundary": "input", "provider": None,
                                   "next_action": "nothing to review"}]}}))
            sys.exit(4)
        raw = {"path": "work.txt", "line": 1, "severity": "high", "instances": ["src.py:1"], "summary": "a blocker", "family": "correctness"}
        if (plans / "trigger.txt").exists():  # sd:14520: every finding's `trigger`, as `ItemCap` sets it
            raw["trigger"] = (plans / "trigger.txt").read_text().strip()
        if (plans / "summary.txt").exists():  # sd:15852: every finding's own words
            raw["summary"] = (plans / "summary.txt").read_text().strip()
        if mode == "blocking-long":  # two findings past a note's 4000 characters, the first over three lines
            first = dict(raw, summary="a long blocker\\n- an example bullet\\n" + "x" * 4500)
            second = dict(raw, path="later.txt", line=9, summary="a later blocker")
            findings = review.dispose([review._finding(first), review._finding(second)], "high")
            print(json.dumps({"status": "blocking", "subject": {"head": git("-C", work, "rev-parse", "HEAD")},
                              "findings": findings}))
            sys.exit(0)
        findings = review.dispose([review._finding(raw)], "high")  # the record shape `--json` prints
        if mode == "gate_failed":
            print(json.dumps({"status": "gate_failed", "cleared_status": "clean", "findings": [],
                              "subject": {"head": git("-C", work, "rev-parse", "HEAD")},
                              "check": {"status": "fail", "checks": [
                                  {"command": ["make", "check"], "exit_code": 2, "failed_steps": ["make target audit"],
                                   "failure": "audit: a long line"}]}}))
            sys.exit(0)
        if mode in ("skip_route", "skip_other"):  # pack sd:8291: a docs-only change the router skips, or not
            print(json.dumps({"status": "skipped", "completed_reviews": 0, "findings": [],
                              "route": {"tier": "skip" if mode == "skip_route" else "cheap", "category": "docs"},
                              "subject": {"head": git("-C", work, "rev-parse", "HEAD")}}))
            sys.exit(0)
        if mode in ("offdelta", "offdelta_short", "offdelta_held", "offdelta_uncovered"):  # pack sd:9769: a blocker on a file nobody touched
            far = {**raw, "path": "far.txt", "instances": ["far.txt:1"], "summary": "an old defect"}
            held = [review._finding(raw)] if mode == "offdelta_held" else []  # and one the fix's file still holds
            print(json.dumps({"status": "blocking", "scope": "branch", "requested_reviews": 2,
                              "completed_reviews": 1 if mode == "offdelta_short" else 2,
                              "covers_from": None if mode == "offdelta_uncovered" else "c" * 40,
                              "subject": {"head": git("-C", work, "rev-parse", "HEAD")},
                              "findings": review.dispose([review._finding(far), *held], "high")}))
            sys.exit(0)
        if mode in ("ruled2_short", "ruled2_uncovered"):  # sd-review held the ruled repeat back itself (sd:10286)
            held = {**raw, "line": 2, "instances": [], "summary": f"a later\\nOption: blocker {review.RULED_NOTE}",
                    "evidence": "the original evidence", "disposition": "advisory"}
            print(json.dumps({"status": "advisory", "scope": "branch", "requested_reviews": 2,
                              "completed_reviews": 1 if mode == "ruled2_short" else 2,
                              "covers_from": None if mode == "ruled2_uncovered" else "c" * 40,
                              "subject": {"head": git("-C", work, "rev-parse", "HEAD")}, "findings": [held]}))
            sys.exit(0)
        # repeat2_short, repeat2_uncovered: repeat2 in a report one reviewer missed, or that covers no delta;
        # blocking2_uncovered: blocking2 read from patches only, so the next round reviews the branch whole
        short = mode == "repeat2_short"
        # blocking2_older: blocking2 beside an older whole review of the head recorded with blocker 1 alone;
        # blocking2_older_uncovered: the same, blocking2 read from patches only
        older = mode in ("blocking2_older", "blocking2_older_uncovered")
        uncovered = mode in ("repeat2_uncovered", "blocking2_uncovered", "blocking2_older_uncovered")
        # repeat2_forked: repeat2 from the branch's real fork, with the binding `sd-review` reports (sd:10919)
        forked = mode == "repeat2_forked"
        # blocking2_recorded: blocking2, recorded as the lead's blocking review prepare reads (sd:14779)
        recorded = mode == "blocking2_recorded" or older
        mode = "blocking2" if mode in ("blocking2_uncovered", "blocking2_recorded") or older else "repeat2" if short or uncovered or forked else mode
        if mode in ("blocking2", "repeat2", "moved2", "twin2"):  # sd:10286: two blockers in the changed file, the second with a newline
            second = {**raw, "line": 2, "instances": [], "summary": "a later\\nOption: blocker",
                      "evidence": "the original evidence"}
            # repeat2: the second alone, its original evidence cited, so a rebuttal holds it back nowhere;
            # moved2: the same file and words at another line, another defect
            # twin2: a third, the second's words and place with other evidence (night triage, sd:10286)
            rows = ([{**second, **({"line": 5} if mode == "moved2" else {})}]
                    if mode in ("repeat2", "moved2") else [raw, second, {**second, "evidence": "other evidence"}]
                    if mode == "twin2" else [raw, second])
            findings, mode = review.dispose([review._finding(row) for row in rows], "high"), "blocking"
        if mode == "absolute":  # pack sd:9769: a blocker spelled as an absolute path inside the checkout
            findings = review.dispose([review._finding({**raw, "path": os.path.join(work, "work.txt")})], "high")
        verified = None  # the digest of the prior it verified, as `sd-review` stamps it (sd:9769)
        if "--verify-report" in sys.argv:
            import hashlib
            verified = hashlib.sha256(json.dumps(json.loads(Path(
                sys.argv[sys.argv.index("--verify-report") + 1]).read_text()), sort_keys=True).encode()).hexdigest()
        print(json.dumps({"status": "blocking" if mode in ("blocking", "absolute") else "clean", "scope": "branch",
                          "requested_reviews": 2, "completed_reviews": 1 if short else 2,
                          "verification_report_digest": verified,
                          "covers_from": None if mode == "clean_uncovered" or uncovered else
                          git("-C", work, "merge-base", "HEAD", "refs/remotes/origin/main") if forked else "c" * 40,
                          **({"binding": {"fixture": "binding"}, "reviewed_by": ["fixture-reader"],
                              "remote_reviews": {"copilot": {"automatic": False}}} if forked else {}),
                          "subject": {"head": git("-C", work, "rev-parse", "HEAD")},
                          "findings": findings if mode in ("blocking", "absolute") else []}))
        if recorded:  # as `record_lead_review` writes a whole blocking `--scope branch` review
            import sqlite3
            db = sqlite3.connect(os.environ["FAKE_DB"])
            branch = git("-C", work, "symbolic-ref", "--short", "HEAD")
            db.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', ?, '2026-01-01T00:00:00Z', ?)", (
                f"review:v1:fixture/repo:{branch}", json.dumps({
                    "repository": "fixture/repo", "branch": branch, "head": git("-C", work, "rev-parse", "HEAD"),
                    "base": git("-C", work, "merge-base", "HEAD", "refs/remotes/origin/main"), "status": "blocking",
                    "binding": {"fixture": "binding"}, "reviewed_by": ["fixture-reader"], "challenge": False,
                    "copilot_automatic": False, "rebuttals": 0,
                    "findings": [row for row in findings if row.get("disposition") == "blocking"][:1 if older else None]})))
            db.commit()
    if role == "sd-ship":
        lane = plans / "lane.json"
        entries = json.loads(lane.read_text()) if lane.exists() else []
        _, args = real("sd-ship")
        assert args.command == "lane", args
        if "list" in sys.argv:
            print(json.dumps({"ok": mode != "unread", "entries": entries}))
            sys.exit(3 if mode == "unread" else 0)
        import sd_lane
        if args.claim not in sd_lane.CLAIMS:  # enqueue_entry's first refusal, which the parser leaves to it
            print(json.dumps({"ok": False, "error": "name the delivery claim prepare needs"}))
            sys.exit(3)
        import sd_ship_body, sd_ship_remote
        try:  # the lane's own title and line checks (`check_lines`, `check_item`), with no commits read
            body = args.body_file.read_text()
            sd_ship_body.refuse_long_lines(args.title, body, [])
            sd_ship_body.refuse_unconventional_title(args.title)
            sd_ship_body.normalize(body, args.items[0])
        except sd_ship_remote.Refusal as error:
            print(json.dumps({"ok": False, "error": f"{error}; nothing was queued"}))
            sys.exit(3)
        if mode == "conflict":  # sd:12837: enqueue's merge probe; the builder merges main, as a lane conflict's rebuild
            print(json.dumps({"ok": False, "code": "merge_conflict",
                              "error": "c0ffee conflicts with origin/main in work.txt: prepare's merge of origin/main "
                                       "would fail; nothing was queued or pushed"}))
            sys.exit(3)
        if mode in ("hub_down", "refused"):  # sd:11504: a hub that dropped, or another refusal; nothing queued
            print(json.dumps({"ok": False, "error": "HubUnreachable: peer closed the session" if mode == "hub_down"
                              else "the fixture refuses", **({"code": "hub_unavailable"} if mode == "hub_down"
                                                            else {"code": "lane_elsewhere"})}))
            sys.exit(3)
        argv = sys.argv
        items = [int(argv[n + 1]) for n, arg in enumerate(argv) if arg == "--item"]
        legacy = plans / "legacy.json"  # an earlier version's queue file: a writing verb imports it first
        if legacy.exists():
            entries += [{**row, "enqueue_seq": len(entries) + n} for n, row in enumerate(json.loads(legacy.read_text()), 1)]
            lane.write_text(json.dumps(entries))
            legacy.unlink()
        if any(row["item"] == items[0] and row["status"] in ("pending", "running") for row in entries):
            print(json.dumps({"ok": False, "error": f"sd:{items[0]} is already queued in this lane"}))
            sys.exit(3)
        if any(row["item"] == items[0] and row.get("id", "").startswith("import-") and row["status"] != "cancelled"
               and row["expected_head"] == argv[argv.index("--expected-head") + 1] for row in entries):
            print(json.dumps({"ok": False, "error": f"sd:{items[0]} at this head already ran in this lane"}))
            sys.exit(3)
        import sqlite3  # the lane's own guard, over each entry as the shared queue stores it now (a hand-back)
        stored = sqlite3.connect(os.environ["FAKE_DB"])
        def now(row):
            newest = stored.execute("SELECT body FROM state WHERE kind = 'checkpoint' AND key = ? ORDER BY id DESC "
                                    "LIMIT 1", (f"lane:v1:example/repo:{row.get('id')}",)).fetchone()
            return {**row, "status": json.loads(newest[0]).get("status")} if newest else row
        try:
            sd_lane.refuse_ran([now(row) for row in entries], items[0], argv[argv.index("--expected-head") + 1])
        except sd_lane.LaneError as error:
            print(json.dumps({"ok": False, "error": str(error)}))
            sys.exit(3)
        entry = {"id": f"e{len(entries) + 1}", "item": items[0], "status": "pending", "enqueue_seq": len(entries) + 1,
                 "expected_head": argv[argv.index("--expected-head") + 1]}
        lane.write_text(json.dumps(entries + [entry]))
        print(json.dumps({"ok": True, **entry}))
    if role == "gh":  # pack sd:7868: an unmanaged repository's draft pull request, kept in `<plans>/pulls.json`
        pulls_file = plans / "pulls.json"
        pulls = json.loads(pulls_file.read_text()) if pulls_file.exists() else []
        argv = sys.argv[1:]
        def opt(name):
            return argv[argv.index(name) + 1]
        if listing:
            print(json.dumps([{"url": row["url"], "baseRefName": row["base"], "headRefOid": row["sha"]}
                              for row in pulls if row["state"] == "open" and row.get("sha")]))
            sys.exit(0)
        if argv[:2] == ["pr", "list"]:
            # As GitHub answers: `--head` matches the name in forks too; the head is the branch's tip now.
            def tip(name):
                done = subprocess.run(["git", "-C", str(plans.parent / "origin.git"), "rev-parse", "--verify",
                                       "--quiet", f"refs/heads/{name}"], capture_output=True, text=True)
                return done.stdout.strip() or None
            print(json.dumps([{"url": row["url"], "isCrossRepository": row.get("fork", False),
                               "baseRefName": row["base"], "headRefOid": row.get("sha") or tip(row["head"])}
                              for row in pulls if row["head"] == opt("--head") and row["state"] == "open"]))
            sys.exit(0)
        if argv[:2] == ["pr", "create"]:
            assert "--draft" in argv and Path(opt("--body-file")).is_file(), argv
            if mode == "refuse":
                print("pull request create failed: GraphQL: not allowed", file=sys.stderr)
                sys.exit(1)
            url = f"https://github.com/{opt('--repo')}/pull/{len(pulls) + 1}"
            pulls_file.write_text(json.dumps(pulls + [{"url": url, "head": opt("--head"), "state": "open",
                                                       "base": opt("--base"), "title": opt("--title")}]))
            print("Creating draft pull request", file=sys.stderr)
            if mode != "mute":
                print(url)
            sys.exit(0)
        sys.exit(f"gh fake: no such call {argv}")
    if role == "gate":  # `sd gate run --label L -- <command>`: its exit code the command's own
        # As `run_gated` does: the command in a process group of its own, INT, TERM and HUP sent on to that
        # group, and a wait for the command to end.
        argv = sys.argv[1:]
        assert argv[0] == "--label" and argv[2] == "--", argv
        import signal
        child = subprocess.Popen(argv[3:], process_group=0)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, lambda number, _frame: os.killpg(child.pid, number))
        code = child.wait()
        sys.exit(128 - code if code < 0 else code)
    if role == "guard":  # `leak-guard.sh scan`: bytes on stdin, lines numbered on LF as `grep -a -n` does
        text = sys.stdin.buffer.read()
        (plans / "guard.txt").write_bytes(text)
        if mode == "none":  # no pattern file: unknown, exit 3
            sys.exit(3)
        hits = [str(number) for number, line in enumerate(text.split(b"\\n"), 1) if b"PRIVATE" in line]
        print(" ".join(hits))
        sys.exit(1 if hits else 0)
    if role == "sd-docs-lint":
        _, args = real("sd-docs-lint")
        assert args.pr_body is not None and args.pr_body.is_file(), args
        if mode == "refuse":  # the real tool's failure lines, on stderr, its stdout only notes
            print("PR privacy: 1 pattern(s) from /x/privacy-patterns, no match")
            print("FAIL pull request body: line 3 matches a privacy pattern in /x/privacy-patterns",
                  file=sys.stderr)
            print("sd-docs-lint: 1 failure(s)", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
''')


def end(process):
    """SIGKILL a process the test started, and reap it."""
    process.kill()
    process.wait()


@contextlib.contextmanager
def lost_lock(connection):
    """A write transaction whose commit the hub refuses: its session was closed while the body ran."""
    yield connection
    raise remote.TransactionLost("01LOST")


def arriving_file(path: Path):
    """`kept_files`, with an ignored file written at `path` just after its first answer."""
    read = build_run.kept_files
    calls: list[tuple] = []

    def kept(*args, **kwargs):
        answer = read(*args, **kwargs)
        if not calls:
            path.write_text("mine\n")
        calls.append(args)
        return answer
    return kept


def late_beat(db, work: Path):
    """`_read`, with a session's beat for `work`, found before the move aside, committed just after it:
    a hook that read the tree's path, then waited for the move's lock (review of build/sd-2103)."""
    read, found = build_run._read, sessions.worktrees([str(work)])

    def answer(argv, *args, **kwargs):
        said = read(argv, *args, **kwargs)
        if "move" in argv and argv[-2] == str(work):
            sessions.beat(db, "session-late", machine=this_host(), cwd=None, found=found)
        return said
    return answer


def killed_move(work: Path):
    """`_read`, whose `git worktree move` of `work` dies after its rename, before git records the move."""
    read = build_run._read

    def answer(argv, *args, **kwargs):
        if "move" in argv and argv[-2] == str(work):
            os.rename(argv[-2], argv[-1])
            raise build_run.Unread("git worktree move gave no answer: killed")
        return read(argv, *args, **kwargs)
    return answer


def registered(repo: Path, work: Path) -> bool:
    """Whether git lists `work` as a worktree of `repo`, at that path."""
    return f"worktree {work}" in support.git(repo, "worktree", "list", "--porcelain").splitlines()


def refused_once(word: str, when=lambda: True):
    """`_read`, whose first git call naming `word` once `when()` holds dies: a recovery interrupted there."""
    read = build_run._read
    seen: list[list[str]] = []

    def answer(argv, *args, **kwargs):
        if word in argv and not seen and when():
            seen.append(argv)
            raise build_run.Unread(f"git worktree {word} gave no answer: killed")
        return read(argv, *args, **kwargs)
    return answer


class Refuses:
    """A connection whose `at`th statement raises `fault`; `seen` lists every statement, so a new read is covered."""

    def __init__(self, real, at, fault, seen):
        self.real, self.at, self.fault, self.seen = real, at, fault, seen

    def execute(self, *args):
        self.seen.append(args[0])
        if len(self.seen) == self.at:
            raise self.fault
        return self.real.execute(*args)

    def __getattr__(self, name):
        return getattr(self.real, name)


def resume_state(run, child=424242):
    """What an earlier image of this process hands over while `child` still runs."""
    return {"run": run, "pid": os.getpid(), "reviewed": None, "ending": None, "marks": [], "groups": None,
            "child": {"name": "claude", "argv": [], "pid": child, "exit": None, "session": False, "offset": 0,
                      "left": 30.0}}


def moving_clock():
    """`time.monotonic`, five seconds further on at every read: a bound passes without a real wait."""
    clock = iter(range(0, 10 ** 9, 5))
    return mock.patch("time.monotonic", side_effect=lambda: next(clock))


def group_gone(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def fake_grep(files: dict[str, str], head: str, argv: list[str]) -> str:
    """`git grep -n -z` over `files` at `head`: `-w -e NAME` as a whole word, or `-E` with each `-e` pattern
    in POSIX classes; `head:path\0line\0text` per matching line."""
    patterns = [argv[index + 1] for index, arg in enumerate(argv) if arg == "-e"]
    if "-E" in argv:
        tests = [re.compile(pattern.replace("[^[:alnum:]_]", r"\W").replace("[[:space:]]", r"\s").replace("[[:alnum:]_]", r"\w")) for pattern in patterns]
    else:
        tests = [re.compile(rf"\b{re.escape(pattern)}\b") for pattern in patterns]
    return "".join(f"{head}:{path}\0{number}\0{text}\n" for path, body in files.items()
                   for number, text in enumerate(body.splitlines(), 1) if any(test.search(text) for test in tests))


#: A `CACHEDIR.TAG` as cargo writes it into `target/`.
CACHE_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n# This file is a cache directory tag.\n"


def cargo(work: Path, *folders: str) -> None:
    """Commit a `Cargo.toml` in each of `folders` of `work` ("" for its top), as a real crate has beside
    its `target/`."""
    for folder in folders or ("",):
        (work / folder).mkdir(parents=True, exist_ok=True)
        (work / folder / "Cargo.toml").write_text("[package]\nname = \"example\"\n")
        support.git(work, "add", "-f", str(Path(folder, "Cargo.toml")))
    support.git(work, "commit", "-q", "-m", "add a manifest")


def exclude(work: Path, patterns: str) -> None:
    """Ignore `patterns` in every worktree of `work`'s repository, through its common `info/exclude`."""
    common = Path(support.git(work, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    (common / "info").mkdir(exist_ok=True)
    (common / "info" / "exclude").write_text(patterns)


def fixture_repository(directory: Path) -> None:
    """`support.repository` with a bare origin, as each `Case` used to build it: built once, then copied.

    Eight git children a test, about a tenth of an average case here (pack sd:14249).
    """
    support.repository(directory / "fixture", bare=directory / "origin.git")


class Case(unittest.TestCase):
    bundle: dict
    items: list[int]
    #: The item round cap each test runs under; None keeps the real `build_run.ITEM_ROUNDS`.
    item_rounds: int | None = 10 ** 6

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        # The fixtures name a satellite lane `work`, which a real machine may be called too: each test runs as the
        # hub `hub` unless it says otherwise (review round 3). A real `hub.json` in this HOME would make it a
        # satellite under the wire harness, so it reads none (pack sd:7955).
        # The item's round cap over its runs (pack sd:13825) is `ItemCap`'s, which keeps the real one
        # (`item_rounds` None).
        pins: list[Any] = [patch_family(build, "this_host", return_value="hub"),
                mock.patch("sd_db.hub.configured", return_value=False)]
        if self.item_rounds is not None:
            pins.append(patch_family(build_run, "ITEM_ROUNDS", self.item_rounds))
        for pinned in pins:
            pinned.start()
            self.addCleanup(pinned.stop)
        self.database = self.root / "sd.db"
        initialise(self.database)
        self.db = connect(self.database)
        self.addCleanup(self.db.close)
        # The checkout and its bare origin come from one template per process, copied (pack sd:14249).
        git_template.copy_template(git_template.template("build-run", fixture_repository), self.root)
        self.repo = self.root / "fixture"
        support.git(self.repo, "update-index", "-q", "--refresh")
        upsert_repo(self.db, str(self.repo), remote="https://github.com/fixture/repo.git", managed=1)
        self.plans = self.root / "plans"
        self.plans.mkdir()
        tools = self.root / "tools"
        tools.mkdir()
        for role in ("claude", "sd-review", "sd-ship", "sd-docs-lint", "gh"):
            (tools / f"{role}.py").write_text(FAKE, encoding="utf-8")
        self.tools = build_run.Tools(**{name: [sys.executable, str(tools / f"{role}.py")] for name, role in
                                        (("claude", "claude"), ("review", "sd-review"), ("ship", "sd-ship"),
                                         ("lint", "sd-docs-lint"), ("gh", "gh"))})
        fakes = {"FAKE_PLANS": str(self.plans), "FAKE_DB": str(self.database), "FAKE_BIN": str(BIN)}
        self.env = {**os.environ, **fakes}
        # The builder's child gets a list of variables (sd:15148), so its fake takes its own on its command line.
        self.tools = dataclasses.replace(self.tools, claude=[
            "/usr/bin/env", *(f"{name}={value}" for name, value in fakes.items()), *self.tools.claude])
        self.logs = self.root / "bulk"

    def plan(self, **roles):
        for role, modes in roles.items():
            (self.plans / f"{role.replace('_', '-')}.json").write_text(json.dumps(modes), encoding="utf-8")

    def calls(self, role=None):
        path = self.plans / "calls.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if role is None or row["role"] == role]

    def press(self, count=1, kinds=()):
        self.items = [create_item(self.db, kind="task", title=f"Build me {n}", repo=str(self.repo), status="ready")
                      for n in range(count)]
        for item, kind in zip(self.items, kinds, strict=False):
            workflow.edit_item(self.db, item, {"work_kind": kind}, who="operator")
        build.queue(self.db, self.items, who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.bundle = bundle
        return bundle

    def assert_start_recovers(self, run):
        """Every statement from the connection to `run()`, failing once: the start retries and keeps the child."""
        state, statements = resume_state(run), []

        def supervise(at, fault, seen):
            attempts, resumed = [], []

            def opened(write=False):
                attempts.append(write)
                return Refuses(connect(self.database), at if len(attempts) == 1 else 0, fault, seen)

            def reached(supervisor):
                resumed.append(supervisor.resumed)
                return {"run": run}

            with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}), \
                    mock.patch("sd_db.connect", opened), mock.patch("time.sleep"), \
                    mock.patch("sys.path", [str(BIN), str(BIN.parent / "lib" / "sd_pack"), *sys.path]), \
                    mock.patch.object(ADAPTER, "log_root", return_value=self.logs), \
                    mock.patch.object(build_run.Supervisor, "run", reached), \
                    patch_family(build, "kill_group") as kill, mock.patch("builtins.print"):
                ADAPTER.supervise_build(mock.Mock(run=run))
            return attempts, resumed, kill

        supervise(0, None, statements)
        self.assertGreaterEqual(len(statements), 4, statements)
        for at in range(1, len(statements) + 1):
            for fault in (HubFaults.UNREACHABLE, HubFaults.MISMATCH):
                with self.subTest(statement=statements[at - 1], fault=type(fault).__name__):
                    attempts, resumed, kill = supervise(at, fault, [])
                    self.assertEqual(len(attempts), 2, "the failed start was tried again")
                    self.assertEqual(resumed, [True], "the supervisor took the child over")
                    kill.assert_not_called()

    def supervisor(self, ident=None, **options):
        options = {"beat_seconds": 0.2, "timeout": 30, "grace": 0.5, **options}
        options = {"cited": ADAPTER.cited, "environ": self.env, **options}
        options.setdefault("log_root", self.logs)
        return build_run.Supervisor(self.db, ident or self.bundle["id"], tools=self.tools, **options)

    def write_pr(self, title="feat(fixture): build the fixture", body="## Summary\n\nx\n\n## Test plan\n\ny\n"):
        logs = build_run.log_dir(self.logs, self.bundle["repo"])
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"sd-{self.bundle['build']}.title").write_text(title + "\n", encoding="utf-8")
        (logs / f"sd-{self.bundle['build']}.body.md").write_text(body)

    def wait_for_builder(self, connection):
        """Until the builder (not the worktree's git) runs: the claude call is logged and its group recorded."""
        for _ in range(200):
            row = build.run(connection, self.bundle["id"])
            if row["step"] == "building" and self.calls("claude") and row["builder_pgid"]:
                return
            time.sleep(0.05)
        raise AssertionError("the builder never started")

    def statuses(self):
        """Each item's status, a parked one's the status its park left (sd:11275)."""
        return [held_status(item_state(self.db, item)["item"]) for item in self.items]

    def latest(self):
        return dict(self.db.execute("SELECT * FROM runner_run ORDER BY run DESC LIMIT 1").fetchone())

    def remote_branches(self):
        return support.git(self.root / "origin.git", "for-each-ref", "--format=%(refname:short)", "refs/heads")


class Judge(unittest.TestCase):
    def lines(self, **final):
        record = {"type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
                  "session_id": "s1", **final}
        return [json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}), json.dumps(record)]

    def test_judge_reads_the_last_line(self):
        self.assertEqual(build_run.judge(self.lines())["state"], "pass")
        self.assertEqual(build_run.judge(self.lines(subtype="error_max_turns", is_error=True))["state"], "max_turns")
        self.assertEqual(build_run.judge(self.lines(is_error=True))["state"], "failed")
        denied = build_run.judge(self.lines(permission_denials=[{"tool_name": "Bash"}]))
        self.assertEqual((denied["state"], denied["tools"]), ("denied", ["Bash"]))
        for lines in ([], self.lines()[:1], ["not json"], self.lines() + ["{\"type\": \"assistant\"}"]):
            with self.subTest(lines=lines):
                self.assertEqual(build_run.judge(lines)["state"], "unknown", "no final result is not a pass")
        missing = self.lines()
        missing[-1] = json.dumps({k: v for k, v in json.loads(missing[-1]).items() if k != "permission_denials"})
        self.assertEqual(build_run.judge(missing)["state"], "unknown")

    def test_a_run_past_the_guards_unread_command_passes(self):
        """sd:15482: `checkout_guard` refuses a Bash command it cannot read, and the builder splits it and goes on.
        A run that then ended success and end_turn passes and names the call; any other denial is a denial."""
        unread = ("PreToolUse:Bash hook error: checkout_guard cannot read this command: it defines a function, and "
                  "the reader does not follow functions, so it cannot tell whether it writes in a lane checkout")
        lane = "PreToolUse:Bash hook error: /repos/x is a lane checkout: the lane and repo-sync own it"

        def said(content, ident="toolu_1", error=True):
            return json.dumps({"type": "user", "session_id": "s1", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": ident, "is_error": error, "content": content}]}})

        def judged(*between, denials=("toolu_1",), tool="Bash", **final):
            rows = [{"tool_name": tool, "tool_use_id": one, "tool_input": {"command": "f() { :; }"}}
                    for one in denials]
            init, result = self.lines(**{"stop_reason": "end_turn", "permission_denials": rows, **final})
            return build_run.judge([init, *between, result])

        passed = judged(said(unread))
        self.assertEqual((passed["state"], passed.get("calls")), ("pass", "Bash `f() { :; }`"))
        both = [said(unread), said(unread, "toolu_2")]
        self.assertEqual(judged(*both, denials=("toolu_1", "toolu_2"))["state"], "pass")
        for name, verdict in {
            "a write in a lane checkout": judged(said(lane)),
            "no refusal in the stream": judged(),
            "one other denial beside it": judged(said(unread), said(lane, "toolu_2"), denials=("toolu_1", "toolu_2")),
            "another call's refusal": judged(said(unread, "toolu_2")),
            "a command that printed the words": judged(said(unread, error=False)),
            "the words further in": judged(said(f"Exit code 1\n{unread}")),
            "content of another shape": judged(said([{"text": unread}])),
            "a message of another shape": judged(json.dumps({"type": "user", "message": "x"}), "[]", "not json"),
            "another tool": judged(said(unread), tool="Write"),
            "a denial with no id": judged(said(unread), denials=(None,)),
            "a turn limit": judged(said(unread), subtype="error_max_turns", is_error=True),
            "an error": judged(said(unread), is_error=True),
            "another stop": judged(said(unread), stop_reason="max_tokens"),
        }.items():
            with self.subTest(name):
                self.assertEqual(verdict["state"], "denied")

    def test_judge_skips_a_trailing_lifecycle_line(self):
        """Claude Code writes a command_lifecycle line after the result (build 168 read as unknown)."""
        tail = json.dumps({"type": "command_lifecycle", "state": "completed", "session_id": "s1"})
        self.assertEqual(build_run.judge(self.lines() + [tail])["state"], "pass")
        self.assertEqual(build_run.judge(self.lines(is_error=True) + [tail, tail])["state"], "failed")
        self.assertEqual(build_run.judge(self.lines()[:1] + [tail])["state"], "unknown")

    def test_judge_reads_the_result_line_past_a_trailing_system_line(self):
        """pack sd:14593: a plugin's system line after the result read as unknown and blocked the build."""
        status = json.dumps({"type": "system", "subtype": "ui_status", "session_id": "s1"})
        tail = json.dumps({"type": "command_lifecycle", "state": "completed", "session_id": "s1"})
        self.assertEqual(build_run.judge(self.lines() + [status])["state"], "pass")
        self.assertEqual(build_run.judge(self.lines() + [status, tail, status])["state"], "pass")
        self.assertEqual(build_run.judge(self.lines(is_error=True) + [status])["state"], "failed")
        for after in ("not json", json.dumps({"type": "assistant"}), json.dumps(["system"]),
                      json.dumps({"type": "system\nresult"}), json.dumps({"type": "systems"})):
            with self.subTest(after=after):
                self.assertEqual(build_run.judge(self.lines() + [status, after])["state"], "unknown",
                                 "only a system or lifecycle line may follow the result")

    def test_judge_refuses_another_sessions_line(self):
        """A judge pass is tied to the run's own session: a result of another session is unknown."""
        self.assertEqual(build_run.judge(self.lines(session_id="s2"))["state"], "unknown")
        self.assertEqual(build_run.judge(self.lines(), session="s9")["state"], "unknown")
        self.assertEqual(build_run.judge(self.lines(), session="s1")["state"], "pass")

    def test_a_usage_limit_line_is_rate_limited(self):
        """Pack sd:9907: builds bc013189 and 3d301374 ended in one turn on this line, and the run read it as a
        plain failure, so each item blocked and parked. It is `rate_limited`, as `sd-review` classes it."""
        weekly = self.lines(is_error=True, api_error_status=429,
                            result="You've hit your weekly limit · resets Nov 24 at 11am",
                            rate_limit_info={"rateLimitType": "seven_day", "resetsAt": 1795543200,
                                             "overageStatus": "disabled"})
        self.assertEqual(build_run.judge(weekly)["state"], "rate_limited")
        marked = self.lines(is_error=True, result="Claude AI usage limit reached")
        self.assertEqual(build_run.judge(marked)["state"], "rate_limited", "a marker sd-review knows, no status")
        for final in ({"is_error": True, "api_error_status": 500}, {"is_error": True, "api_error_status": "429"},
                      {"is_error": False, "api_error_status": 429, "subtype": "error_during_execution"},
                      {"is_error": True, "result": "the build failed"}):
            with self.subTest(final=final):
                self.assertEqual(build_run.judge(self.lines(**final))["state"], "failed")

    def test_the_hold_ends_at_a_sane_reset_or_in_an_hour(self):
        """Pack sd:9907: the hold ends at the limit's `resetsAt` when it is ahead, within `HOLD_MAX_SECONDS`;
        any other value, magnitude or shape holds `HOLD_SECONDS`, never forever and never not at all."""
        stamp, hour = "2026-11-21T18:00:00+00:00", "2026-11-21T19:00:00+00:00"
        start = int(datetime.fromisoformat(stamp).timestamp())
        reset = 1795543200  # 2026-11-24T18:00:00Z, the line builds bc013189 and 3d301374 ended on

        def final(value):
            return json.dumps({"type": "result", "rate_limit_info": {"resetsAt": value}})

        self.assertEqual(build.hold_until(final(reset), stamp), "2026-11-24T18:00:00+00:00")
        self.assertEqual(build.hold_until(final(reset + 0.5), stamp), "2026-11-24T18:00:00+00:00")
        for value in (None, True, False, 0, -1, 5e-324, 1e308, 10 ** 400, -(10 ** 400), float("inf"), float("-inf"),
                      float("nan"), str(reset), [reset], {"at": reset}, reset * 1000, start, start - 86400,
                      start + build.HOLD_MAX_SECONDS + 1):
            with self.subTest(value=value):
                self.assertEqual(build.hold_until(final(value), stamp), hour)
        for text in (None, "", "not json", "[" * 100000, "]", json.dumps([1]), json.dumps({"rate_limit_info": 5}),
                     final(reset)[:40]):
            with self.subTest(text=text[:20] if text else text):
                self.assertEqual(build.hold_until(text, stamp), hour)

    def test_the_markers_are_sd_reviews(self):
        """Pack sd:9907: one vocabulary; `sd-review`'s markers, read from its source, are the run's."""
        import ast
        tree = ast.parse((BIN / "sd-review").read_text(encoding="utf-8"))
        found = [ast.literal_eval(node.value) for node in ast.walk(tree) if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == "RATE_LIMIT_MARKERS" for target in node.targets)]
        self.assertEqual([build_run.RATE_LIMIT_MARKERS], found)


class Stacked(Case):
    """sd:14233: a branch reset onto a pull request stacked on a feature branch is measured from that branch."""

    def stack(self) -> str:
        """A topic pull request stacked on `feature/x`, the builder's reset target; the feature commit."""
        tree = support.git(self.repo, "rev-parse", "origin/main^{tree}")
        feature = support.git(self.repo, "commit-tree", tree, "-p", "origin/main", "-m", "feature")
        topic = support.git(self.repo, "commit-tree", tree, "-p", feature, "-m", "topic")
        support.git(self.repo, "push", "-q", "origin", f"{feature}:refs/heads/feature/x", f"{topic}:refs/heads/topic")
        (self.plans / "pulls.json").write_text(json.dumps([
            {"url": "https://github.com/fixture/repo/pull/7", "head": "topic", "base": "feature/x", "state": "open",
             "sha": topic},
            {"url": "https://github.com/fixture/repo/pull/8", "head": "other", "base": "release", "state": "open",
             "sha": support.git(self.repo, "rev-parse", "origin/main")}]))  # main holds its head: no stack
        (self.plans / "stack.txt").write_text(topic)
        return feature

    def test_a_stacked_branch_reviews_from_its_pull_requests_base_and_blocks_before_the_lane(self):
        feature = self.stack()
        self.press()
        self.write_pr()
        self.plan(claude=["stack"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("stacked on feature/x: land by hand", ended["blocked"])
        self.assertIn("https://github.com/fixture/repo/pull/7", ended["blocked"])
        [review] = self.calls("sd-review")
        self.assertEqual(review["argv"][review["argv"].index("--base") + 1], feature, review["argv"])
        self.assertFalse([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]])

    def test_a_nearer_pull_request_to_main_outranks_an_older_stacked_one(self):
        """sd:15109: a head on a stacked pull request, then a nearer one targeting main, is not stacked."""
        self.stack()
        topic = (self.plans / "stack.txt").read_text()
        near = support.git(self.repo, "commit-tree", f"{topic}^{{tree}}", "-p", topic, "-m", "near")
        support.git(self.repo, "push", "-q", "origin", f"{near}:refs/heads/near")
        (self.plans / "pulls.json").write_text(json.dumps([
            {"url": "https://github.com/fixture/repo/pull/7", "head": "topic", "base": "feature/x", "state": "open",
             "sha": topic},
            {"url": "https://github.com/fixture/repo/pull/9", "head": "near", "base": "main", "state": "open",
             "sha": near}]))
        (self.plans / "stack.txt").write_text(near)
        self.press()
        self.write_pr()
        self.plan(claude=["stack"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        [review] = self.calls("sd-review")
        self.assertNotIn("--base", review["argv"])

    def test_a_head_shared_with_a_pull_request_to_main_stays_stacked(self):
        """sd:15109: one head open against main and a feature branch is ambiguous: it blocks, never lands."""
        self.stack()
        topic = (self.plans / "stack.txt").read_text()
        (self.plans / "pulls.json").write_text(json.dumps([
            {"url": f"https://github.com/fixture/repo/pull/{number}", "head": "topic", "base": base, "state": "open",
             "sha": topic} for number, base in ((9, "main"), (7, "feature/x"))]))
        self.press()
        self.write_pr()
        self.plan(claude=["stack"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertIn("stacked on feature/x: land by hand", ended.get("blocked") or "", ended)

    def test_a_stacked_verify_that_falls_back_to_a_full_review_keeps_the_feature_base(self):
        """sd:15105: a refused verify plan retries the branch in full; a stacked branch's full review still
        reads from its fork off the pull request's base, not the default branch."""
        self.full_retry("garbage")

    def test_a_stacked_delta_that_covers_nothing_retries_from_the_feature_base(self):
        """sd:15084: a clean delta that covers no branch takes the same full retry, with the stacked base."""
        self.full_retry("clean_uncovered")

    def full_retry(self, verify_answer: str) -> None:
        feature = self.stack()
        self.press()
        self.write_pr()
        self.plan(claude=["stack", "fix1"], sd_review=["blocking", verify_answer, "clean"])
        ended = self.supervisor().run()
        self.assertIn("stacked on feature/x: land by hand", ended.get("blocked") or "", ended)
        _first, verify, retry = [call["argv"] for call in self.calls("sd-review")]
        self.assertIn("--verify-report", verify)
        self.assertNotIn("--verify-report", retry)
        self.assertIn("--base", retry, "the full retry lost the stacked branch's feature base")
        self.assertEqual(retry[retry.index("--base") + 1], feature, retry)

    def test_an_unlisted_stack_gets_no_cut_pass_so_a_merged_parent_stays_out_of_scope(self):
        """Review of build/sd-4607, rounds 1 and 2: with the listing failed the brief guessed a base for its cut
        pass, first main, then the nearest origin commit, which a merge of the moved parent branch puts on the
        wrong side. No commit is the base of an unlisted stack, so its brief has no cut pass."""
        feature = self.stack()
        topic = (self.plans / "stack.txt").read_text()
        moved = support.git(self.repo, "commit-tree", f"{feature}^{{tree}}", "-p", feature, "-m", "feature moved")
        support.git(self.repo, "push", "-q", "origin", f"{moved}:refs/heads/feature/x")
        self.tools = dataclasses.replace(self.tools, gh=[sys.executable, "-c", "import sys; sys.exit(1)"])
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        self.assertEqual(supervisor.worktree(), "building")
        work = Path(self.bundle["work_path"])
        support.git(work, "reset", "-q", "--hard", topic)
        support.git(work, "merge", "-q", "--no-edit", moved)
        head = support.git(work, "rev-parse", "HEAD")
        self.assertNotIn(head, (topic, moved))
        prompt = " ".join(build_run.BRIEF.format(**supervisor.brief()).split())
        self.assertEqual(re.findall(r"skill on the diff against (\S+),", prompt), [])
        self.assertIn("`Cut: base not known`", prompt)
        self.assertIn(f"check the commits since {head} and the body", prompt)
        self.assertEqual(supervisor.unfinished(), "", "the parent's commits count as before, listed or not")

    def test_a_resumed_builder_gets_the_current_base_and_cut_rule(self):
        """sd:15381: a branch stacked after its first brief kept that brief's base and cut pass on a resume,
        so the pass could cut the parent branch's changes, with the pull request listing failed or not."""
        self.stack()
        listing = self.tools
        self.tools = dataclasses.replace(self.tools, gh=[sys.executable, "-c", "import sys; sys.exit(1)"])
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        self.assertEqual(supervisor.worktree(), "building")
        topic = (self.plans / "stack.txt").read_text()
        support.git(Path(self.bundle["work_path"]), "reset", "-q", "--hard", topic)
        self.assertTrue(build.write(self.db, self.bundle["id"], session_id="session-fixture"))

        def resumed() -> str:
            with mock.patch.object(supervisor, "claude", return_value="reviewing") as claude:
                supervisor.building()
            self.assertEqual(claude.call_args.kwargs["session"], "session-fixture")
            return " ".join(claude.call_args.args[0].split())

        prompt = resumed()
        self.assertIn("Run no `ponytail:ponytail-review` pass", prompt)
        self.assertIn(f"check the commits since {topic}", prompt)
        self.assertNotIn("skill on the diff against", prompt)
        supervisor.tools = listing
        prompt = resumed()
        self.assertIn("skill on the diff against origin/feature/x,", prompt)
        self.assertIn("check the commits since origin/feature/x", prompt)

    def test_a_stacked_branchs_own_gate_scopes_from_the_fetched_feature_base(self):
        """sd:15025: `sd gate check --base` takes a branch and reads `refs/remotes/origin/<branch>` itself, so
        the bare name `own_checks` passes finds the base `stacked` fetched, with no local branch of that name."""
        self.stack()
        home = self.root / "home"
        initialise(home=home)  # the real verb reads the declaration from its own HOME's database
        with contextlib.closing(connect(home=home)) as db:
            upsert_repo(db, str(self.repo), managed=1)
            repos.set_declaration(db, str(self.repo), "check_scope", {
                "schema_version": 1, "docs_paths": ["docs/**"], "docs_command": ["true"]})
        (self.repo / "CLAUDE.local.md").write_text(
            "<!-- SD-AI-COMMAND-PACK:LOCAL:START -->\ncheck: true\n<!-- SD-AI-COMMAND-PACK:LOCAL:END -->\n")
        self.env.update(HOME=str(home), SD_GATE_SLOTS_DIR=str(self.root / "slots"))
        self.press()
        self.write_pr()
        self.plan(claude=["stack", "fix1"], sd_review=["gate_failed", "clean"])  # a known failure reruns the gate
        supervisor = self.supervisor(checks=lambda work: [])
        ended = supervisor.run()
        self.assertIn("stacked on feature/x: land by hand", ended.get("blocked") or "", ended)
        self.assertEqual(support.git(self.repo, "branch", "--list", "feature/x"), "")
        report = json.loads(supervisor.out("checks").read_text())["report"]
        self.assertEqual(report["scope"]["fork"], support.git(self.repo, "rev-parse", "origin/feature/x"))

    def test_an_unstacked_build_proceeds_on_the_default_base_while_gh_fails(self):
        """A failed GitHub read stops only a build some origin branch under the head may stack on."""
        self.tools = dataclasses.replace(self.tools, gh=[sys.executable, "-c", "import sys; sys.exit(1)"])
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)


class Supervise(Case):
    def test_the_copied_fixture_pushes_to_its_own_origin(self):
        """pack sd:14249. Each case's checkout is a template's copy: it pushes to its own bare origin, never the template's."""
        template = git_template.template("build-run", fixture_repository)
        self.assertEqual(support.git(self.repo, "remote", "get-url", "origin"), str(self.root / "origin.git"))
        self.assertEqual(support.git(self.repo, "status", "--porcelain"), "")
        (self.repo / "mine.txt").write_text("mine\n")
        support.git(self.repo, "add", "mine.txt")
        support.git(self.repo, "commit", "-qm", "mine")
        support.git(self.repo, "push", "-q", "origin", "main")
        head = support.git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(support.git(self.root / "origin.git", "rev-parse", "main"), head)
        self.assertNotEqual(support.git(template / "origin.git", "rev-parse", "main"), head)
        self.assertNotEqual(support.git(template / "fixture", "rev-parse", "HEAD"), head)

    def test_the_fakes_refuse_what_the_real_tools_refuse(self):
        """Review round 1: the fake took an enqueue the real `sd-ship` refuses; now each parses as its tool does."""
        body = self.root / "body.md"
        body.write_text("## Summary\n", encoding="utf-8")
        enqueue = ["-C", str(self.repo), "lane", "enqueue", "--item", "1", "--title", "fix: x", "--body-file",
                   str(body), "--expected-head", "HEAD"]
        for argv, code in ((enqueue, 3), ([*enqueue, "--deliver"], 0), (["-C", str(self.repo), "lane", "lsit"], 2)):
            with self.subTest(argv=argv):
                done = subprocess.run([*self.tools.ship, *argv], capture_output=True, text=True, env=self.env,
                                      check=False)
                self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        done = subprocess.run([*self.tools.review, "-C", str(self.repo), "--scope", "brnach", "--json"],
                              capture_output=True, text=True, env=self.env, check=False)
        self.assertEqual(done.returncode, 2, done.stderr)

    def test_the_builder_env_carries_the_run_and_items_for_otel(self):
        """pack sd:6943: Claude Code's OTel names the run; a value already there stays first."""
        self.press(2)
        self.env["OTEL_RESOURCE_ATTRIBUTES"] = "host.name=fixture"
        env = self.supervisor().env
        self.assertEqual(env["OTEL_RESOURCE_ATTRIBUTES"], f"host.name=fixture,sd.build_run={self.bundle['id']},"
                         f"sd.items={self.items[0]};{self.items[1]}")
        self.assertNotIn("CLAUDE_CODE_ENABLE_TELEMETRY", {key for key in env if key not in os.environ})

    def test_the_claude_child_env_names_the_run(self):
        """pack sd:9715: machine hooks tell a headless builder by SD_BUILD_RUN."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        runs = [call["run"] for call in self.calls("claude")]
        self.assertTrue(runs)
        self.assertEqual(set(runs), {self.bundle["id"]})

    def test_only_the_builders_child_loses_the_dispatchers_secrets(self):
        """sd:15148: every key the dispatcher held reached the builder. Its first build and its fix now get the
        listed variables alone; the supervisor, its gate, the review and the lane keep the whole environment."""
        self.env.update(FIXTURE_API_KEY="not-for-the-builder", GITHUB_PERSONAL_ACCESS_TOKEN="example-pat",
                        CUSTOM_CLAUDE_CODE_OAUTH_TOKEN="fixture-login", SD_GATE_SLOTS_DIR=str(self.root / "slots"),
                        CLAUDE_CODE_ENABLE_TELEMETRY="1", XDG_CONFIG_HOME=str(self.root / "no-config"))
        secrets = {"FIXTURE_API_KEY", "GITHUB_PERSONAL_ACCESS_TOKEN", "CUSTOM_CLAUDE_CODE_OAUTH_TOKEN"}
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(self.root / "tools" / "gate.py")],
                                         check=[sys.executable, "-c", "exit(0)"])
        (self.root / "tools" / "gate.py").write_text(FAKE, encoding="utf-8")
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["gate_failed", "clean"])
        supervisor = self.supervisor(checks=lambda work: [[sys.executable, "-c", "exit(0)"]])
        supervisor.run()
        builders = self.calls("claude")
        self.assertEqual(len(builders), 2, "a build and a fix")
        for call in builders:
            names = set(call["names"])
            self.assertEqual(names & secrets, set())
            self.assertEqual((call["run"], call["login"]), (self.bundle["id"], True))
            self.assertLessEqual({"PATH", "HOME", "SD_GATE_SLOTS_DIR", "CLAUDE_CODE_ENABLE_TELEMETRY",
                                  "XDG_CONFIG_HOME", "OTEL_RESOURCE_ATTRIBUTES", "CARGO_BUILD_JOBS",
                                  *build_run.THREAD_VARIABLES}, names)
        for role in ("gate", "sd-review", "sd-ship"):
            calls = self.calls(role)
            self.assertTrue(calls, role)
            for call in calls:
                self.assertLessEqual(set(supervisor.env), set(call["names"]), role)
        self.assertLessEqual(secrets, set(supervisor.env))

    def settings_file(self, text):
        """This machine's `sd.*` settings, as `config.json` holds them, under this case's own config folder."""
        path = self.root / "config" / "sd-ai-command-pack" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if isinstance(text, str) else json.dumps({"config": {"sd": text}}), encoding="utf-8")
        self.env.update(XDG_CONFIG_HOME=str(self.root / "config"), HOME=str(self.root))

    def built_and_fixed(self):
        """A build, a review that refuses it, and its fix: every tool's calls."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["gate_failed", "clean"])
        self.supervisor().run()
        self.assertEqual(len(self.calls("claude")), 2, "a build and a fix")
        return self.calls()

    def test_a_builder_gets_no_sandbox_settings_while_the_setting_is_off(self):
        """sd:15156: unset and `off` start the builder as before."""
        self.settings_file({"builder_sandbox": "off", "secrets_file": "/example/keys.sh"})
        self.assertEqual([call["role"] for call in self.built_and_fixed() if "--settings" in call["argv"]], [])
        self.settings_file({})
        self.assertEqual(build_run_dispatch.sandbox_argv(self.env), [])

    def test_the_sandbox_setting_reaches_the_builders_child_alone(self):
        """sd:15156: the build and its fix run sandboxed, in the one form that cannot fall back to unsandboxed;
        the review, the lane and every other child get no such settings."""
        (self.root / "keys.sh").write_text("")
        (self.root / "linked.sh").symlink_to(self.root / "keys.sh")
        self.settings_file({"builder_sandbox": "on", "secrets_file": str(self.root / "linked.sh"), "tmp_disk": "/example/ram"})
        self.env["SD_GATE_SLOTS_DIR"] = str(self.root / "slots")
        calls = self.built_and_fixed()
        self.assertEqual({call["role"] for call in calls if "--settings" in call["argv"]}, {"claude"})
        self.assertLessEqual({"sd-review", "sd-ship"}, {call["role"] for call in calls})
        for call in self.calls("claude"):
            argv = call["argv"]
            box = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
            self.assertEqual((box["enabled"], box["failIfUnavailable"], box["allowUnsandboxedCommands"]),
                             (True, True, False))
            store = str(self.root / ".local/share/sd/sd.db")
            self.assertEqual(box["filesystem"]["allowWrite"],
                             [store, f"{store}-wal", f"{store}-shm", str(self.root / "slots"), "/example/ram"])
            self.assertEqual(box["credentials"], {"preset": "standard",
                                                  "files": [{"path": str(self.root / "keys.sh"), "mode": "deny"}]})
            self.assertEqual(box["network"]["allowedDomains"], [])
            self.assertIn("sandbox blocked", argv[argv.index("--append-system-prompt") + 1])

    def test_a_sandboxed_builder_on_a_satellite_may_reach_the_hub(self):
        """sd:15156: its `sd task show` and `sd task note` are network calls there."""
        self.settings_file({"builder_sandbox": "on"})
        hub = self.root / ".config" / "sd" / "hub.json"
        hub.parent.mkdir(parents=True)
        hub.write_text(json.dumps({"hub": "hub.example.test", "address": "100.64.0.1"}), encoding="utf-8")
        argv = build_run_dispatch.sandbox_argv(self.env)
        box = json.loads(argv[argv.index("--settings") + 1])["sandbox"]
        self.assertEqual(box["network"]["allowedDomains"], ["hub.example.test", "100.64.0.1"])
        self.assertEqual(box["credentials"]["files"], [], "no secrets file is named, so none is guessed")

    def test_a_setting_that_does_not_read_starts_no_builder(self):
        """sd:15156: an unread setting is not `off`: a builder the operator sandboxed would run without it."""
        self.settings_file({"builder_sandbox": "yes"})
        self.press()
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertIn("the builder sandbox setting: invalid sd.builder_sandbox policy",
                      build.run(self.db, self.bundle["id"])["detail"])
        self.assertEqual(self.calls("claude"), [])
        self.settings_file("{not json")
        with self.assertRaisesRegex(build_run_dispatch.SandboxUnread, "is not valid JSON"):
            build_run_dispatch.sandbox_argv(self.env)

    def test_a_sandbox_that_cannot_start_blocks_the_run_with_its_reason(self):
        """sd:15156: Claude Code exits before its first line, which read as `wrote no stream line` alone."""
        self.settings_file({"builder_sandbox": "on"})
        self.press()
        self.plan(claude=["no_sandbox"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        detail = build.run(self.db, self.bundle["id"])["detail"]
        self.assertIn("sandbox required but unavailable: a fixture reason", detail)
        self.assertIn("sd config set sd.builder_sandbox off", detail)

    def test_the_supervisor_env_drops_a_hooks_git_location(self):
        """pack sd:9709 round 26: the supervisor's git calls and the builder start from this env; a hook's
        `GIT_DIR` or `GIT_WORK_TREE` would point them at the hook's repository, not the run's worktree."""
        self.press(1)
        self.env.update({"GIT_DIR": "/decoy/.git", "GIT_WORK_TREE": "/decoy", "GIT_INDEX_FILE": "/decoy/index",
                         "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "url.file:///decoy.git.insteadOf",
                         "GIT_CONFIG_VALUE_0": "origin", "GIT_CONFIG_KEY_1": "maintenance.auto",
                         "GIT_CONFIG_VALUE_1": "false"})
        env = self.supervisor().env
        # Only the suite's maintenance keys ride on, renumbered; a one-off `insteadOf` does not (pack sd:9863).
        self.assertEqual({key for key in env if key in paths.GIT_LOCAL} - {"GIT_CONFIG_COUNT"}, set())
        self.assertEqual((env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]),
                         ("1", "maintenance.auto", "false"))
        self.assertIsNone(env.get("GIT_CONFIG_KEY_1"))
        for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            self.assertEqual(env[key], self.env[key], "config isolation stays")

    def test_a_press_runs_to_the_lane(self):
        """Two items, one run, one branch, one lane entry; the members end done and the items stay in progress."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended, {"run": self.bundle["id"], "outcome": None, "step": "enqueued"})
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["step"], row["session_id"], row["outcome"]), ("enqueued", "session-fixture", None))
        self.assertEqual([m["status"] for m in row["members"]], ["done", "done"])
        self.assertEqual(self.statuses(), ["in_progress", "in_progress"])
        enqueue = [call["argv"] for call in self.calls("sd-ship") if "enqueue" in call["argv"]]
        self.assertEqual(len(enqueue), 1)
        self.assertEqual([enqueue[0][n + 1] for n, arg in enumerate(enqueue[0]) if arg == "--item"],
                         [str(item) for item in self.items])
        self.assertEqual(json.loads(row["final"])["result"], "built (pass)")
        cost = self.db.execute("SELECT * FROM cost WHERE build = ?", (row["build"],)).fetchone()
        self.assertEqual((cost["source"], cost["usd"], cost["tokens_in"], cost["tokens_out"]), ("run", 0.42, 10, 20))
        self.assertEqual((cost["provider"], cost["bill"]), (None, None), "no registry: attribution stays unknown")
        # sd:12593: the row names the models the run reported; a mixed run names both, not the costliest.
        self.assertEqual(cost["model"], "claude-fixture + claude-small")
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND body LIKE '%report%'", (self.items[0],))
        self.assertIn("built (pass)", note.fetchone()["body"])
        self.assertEqual(self.remote_branches(), "main", "the fake lane pushed nothing; the supervisor neither")
        self.assertIsNone(self.latest()["cancel_requested"])

    def test_the_reported_model_is_the_one_the_run_used_or_none(self):
        """sd:12593: a model the run did not report is None, never guessed from the one it was asked for. A run
        that used several names them all, sorted, never only the costliest (review of sd:12593)."""
        reported = build_run.reported_model
        self.assertEqual(reported({"modelUsage": {"b": {"costUSD": 1}, "a": {"costUSD": 1}}}), "a + b")
        self.assertEqual(reported({"modelUsage": {"b": {}, "a<b>": {}}}), None, "one name unread: not the rest")
        self.assertIsNone(reported({"modelUsage": {f"m{n}": {} for n in range(build_run.MODELS_MAX + 1)}}))
        self.assertEqual(reported({"modelUsage": {"only": {}}}), "only")
        final: dict
        for final in ({}, {"modelUsage": None}, {"modelUsage": []}, {"modelUsage": {}}, {"modelUsage": {"": {}}},
                      {"modelUsage": {"x" * 201: {}}}, {"modelUsage": {"a\nb": {}}}, {"modelUsage": {"a<b>": {}}}):
            with self.subTest(final=final):
                self.assertIsNone(reported(final))
        self.assertEqual(reported({"modelUsage": {"m": {"costUSD": float("nan")}}}), "m")

    def test_a_builder_cost_row_names_its_provider_and_bill(self):
        """sd:10400: the builder is `claude -p`, so its row names the claude entry and the bill the registry gives it."""
        shutil.copy(Path(__file__).resolve().parents[2] / "providers.yaml", self.database.parent / "providers.yaml")
        self.press(1)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        cost = self.db.execute("SELECT provider, bill FROM cost WHERE pass = ?", (self.bundle["id"],)).fetchone()
        self.assertEqual((cost["provider"], cost["bill"]), ("claude", "anthropic"))

    #: Registry files `registry.parse` does not refuse by name: bytes that are not UTF-8 (`UnicodeDecodeError`)
    #: and a shape it reads as a key (`TypeError`).
    UNREADABLE = {"not UTF-8": b"\xff\xfe", "a list for a bill name": (
        b'bills:\n  a: { cost: subscription }\nproviders:\n  claude: { start: "claude -p", vendor: a, bill: [x],'
        b' roles: [author] }\nroles:\n  author: [claude]\n')}

    def test_an_unreadable_registry_leaves_the_cost_row_unattributed(self):
        """Class pass: attribution is optional, so no registry file may end a passing run before its result."""
        self.press(1)
        for name, body in self.UNREADABLE.items():
            with self.subTest(name):
                (self.database.parent / "providers.yaml").write_bytes(body)
                self.assertEqual(build_run.claude_entry(self.db), (None, None))
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run(), {"run": self.bundle["id"], "outcome": None, "step": "enqueued"})
        cost = self.db.execute("SELECT provider, bill, usd FROM cost WHERE pass = ?", (self.bundle["id"],)).fetchone()
        self.assertEqual(tuple(cost), (None, None, 0.42))

    def test_a_row_gone_before_the_write_leaves_the_cost_row_unattributed(self):
        """Class pass: a `provider` or `bill` row removed after the lookup read it is no refused cost row."""
        self.press(1)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        with mock.patch.object(build_run, "claude_entry", return_value=("claude", "anthropic")):
            ended = self.supervisor().run()
        self.assertEqual(ended, {"run": self.bundle["id"], "outcome": None, "step": "enqueued"})
        cost = self.db.execute("SELECT provider, bill, usd FROM cost WHERE pass = ?", (self.bundle["id"],)).fetchall()
        self.assertEqual([tuple(row) for row in cost], [(None, None, 0.42)])

    def test_a_declaration_read_refused_is_unread_runtime_data(self):
        """Fix-up of sd:10400's cherry-pick: it dropped the `SdDbError` import `runtime_data` catches, so a
        refused declaration read raised `NameError` instead of reading as unknown (None)."""
        self.press(1)
        with mock.patch.object(build_run.repos, "declarations", side_effect=SdDbError("refused")):
            self.assertIsNone(self.supervisor().runtime_data())

    def test_a_declared_base_is_where_the_build_starts_and_opens_its_pull_request(self):
        """sd:12894: the row's `policy.base` is the build's base, not `origin/HEAD`; with none, origin/HEAD."""
        self.press(1)
        self.assertEqual(self.supervisor().base(), "origin/main")
        repos.set_declaration(self.db, self.repo, "policy", {"base": "nightly"})
        self.assertEqual(self.supervisor().base(), "origin/nightly")

    def test_a_skipped_member_is_not_delivered(self):
        """Review round 2: only the members a branch commit's `Closes:` trailer cites are enqueued and done; the
        other, skipped with no question, ends and returns to ready, not blocked (sd:8960, sd:11248)."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["skip"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        enqueue = next(call["argv"] for call in self.calls("sd-ship") if "enqueue" in call["argv"])
        self.assertEqual([enqueue[n + 1] for n, arg in enumerate(enqueue) if arg == "--item"], [str(self.items[0])])
        self.assertEqual(self.statuses(), ["in_progress", "ready"])
        # The skip took it out of the bundle, so the open run lists it no more (lead review round 2 of sd:11248).
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]], ["done"])
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND body LIKE '%Closes: sd:%'", (self.items[1],))
        self.assertIsNotNone(note.fetchone(), "the skipped item says why it stays open")

    def test_a_blocked_run_keeps_a_member_its_body_cites_as_a_review_fix(self):
        """Lead review round 2 of sd:11248: the skip check read the branch with an empty body, so a member cited
        only by a `Lane review fix, pack sd:N` line in the body, which enqueue reads as delivered, went back to
        ready while the branch still delivers it. It reads the body file as enqueue does: both stay blocked."""
        self.press(2)
        self.write_pr(title="", body=f"## Summary\n\nx\n\nLane review fix, pack sd:{self.items[1]}: y\n\n"
                                     f"## Test plan\n\nz\n")
        self.plan(claude=["skip"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual(self.statuses(), ["blocked", "blocked"])

    def test_a_blocked_run_returns_the_member_it_skipped_to_ready_without_the_blocker(self):
        """sd:11248: a two-item run that commits one and then blocks (here on its title) blocks that one; the other,
        no commit's `Closes:` trailer citing it, returns to ready with a skip note and no `Build blocked` followup."""
        self.press(2)
        self.write_pr(title="")
        self.plan(claude=["skip"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertEqual(self.statuses(), ["blocked", "ready"])
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]], ["blocked"])
        followups = [row["body"] for row in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'action'", (self.items[1],))]
        self.assertEqual(followups, [])
        moved = self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'status_change' ORDER BY id DESC",
                                (self.items[1],)).fetchone()["body"]
        self.assertIn(f"skipped by run {self.bundle['id']}", moved)
        self.assertNotIn("title", moved, "the run's blocker is not the skipped item's")
        self.assertNotEqual(item_state(self.db, self.items[1])["item"]["status"], "parked")

    def test_a_run_that_ends_with_a_question_keeps_the_member_it_skipped_blocked(self):
        """sd:13852 lane review: the builder committed the lead alone and was denied a second time, so the run ended
        with its question on the lead. The uncited member went back to ready, for auto-pickup to build before the
        operator answered."""
        self.press(2)
        self.write_pr()
        sup = self.supervisor()
        self.assertEqual(sup.worktree(), "building")
        work = Path(self.bundle["work_path"])
        (work / "lead.txt").write_text("lead\n", encoding="utf-8")
        support.git(work, "add", "lead.txt")
        support.git(work, "commit", "-q", "-m", f"fix: lead\n\nCloses: sd:{self.items[0]}")
        self.assertEqual(sup.skipped(), [self.items[1]], "the fixture: the run reads the member as skipped")
        verdict = {"tools": ["Bash"], "calls": "Bash `x`", "why": "permission denied"}
        ended = sup.finish("blocked", verdict["why"], question=sup.denial_question(verdict))
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(self.statuses(), ["blocked", "blocked"])

    def test_a_blocked_run_with_no_trailer_at_all_blocks_every_member(self):
        """sd:11248: a run that delivered nothing skipped nothing: each member keeps the run's block."""
        self.press(2)
        self.write_pr(title="")
        self.plan(claude=["none"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual(self.statuses(), ["blocked", "blocked"])

    def test_a_blocked_run_with_an_uncited_commit_keeps_every_member_blocked(self):
        """Review of sd:11248: a commit no `Closes:` trailer marks may be the skipped member's unfinished work, and
        Retry rebuilds only the members still blocked; the run cannot tell, so every member keeps the block."""
        self.press(2)
        self.write_pr(title="")
        self.plan(claude=["skip-partial"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual(self.statuses(), ["blocked", "blocked"])

    def test_a_worktree_on_another_branch_skips_no_member(self):
        """Lead review of sd:11244: the kept worktree sits on a topic branch whose commit cites only the lead,
        while the build branch may hold the other member's work; the guard's block reads no skip from the wrong
        checkout, so every member keeps the block."""
        self.press(2)
        self.write_pr()
        sup = self.supervisor()
        self.assertEqual(sup.worktree(), "building")
        work = Path(self.bundle["work_path"])
        support.git(work, "checkout", "-q", "-b", "other-topic")
        (work / "lead.txt").write_text("lead\n", encoding="utf-8")
        support.git(work, "add", "lead.txt")
        support.git(work, "commit", "-q", "-m", f"fix: lead\n\nCloses: sd:{self.items[0]}")
        ended = sup.guarded()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(self.statuses(), ["blocked", "blocked"])

    def test_a_blocked_run_whose_worktree_holds_uncommitted_edits_keeps_every_member_blocked(self):
        """Lead review of sd:11248: the lead is committed with its trailer and the other member's edits are left
        unstaged; the run blocks on the dirty worktree, and a member back at ready would leave Retry and strand
        those edits in the old worktree, so every member keeps the block."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["skip-dirty"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("dirty", build.run(self.db, self.bundle["id"])["detail"] or "")
        self.assertEqual(self.statuses(), ["blocked", "blocked"])

    def test_an_enqueued_run_with_an_uncited_commit_holds_its_skipped_member(self):
        """Review of sd:11248: a commit no `Closes:` trailer marks may hold the skipped member's unfinished work,
        and it waits in the lane; a member back at ready would be rebuilt beside it, so it stays blocked."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["skip-partial"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        self.assertEqual(self.statuses(), ["in_progress", "blocked"])
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]],
                         ["done", "blocked"])

    def test_a_member_with_an_open_question_is_not_enqueued(self):
        """sd:6571: an earlier run's commit cites the member, but this run's builder skipped it with a question."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        add_note(self.db, self.items[0], "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("open question", ended["blocked"])
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_only_the_member_with_an_open_question_stays_out(self):
        self.press(2)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        add_note(self.db, self.items[1], "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        enqueue = next(call["argv"] for call in self.calls("sd-ship") if "enqueue" in call["argv"])
        self.assertEqual([enqueue[n + 1] for n, arg in enumerate(enqueue) if arg == "--item"], [str(self.items[0])])
        self.assertEqual(self.statuses(), ["in_progress", "blocked"])
        # The lane adds each open item a branch commit's trailer cites to the closing set, unless a `Refs:`
        # line keeps it open: the questioned member's old trailer must not close it.
        work = Path(build.run(self.db, self.bundle["id"])["work_path"])
        head = enqueue[enqueue.index("--expected-head") + 1]
        body = Path(enqueue[enqueue.index("--body-file") + 1]).read_text(encoding="utf-8")
        self.db.execute("UPDATE item SET status = 'in_progress' WHERE id = ?", (self.items[1],))
        cited = LANE.cited_closes(self.db, self.items[0], body, LANE.branch_commits(work, "main", head, ()), (),
                                  branch=build.branch(self.bundle["build"]))
        self.assertEqual([row["item"] for row in cited], [])

    def test_the_lane_entry_is_found_by_any_delivered_member(self):
        """The entry's item is the first member delivered, so the lookups (resume, watch) read every member."""
        (self.plans / "lane.json").write_text(json.dumps([{"id": "e1", "item": 7, "status": "merged",
                                                           "enqueue_seq": 1}]))
        found = build_run.lane_entry(self.tools.ship, self.repo, [5, 7], env=self.env)
        self.assertEqual(found and found["id"], "e1")
        self.assertIsNone(build_run.lane_entry(self.tools.ship, self.repo, [5], env=self.env))

    def test_the_lane_entry_is_read_on_the_runs_branch_alone(self):
        """Review of build/sd-1808: a rebuild shares items, and can share a head, with the failed branch's entry;
        the newest entry of the items was taken whatever its branch. A row with no branch, an earlier version's
        import, still counts."""
        (self.plans / "lane.json").write_text(json.dumps([
            {"id": "e1", "item": 7, "status": "failed", "enqueue_seq": 1, "branch": "build/sd-2"},
            {"id": "e2", "item": 7, "status": "failed", "enqueue_seq": 2, "branch": "build/sd-1"}]))
        found = build_run.lane_entry(self.tools.ship, self.repo, [7], branch="build/sd-2", env=self.env)
        self.assertEqual(found and found["id"], "e1")
        self.assertIsNone(build_run.lane_entry(self.tools.ship, self.repo, [7], branch="build/sd-3", env=self.env))
        (self.plans / "lane.json").write_text(json.dumps([{"id": "e3", "item": 7, "status": "merged",
                                                           "enqueue_seq": 1}]))
        found = build_run.lane_entry(self.tools.ship, self.repo, [7], branch="build/sd-3", env=self.env)
        self.assertEqual(found and found["id"], "e3")

    def test_an_unread_delivery_writes_nothing(self):
        """`cited` None (the commits were not read) is unknown: no enqueue, no outcome; the reap retries."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertIsNone(ADAPTER.cited(self.repo, "origin/no-such-branch", "HEAD", ""))
        ended = self.supervisor(cited=lambda *_: None).run()
        self.assertEqual((ended["outcome"], self.latest()["outcome"]), (None, None))
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_a_builder_that_skips_every_item_with_a_question_waits_on_the_operator(self):
        """sd:9219, sd:16345: no commit, and every item has a question since the run started. The run ends done,
        naming the wait; each item is ready again, unparked, with its one question, and no build takes it."""
        self.press(2)
        self.plan(claude=["asked"], sd_review=["clean"])
        for item in self.items:
            add_note(self.db, item, "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        ended = self.supervisor().run()
        self.assertEqual((ended["outcome"], ended["blocked"]), ("done", None))
        run = build.run(self.db, self.bundle["id"])
        self.assertEqual(run["detail"], f"needs an answer: sd:{self.items[0]}, sd:{self.items[1]}")
        self.assertIsNotNone(run["released_at"])
        for item in self.items:
            kinds = [row["kind"] for row in self.db.execute("SELECT kind FROM note WHERE item = ?", (item,))]
            self.assertEqual((item_state(self.db, item)["item"]["status"], kinds.count("question"),
                              kinds.count("action")), ("ready", 1, 0))
            self.assertEqual(self.last_build(item)[0], "cancelled")
            with self.assertRaisesRegex(build.BuildRefused, "waits on question note"):
                build.queue(self.db, [item], who="operator")
        self.assertEqual(build.eligible(self.db), [])

    def last_build(self, item):
        return tuple(self.db.execute("SELECT status, result FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                     (item,)).fetchone())

    def test_a_builder_that_reports_no_change_needed_ends_the_item_done(self):
        """sd:16345: no commit, and the report says why each item needs none. The run ends done with the reason,
        and no item is blocked, parked or given a followup."""
        self.press(2)
        self.report("Read both.\n\n" + "\n".join(
            f"No change needed: sd:{item} - <b>main</b> holds it since café" for item in self.items))
        self.plan(claude=["report"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual((ended["outcome"], ended["blocked"]), ("done", None))
        run = build.run(self.db, self.bundle["id"])
        self.assertIsNotNone(run["released_at"])
        for item in self.items:
            self.assertIn(f"no change needed: sd:{item} - <b>main</b> holds it since café", run["detail"])
            self.assertEqual(item_state(self.db, item)["item"]["status"], "done")
            self.assertEqual(self.last_build(item), ("done", "no change needed: <b>main</b> holds it since café"))
            moved = [row["body"] for row in self.db.execute(
                "SELECT body FROM note WHERE item = ? AND kind = 'status_change' ORDER BY id", (item,))][-1]
            self.assertIn("in_progress -> done by build", moved)
            self.assertIn("no change needed: <b>main</b> holds it since café", moved)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM note WHERE kind = 'action'").fetchone()[0], 0)
        self.assertEqual(activity_reads.item_runs(self.db, self.items), [], "a run with no commit holds no slice")

    def test_a_run_with_one_item_unchanged_and_one_asked_ends_each_its_own_way(self):
        """sd:16345: a question outranks the report's line for the same item."""
        self.press(3)
        first, second, third = self.items
        self.report(f"No change needed: sd:{first} - done before\nNo change needed: sd:{third} - done before")
        for item in (second, third):
            add_note(self.db, item, "question", "Which?\nOption: Yes (Recommended)\nOption: No")
        self.plan(claude=["report"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual([item_state(self.db, item)["item"]["status"] for item in self.items],
                         ["done", "ready", "ready"])

    def test_a_report_that_does_not_close_every_item_still_blocks(self):
        """sd:16345: only a whole line that names an item of the bundle and gives a reason closes one."""
        self.press()
        one = self.items[0]
        self.report("\n".join(("No change needed", f"No change needed: sd:{one}", f"No change needed: sd:{one} - ",
                               f"I think No change needed: sd:{one} - x", f"No change needed: sd:{one}9 - x",
                               f"> No change needed: sd:{one} - x", f"No change needed: sd:{'9' * 5000} - x")))
        self.plan(claude=["report"], sd_review=["clean"])
        self.assertIn("left no commit", self.supervisor().run()["blocked"])
        self.assertEqual(item_state(self.db, one)["item"]["status"], "blocked")

    def test_a_cancel_asked_before_a_run_ends_empty_still_parks_its_item(self):
        """sd:16345: the operator's cancel is read in the write that ends the run, so it outranks the report."""
        self.press()
        self.db.execute("UPDATE runner_run SET cancel_requested = 'cancelled by operator' WHERE id = ?",
                        (self.bundle["id"],))
        self.db.commit()
        build.end(self.db, self.bundle["id"], "done", "no change needed", empty=[(self.items[0], "done before")])
        self.assertEqual(item_state(self.db, self.items[0])["item"]["status"], "parked")

    def test_an_empty_end_a_hub_fault_kept_is_written_by_the_next_start(self):
        """sd:16345: the kept end crosses an exec as JSON, its reasons with it."""
        self.press(2)
        kept = json.loads(json.dumps(("done", "ended empty", None, [(self.items[0], "done before")])))
        supervisor = self.supervisor()
        supervisor.ending = tuple(kept)
        self.assertEqual(supervisor.run()["outcome"], "done")
        self.assertEqual([item_state(self.db, item)["item"]["status"] for item in self.items], ["done", "ready"])

    def test_an_item_moved_by_hand_stays_where_it_was_put_when_its_run_ends_empty(self):
        self.press(2)
        writes.transition(self.db, self.items[0], "planning", who="operator", reason="moved")
        writes.transition(self.db, self.items[1], "planning", who="operator", reason="moved")
        build.end(self.db, self.bundle["id"], "done", "ended empty", empty=[(self.items[0], "done before")])
        self.assertEqual([item_state(self.db, item)["item"]["status"] for item in self.items],
                         ["planning", "planning"])

    def report(self, text):
        (self.plans / "report.txt").write_text(text)

    def test_a_resolved_question_is_not_open(self):
        """sd:9219 review round 2: a question closed with `sd note resolve` asks nothing, so a run with no
        commit left no commit: each item gets the followup."""
        self.press(2)
        self.plan(claude=["asked"], sd_review=["clean"])
        for item in self.items:
            resolve_note(self.db, add_note(self.db, item, "question", "Which?\nOption: Yes (Recommended)\nOption: No"))
        self.assertIn("left no commit", self.supervisor().run()["blocked"])
        counts = [self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND kind = 'action'",
                                  (item,)).fetchone()[0] for item in self.items]
        self.assertEqual(counts, [1, 1])

    def test_a_question_keeps_the_followup_and_park_of_a_block_it_did_not_cause(self):
        """sd:9219 review: every item asked, but the builder left its worktree dirty. The dirty worktree blocks
        the run, so each item still gets the followup, and the release parks it."""
        self.press(2)
        self.plan(claude=["asked-dirty"], sd_review=["clean"])
        for item in self.items:
            add_note(self.db, item, "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        self.assertIn("dirty", self.supervisor().run()["blocked"])
        counts = [self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND kind = 'action'",
                                  (item,)).fetchone()[0] for item in self.items]
        self.assertEqual(counts, [1, 1])
        build.reap(self.db, probe=GoneProbe(alive=False, group=False))
        parked = [item_state(self.db, item)["item"]["status"] == "parked" for item in self.items]
        self.assertEqual(parked, [True, True])

    def test_a_builder_that_skips_one_item_with_a_question_blocks_the_other(self):
        """sd:9219, the other side: no commit, one item asked. The run left no commit, a block the question did
        not cause, so each item gets the followup and the park."""
        self.press(2)
        self.plan(claude=["asked"], sd_review=["clean"])
        add_note(self.db, self.items[0], "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        self.assertIn("left no commit", self.supervisor().run()["blocked"])
        counts = [self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND kind = 'action'",
                                  (item,)).fetchone()[0] for item in self.items]
        self.assertEqual(counts, [1, 1])
        build.reap(self.db, probe=GoneProbe(alive=False, group=False))
        parked = [item_state(self.db, item)["item"]["status"] == "parked" for item in self.items]
        self.assertEqual(parked, [True, True])

    def test_a_branch_that_delivers_nothing_blocks(self):
        self.press()
        self.write_pr()
        self.plan(claude=["none"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("delivers no item", ended["blocked"])
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def enqueued_argv(self):
        """The one `lane enqueue` the run made: its items, and its claim flag."""
        [argv] = [call["argv"] for call in self.calls("sd-ship") if "enqueue" in call["argv"]]
        return ([int(argv[n + 1]) for n, arg in enumerate(argv) if arg == "--item"],
                [arg for arg in argv if arg in ("--deliver", "--associate-only")])

    def merged_by_the_lane(self):
        entries = json.loads((self.plans / "lane.json").read_text())
        (self.plans / "lane.json").write_text(json.dumps([{**row, "status": "merged"} for row in entries]))
        lane = lambda row, items: build_run.lane_entry(self.tools.ship, self.repo, items, env=self.env)  # noqa: E731
        return build_run.watch(self.db, lane=lane, probe=GoneProbe(alive=False, group=False))

    def test_a_branch_that_only_refers_lands_associate_only_and_leaves_its_item_ready(self):
        """sd:16349: a slice's commits say `Refs: sd:N` alone. The run ended blocked, and a person settled it. The
        item stays in_progress while the lane holds the branch, so no pickup builds beside it; the merge readies it."""
        self.press()
        self.write_pr()
        self.plan(claude=["refs"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run().get("step"), "enqueued")
        self.assertEqual(self.enqueued_argv(), ([self.items[0]], ["--associate-only"]))
        self.assertEqual(self.statuses(), ["in_progress"])
        self.assertEqual(self.merged_by_the_lane(), [{"run": self.bundle["id"], "step": "cleaning"}])
        self.assertEqual(self.statuses(), ["ready"])
        self.assertEqual(self.merged_by_the_lane(), [], "a second tick moves nothing")

    def test_an_associate_only_entry_names_one_item_and_every_slice_is_ready_after_it(self):
        """sd:16349: an associate-only claim takes one `--item`; each other member that is a slice rides it."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["refs"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run().get("step"), "enqueued")
        self.assertEqual(self.enqueued_argv(), ([self.items[0]], ["--associate-only"]))
        self.merged_by_the_lane()
        self.assertEqual(self.statuses(), ["ready", "ready"])

    def test_a_mixed_bundle_delivers_one_item_and_leaves_the_referred_one_ready(self):
        """sd:16349, run 5bc0bd0c: one item closed, one only cited by `Refs:`; the second ended blocked."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["mixed"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run().get("step"), "enqueued")
        self.assertEqual(self.enqueued_argv(), ([self.items[0]], ["--deliver"]))
        self.assertEqual(self.statuses(), ["in_progress", "in_progress"])
        argv = next(call["argv"] for call in self.calls("sd-ship") if "enqueue" in call["argv"])
        body = Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8")
        self.assertIn(f"\nRefs: sd:{self.items[1]}\n", body, "a Summary that names the slice still enqueues")
        self.merged_by_the_lane()
        self.assertEqual(self.statuses(), ["in_progress", "ready"], "the lane's merge closes the first itself")

    def test_a_blocked_mixed_run_keeps_the_referred_member(self):
        """sd:16349: its slice is on the branch, so a block holds it for Retry: at ready a pickup rebuilds it."""
        self.press(2)
        self.write_pr(title="")
        self.plan(claude=["mixed"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run().get("outcome"), "blocked")
        self.assertEqual(self.statuses(), ["blocked", "blocked"])

    def test_a_commit_that_cites_no_item_still_blocks_beside_a_slice(self):
        """sd:16349: the uncited commit may be the last item's unfinished work, so that item waits blocked."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["refs-partial"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run().get("step"), "enqueued")
        self.assertEqual(self.statuses(), ["in_progress", "blocked"])

    def test_a_reverted_slice_lands_nothing(self):
        """Review of sd:16349: the slice was undone by a `revert:` that names no sha, and what is left cites no item;
        the run enqueued that work under the slice's item."""
        self.press()
        self.write_pr()
        self.plan(claude=["refs-reverted"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked")
        self.assertIn("delivers no item", ended.get("blocked", ""))
        self.assertFalse([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]])

    def test_a_slice_whose_item_asked_a_question_waits_on_the_operator(self):
        """sd:16349: a `Refs:` line lands no slice of an item whose question is open, as a `Closes:` one does not."""
        self.press()
        self.write_pr()
        self.plan(claude=["refs"], sd_review=["clean"])
        add_note(self.db, self.items[0], "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked")
        self.assertIn("open question", ended.get("blocked", ""))

    def test_a_design_that_is_only_referred_to_is_no_slice(self):
        """sd:16349: a design ships whole, with `Closes:` and code; a `Refs:` line alone still blocks."""
        self.press()
        self.write_pr()
        self.plan(claude=["refs"], sd_review=["clean"])
        with mock.patch("sd_db.build_lane.aboard", side_effect=lambda _db, items: set(items)):
            ended = self.supervisor().run()
        self.assertIn("delivers no item", ended.get("blocked", ""))

    def test_a_slice_resumed_after_its_enqueue_enqueues_once(self):
        """sd:16349: the supervisor died after the lane took the entry; the next run reads it, and sends no second."""
        self.press()
        self.write_pr()
        self.plan(claude=["refs"], sd_review=["clean"])
        with mock.patch.object(build, "enqueued", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.supervisor().run()
        self.assertEqual(self.supervisor().enqueuing(), "enqueued")
        self.assertEqual(self.enqueued_argv(), ([self.items[0]], ["--associate-only"]))

    def test_a_group_of_zombies_reads_gone(self):
        """sd:6406: under load a git grandchild's zombie waits for launchd to reap it, and macOS answers
        EPERM to `killpg` on a group that holds only zombies; that group runs nothing, so it is gone."""
        self.press()
        leader = subprocess.Popen([sys.executable, "-c", "import os\nif os.fork() == 0: os._exit(0)\nos._exit(0)"],
                                  start_new_session=True)
        self.addCleanup(leader.wait)
        # Every member, not only the leader: under gate load the forked child still ran when the leader was
        # already a zombie, so the group read alive (2026-10-30 04:07 local time).
        def states():
            rows = subprocess.run(["ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True).stdout.split("\n")
            return [row.split()[1] for row in rows if row.split() and row.split()[0] == str(leader.pid)]

        deadline = time.monotonic() + 30
        while not states() or any(state[:1] != "Z" for state in states()):
            self.assertLess(time.monotonic(), deadline, f"the group never became zombies: {states()}")
            time.sleep(0.05)
        self.assertIs(build.Probe.group(leader.pid), False)
        self.assertTrue(self.supervisor().end_group(leader.pid))

    def test_a_leader_that_dies_between_the_poll_and_the_read_is_reaped(self):
        """Gate at e97e9f626: a leader dead after the poll read gone as a zombie, and stayed unreaped."""
        self.press()
        leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(end, leader)

        class DiesAtTheRead(build.Probe):
            @staticmethod
            def group(pgid):
                os.kill(pgid, signal.SIGKILL)
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pgid)], capture_output=True, text=True)
                    if state.stdout.strip().startswith("Z"):
                        return False
                    time.sleep(0.02)
                raise AssertionError("the leader never became a zombie")

        self.assertTrue(self.supervisor(probe=DiesAtTheRead).end_group(leader.pid, leader))
        self.assertIsNotNone(leader.returncode, "the supervisor reaps the leader it read as gone")
        self.assertTrue(group_gone(leader.pid))

    def test_a_group_whose_leader_dies_between_two_reads_stays_ours(self):
        """Gate flake at 257aeff94: the check's leader exited after `alive` and was reaped before `started`, so
        `ours` dropped its group, and the `sleep` it left ran on beside the retry. A leader gone at a second read
        frees no number while the group has a member: the group stays ours."""
        self.press()

        class ReapedAtTheStart(build.Probe):
            lives = [True, False]

            @staticmethod
            def group(pgid):
                return True

            @classmethod
            def alive(cls, pid):
                return cls.lives.pop(0)

            @staticmethod
            def started(pid):
                return None

        self.assertTrue(self.supervisor(probe=ReapedAtTheStart).ours(4242, "Thu Nov 19 13:16:42 2026"))

    def test_an_unread_ps_does_not_fail_an_end_once_the_group_is_gone(self):
        """Review of b34af431e: an unread `ps` set a flag no later read cleared, so a run whose group read
        ESRCH ended a survivor, managed builds too. Its known groups' ESRCH is True, as `kill_group` reads it."""
        self.press()
        leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(end, leader)
        with patch_family(build, "descendant_groups", return_value=None):
            self.assertTrue(self.supervisor().end_group(leader.pid, leader))
        self.assertIsNotNone(leader.poll(), "the group was signalled and is gone")

    def questions(self):
        return [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'question'",
                                                       (self.items[0],))]

    def test_judge_last_line_not_exit(self):
        """Failure table, Judge: exit 0 (here 3) with a permission denial is a denial; the exit code is no verdict.

        pack sd:6723: the first denial requeues the run once at its step, with no question, and the retry's
        brief carries the denied call; the second blocks with the question."""
        self.press()
        self.plan(claude=["deny"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "denied")
        self.assertEqual((self.statuses(), self.questions()), (["in_progress"], []))
        self.assertEqual(self.calls("sd-review"), [], "no review after a denial")
        retry = build.run(self.db, ended["retry"])
        self.assertEqual((retry["step"], retry["session_id"], retry["run"]), ("building", "session-fixture", 2))
        self.plan(claude=["deny"])
        again = self.supervisor(retry["id"]).run()
        prompt = self.calls("claude")[-1]["argv"]
        prompt = prompt[prompt.index("-p") + 1]
        self.assertIn("permission denied: Bash `git push`", prompt)
        self.assertIn("never amend", prompt)
        self.assertEqual(again["outcome"], "blocked")
        self.assertEqual(self.statuses(), ["blocked"])
        self.assertEqual(len(self.questions()), 1)
        self.assertIn("denied Bash", self.questions()[0])
        # pack sd:6708: the same denial after a requeue needs the brief changed.
        _, options = writes.parse(self.questions()[0])
        self.assertEqual(writes.recommended(self.questions()[0], options),
                         options.index("Change the brief, then requeue (Recommended)"))

    def test_the_brief_keeps_the_builder_in_its_worktree(self):
        """pack sd:6723: the brief holds the three lines, and the builder may commit with -m or -F."""
        self.press()
        self.plan(claude=["pass"])
        self.supervisor().run()
        argv = self.calls("claude")[0]["argv"]
        prompt = argv[argv.index("-p") + 1]
        self.assertIn("Write no file outside the worktree", prompt)
        self.assertIn("never amend", prompt)
        self.assertIn("Bash(git commit -F:*)", argv[argv.index("--allowedTools"):argv.index("--permission-mode")])

    def test_the_brief_runs_the_body_lint_before_the_report(self):
        """sd:11664: four research builds parked at enqueue: their bodies cited a pin as `<org>/<repo> @ <sha>`,
        which the body lint's privacy patterns refuse. The brief names a pin by its role and has the builder run
        the supervisor's own lint line on its body before the report, so a hit is fixed in the build."""
        self.press()
        self.plan(claude=["pass"])
        supervisor = self.supervisor()
        supervisor.run()
        argv = self.calls("claude")[0]["argv"]
        prompt = argv[argv.index("-p") + 1]
        self.assertIn("by its role", prompt)
        self.assertIn(shlex.join([*supervisor.tools.lint, "--pr-body", str(supervisor.body)]), prompt)
        # sd:12839: the line carries the title, so the builder runs enqueue's own check before it reports.
        self.assertIn(shlex.join([*supervisor.tools.lint, "--pr-body", str(supervisor.body),
                                  "--pr-title", str(supervisor.title)]), prompt)

    def test_a_builders_child_runs_its_tests_on_capped_threads(self):
        """sd:10393: a builder's cargo, pytest and Unity runs took every core; its child now starts with the cap,
        and a lower count the dispatcher's own environment set wins, as it does for a gate holder."""
        gate = build_run._gate_slots()
        for name in (*gate.CPU_VARIABLES, *build_run.THREAD_VARIABLES, "CI", "GITHUB_ACTIONS"):
            self.env.pop(name, None)  # a gate holder runs this test with its own caps set: none may reach it
        self.env.update(SD_GATE_SLOTS="1", TEST_WORKERS="1", XDG_CONFIG_HOME=str(self.root / "no-config"))
        self.press()
        self.plan(claude=["pass"])
        supervisor = self.supervisor()
        with mock.patch("os.getloadavg", return_value=(0.0, 0.0, 0.0)), mock.patch("os.cpu_count", return_value=16):
            supervisor.run()
        call = self.calls("claude")[0]
        self.assertEqual((call["jobs"], call["xdist"]), ("16", "16"), "one slot: a gate's share is every core")
        self.assertEqual(supervisor.env["TEST_WORKERS"], "1", "the lower count set wins")
        prompt = call["argv"][call["argv"].index("-p") + 1]
        self.assertIn("$CARGO_BUILD_JOBS", prompt)
        with mock.patch("os.getloadavg", return_value=(30.0, 13.0, 9.0)), mock.patch("os.cpu_count", return_value=16):
            self.assertEqual(supervisor.threads()["CARGO_BUILD_JOBS"], "3", "the load leaves 3 cores idle")
        with mock.patch("os.getloadavg", side_effect=OSError), mock.patch("os.cpu_count", return_value=16):
            self.assertEqual(supervisor.threads()["NEXTEST_TEST_THREADS"], "16", "an unread load caps at the share")

    def test_the_builders_cap_does_not_reach_the_gate_the_supervisor_runs(self):
        """sd:11403: under load the builder's child got TEST_WORKERS=1, and the supervisor's own gate ran with it,
        so `run-tests.py` split tests.test_sd_ship into one part, which a load cut at exit 143."""
        gate = build_run._gate_slots()
        for name in (*gate.CPU_VARIABLES, *build_run.THREAD_VARIABLES, "CI", "GITHUB_ACTIONS"):
            self.env.pop(name, None)
        self.env.update(SD_GATE_SLOTS="4", XDG_CONFIG_HOME=str(self.root / "no-config"))
        tools = self.root / "tools"
        (tools / "gate.py").write_text(FAKE, encoding="utf-8")
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(tools / "gate.py")],
                                         check=[sys.executable, "-c", "exit(0)"])
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["gate_failed", "clean"])
        supervisor = self.supervisor(checks=lambda work: [[sys.executable, "-c", "exit(0)"]])
        with mock.patch("os.getloadavg", return_value=(15.0, 15.0, 15.0)), mock.patch("os.cpu_count", return_value=16):
            supervisor.run()
        self.assertEqual(self.calls("claude")[0]["workers"], "1", "the builder's child runs on the idle core")
        gates = self.calls("gate")
        self.assertTrue(gates, "the pass ran no gate")
        self.assertEqual({(call["workers"], call["jobs"]) for call in gates}, {(None, None)},
                         "the gate sizes its own workers")
        self.assertIsNone(supervisor.env.get("TEST_WORKERS"))

    def test_the_thread_cap_takes_the_lower_of_the_gate_share_and_the_idle_cores(self):
        """sd:10393: at most a gate holder's share of the cores, at most the cores the load leaves idle, at least 1."""
        for slots, load, cap in (("4", 2.0, 4), ("4", 14.0, 2), ("4", 104.0, 1), ("4", None, 4),
                                 ("4", math.nan, 4), ("4", math.inf, 4), ("0", 2.0, 14), ("bad", 0.0, 16),
                                 ("20", 0.0, 1)):
            with self.subTest(slots=slots, load=load):
                env = {"SD_GATE_SLOTS": slots, "XDG_CONFIG_HOME": str(self.root / "no-config")}
                self.assertEqual(build_run.thread_cap(env, load=load, cores=16), cap)

    def test_the_thread_cap_reads_the_machine_setting_from_the_environment_it_is_given(self):
        """Review of build/sd-1808: the cap's inputs come from the environment handed in, never the host's: the
        variable first, then CI, then `sd.gate_slots` in that environment's config."""
        home = self.root / "config"
        (home / "sd-ai-command-pack").mkdir(parents=True)
        (home / "sd-ai-command-pack" / "config.json").write_text(
            json.dumps({"config": {"sd": {"gate_slots": "8"}}}), encoding="utf-8")
        env = {"XDG_CONFIG_HOME": str(home)}
        self.assertEqual(build_run.thread_cap(env, load=0.0, cores=16), 2)
        self.assertEqual(build_run.thread_cap({**env, "SD_GATE_SLOTS": "4"}, load=0.0, cores=16), 4)
        self.assertEqual(build_run.thread_cap({**env, "CI": "1"}, load=0.0, cores=16), 16, "CI caps no gate")

    def test_a_success_line_passes_whatever_the_exit_code(self):
        self.press()
        self.write_pr()
        self.plan(claude=["exit3"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")

    def test_a_denial_the_builder_got_past_with_its_work_finished_passes(self):
        """sd:9054: a denied read-only call, then the work finished, is no loss: the run goes on, and the
        report names the denied call. A denial that left the work unfinished still loses (pack sd:6723)."""
        self.press()
        self.write_pr()
        self.plan(claude=["deny-read"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual((ended.get("outcome"), ended.get("step")), (None, "enqueued"))
        report = self.db.execute("SELECT body FROM note WHERE item = ? AND body LIKE 'Build run % report:%'",
                                 (self.items[0],)).fetchone()["body"]
        self.assertIn("Denied on the way: Bash `rtk git show HEAD`", report)

    def test_a_denied_fix_round_that_committed_nothing_is_a_denial(self):
        """sd:9054 review: on a fix round the branch is ahead already; a denial passes only when the child
        itself committed, so one that stopped the fix is a denial, not another review round."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "deny"], sd_review=["blocking", "clean"])
        ended = self.supervisor().run()
        self.assertEqual((ended.get("outcome"), len(self.calls("sd-review"))), ("denied", 1))

    def test_a_fix_round_past_an_unread_command_is_no_denial(self):
        """sd:15482: a fix round with nothing to commit lost its run to one command the guard could not read."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "unread"], sd_review=["blocking", "clean"])
        ended = self.supervisor().run()
        self.assertNotEqual(ended.get("outcome"), "denied")
        self.assertTrue(self.db.execute("SELECT 1 FROM note WHERE item = ? AND body LIKE 'Build run % report:%' "
                                        "AND body LIKE '%Denied on the way: Bash `f() { :; }`%'",
                                        (self.items[0],)).fetchone())

    def test_a_line_of_another_session_blocks(self):
        self.press()
        self.plan(claude=["other"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertIn("session-of-another-run", self.latest()["detail"])

    def test_max_turns_retries_once(self):
        """Failure table, Judge: `error_max_turns` is a loss at building: a fresh row there, the session kept."""
        self.press()
        self.plan(claude=["max_turns"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "error_max_turns")
        retry = build.run(self.db, ended["retry"])
        self.assertEqual((retry["step"], retry["session_id"], retry["run"]), ("building", "session-fixture", 2))
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor(retry["id"]).run()["step"], "enqueued")
        resumed = [call["argv"] for call in self.calls("claude")][-1]
        self.assertEqual(resumed[resumed.index("--resume") + 1], "session-fixture")

    def test_a_usage_limit_requeues_the_bundle_and_holds_this_host(self):
        """Pack sd:9907: a run that hit the account's usage limit blocked and parked its items, and each new
        claim on that host died in one turn. It requeues the whole bundle, with no block, park or followup,
        and this host claims nothing until the limit's `resetsAt`."""
        self.press(2)
        self.plan(claude=["rate_limited"])
        ended = self.supervisor().run()
        self.assertEqual((ended["outcome"], ended["retry"]), ("rate_limited", None))
        self.assertEqual(self.statuses(), ["ready", "ready"])
        rows = self.db.execute("SELECT status FROM build WHERE id IN (?, ?) ORDER BY id",
                               (self.bundle["build"], self.bundle["members"][1]["id"])).fetchall()
        self.assertEqual([row["status"] for row in rows], ["queued", "queued"])
        self.assertEqual([item_state(self.db, item)["item"]["status"] == "parked" for item in self.items], [False, False])
        kinds = {row["kind"] for row in self.db.execute(
            f"SELECT kind FROM note WHERE item IN ({', '.join('?' for _ in self.items)})", self.items)}
        self.assertNotIn("action", kinds)
        self.assertIsNotNone(build.run(self.db, self.bundle["id"])["released_at"])
        reset = datetime.fromtimestamp(int((self.plans / "reset.txt").read_text()), UTC)
        until = reset.isoformat(timespec="seconds")
        self.assertEqual(writes.read_settings(self.db, ["build.rate_hold.hub"]), {"build.rate_hold.hub": until})
        self.assertIsNone(build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                      root=self.root / "worktrees"), "this host claims nothing before the reset")
        later = (reset + timedelta(seconds=1)).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.assertEqual((again["build"], again["work_path"], again["run"]),
                         (self.bundle["build"], self.bundle["work_path"], 2), "the same bundle, in its worktree")

    def test_a_usage_limit_claim_resumes_the_step_session_and_round(self):
        """Advisory of PR #1960 (sd:9973): the claim after a usage limit opened at `claimed` with no session and
        round 0, so a bundle limited in its third fix round rebuilt from scratch with a fresh round budget. It
        resumes its session and round, and a fix its own step (review of build/sd-1557), not `RESUME`'s."""
        self.press()
        ident = self.bundle["id"]
        reset = int(datetime.now(UTC).timestamp()) + 60
        self.assertTrue(build.write(self.db, ident, step="fixing", session_id="session-limited", review_round=2,
                                    final=json.dumps({"rate_limit_info": {"resetsAt": reset}})))
        build.end(self.db, ident, build.RATE_LIMITED, "rate limited")
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        row = build.run(self.db, again["id"])
        self.assertEqual((row["step"], row["session_id"], row["review_round"]), ("fixing", "session-limited", 2))

    def test_a_usage_limit_claim_keeps_the_question_cutoff(self):
        """Lane review of build/sd-1557: the reclaim's new run moved the time open questions are read from, so a
        member skipped with a question asked before the limit returned to planning, its question unseen."""
        self.press(2)
        ident = self.bundle["id"]
        member = self.items[1]
        reset = int(datetime.now(UTC).timestamp()) + 60
        self.assertTrue(build.write(self.db, ident, step="fixing", session_id="session-limited", review_round=1,
                                    final=json.dumps({"rate_limit_info": {"resetsAt": reset}})))
        add_note(self.db, member, "question", "skipped: which parser?\nOption: a (Recommended)\nOption: b")
        self.db.execute("UPDATE note SET timestamp = ? WHERE item = ? AND kind = 'question'",
                        (build.run(self.db, ident)["created_at"], member))
        self.db.commit()
        build.end(self.db, ident, build.RATE_LIMITED, "rate limited")
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.assertTrue(build.enqueued(self.db, again["id"], [self.items[0]]))
        status = self.db.execute("SELECT status FROM build WHERE item = ? AND id <> ? ORDER BY id DESC",
                                 (member, self.bundle["build"])).fetchone()["status"]
        self.assertEqual(status, "blocked", "the question asked before the limit still holds the member")

    def test_a_usage_limit_claim_refuses_a_bundle_whose_lane_moved_off_its_host(self):
        """Review of build/sd-1557: the claim after a usage limit resumed the old session on whichever host now
        runs the lane, though the worktree and session stay where the run ran: it refuses, naming that host."""
        self.press(2)
        ident = self.bundle["id"]
        reset = int(datetime.now(UTC).timestamp()) + 60
        self.assertTrue(build.write(self.db, ident, step="fixing", session_id="session-limited", review_round=1,
                                    final=json.dumps({"rate_limit_info": {"resetsAt": reset}})))
        build.end(self.db, ident, build.RATE_LIMITED, "rate limited")
        # It ran on the satellite `work`; the lane moved to the hub during the hold.
        self.db.execute("UPDATE runner_run SET owner = 'fixture@work' WHERE id = ?", (ident,))
        self.db.commit()
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            self.assertIsNone(build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                          root=self.root / "worktrees"))
        rows = self.db.execute("SELECT status, result FROM build WHERE id = ? OR parent = ? ORDER BY id",
                               (self.bundle["build"], self.bundle["build"])).fetchall()
        self.assertEqual([row["status"] for row in rows], ["blocked", "blocked"])
        self.assertIn(f"build run {ident} hit the usage limit on work", rows[0]["result"])
        self.assertIn("move its lane back to work", rows[0]["result"])

    def test_a_usage_limit_resume_checks_the_worktree_branch_first(self):
        """Review of build/sd-1654 (build.py:1934): the claim after a usage limit resumes at its step, past the
        `worktree` step and its branch check. A worktree moved to another branch while the bundle waited had
        the builder resume there. The resumed run checks the branch first and blocks, as a fresh claim does."""
        self.press()
        self.write_pr()
        ident = self.bundle["id"]
        self.assertEqual(self.supervisor().worktree(), "building")
        reset = int(datetime.now(UTC).timestamp()) + 60
        self.assertTrue(build.write(self.db, ident, step="building", session_id="session-limited",
                                    final=json.dumps({"rate_limit_info": {"resetsAt": reset}})))
        build.end(self.db, ident, build.RATE_LIMITED, "rate limited")
        support.git(Path(self.bundle["work_path"]), "checkout", "-q", "-b", "elsewhere")
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.assertEqual(build.run(self.db, again["id"])["step"], "building")
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(again["id"]).run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("is on elsewhere, not build/sd-", ended["blocked"])
        self.assertEqual(self.calls("claude"), [], "no builder ran on the wrong branch")

    def test_a_fault_inside_the_usage_limit_end_writes_nothing_and_the_next_end_finishes(self):
        """Pack sd:9907, failure table row 2: the outcome, the release, the requeue and the hold are one
        transaction. A fault at its last write leaves the run open and its bundle running, as the
        resumed supervisor finds it; its end then settles all of it."""
        self.press(2)
        ident = self.bundle["id"]
        reset = int(datetime.now(UTC).timestamp()) + 7200
        self.assertTrue(build.write(self.db, ident, step="building", final=json.dumps(
            {"type": "result", "is_error": True, "api_error_status": 429, "rate_limit_info": {"resetsAt": reset}})))
        with patch_family(build, "set_setting", side_effect=sqlite3.OperationalError("disk I/O error")), \
                self.assertRaises(sqlite3.OperationalError):
            build.end(self.db, ident, build.RATE_LIMITED, "rate limited")
        row = build.run(self.db, ident)
        self.assertEqual((row["outcome"], row["released_at"]), (None, None))
        self.assertEqual([member["status"] for member in row["members"]], ["running", "running"])
        self.assertEqual((self.statuses(), writes.read_settings(self.db, ["build.rate_hold.hub"])),
                         (["in_progress", "in_progress"], {}))
        ended = build.end(self.db, ident, build.RATE_LIMITED, "rate limited")
        assert ended is not None
        self.assertEqual(ended["outcome"], "rate_limited")
        self.assertEqual(self.statuses(), ["ready", "ready"])
        self.assertEqual(writes.read_settings(self.db, ["build.rate_hold.hub"]),
                         {"build.rate_hold.hub": datetime.fromtimestamp(reset, UTC).isoformat(timespec="seconds")})

    def test_a_pass_needs_a_clean_worktree_ahead(self):
        self.press()
        self.plan(claude=["pass"])
        supervisor = self.supervisor()
        real = supervisor.unfinished

        def dirty():
            (Path(self.bundle["work_path"]) / "stray.txt").write_text("x")
            return real()

        supervisor.unfinished = dirty
        self.assertEqual(supervisor.run()["outcome"], "blocked")
        self.assertIn("dirty", self.latest()["detail"])

    def test_a_dirty_worktree_gets_one_tidy_round_on_the_builder_session(self):
        """sd:15443: a passing builder that left a stray file is resumed once to commit or clean it, and the run
        goes on to its review and enqueue instead of blocking the bundle for a hand Retry."""
        self.press()
        self.write_pr()
        self.plan(claude=["dirty", "tidy"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        builders = self.calls("claude")
        self.assertEqual(len(builders), 2)
        tidy = builders[1]["argv"]
        self.assertIn("--resume", tidy)
        self.assertIn("partial.txt", tidy[tidy.index("-p") + 1])

    def test_a_worktree_still_dirty_after_its_tidy_round_blocks(self):
        """sd:15443: the tidy round runs once; a worktree it left dirty blocks the run as before."""
        self.press()
        self.plan(claude=["dirty", "unchanged", "unchanged"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertIn("dirty", self.latest()["detail"])
        self.assertEqual(len(self.calls("claude")), 2)

    def test_no_tidy_round_runs_while_a_member_has_no_citation(self):
        """sd:15465: the leftover may be the skipped member's unfinished edits. A tidy commit shipped them under
        the lead's own trailer, which no citation check can tell apart, so the run blocks as a dirty one does."""
        self.press(2)
        self.write_pr()
        (self.plans / "close.txt").write_text(str(self.items[0]))
        self.plan(claude=["skip-dirty", "tidy-close"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("dirty", self.latest()["detail"])
        self.assertEqual(len(self.calls("claude")), 1)
        self.assertTrue((Path(self.bundle["work_path"]) / "partial.txt").exists())
        self.assertEqual(self.statuses(), ["blocked", "blocked"])

    def test_a_bundle_whose_members_are_all_cited_gets_its_tidy_round(self):
        """sd:15465: the guard asks for each member's citation, not for a bundle of one."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["dirty", "tidy"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(self.calls("claude")), 2)

    def test_a_tidy_round_closes_no_item_the_builder_did_not_close(self):
        """sd:15443 review: a tidy commit closing an item no earlier commit closed blocks the run."""
        self.press()
        self.write_pr()
        (self.plans / "close.txt").write_text("424242")
        self.plan(claude=["dirty", "tidy-close"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("tidy round closed sd:424242", self.latest()["detail"])

    def test_a_later_round_that_merges_main_is_not_read_as_the_tidy_round(self):
        """sd:15443 review round 2: the tidy check ran after every later builder call, so a fix round that
        merged main read main's commits, and the items they close, as the tidy round's, and blocked delivery."""
        self.press()
        self.write_pr()
        (self.plans / "extra.json").write_text(json.dumps({
            "files": {"conflict.txt": b"ours\n".hex()},
            "merge": {"file": "conflict.txt", "theirs": b"theirs\n".hex(), "resolved": b"ours\n".hex(),
                      "message": "chore: main moves on\n\nCloses: sd:424242"}}))
        self.plan(claude=["dirty", "tidy", "extra"], sd_review=["blocking", "clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(self.calls("claude")), 3)

    def dirty_first(self, before, after=lambda work: None, mode="pass"):
        """A passing builder in a worktree `before` made dirty blocks with no tidy round; `after` runs once it passed."""
        self.press()
        self.plan(claude=[mode, "unchanged"], sd_review=["clean"])
        supervisor = self.supervisor()
        building, unfinished, work = supervisor.building, supervisor.unfinished, Path(self.bundle["work_path"])

        def started():
            before(work)
            return building()

        def ended():
            after(work)
            return unfinished()

        supervisor.building, supervisor.unfinished = started, ended
        self.assertEqual(supervisor.run()["outcome"], "blocked")
        self.assertIn("dirty", self.latest()["detail"])
        self.assertEqual(len(self.calls("claude")), 1)

    def test_a_worktree_dirty_before_the_builder_gets_no_tidy_round(self):
        """sd:15464: with older edits there, no status line proves a change is the builder's, so none is offered."""
        self.dirty_first(lambda work: (work / "older.txt").write_text("before the builder\n"), mode="dirty")

    def test_an_older_edit_the_builder_staged_gets_no_tidy_round(self):
        """sd:15464: staging turned ` M` into `M `, which read as the builder's own leftover to commit or delete."""
        def edited(work):
            (work / "kept.txt").write_text("base\n")
            support.git(work, "add", "kept.txt")
            support.git(work, "commit", "-q", "-m", "chore: a tracked file")
            (work / "kept.txt").write_text("the operator's edit\n")

        self.dirty_first(edited, lambda work: support.git(work, "add", "kept.txt"))

    def test_an_older_ignored_file_the_builder_exposed_gets_no_tidy_round(self):
        """sd:15464: a plain status hides an ignored file, which a forced add then shows as the builder's."""
        def ignored(work):
            (work / ".gitignore").write_text("local.cfg\n")
            support.git(work, "add", ".gitignore")
            support.git(work, "commit", "-q", "-m", "chore: ignore")
            (work / "local.cfg").write_text("the operator's\n")

        self.dirty_first(ignored, lambda work: support.git(work, "add", "-f", "local.cfg"))

    def test_timeout_kills_group(self):
        """Failure table, Building: a hung builder's group is ended at the timeout; a fresh row retries once."""
        self.press()
        self.plan(claude=["hang"])
        # A git call slower than the timeout, as on a loaded machine: the short timeout starts at
        # Building, so the run times out there and not in Worktree.
        self.tools = dataclasses.replace(self.tools, git=["sh", "-c", 'sleep 2; exec git "$@"', "git"])
        supervisor = self.supervisor()
        building = supervisor.building

        def hung() -> str | dict:
            supervisor.timeout = 1.5
            return building()

        supervisor.building = hung
        ended = supervisor.run()
        old = build.run(self.db, self.bundle["id"])
        self.assertEqual(ended["outcome"], "timed_out")
        self.assertTrue(group_gone(old["builder_pgid"]))
        self.assertEqual(build.run(self.db, ended["retry"])["step"], "building")

    def test_review_rounds_bound(self):
        """Failure table, Reviewing: blockers after REVIEW_ROUNDS plain fixes and one ruling round block the
        items; each fix resumes. No fix is a class pass (sd:14520)."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), self.fixed_ruling()],
                  sd_review=["blocking"] * (R + 2))
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn(f"{R + 2} review rounds left blockers: work.txt:1 a blocker", self.latest()["detail"])
        self.assertEqual(len(self.calls("sd-review")), R + 2)
        fixes = [call["argv"] for call in self.calls("claude")][1:]
        self.assertEqual([argv[argv.index("--resume") + 1] for argv in fixes], ["session-fixture"] * (R + 1))
        prompts = [argv[argv.index("-p") + 1] for argv in fixes]
        self.assertIn("- work.txt:1 a blocker", prompts[0], "the fix names each blocker")
        for prompt in prompts[:-1]:
            self.assertIn("the instance reported", prompt, "sd:14520: a fix covers the reported instance")
            self.assertNotIn("enumerate every instance", prompt)
        self.assertIn("rule each numbered blocker", prompts[-1], "sd:10286: the last round rules")
        self.assertIn("1. work.txt:1 a blocker", prompts[-1])
        self.assertEqual(self.statuses(), ["blocked"])

    def fixed_ruling(self):
        """The ruling round's child that rules its one blocker FIX, as each ruling round writes a file (sd:10913)."""
        (self.plans / "rulings.txt").write_text(json.dumps([{"blocker": 1, "ruling": "fix", "reason": "a failing input"}]))
        return "rule_apart"

    def ruling_round(self, rulings, *, after=("clean",), members=1, last="blocking2", rule="rule_apart",
                     **options):
        """A run whose class pass left `last`'s blockers, its ruling round writing `rulings` (text, or rows).
        `rule`: the round's fix commits apart from the blockers' file, or (`rule_here`) to that file."""
        R = build_run.REVIEW_ROUNDS
        self.press(members)
        self.write_pr()
        if rulings is not None:
            (self.plans / "rulings.txt").write_text(rulings if isinstance(rulings, str) else json.dumps(rulings))
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), rule],
                  sd_review=[*["blocking"] * R, last, *after])
        return self.supervisor(**options).run()

    def decisions(self, item=None):
        """Each ruling the run noted: a comment, as every note the library writes is (sd:3008)."""
        return [body for (body,) in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'comment' AND body GLOB 'Build run * ruling [0-9]* at *' "
            "ORDER BY id", (item or self.items[0],))]

    def rebuttals(self):
        return [json.loads(body)["proposal"] for (body,) in self.db.execute(
            "SELECT body FROM state WHERE kind = 'checkpoint' AND key LIKE 'ship-adjudication:build-run:%' ORDER BY id")]

    def test_a_builders_file_ruling_whose_cite_the_reason_cut_ends_on_files_no_wrong_item(self):
        """Review of build 4456 (sd:14822), the builder's own rulings file: its reason is cut at REASON_MAX as
        it reads, so a cite cut at that boundary named another open item and the follow-up was dropped. A cite
        past the reason's start is no filing (lead 2026-12-19, round 9): it files its own follow-up."""
        cited, prefix, reason = boundary_cite(self.db, self.repo)
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "file", "reason": reason}])
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(follow_ups(self.db)), 1)
        self.assertEqual(ruled_on(self.db, prefix), [])
        self.assertEqual(ruled_on(self.db, cited), [])

    def test_a_run_at_the_cap_rules_its_blockers_and_delivers(self):
        """sd:10286: a run at the cap with one fixable and one rejectable blocker delivers without a park. The
        builder rules in a file; the supervisor records each ruling as a decision note and the reject as a
        rebuttal at the head after the round's last commit, in the record `sd-review` reads."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "names  no failing\ninput"}])
        self.assertEqual(ended.get("step"), "enqueued", ended)
        ruling = [call["argv"] for call in self.calls("claude")][-1]
        prompt = ruling[ruling.index("-p") + 1]
        self.assertEqual(ruling[ruling.index("--model") + 1], build_run.STRONGEST)
        self.assertIn("1. work.txt:1 a blocker", prompt)
        self.assertIn("2. work.txt:2 a later", prompt)
        self.assertNotIn("name the class", prompt, "the ruling round fixes only its fix rulings")
        for command in ("adjudicate", "sd task note", "sd task add"):
            self.assertNotIn(command, prompt, "the builder is sent to a write only the supervisor can make")
        head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
        first, second = self.decisions()
        self.assertIn(f"ruling 1 at {head[:12]}: FIX, a failing input. Blocker: work.txt:1 a blocker", first)
        self.assertIn(f"ruling 2 at {head[:12]}: REJECT, names no failing input. Blocker: work.txt:2", second)
        (proposal,) = self.rebuttals()
        self.assertEqual(proposal["bindings"]["head"], head, "the rebuttal is not at the head the round left")
        (finding,) = proposal["findings"]
        self.assertEqual((finding["raw_finding"]["path"], finding["raw_finding"]["line"],
                          finding["response_disposition"], finding["reason"]),
                         ("work.txt", 2, "rebutted", "names no failing input"))
        self.assertFalse(self.rulings_file().exists(), "applied rulings stay for another head")

    def test_a_ruled_blocker_the_next_review_repeats_clears(self):
        """Lead round-3 ruling on sd:10286: a REJECT or FILE ruling stops that blocker parking the run when the
        next review repeats it with its original evidence, which a rebuttal does not hold back. A repeat of a
        FIX ruling, or of an unruled blocker, still parks."""
        for ruling in ("reject", "file"):
            with self.subTest(ruling):
                self.setUp()
                ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                           {"blocker": 2, "ruling": ruling, "reason": "no failing input"}],
                                          after=("repeat2",))
                self.assertEqual(ended.get("step"), "enqueued", ended)
                self.assertTrue(any("cleared by its ruling" in body for (body,) in self.db.execute(
                    "SELECT body FROM note WHERE item = ?", (self.items[0],))))
        for after in (("blocking",), ("blocking2",)):
            with self.subTest(after=after):
                self.setUp()
                ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                           {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                          after=after)
                self.assertEqual(ended["outcome"], "blocked", ended)
                self.assertIn("work.txt:1 a blocker", self.latest()["detail"])

    def test_a_ruling_round_with_no_commit_enqueues_at_the_ruled_head(self):
        """sd:14779: every blocker ruled reject or file and no commit: the review that found them judged this
        very tree, so the run enqueues at it; a second review only rewords a blocker (`moved2`) and parks.
        Prepare reads the lead's blocking review of that head: the rulings answer it there, so its
        `refuse_unruled_lead` passes and its lead review stands as the ruled pass (review of build 4397)."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "reject", "reason": "no failing input"},
                                   {"blocker": 2, "ruling": "file", "reason": "outside the change"}],
                                  rule="rule_none", last="blocking2_recorded", after=("moved2",))
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(self.calls("sd-review")), build_run.REVIEW_ROUNDS + 1, "no second review")
        self.assertEqual(len(self.rebuttals()), 2)
        work = Path(self.bundle["work_path"])
        head = support.git(work, "rev-parse", "HEAD").strip()
        sys.path.insert(0, str(BIN))
        sys.path.insert(1, str(BIN.parent / "lib" / "sd_pack"))
        try:
            lane = importlib.import_module("sd_ship_review")
        finally:
            sys.path.remove(str(BIN))
            sys.path.remove(str(BIN.parent / "lib" / "sd_pack"))
        operation = mock.Mock(connection=self.db, repository="fixture/repo", branch=self.bundle["branch"], state={},
                              **{"history.native.return_value": []})
        self.assertEqual(lane.unruled_lead_blockers(operation, head), [], "prepare refuses unruled_blockers")
        record, why = lane.lead_review(self.db, work, "fixture/repo", self.bundle["branch"], head, "main",
                                       {"fixture": "binding"})
        self.assertIsNotNone(record, why)
        # A newer lead review of that head with a blocker no ruling answers: prepare refuses it.
        extra = {**record["findings"][0], "line": 9, "summary": "an unruled blocker"}
        key = f"review:v1:fixture/repo:{self.bundle['branch']}"
        self.db.execute("INSERT INTO state (kind, key, timestamp, body) VALUES ('checkpoint', ?, "
                        "'2026-01-02T00:00:00Z', ?)", (key, json.dumps({
                            **{name: value for name, value in record.items() if name not in ("status", "head_only")},
                            "status": "blocking", "findings": [*record["findings"], extra]})))
        self.assertIn(extra, lane.unruled_lead_blockers(operation, head), "an unruled blocker passes prepare")

    def test_a_rejected_blocker_at_the_ruled_head_blocks_again_after_a_new_caller(self):
        """Lane review of build 4413 (build_run_review.py:934): the no-commit shortcut wrote a lead receipt of
        its own, newer than the build's rulings; `sd-review` reads newest first and held an uncited repeat by
        lead matching once the tree changed. The rulings alone stand there: a change since the ruled head
        (a new caller) lapses them, so the next review raises the rejected blocker again; and a fix verified
        from the ruled record would re-check no ruling, so that record is no fix base."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "reject", "reason": "no failing input"},
                                   {"blocker": 2, "ruling": "file", "reason": "outside the change"}],
                                  rule="rule_none", last="blocking2_recorded", after=("moved2",))
        self.assertEqual(ended.get("step"), "enqueued", ended)
        review = importlib.import_module("tests.test_sd_review").sd_review
        rows = self.db.execute(review.REBUTTED_QUERY, ("", "fixture/repo", self.bundle["branch"], 200, None)).fetchall()
        rejected = self.rebuttals()[0]["findings"][0]["raw_finding"]
        # A new caller in another file: the cited file is unchanged, the tree is not.
        seen = review.rebuttals(rows, lambda _head: True, lambda _head, path: path is not None)
        repeat = {"path": rejected["path"], "line": rejected["line"], "summary": rejected["summary"],
                  "severity": "high", "family": "correctness", "instances": []}
        (found,) = review.dispose([review._finding(repeat)], "high", seen)
        self.assertEqual(found["disposition"], "blocking", "a rejected blocker stays held after a new caller")
        sys.path.insert(0, str(BIN))
        sys.path.insert(1, str(BIN.parent / "lib" / "sd_pack"))
        try:
            sd_lib = importlib.import_module("sd_lib")
        finally:
            sys.path.remove(str(BIN))
            sys.path.remove(str(BIN.parent / "lib" / "sd_pack"))
        key = sd_lib.lead_review_key("fixture/repo", self.bundle["branch"])
        lead, body = self.db.execute("SELECT id, body FROM state WHERE id = (SELECT MAX(id) FROM state WHERE "
                                     "kind = 'checkpoint' AND key = ?)", (key,)).fetchone()
        self.assertTrue(sd_lib.lane_since(self.db, Path(self.bundle["work_path"]), "fixture/repo",
                                          self.bundle["branch"], lead, json.loads(body)), "a fix base")

    def test_a_ruling_round_with_no_commit_after_an_unrecorded_review_reviews_again(self):
        """Review of build 4397 (build_run_review.py:99): a blocking review read from patches alone, or short
        of its readers, proves no rest of the tree clean, and `sd-review` records it for no prepare: ruling
        its blockers is no pass, so the review runs again, as it does after a fix."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "reject", "reason": "no failing input"},
                                   {"blocker": 2, "ruling": "file", "reason": "outside the change"}],
                                  rule="rule_none", last="blocking2_uncovered", after=("moved2",))
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(len(self.calls("sd-review")), build_run.REVIEW_ROUNDS + 2, "a second review")

    def test_a_ruling_round_with_no_commit_past_an_older_review_reviews_again(self):
        """Lane review of build 4413 (build_run_review.py:906): two reviews at one head, an older whole one
        recorded with blocker 1 alone and the blocking round's own, read from patches, with both. The older
        record is not the round's report: its blockers all ruled is no pass, so the review runs again. So
        too when the round's own report is whole: the record holds one of its two blockers."""
        for last in ("blocking2_older_uncovered", "blocking2_older"):
            with self.subTest(last=last):
                self.setUp()
                ended = self.ruling_round([{"blocker": 1, "ruling": "reject", "reason": "no failing input"},
                                           {"blocker": 2, "ruling": "file", "reason": "outside the change"}],
                                          rule="rule_none", last=last, after=("moved2",))
                self.assertEqual(ended["outcome"], "blocked", ended)
                self.assertEqual(len(self.calls("sd-review")), build_run.REVIEW_ROUNDS + 2, "a second review")

    def test_a_ruling_round_with_no_commit_and_a_fix_ruling_reviews_again(self):
        """sd:14779: a FIX ruling the round carried out in no commit is no ruled head: the review runs."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  rule="rule_none", after=("moved2",))
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(len(self.calls("sd-review")), build_run.REVIEW_ROUNDS + 2)

    def test_the_lane_holds_back_the_ruled_repeat_the_build_cleared(self):
        """Review of sd:10286 (build_run.py:2199, :2256): `settled` clears a ruled repeat that cites evidence,
        and the run enqueues; the lane's `sd-review` blocked that same repeat, a rebuttal holding back only an
        uncited one. The ruling's rebuttal now holds back the cited repeat there too.

        Class pass 4: the build and the lane judge a ruled repeat by one rule. The rebuttal carries the
        evidence the ruling judged, so a fresh reproduction at the same place still blocks in the lane."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2",))
        self.assertEqual(ended.get("step"), "enqueued", ended)
        review = importlib.import_module("tests.test_sd_review").sd_review
        (body,) = self.db.execute("SELECT body FROM state WHERE kind = 'checkpoint' AND key LIKE "
                                  "'ship-adjudication:build-run:%'").fetchone()
        ruled = json.loads(body)["proposal"]["findings"][0]["raw_finding"]
        self.assertEqual(ruled.get("evidence"), "the original evidence", "the rebuttal omits what it judged")
        seen = review.rebuttals([(body,)], lambda _head: True, lambda _head, _path: True)
        for evidence, lane in (("the original evidence", "advisory"), ("a new failing input", "blocking")):
            with self.subTest(evidence=evidence):
                repeat = {"path": ruled["path"], "line": ruled["line"], "summary": ruled["summary"],
                          "severity": "high", "family": "correctness", "instances": [], "evidence": evidence}
                (found,) = review.dispose([review._finding(repeat)], "high", seen)
                self.assertEqual(found["disposition"], lane)

    def test_a_settled_final_review_is_the_lanes_lead_pass(self):
        """sd:10919: a final review whose blockers every ruling cleared, at head H, is recorded as the lead
        pass the lane reuses: prepare at H skips its review; a head moved by a commit of its own reviews."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2_forked",))
        self.assertEqual(ended.get("step"), "enqueued", ended)
        work = Path(self.bundle["work_path"])
        head = support.git(work, "rev-parse", "HEAD").strip()
        sys.path.insert(0, str(BIN))
        sys.path.insert(1, str(BIN.parent / "lib" / "sd_pack"))
        try:
            lane = importlib.import_module("sd_ship_review")
            key = importlib.import_module("sd_lib").lead_review_key("fixture/repo", self.bundle["branch"])
        finally:
            sys.path.remove(str(BIN))
            sys.path.remove(str(BIN.parent / "lib" / "sd_pack"))
        found = self.db.execute("SELECT body FROM state WHERE kind = 'checkpoint' AND key = ?", (key,)).fetchone()
        self.assertIsNotNone(found, "the settled pass is not recorded for the lane")
        self.assertEqual(json.loads(found[0])["status"], "advisory")
        record, why = lane.lead_review(self.db, work, "fixture/repo", self.bundle["branch"], head, "main",
                                       {"fixture": "binding"})
        self.assertIsNotNone(record, why)
        # A clean merge of main far from the branch carries a plain pass; a ruling judged the tree at H, and
        # main may add the caller it said was missing, so this pass covers H alone (review of sd:10919).
        support.git(work, "checkout", "-q", "--detach", "refs/remotes/origin/main")
        (work / "far").mkdir()
        (work / "far" / "caller.txt").write_text("a new caller\n", encoding="utf-8")
        support.git(work, "add", "far")
        support.git(work, "commit", "-q", "-m", "feat: a new caller")
        support.git(work, "update-ref", "refs/remotes/origin/main", "HEAD")
        support.git(work, "checkout", "-q", self.bundle["branch"])
        support.git(work, "merge", "-q", "--no-edit", "refs/remotes/origin/main")
        merged = support.git(work, "rev-parse", "HEAD").strip()
        self.assertIsNotNone(lane.carry_forward(work, head, merged, "refs/remotes/origin/main"))
        record, why = lane.lead_review(self.db, work, "fixture/repo", self.bundle["branch"], merged, "main",
                                       {"fixture": "binding"})
        self.assertIsNone(record, why)
        support.git(work, "commit", "-q", "--allow-empty", "-m", "fix: later")
        moved = support.git(work, "rev-parse", "HEAD").strip()
        record, why = lane.lead_review(self.db, work, "fixture/repo", self.bundle["branch"], moved, "main",
                                       {"fixture": "binding"})
        self.assertIsNone(record, why)

    def test_a_build_s_lead_pass_names_the_lens_its_report_read_through(self):
        """Lead review of build/sd-3728 (sd:13401): the lead record a build rebuilds from its report dropped the
        lens, so a lens report would have stood as a plain pass."""
        review = importlib.import_module("sd_db.build_run_review")
        for lens in (None, "research-brief"):
            with self.subTest(lens=lens):
                report = self.root / "review.json"
                report.write_text(json.dumps({"subject": {"head": "a" * 40}, "covers_from": "b" * 40, "binding": {},
                                              "lens": lens}), encoding="utf-8")
                run = mock.Mock(db=self.db, row={"branch": "build/sd-1"}, ident="r",
                                **{"out.return_value": report, "github.return_value": "fixture/repo"})
                review.ReviewSteps.lead_pass(run, "a" * 40, "clean")
                (body,) = self.db.execute("SELECT body FROM state WHERE key = 'review:v1:fixture/repo:build/sd-1' "
                                          "ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(json.loads(body).get("lens"), lens)

    def test_two_rulings_one_words_and_place_clear_no_repeat(self):
        """Night triage of sd:10286 (bin/sd-review:917, build_run.py:2199): two ruled blockers with one summary
        and place but other evidence. The lane reads only the newest record there, so it blocked the repeat of
        the older one that `settled` cleared and the run enqueued. Neither clears now: the run parks."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"},
                                   {"blocker": 3, "ruling": "reject", "reason": "no failing input"}],
                                  last="twin2", after=("repeat2",))
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_a_ruling_the_lane_cannot_read_clears_nothing(self):
        """Class pass 4 on sd:10286: `settled` cleared a ruled repeat from its own checkpoint, written even
        when no rebuttal was: a repository with no GitHub origin, where `sd-review` reads none, or a branch
        delta that did not read. The lane then blocked what the build enqueued. Such a ruling is noted, not
        applied, and its repeat parks the run."""
        cases = {"no GitHub origin": lambda: self.db.execute("UPDATE repo SET remote = 'https://example.test/r.git'"),
                 "an unread branch": lambda: self.enterContext(
                     mock.patch.object(build_run.Supervisor, "branch_delta", return_value=None))}
        for name, arrange in cases.items():
            with self.subTest(name):
                self.setUp()
                arrange()
                ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                           {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                          after=("repeat2",))
                self.assertEqual(ended.get("outcome"), "blocked", ended)
                self.assertEqual(self.rebuttals(), [])
                self.assertIn("not applied: no rebuttal the lane's review reads", self.decisions()[1])

    def test_a_settled_review_runs_the_gate_its_blocking_report_skipped(self):
        """Review of sd:10286: `sd-review` runs no gate on a blocking report, so a managed run whose ruled
        repeat settles to a pass runs the repository's checks before it enqueues; a failed one delivers
        nothing."""
        tools = self.root / "tools"
        (tools / "gate.py").write_text(FAKE, encoding="utf-8")
        # Class pass: the gate itself (`sd gate check`: its tree, environment and recipe), which fails here,
        # not the bare entrypoints, which pass in the builder's worktree and environment.
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(tools / "gate.py")],
                                         check=[sys.executable, "-c", "exit(3)"])
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2",), checks=lambda work: [[sys.executable, "-c", "exit(0)"]])
        self.assertEqual(len(self.calls("gate")), 1, "the settled pass ran no gate")
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def known_failure(self, code):
        """A managed run whose first review cleared and whose gate failed; its own check exits `code` after."""
        tools = self.root / "tools"
        (tools / "gate.py").write_text(FAKE, encoding="utf-8")
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(tools / "gate.py")],
                                         check=[sys.executable, "-c", f"exit({code})"])
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.write_pr()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), self.fixed_ruling()],
                  sd_review=["gate_failed", "clean"])
        return self.supervisor(checks=lambda work: [[sys.executable, "-c", "exit(0)"]]).run()

    def test_a_known_failure_still_failing_spends_no_review(self):
        """sd:10914: after a fix round for a failed gate, the check runs again before the review. One that
        still fails starts no reviewer and goes back to the builder."""
        ended = self.known_failure(3)
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(len(self.calls("sd-review")), 1, "a review ran on a head whose known failure stands")
        self.assertGreater(len(self.calls("gate")), 1, "the check was not run again after each fix")
        self.assertIn("exit 3", self.latest()["detail"])

    def test_a_known_failure_that_passes_reviews_once_and_checks_once(self):
        """sd:10914: a rerun that passes permits the usual review, and its pass is the round's check."""
        ended = self.known_failure(0)
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual((len(self.calls("sd-review")), len(self.calls("gate"))), (2, 1))

    def test_a_healthy_build_runs_no_extra_check(self):
        """sd:10914: no known failure, no rerun: a clean managed review runs no check of its own."""
        tools = self.root / "tools"
        (tools / "gate.py").write_text(FAKE, encoding="utf-8")
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(tools / "gate.py")],
                                         check=[sys.executable, "-c", "exit(0)"])
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "clean"])
        ended = self.supervisor(checks=lambda work: [[sys.executable, "-c", "exit(0)"]]).run()
        self.assertEqual(ended.get("step"), "enqueued")
        self.assertEqual(self.calls("gate"), [])

    def test_a_ruled_repeat_in_an_incomplete_review_is_no_pass(self):
        """Review of sd:10286: clearing a ruled blocker turns no short or uncovered review into a pass. A
        report one reviewer missed, or one that covers no delta, proves nothing else clean."""
        for after in ("repeat2_short", "repeat2_uncovered"):
            with self.subTest(after):
                self.setUp()
                ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                           {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                          after=(after,))
                self.assertEqual(ended.get("outcome"), "blocked", ended)
                self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_a_repeat_sd_review_holds_in_an_incomplete_review_is_no_pass(self):
        """Review of sd:10286 (build_run.py:1798, sd-review:1832): `sd-review` downgrades the last blocker
        under a ruling and reports `advisory`. A report one reviewer missed, or one that covers no delta,
        proves nothing else clean, so the held repeat still blocks."""
        for after in ("ruled2_short", "ruled2_uncovered"):
            with self.subTest(after):
                self.setUp()
                ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                           {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                          after=(after, after))  # an uncovered delta is asked again whole
                self.assertEqual(ended.get("outcome"), "blocked", ended)
                self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_the_held_notes_are_the_ones_sd_review_writes(self):
        """sd:10286: the build reads a held repeat by the note `sd-review` ends its summary with."""
        import importlib.machinery
        import types
        bin_dir = str(Path(build_run.__file__).resolve().parents[2] / "bin")
        sys.path.insert(0, bin_dir)
        try:
            loader = importlib.machinery.SourceFileLoader("sd_review_notes", os.path.join(bin_dir, "sd-review"))
            review = types.ModuleType(loader.name)
            review.__file__ = loader.path
            loader.exec_module(review)
        finally:
            sys.path.remove(bin_dir)
        self.assertEqual(build_run.HELD_NOTES, (review.REPEAT_NOTE, review.RULED_NOTE))

    def test_a_ruled_repeat_in_an_uncovered_full_branch_review_is_no_pass(self):
        """Review of sd:10286: the review after the ruling round reads the whole branch (the last round
        covered none), and its report read patches only (no `covers_from`). Clearing the ruled repeat
        turns it into no pass: it proves nothing else clean."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  last="blocking2_uncovered", after=("repeat2_uncovered",))
        self.assertNotIn("--verify-report", self.calls("sd-review")[-1]["argv"], "a delta, not the branch")
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_a_ruling_lapses_when_its_round_changes_a_configuration_file(self):
        """Review of sd:10286 (build_run.py:2325, :782, :2445): an unchanged function reads a setting the
        round's fix changed; the finding names neither the file nor a name it defines, and no name edge
        reaches it. A ruling judged the old value, so a round that changes a configuration file applies no
        reject or file ruling: the repeat parks the run."""
        # Class pass 7 (build_run.py:788): any file the name walk does not read as Python, whatever its name.
        for mode, name in (("rule_config", "settings.json"), ("rule_data", "limits.dat")):
            with self.subTest(name):
                self.setUp()
                ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                           {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                          after=("repeat2",), rule=mode)
                self.assertEqual(ended.get("outcome"), "blocked", ended)
                self.assertEqual(self.rebuttals(), [])
                self.assertIn(f"not applied: the round changed {name} (no Python source)", self.decisions()[1])

    def test_a_ruling_lapses_when_its_round_changes_declared_runtime_data(self):
        """sd:10906: code reads a `.py` file as data, by no name, and the round changed it. The name walk read
        it as source, so the reject applied. A path the policy's `runtime_data` declares lapses it."""
        repos.set_declaration(self.db, self.repo, "policy", {"runtime_data": ["apart.py"]})
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2",))
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.rebuttals(), [])
        self.assertIn("not applied: the round changed apart.py (declared runtime data)", self.decisions()[1])

    def test_an_owner_preset_declares_runtime_data(self):
        """sd:12018: the owner preset's `runtime_data` lapses a ruling as the row's own does."""
        from sd_db.writes import set_setting

        self.db.execute("UPDATE repo SET remote = 'git@github.com:example/one.git' WHERE path = ?", (str(self.repo),))
        set_setting(self.db, "policy.owner.example", '{"runtime_data": ["apart.py"]}')
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2",))
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("not applied: the round changed apart.py (declared runtime data)", self.decisions()[1])

    def test_a_lapsed_file_ruling_still_files_its_follow_up(self):
        """sd:10914 review: a FILE ruling the round's runtime-data change lapsed filed no item, and a review
        that omitted the blocker enqueued the build: the follow-up was lost. A lapse skips the clearing and
        the rebuttal alone; the item is filed and the lead's note names it."""
        repos.set_declaration(self.db, self.repo, "policy", {"runtime_data": ["apart.py"]})
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "file", "reason": "older than this change"}],
                                  after=("clean",))
        self.assertEqual(ended.get("step"), "enqueued", ended)
        (filed,) = self.db.execute("SELECT id FROM item WHERE title LIKE 'Review follow-up%work.txt:2%'").fetchall()
        self.assertIn(f"FILE as sd:{filed['id']}, older than this change; not applied: the round changed "
                      f"apart.py (declared runtime data)", self.decisions()[1])
        self.assertEqual(self.rebuttals(), [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM state WHERE kind = 'checkpoint' AND key LIKE ?",
                                         (f"{build_run.RULED}%",)).fetchone()[0], 0)

    def test_declared_runtime_data_is_matched_by_glob(self):
        """sd:10906: `runtime_data` globs as `check_scope` reads them: `*` in one segment, `**` across them."""
        self.assertEqual(build_run.unwalked(self.root, ["a/b.py", "data/x/t.py", "top.py", "c.py"],
                                            data=["data/**", "c.py"]),
                         ["c.py (declared runtime data)", "data/x/t.py (declared runtime data)"])

    def test_only_python_source_is_a_file_the_name_walk_reads(self):
        """Class pass 7: a `.py` file, or a regular file whose first line is a Python shebang; a symlink, a
        missing file, a file that does not read or any other is none, fail closed."""
        (self.root / "tool").write_text("#!/usr/bin/env python3\nx = 1\n")
        (self.root / "run.sh").write_text("#!/bin/sh\n")
        (self.root / "link.py").symlink_to("tool")
        (self.root / "bytes").write_bytes(b"\xff\xfe#!python")
        self.assertEqual(build_run.unwalked(self.root, ["a/b.py", "tool", "run.sh", "link.py", "gone", "bytes", ""]),
                         [" (no Python source)", "bytes (no Python source)", "gone (no Python source)",
                          "link.py (no Python source)", "run.sh (no Python source)"])

    def test_a_ruling_lapses_when_its_round_changes_the_ruled_file(self):
        """Class pass 3 on sd:10286: a ruling judged the code at the reviewed head. A fix in the same round
        that changes a file the blocker names can make it reachable, so the reject clears nothing and takes
        no rebuttal: the repeat parks the run, and the decision note says the ruling was not applied."""
        for ruling in ("reject", "file"):
            with self.subTest(ruling):
                self.setUp()
                ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                           {"blocker": 2, "ruling": ruling, "reason": "no failing input"}],
                                          after=("repeat2",), rule="rule_here")
                self.assertEqual(ended.get("outcome"), "blocked", ended)
                self.assertIn("work.txt:2 a later", self.latest()["detail"])
                self.assertEqual(self.rebuttals(), [])
                self.assertEqual(self.db.execute("SELECT count(*) FROM state WHERE kind = 'checkpoint' AND "
                                                 "key LIKE 'build-run-ruled:%'").fetchone()[0], 0)
                self.assertIn("not applied: the round changed work.txt", self.decisions()[1])

    def test_a_ruling_lapses_when_its_rounds_changes_do_not_read(self):
        """Class pass 3, fail closed: with no reviewed head or no delta to read, a reject is noted, not applied."""
        self.press()
        supervisor = self.supervisor()
        row = {"path": "work.txt", "line": 2, "summary": "a later", "instances": ["other.py:9"]}
        supervisor.rule(1, row, "reject", "no failing input", "a" * 40, "example/repo", ["work.txt"], None)
        supervisor.rule(2, row, "reject", "no failing input", "a" * 40, "example/repo", ["work.txt"], ["other.py"])
        supervisor.rule(3, row, "reject", "no failing input", "a" * 40, "example/repo", ["work.txt"], ["far.py"])
        first, second, third = self.decisions()
        self.assertIn("not applied: the round's own changes did not read", first)
        self.assertIn("not applied: the round changed other.py", second)
        self.assertNotIn("not applied", third)
        self.assertEqual(len(self.rebuttals()), 1)
        self.assertEqual([key.rsplit(":", 1)[1] for (key,) in self.db.execute(
            "SELECT key FROM state WHERE kind = 'checkpoint' AND key LIKE 'build-run-ruled:%'")], ["3"])

    def test_a_ruling_lapses_when_its_round_changes_a_file_its_evidence_names(self):
        """Lead ruling on sd:10286: a reject of the crash at parse.py, whose repro routes '' through
        dispatch.py, judged the old caller. A fix that changes dispatch.py in the same round can make it
        reachable, so the ruling is re-verified, not carried to the new head; one that changes neither
        file carries."""
        self.press()
        supervisor = self.supervisor()
        row = {"path": "src/parse.py", "line": 4, "summary": "int('') raises on an empty count",
               "evidence": "src/dispatch.py forwards '' to parse_count, and int('') raises ValueError"}
        head = "a" * 40
        supervisor.rule(1, row, "reject", "no caller passes ''", head, "example/repo", ["src/dispatch.py"],
                        ["src/dispatch.py"])
        supervisor.rule(2, dict(row, evidence="dispatch.py forwards ''"), "reject", "no caller passes ''",
                        head, "example/repo", ["src/dispatch.py"], ["src/dispatch.py"])
        supervisor.rule(3, row, "reject", "no caller passes ''", head, "example/repo", ["src/far.py"],
                        ["src/far.py"])
        first, second, third = self.decisions()
        self.assertIn("not applied: the round changed src/dispatch.py", first)
        self.assertIn("not applied: the round changed src/dispatch.py", second)
        self.assertNotIn("not applied", third)
        self.assertEqual(len(self.rebuttals()), 1)
        answer = {"status": "blocking", "blockers": [row]}
        self.assertEqual(supervisor.settled(answer, head)["status"], "advisory")

    def test_a_ruling_lapses_when_its_round_changes_a_function_its_evidence_names(self):
        """Review of sd:10286: the repro names the changed caller by function, not file (`forward()`
        passes ''). A fix to that function in the round re-verifies the ruling; one to another does not."""
        self.press()
        supervisor = self.supervisor()
        row = {"path": "src/parse.py", "line": 4, "summary": "int('') raises on an empty count",
               "evidence": "forward() passes '' to parse_count, and int('') raises ValueError"}
        head = "a" * 40
        supervisor.rule(1, row, "reject", "no caller passes ''", head, "example/repo", ["src/dispatch.py"],
                        ["src/dispatch.py"], {"forward"})
        supervisor.rule(2, row, "reject", "no caller passes ''", head, "example/repo", ["src/dispatch.py"],
                        ["src/dispatch.py"], {"route"})
        supervisor.rule(3, row, "reject", "no caller passes ''", head, "example/repo", ["src/dispatch.py"],
                        ["src/dispatch.py"], None)
        first, second, third = self.decisions()
        self.assertIn("not applied: the round changed forward", first)
        self.assertNotIn("not applied", second)
        self.assertIn("not applied: the round's own changes did not read", third)

    def test_a_ruling_lapses_when_its_round_adds_a_caller_no_finding_names(self):
        """Class pass on sd:10286: the round's fix adds, in a file the blocker does not name, a caller of
        the function the blocker sits in. The reject judged the code without that caller, so it clears
        nothing: the repeat parks the run."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2",), rule="rule_caller")
        self.assertIn("not applied: the round changed a caller of work.txt:2", self.decisions()[1])
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.rebuttals(), [])

    def test_a_rounds_reach_is_a_caller_or_a_name_the_blocker_uses(self):
        """Class pass on sd:10286, each instance from the code: a round that changes a caller of the
        blocker's function, direct or through an unchanged one, or a module name that function uses,
        reaches it; one that changes unrelated code does not, and a delta git cannot read reaches all."""
        self.press()
        supervisor = self.supervisor()
        work = Path(self.bundle["work_path"])
        work.mkdir(parents=True, exist_ok=True)
        support.git(work, "init", "-q")

        def commit(files):
            for name, text in files.items():
                (work / name).parent.mkdir(parents=True, exist_ok=True)
                (work / name).write_text(text)
            support.git(work, "add", "-A")
            support.git(work, "-c", "user.name=operator", "-c", "user.email=operator@example.test",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "fix: a round")
            return support.git(work, "rev-parse", "HEAD")

        base = commit({"src/parse.py": "import limits\n\ndef parse_count(text):\n    return int(text) + limits.LIMIT\n",
                       "src/limits.py": "LIMIT = 3\n",
                       "src/table.py": "TABLE = {\n    'count': 3,\n}\n",
                       "src/size.py": "import table\n\ndef size(text):\n    return len(text) + table.TABLE['count']\n",
                       "src/dispatch.py": "def forward(text):\n    return text\n",
                       "src/route.py": "def route(text):\n    return middle(text)\n",
                       "src/middle.py": "def middle(text):\n    return parse_count(text)\n",
                       "src/far.py": "def far():\n    return 1\n",
                       "src/run.py": "def run(payload):\n    return parse(payload)['k']\n",
                       "src/load.py": "def parse(payload):\n    return decode(payload)\n",
                       "src/decode.py": "def decode(payload):\n    return {'k': payload}\n"})
        row = {"path": "src/parse.py", "line": 4, "summary": "an empty count raises"}
        # Review of sd:10286: the round makes an unchanged helper's callee return None; `run` indexes it.
        sized = {"path": "src/size.py", "line": 4, "summary": "a text count is no int"}
        helper = {"path": "src/run.py", "line": 2, "summary": "`run()` indexes what `parse()` returns"}
        support.git(work, "reset", "-q", "--hard", base)
        head = commit({"src/decode.py": "def decode(payload):\n    return None if payload == 'null' else {}\n"})
        reach = supervisor.reaches(helper, build_run.round_words(supervisor.tools.git, str(work), base, head), head)
        self.assertTrue(reach, "a changed callee below an unchanged helper reaches the blocker")
        cases = {"src/dispatch.py": ("def forward(text):\n    return parse_count(text or '')\n", "a caller of"),
                 "src/route.py": ("def route(text):\n    return middle(text or '')\n", "a caller of"),
                 "src/limits.py": ("LIMIT = ''\n", "a name"),
                 # Review of sd:10286: a change inside a binding written over lines binds its name too.
                 "src/table.py": ("TABLE = {\n    'count': '',\n}\n", "a name"),
                 "src/table.py ": ("TABLE = {\n}\n", "a name"),
                 "src/far.py": ("def far():\n    return 2\n", None)}
        for name, (text, said) in cases.items():
            with self.subTest(name):
                support.git(work, "reset", "-q", "--hard", base)
                head = commit({name.strip(): text})
                blocker = sized if name.startswith("src/table.py") else row
                reach = supervisor.reaches(blocker, build_run.round_words(supervisor.tools.git, str(work), base, head), head)
                self.assertEqual(bool(reach), said is not None, reach)
                if said:
                    self.assertIn(said, reach[0])
        self.assertTrue(supervisor.reaches(row, None, base), "an unread delta reaches every blocker")

    def test_a_rounds_reach_reads_a_statement_past_what_its_text_holds(self):
        """Class pass on sd:10286: a statement's bounds were counted from its brackets as text, so a bracket
        in a string or a comment, or a continuation with no bracket, cut it short and its binding or its
        entries were missed. Each instance from the code: the changed line's binding (`round_words`), a
        table's later entries (`calls_into`), a reference inside a table (`called_from`), and a hunk that
        does not hold the statement's first line, which reaches every blocker."""
        self.press()
        supervisor = self.supervisor()
        work = Path(self.bundle["work_path"])
        work.mkdir(parents=True, exist_ok=True)
        support.git(work, "init", "-q")

        def commit(files):
            for name, text in files.items():
                (work / name).parent.mkdir(parents=True, exist_ok=True)
                (work / name).write_text(text)
            support.git(work, "add", "-A")
            support.git(work, "-c", "user.name=operator", "-c", "user.email=operator@example.test",
                        "-c", "commit.gpgsign=false", "commit", "-qm", "fix: a round")
            return support.git(work, "rev-parse", "HEAD")

        size = "import table\n\ndef size(text):\n    return len(text) + table.{}['count']\n"
        base = commit({
            "src/string.py": "QUOTED = {\n    'close': ')}',\n    'count': 3,\n}\n",
            "src/use_string.py": size.format("QUOTED"),
            "src/comment.py": "NOTED = {\n    'a': 1,  # see a)\n    'count': 3,\n}\n",
            "src/use_comment.py": size.format("NOTED"),
            "src/hashed.py": "HASHED = {\n    'close': ')',\n# a note\n    'count': 3,\n}\n",
            "src/use_hashed.py": size.format("HASHED"),
            "src/text.py": "TEXT = \"\"\"\n    three\n\"\"\"\n",
            "src/use_text.py": "import text\n\ndef size():\n    return int(text.TEXT)\n",
            "src/slash.py": "TOTAL = 1 + \\\n    2\n",
            "src/use_slash.py": "import slash\n\ndef size():\n    return slash.TOTAL\n",
            "src/entries.py": "ENTRIES = {\n    'close': ')}',\n    'count': count_of,\n}\n",
            "src/use_entries.py": size.format("ENTRIES"),
            "src/count.py": "def count_of():\n    return 3\n",
            "src/handlers.py": "HANDLERS = {\n    'close': ')}',\n    'a': handler_a,\n}\n",
            "src/handle.py": "def handler_a(text):\n    return int(text)\n",
            "src/serve.py": "def serve(key, text):\n    return HANDLERS[key](text)\n",
            "src/far.py": "def far():\n    return 1\n"})
        cases = {
            "a bracket in a string": ("src/string.py", "QUOTED = {\n    'close': ')}',\n    'count': '',\n}\n",
                                      "src/use_string.py", 4, "a name"),
            "a bracket in a comment": ("src/comment.py", "NOTED = {\n    'a': 1,  # see a)\n    'count': '',\n}\n",
                                       "src/use_comment.py", 4, "a name"),
            "a column-0 comment in a table": ("src/hashed.py",
                                              "HASHED = {\n    'close': ')',\n# a note\n    'count': '',\n}\n",
                                              "src/use_hashed.py", 4, "a name"),
            "a string over lines": ("src/text.py", "TEXT = \"\"\"\n    none\n\"\"\"\n", "src/use_text.py", 4, "a name"),
            "a backslash": ("src/slash.py", "TOTAL = 1 + \\\n    ''\n", "src/use_slash.py", 4, "a name"),
            "a table's later entry": ("src/count.py", "def count_of():\n    return ''\n",
                                      "src/use_entries.py", 4, "a name"),
            "a reference in a table": ("src/serve.py", "def serve(key, text):\n    return HANDLERS[key](text or '')\n",
                                       "src/handle.py", 2, "a caller of"),
            "unrelated": ("src/far.py", "def far():\n    return 2\n", "src/use_string.py", 4, None)}
        for name, (path, text, cited, line, said) in cases.items():
            with self.subTest(name):
                support.git(work, "reset", "-q", "--hard", base)
                head = commit({path: text})
                row = {"path": cited, "line": line, "summary": "a text count is no int"}
                reach = supervisor.reaches(row, build_run.round_words(supervisor.tools.git, str(work), base, head), head)
                self.assertEqual(bool(reach), said is not None, reach)
                if said:
                    self.assertIn(said, reach[0])
        # A hunk that starts inside a statement names no binding: the delta is unknown, and reaches all.
        cut = "diff --git a/t.py b/t.py\n--- a/t.py\n+++ b/t.py\n@@ -3 +3 @@\n     'a': 1,\n-    'count': 3,\n+    'count': '',\n"
        with patch_family(build_run, "_read", return_value=cut):
            self.assertIsNone(build_run.round_words(["git"], str(work), base, base))

    def test_a_ruling_clears_no_gate_blocker(self):
        """Review of sd:10286: the review gate's own blocker (a response past its byte limit, a finding it could
        not place) names no code a ruling judged. A reject of it records nothing, and its repeat still blocks:
        the omitted evidence may hold a real blocker."""
        self.press()
        supervisor = self.supervisor()
        head = "a" * 40
        rows = [{"path": "<review-response>", "line": None, "severity": "high", "family": "correctness",
                 "summary": "response exceeds the declared byte limit; omitted evidence may contain blocking findings"},
                {"path": "<unknown>", "line": None, "summary": "a finding with no place"}]
        for number, row in enumerate(rows, 1):
            supervisor.rule(number, row, "reject", "no failing input", head, "example/repo", ["work.txt"], ["far.py"])
        self.assertEqual(self.rebuttals(), [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM state WHERE kind = 'checkpoint' AND "
                                         "key LIKE 'build-run-ruled:%'").fetchone()[0], 0)
        for body in self.decisions():
            self.assertIn("not applied: the review gate's own blocker", body)
        answer = {"status": "blocking", "blockers": rows}
        self.assertEqual(supervisor.settled(answer, head), answer)

    def test_a_ruling_clears_only_its_own_place(self):
        """Review of sd:10286: a finding with the ruled blocker's file and words at another line is another
        defect, and it still parks the run."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("moved2",))
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("work.txt:5 a later", self.latest()["detail"])

    def test_a_round_file_rewritten_after_the_rulings_clears_nothing(self):
        """Review of sd:10286, a hub fault: the review after the ruling round rewrote the round's blockers, and
        a replay maps ruling 2 onto the new blocker 2. The ruling is read as the blocker it ruled."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2",))
        self.assertEqual(ended.get("step"), "enqueued", ended)
        again = self.supervisor()
        head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
        other = {"path": "work.txt", "line": 7, "summary": "an unresolved defect"}
        again.round_file.write_text(json.dumps([{"path": "work.txt", "line": 1, "summary": "a blocker"}, other]))
        answer = again.settled({"status": "blocking", "blockers": [other]}, head)
        self.assertEqual((answer["status"], answer["blockers"]), ("blocking", [other]))

    def test_a_ruling_rebuttal_names_the_files_the_branch_changes(self):
        """Review of sd:10286: as a follow-up's rebuttal does, a ruling's rebuttal lists each file the branch
        changes, so a later change to a caller there lapses it in the lane."""
        self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                           {"blocker": 2, "ruling": "reject", "reason": "no failing input"}])
        (proposal,) = self.rebuttals()
        self.assertIn("work.txt", proposal["findings"][0]["raw_finding"]["instances"])

    def test_the_ruling_brief_carries_each_blockers_evidence(self):
        """Review of sd:10286: the builder rules on the failing input, so the brief names it, on one line."""
        self.press()
        """Class pass: quoted as JSON, so a failing input's own whitespace reaches the builder unchanged, and
        a cut one says so."""
        supervisor = self.supervisor()
        said = supervisor.numbered([{"path": "a.py", "line": 3, "summary": "s", "evidence": "run  x\n\tit fails "}])
        self.assertEqual(said, '1. a.py:3 s (evidence, a JSON string: "run  x\\n\\tit fails ")')
        long = supervisor.numbered([{"path": "a.py", "line": 3, "summary": "s",
                                     "evidence": "é" * (build_run.EVIDENCE_MAX + 5)}])
        self.assertIn(f"its first {build_run.EVIDENCE_MAX} of {build_run.EVIDENCE_MAX + 5} characters", long)
        self.assertEqual(supervisor.numbered([{"path": "a.py", "line": 3, "summary": "s", "evidence": " \n"}]),
                         "1. a.py:3 s")

    def test_a_ruling_clears_only_the_blocker_it_ruled_word_for_word(self):
        """Class pass on sd:10286: a ruling acts on the blocker itself, no folded copy. A finding at the ruled
        file and line that differs in its words' case or whitespace, its class, its instances or its evidence
        is another claim and still blocks; the same record clears."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2",))
        self.assertEqual(ended.get("step"), "enqueued", ended)
        again = self.supervisor()
        head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
        (ruled,) = [json.loads(body) for (body,) in self.db.execute(
            "SELECT body FROM state WHERE kind = 'checkpoint' AND key LIKE 'build-run-ruled:%'")]
        self.assertEqual(again.settled({"status": "blocking", "blockers": [dict(ruled)]}, head)["status"], "advisory")
        for name, other in {"case": {"summary": ruled["summary"].upper()},
                            "whitespace": {"summary": " ".join(ruled["summary"].split())},
                            "class": {"family": "security"}, "instances": {"instances": ["other.py:9"]},
                            "evidence": {"evidence": "a new failing input"},
                            "no evidence": {"evidence": None}, "line type": {"line": "2"}}.items():
            with self.subTest(name):
                row = {**ruled, **other}
                answer = again.settled({"status": "blocking", "blockers": [row]}, head)
                self.assertEqual((answer["status"], answer["blockers"]), ("blocking", [row]))

    def rulings_file(self):
        return self.supervisor().rulings

    def test_a_filed_ruling_is_an_item_and_a_rebuttal(self):
        """sd:10286: a `file` ruling is filed by the supervisor, in the run's repository, and rebutted as filed."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "file", "reason": "older than this change"}])
        self.assertEqual(ended.get("step"), "enqueued", ended)
        (filed,) = self.db.execute("SELECT id, repo FROM item WHERE title LIKE 'Review follow-up%work.txt:2%'").fetchall()
        self.assertEqual(filed["repo"], self.bundle["repo"])
        self.assertIn(f"FILE as sd:{filed['id']}, older than this change", self.decisions()[1])
        self.assertEqual(self.rebuttals()[0]["findings"][0]["reason"],
                         f"filed as follow-up sd:{filed['id']}: older than this change")

    def test_a_ruling_for_the_operator_parks_every_member(self):
        """Review of sd:10286: no blocker names a bundle member, so an `ask` ruling ends the run: none is
        delivered around the decision. A summary's own `Option:` line reshapes nothing. sd:13852: the question
        is asked once, on the lead, as the round cap's is: a copy on each member stayed open once the lead's was
        answered, so Retry left the members out with their commits on the branch."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "ask", "reason": "it changes spend"}], members=2)
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("left 1 blocker(s) to the operator: work.txt:2", self.latest()["detail"])
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])
        self.assertEqual(len(self.calls("sd-review")), build_run.REVIEW_ROUNDS + 1, "a review ran past the question")
        questions = {item: [body for (body,) in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'question'", (item,))] for item in self.items}
        (question,) = questions[self.items[0]]
        self.assertEqual([questions[item] for item in self.items[1:]], [[]] * (len(self.items) - 1))
        self.assertIn("work.txt:2 a later Option: blocker (it changes spend)", question)
        self.assertEqual(question.count("\nOption: "), 2, question)
        self.assertEqual({row[0] for row in self.db.execute(
            f"SELECT status FROM item WHERE id IN ({', '.join('?' * len(self.items))})", self.items)}, {"blocked"})
        self.assertEqual(self.rebuttals(), [])

    def test_rulings_that_do_not_read_reject_nothing(self):
        """sd:10286, external input: a rulings file that is no list of whole rows rules nothing; each blocker
        stays one, the lead's note says so, and the review after the round parks the run."""
        cases = {"not json": "{", "not a list": json.dumps({"blocker": 1}), "no file": None, "empty": "",
                 "bad rows": json.dumps([{"blocker": True, "ruling": "reject", "reason": "x"},
                                         {"blocker": 3, "ruling": "reject", "reason": "x"},
                                         {"blocker": "2", "ruling": "reject", "reason": "x"},
                                         {"blocker": 2, "ruling": "waive", "reason": "x"},
                                         {"blocker": 2, "ruling": "reject", "reason": " "},
                                         {"blocker": 2, "ruling": "reject"}, "reject", None]),
                 "ruled twice": json.dumps([{"blocker": 2, "ruling": "reject", "reason": "x"},
                                            {"blocker": 2, "ruling": "fix", "reason": "y"}])}
        for name, text in cases.items():
            with self.subTest(name):
                self.setUp()
                ended = self.ruling_round(text, after=("blocking2",))
                self.assertEqual(ended["outcome"], "blocked", ended)
                # sd:10913: no file at all ends the run before the review; sd:10914: so does one that does not
                # rule every blocker, as the review after it may omit one.
                self.assertIn("the ruling round wrote no rulings file" if name == "no file" else
                              "do not rule every blocker", self.latest()["detail"])
                self.assertEqual(len(self.calls("sd-review")), build_run.REVIEW_ROUNDS + 1)
                self.assertFalse(self.supervisor().rulings_applied())
                self.assertEqual((self.decisions(), self.rebuttals()), ([], []))

    def test_a_ruling_round_that_writes_no_rulings_file_delivers_nothing(self):
        """sd:10913: the ruling round wrote no rulings file and the review after it omitted the blockers. The
        run delivered; it now ends blocked before that review, and no review is spent."""
        R = build_run.REVIEW_ROUNDS
        ended = self.ruling_round(None, after=("clean",))
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("the ruling round wrote no rulings file", self.latest()["detail"])
        self.assertEqual(len(self.calls("sd-review")), R + 1, "a review ran after the missing rulings")
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_a_rulings_file_that_leaves_a_blocker_unruled_delivers_nothing(self):
        """sd:10914: a rulings file that ruled blocker 1 alone read as applied; the review after it omitted
        blocker 2 and the run delivered it unruled, and the lane reuses that pass (sd:10919). Each blocker
        needs a ruling that reads: else the run ends blocked before that review, none applied, no mark."""
        R = build_run.REVIEW_ROUNDS
        ended = self.ruling_round([{"blocker": 1, "ruling": "reject", "reason": "no failing input"}],
                                  after=("clean",))
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("no single ruling for blocker(s) 2", self.latest()["detail"])
        self.assertEqual(len(self.calls("sd-review")), R + 1, "a review ran after the unruled blocker")
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])
        self.assertEqual((self.decisions(), self.rebuttals()), ([], []))
        again = self.supervisor()
        self.assertFalse(again.rulings_applied(), "a round with an unruled blocker reads as applied")
        # A later walk reads the same file and stays blocked: the mark is never written around it.
        head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
        self.assertIsNotNone(again.ruled(head))
        self.assertEqual(again.ending[0], "blocked")
        self.assertFalse(again.rulings_applied())

    def test_rulings_for_round_blockers_that_do_not_read_apply_nothing(self):
        """sd:10914, class pass: a round file lost or not JSON reads as no blocker, so an empty rulings list
        ruled them all. The round's blockers must read, else nothing applies and no mark is written."""
        for name, text in {"no round file": None, "not json": "{", "empty list": "[]"}.items():
            with self.subTest(name):
                self.setUp()
                self.ruling_round([], after=("clean",))
                again = self.supervisor()
                again.round_file.unlink(missing_ok=True)
                if text is not None:
                    again.round_file.write_text(text)
                again.rulings.write_text("[]")
                head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
                self.assertIsNotNone(again.ruled(head))
                self.assertEqual(again.ending[0], "blocked")
                self.assertIn("the round's blockers did not read", again.ending[1])
                self.assertFalse(again.rulings_applied())

    def test_applied_rulings_walked_again_review_as_usual(self):
        """sd:10913: a later walk at the same count, the applied rulings file gone, is no missing file."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}])
        self.assertEqual(ended.get("step"), "enqueued", ended)
        again = self.supervisor()
        head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
        self.assertFalse(again.rulings.exists())
        self.assertIsNone(again.ruled(head))

    def test_applied_rulings_clear_no_later_round_at_the_same_head(self):
        """Review of sd:10913: the applied mark named the commit alone, so a later blocking round at that same
        head, whose ruling round wrote no file, read as applied and reviewed as usual. It names the round."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}])
        self.assertEqual(ended.get("step"), "enqueued", ended)
        again = self.supervisor()
        self.assertTrue(again.rulings_applied())
        head = again.round_head()
        # A later blocking round at the same commit, as `blocked_round` records it.
        record_state(self.db, "checkpoint", key=f"{build_run.ROUND_HEAD}{again.row['build']}", body=head)
        self.assertEqual(again.round_head(), head)
        self.assertFalse(again.rulings_applied(), "a later round's missing rulings read as applied")

    def test_a_reason_is_one_bounded_line(self):
        """sd:10286, long input: a reason is folded and cut before it is a note or a rebuttal."""
        self.ruling_round([{"blocker": 1, "ruling": "reject", "reason": "é" * 5000},
                           {"blocker": 2, "ruling": "fix", "reason": "y"}])
        self.assertEqual(self.rebuttals()[0]["findings"][0]["reason"], "é" * build_run.REASON_MAX)

    def test_a_rulings_file_from_before_the_round_is_not_this_rounds(self):
        """sd:10286, a stale value: a rulings file an earlier round left is gone before the ruling child
        starts, so a builder that writes none rejects nothing, and delivers nothing (sd:10913)."""
        self.press()
        self.supervisor().logs.mkdir(parents=True, exist_ok=True)
        self.rulings_file().write_text(json.dumps([{"blocker": 1, "ruling": "reject", "reason": "stale"}]))
        R = build_run.REVIEW_ROUNDS
        self.write_pr()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 2))], sd_review=[*["blocking"] * (R + 1), "clean"])
        self.assertEqual(self.supervisor().run().get("outcome"), "blocked")
        self.assertIn("the ruling round wrote no rulings file", self.latest()["detail"])
        self.assertEqual((self.decisions(), self.rebuttals()), ([], []))

    def test_rulings_walked_twice_are_written_once(self):
        """sd:10286, a step run twice: a second supervisor that applies the same rulings at the same head, its
        marks gone, writes no second note, item or rebuttal."""
        ended = self.ruling_round([{"blocker": 1, "ruling": "file", "reason": "older"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no input"}])
        self.assertEqual(ended.get("step"), "enqueued", ended)
        again = self.supervisor()
        head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
        (self.plans / "rulings.txt").replace(again.rulings)
        self.assertIsNone(again.ruled(head))
        self.assertEqual((len(self.decisions()), len(self.rebuttals())), (2, 2))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM item WHERE title LIKE 'Review follow-up%'").fetchone()[0], 1)

    def test_a_check_blocker_takes_no_rebuttal(self):
        """sd:10286: a blocker that is no review finding (an enqueue check, line "-") is noted, never rebutted
        or filed: no review reads a rebuttal for it."""
        self.press()
        supervisor = self.supervisor()
        supervisor.rule(1, {"path": "enqueue check", "line": "-", "summary": "the title is long"}, "file", "x",
                        "a" * 40, "example/fixture")
        self.assertEqual(len(self.decisions()), 1)
        self.assertEqual(self.rebuttals(), [])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM item WHERE title LIKE 'Review follow-up%'").fetchone()[0], 0)

    def test_fix_rounds_past_the_third_escalate(self):
        """Pack sd:9264: early fix rounds run on the bundle's model; later ones run on the strongest model
        (sd:10192), with no class added to the brief (sd:14520); a bundle that is not all mechanical runs every
        call at high effort (sd:14540) and the park stays."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), self.fixed_ruling()],
                  sd_review=["blocking"] * (R + 2))
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertEqual(len(self.calls("sd-review")), R + 2, "the park moved")
        calls = [call["argv"] for call in self.calls("claude")]
        self.assertEqual([argv[argv.index("--effort") + 1] if "--effort" in argv else None for argv in calls],
                         ["high"] * len(calls), "a builder call does not run at high effort")
        fixes = calls[1:]
        models = [argv[argv.index("--model") + 1] for argv in fixes]
        E = build_run.ESCALATE_AFTER
        self.assertLess(E, R, "no fix escalates before the park (sd:10111)")
        self.assertEqual(models[:E], ["opus"] * E, "an early round escalated")
        self.assertEqual(models[E:], [build_run.STRONGEST] * (R + 1 - E), "a late round did not escalate")
        prompts = [argv[argv.index("-p") + 1] for argv in fixes]
        self.assertFalse(any("name the class" in prompt for prompt in prompts))
        escalated = [body for (body,) in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))
                     if "escalated" in body]
        self.assertEqual(len(escalated), 1, "the escalation is not recorded once on the run's item")

    def test_an_all_mechanical_bundle_runs_at_medium_effort_until_its_fixes_escalate(self):
        """sd:16452: an all-mechanical bundle builds and first fixes at medium effort, whatever model it claimed;
        the escalated fix, and the opus call that replaces a refused one, run at high. A mixed bundle stays high."""
        for kinds, model, effort in ((("mechanical", "mechanical"), None, "medium"),
                                     (("mechanical", "mechanical"), "opus", "medium"),
                                     (("mechanical", "normal"), None, "high")):
            with self.subTest(kinds=kinds, model=model):
                self.setUp()
                with patch_family(build, "build_model", return_value=model):
                    self.press(2, kinds=kinds)
                self.write_pr()
                self.plan(claude=["pass", "fix1", "rate_limited", "fix2"], sd_review=["blocking", "blocking", "clean"])
                self.assertEqual(self.supervisor().run().get("step"), "enqueued")
                calls = [call["argv"] for call in self.calls("claude")]
                self.assertEqual([argv[argv.index("--effort") + 1] for argv in calls], [effort, effort, "high", "high"])

    def fallback_notes(self):
        return [body for (body,) in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))
                if "allowance is used up" in body]

    def test_an_escalated_fix_at_a_usage_limit_runs_again_on_opus(self):
        """Operator 2026-12-17 (sd:14590): with Fable's allowance used up the escalated round was released
        again and again. Refused on fable, the round runs once more on opus at the same effort, and says so."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "rate_limited", "fix2"], sd_review=["blocking", "blocking", "clean"])
        self.assertEqual(self.supervisor().run().get("step"), "enqueued")
        calls = [call["argv"] for call in self.calls("claude")]
        self.assertEqual([argv[argv.index("--model") + 1] for argv in calls],
                         ["opus", "opus", build_run.STRONGEST, "opus"])
        self.assertEqual(calls[3][calls[3].index("--effort") + 1], "high")
        self.assertEqual(calls[3][calls[3].index("-p") + 1], calls[2][calls[2].index("-p") + 1], "another brief")
        self.assertEqual(calls[3][calls[3].index("--resume") + 1], "session-fixture")
        notes = self.fallback_notes()
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("fix round ran on opus: fable's allowance is used up", notes[0])

    def test_an_escalated_fix_refused_on_opus_too_releases(self):
        """Sd:14590: an account-wide limit refuses the opus call as well: the run releases as a limit did."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "rate_limited", "rate_limited"], sd_review=["blocking", "blocking"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        models = [argv[argv.index("--model") + 1] for argv in (call["argv"] for call in self.calls("claude"))]
        self.assertEqual(models, ["opus", "opus", build_run.STRONGEST, "opus"], "not one opus call, then release")
        self.assertEqual(len(self.fallback_notes()), 1)

    def test_an_opus_fallback_does_not_apply_the_refused_rulings(self):
        """Review of sd:14590: the fable ruling round wrote rulings, then met the limit; the opus call that
        ran after it wrote none, and the supervisor applied fable's as if opus had ruled them."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.write_pr()
        (self.plans / "rulings.txt").write_text(json.dumps([
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "no failing input"}]))
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), "rule_limited", "fixz"],
                  sd_review=[*["blocking"] * R, "blocking2", "clean"])
        self.supervisor().run()
        models = [argv[argv.index("--model") + 1] for argv in (call["argv"] for call in self.calls("claude"))]
        self.assertEqual(models[-2:], [build_run.STRONGEST, "opus"])
        self.assertEqual(self.decisions(), [], "rulings the refused call left were applied")
        self.assertEqual(self.rebuttals(), [])

    def test_review_rounds_cap_is_two(self):
        """Operator 2026-11-23 (sd:10128, sd:10286): two rounds with blockers, then the ruling round: a park
        after 4 reviews."""
        self.assertEqual(build_run.REVIEW_ROUNDS, 2)
        self.assertEqual(build_run.ESCALATE_AFTER, 1)

    def test_review_rounds_rule_reaches_the_builder(self):
        """Pack sd:9584: the brief asks for a failure table on a parser or event matching."""
        self.assertIn("a parser, a journal or event matching", build_run.BRIEF)

    def test_the_brief_lists_the_blocker_classes_reviews_found_most(self):
        """sd:9770: the brief carries the classes recorded review rounds found most, top first, with counts."""
        self.press()
        item = self.items[0]
        for _ in range(2):
            add_note(self.db, item, "comment", build.ROUND_BLOCKERS + "- a.py:3 a race between two writers\n"
                     "- b.py:4 a retry charges the cost twice")
        add_note(self.db, item, "comment", build.ROUND_BLOCKERS + "- c.py:1 a race on the lease")
        add_note(self.db, item, "comment", "Some other comment about a stale head")
        old = add_note(self.db, item, "comment", build.ROUND_BLOCKERS + "- d.py:1 a stale head")
        self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:00+00:00' WHERE id = ?", (old,))
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        race = "- two writers or a read-then-write that another process can interleave (3)"
        retry = "- a step run twice: a retry or replay that writes or charges again (2)"
        self.assertIn("Before the first review, check the change against the blocker classes", prompt)
        self.assertIn(race, prompt)
        self.assertIn(retry, prompt)
        self.assertLess(prompt.index(race), prompt.index(retry), "the most found class comes first")
        self.assertNotIn("went stale", prompt, "neither an old round nor another note counts")

    def test_the_brief_carries_the_blocker_classes_that_came_back_on_the_files_its_items_name(self):
        """sd:16454: a class two rounds or more found on a file an item names is in the brief, its newest text
        quoted, under the length cap. One round, another file, another repository or an old round adds nothing."""
        self.press()
        item = self.items[0]
        self.db.execute("UPDATE item SET body = ? WHERE id = ?", (json.dumps({"text": "Fix parse.py and `lib/b.py`."}), item))
        repo = self.db.execute("SELECT repo FROM item WHERE id = ?", (item,)).fetchone()[0]
        other = create_item(self.db, kind="task", title="Elsewhere", status="done", repo=None)
        supervisor = self.supervisor()

        def round_of(text, on=item):
            return add_note(self.db, on, "comment", build.ROUND_BLOCKERS + text)

        round_of("- lib/parse.py:3 a retry charges twice\n- lib/parse.py:9 a retry writes twice")
        round_of("- lib/b.py:None a stale head (class staleness; instances: lib/retry.py:1)")
        round_of("- lib/c.py:4 a retry charges twice\n- lib/parser.py:4 a retry charges twice\nsome gate output")
        round_of("- lib/c.py:4 a retry charges twice\n- lib/parser.py:4 a retry charges twice")
        round_of("- lib/b.py:7 a stale head", on=other)
        old = round_of("- lib/b.py:7 a stale head")
        self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:00+00:00' WHERE id = ?", (old,))
        self.assertNotIn("came back", build_run.BRIEF.format(**supervisor.brief()), f"one round in {repo} each")

        round_of("- lib/parse.py:5 the retry {again} " + "é" * 5000)
        prompt = build_run.BRIEF.format(**supervisor.brief())
        lessons = [line for line in prompt.splitlines() if line.startswith("- lib/")]
        self.assertEqual(len(lessons), 1, lessons)
        self.assertTrue(lessons[0].startswith(
            "- lib/parse.py: a step run twice: a retry or replay that writes or charges again (2 rounds); "
            "newest: the retry {again} é"), lessons[0])
        self.assertLessEqual(len(lessons[0]), build_run_base.LESSON_CHARS)

        for name in range(9):
            for _ in range(2):
                round_of(f"- lib/m{name}/parse.py:5 a stale head")
        lines = [line for line in build_run.BRIEF.format(**supervisor.brief()).splitlines() if line.startswith("- lib/")]
        self.assertEqual(len(lines), build_run_base.LESSONS_TOP)

    def test_the_brief_names_the_rule_tests_the_gate_always_runs(self):
        """sd:13937: 15 of 24 gate failures after a clean review named a rule test the builder never ran.
        The brief names each test module the worktree marks always-run, and none for a repo with none."""
        self.press()
        supervisor = self.supervisor()
        self.assertEqual(supervisor.brief()["rules"], "")
        tests = supervisor.work / "tests"
        tests.mkdir(parents=True, exist_ok=True)
        (tests / "test_caps.py").write_text("# select-tests: always-run\nimport unittest\n")
        (tests / "test_names.py").write_text("x = 1\n# select-tests: always-run  \n")
        (tests / "test_other.py").write_text("# select-tests: always-run, not this one\n")
        (tests / "sd_db").mkdir()
        (tests / "sd_db" / "test_marks.py").write_text("# select-tests: always-run\n")
        prompt = build_run.BRIEF.format(**supervisor.brief())
        self.assertIn("python3 -m unittest tests.sd_db.test_marks tests.test_caps tests.test_names\n", prompt)
        self.assertIn("after each merge of main", " ".join(prompt.split()), "main can tighten a rule (sd:15149)")
        self.assertNotIn("test_other", prompt)

    def test_a_precheck_that_runs_the_rule_tests_replaces_their_own_line(self):
        """sd:15612: `make precheck` here runs each always-run module, so naming them again ran them twice. A
        Makefile whose precheck runs no such runner keeps the line."""
        self.press()
        supervisor = self.supervisor()
        (supervisor.work / "tests").mkdir(parents=True, exist_ok=True)
        (supervisor.work / "tests" / "test_caps.py").write_text("# select-tests: always-run\n")
        makefile = supervisor.work / "Makefile"
        for body, named in (("check:\n\tpython3 .github/scripts/run-precheck.py\nprecheck: lint\n\tmypy .\n", True),
                            ("precheck: lint audit\n\tpython3 .github/scripts/run-precheck.py\n", False)):
            with self.subTest(body=body):
                makefile.write_text(body)
                rules = " ".join(supervisor.rules().split())
                self.assertEqual("python3 -m unittest" in rules, named)
                self.assertIn("after each merge of main", rules, "main can tighten a rule (sd:15149)")
        makefile.write_bytes(b"\xff\nprecheck:\n\trun-precheck.py\n")
        self.assertIn("python3 -m unittest tests.test_caps", supervisor.rules(), "an unreadable Makefile drops nothing")

    def test_an_item_with_a_jira_key_opens_its_pull_request_body_with_it(self):
        """sd:14911: a new pull request's body opens with one line naming the item's Jira key; the branch stays
        `build/sd-N`. The brief says so, and a body that leaves the key out is a fix round before any review."""
        self.press()
        self.db.execute("UPDATE item SET external_id = 'jira:EX-12' WHERE id = ?", (self.items[0],))
        self.write_pr(body="Second half of EX-123 (step 2)\n\n## Summary\n\nEX-12 follows.\n")
        self.plan(claude=["pass", "fix"], sd_review=["clean"])
        supervisor = self.supervisor()
        self.assertIn(f"names the Jira key of each item you deliver, EX-12 (sd:{self.items[0]}),",
                      build_run.BRIEF.format(**supervisor.brief()))
        self.assertRegex(supervisor.row["branch"], r"^build/sd-[0-9]+$")
        supervisor.run()
        fix = self.calls("claude")[1]["argv"]
        self.assertIn("the body's first line names no EX-12:", fix[fix.index("-p") + 1])
        self.assertEqual(self.calls("sd-review"), [])

    def test_a_body_that_opens_with_the_jira_key_goes_to_review(self):
        self.press()
        self.db.execute("UPDATE item SET external_id = 'jira:EX-12' WHERE id = ?", (self.items[0],))
        self.write_pr(body="\nSecond half of EX-12 (step 2)\n\n## Summary\n")
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual((ended.get("step"), len(self.calls("claude"))), ("enqueued", 1), ended)

    def test_a_jira_key_inside_a_longer_identifier_does_not_open_the_body(self):
        """sd:15331: `xEX-12` and `EX-12b` name another thing, and passed as the item's key."""
        self.press()
        self.db.execute("UPDATE item SET external_id = 'jira:EX-12' WHERE id = ?", (self.items[0],))
        supervisor = self.supervisor()
        with mock.patch.object(supervisor, "cited", return_value={self.items[0]}):
            for first in ("xEX-12", "éEX-12", "A_EX-12", "A-EX-12", "EX-123", "EX-12b", "EX-12_b", "EX-12-b", "EX-12é"):
                with self.subTest(first=first):
                    self.assertEqual(len(supervisor.unkeyed("HEAD", f"Half of {first} (step 2)\n")), 1)
            for first in ("EX-12", "(EX-12)", "[EX-12](https://example.test/browse/EX-12)", "EX-12, EX-13", "EX-12's",
                          "EX-12.", "EX-12: a", "EX-12-", "EX-12b of EX-12"):
                with self.subTest(first=first):
                    self.assertEqual(supervisor.unkeyed("HEAD", f"{first}\n"), [])

    def test_a_brief_with_no_jira_key_asks_for_no_opening_line(self):
        self.press()
        self.assertEqual(self.supervisor().brief()["jira"], "")

    def test_a_brief_with_no_recorded_round_has_no_checklist(self):
        """sd:9770: no recorded blocker, no checklist."""
        self.press()
        self.assertEqual(self.supervisor().brief()["checklist"], "")

    def test_a_blocked_round_records_its_blockers_for_the_checklist(self):
        """sd:9770: each blocked round notes its blockers on the lead, once, as the checklist's record."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix"], sd_review=["blocking", "clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        notes = [body for (body,) in self.db.execute("SELECT body FROM note WHERE item = ? AND body LIKE ?",
                                                     (self.items[0], build.ROUND_BLOCKERS + "%"))]
        self.assertEqual(notes, [build.ROUND_BLOCKERS + "- work.txt:1 a blocker (class correctness; instances: src.py:1)"])

    def design(self, body):
        """A builder commit that adds a docs/work design.md with no failure table, and `body` as the PR body."""
        (self.plans / "extra.json").write_text(json.dumps({"files": {
            "docs/work/2026-11-21-example/design.md": b"# Example\n\nitem: sd:1\n\nSteps move state.\n".hex()}}))
        self.press()
        self.write_pr(body=body)
        self.plan(claude=["extra"], sd_review=["clean"])

    def test_a_state_moving_change_with_no_failure_table_does_not_reach_review(self):
        """sd:9770: a change with a docs/work design.md and no failure table never starts review; the refusal
        names the rule."""
        self.design("## Summary\n\nx\n\n## Test plan\n\ny\n")
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.calls("sd-review"), [], "no review ran")
        self.assertIn("failure table", self.latest()["detail"])
        self.assertIn("WORKFLOW.md, Review rounds", self.latest()["detail"])
        fix = self.calls("claude")[1]["argv"]
        self.assertIn("docs/work/2026-11-21-example/design.md", fix[fix.index("-p") + 1])

    def untabled_body_blocks(self, table):
        """Review of sd:9770: a table is a header naming the five columns and at least one data row."""
        self.design(f"## Summary\n\n{table}\n## Test plan\n\ny\n")
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.calls("sd-review"), [], "no review ran")

    def test_prose_naming_the_columns_is_no_failure_table(self):
        self.untabled_body_blocks("Each step needs state, failure, recovery and test.\n")

    def test_a_header_with_no_rows_is_no_failure_table(self):
        self.untabled_body_blocks("```\n| Step | State moved | Failure | Recovery | Test |\n"
                                  "| --- | --- | --- | --- | --- |\n```\n")

    def test_a_table_is_a_header_and_a_data_row(self):
        header = "| Step | State moved | Failure | Recovery | Test |\n"
        row = "| write | note | crash | replay | test_x |\n"
        plain = "step   | state moved | failure | recovery | test\nwrite  | note        | crash   | replay   | test_x\n"
        for text, expected in (("Each step needs state, failure, recovery and test.", False), (header, False),
                               (header + "| --- | --- | --- | --- | --- |\n", False),
                               (header + "| --- | --- | --- | --- | --- |\n" + row, True), (header + row, True),
                               (plain, True), (header + "\n" + row, False),
                               # pack sd:9866: a data row fills the five columns, not one cell or a lone pipe.
                               (header + "| --- | --- | --- | --- | --- |\n| write |\n", False),
                               (header + "|\n", False), (header + "write | note\n", False)):
            with self.subTest(text=text):
                self.assertIs(build_run.failure_table(text), expected)

    def test_a_state_moving_change_with_a_failure_table_reaches_review(self):
        """sd:9770: the same change with the table in the body is reviewed and enqueued."""
        self.design("## Summary\n\nx\n\n```\n| Step | State moved | Failure | Recovery | Test |\n"
                    "| --- | --- | --- | --- | --- |\n| write | note | crash | replay | test_x |\n```\n\n"
                    "## Test plan\n\ny\n")
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(self.calls("sd-review")), 1)

    def names_design(self, item, path="docs/work/2026-12-01-parent/design.md"):
        """Make `item` a mechanism item: its body names a design (sd:15879), by default one the tree does not hold."""
        self.db.execute("UPDATE item SET body = ? WHERE id = ?", (json.dumps({"Design": path}), item))

    def test_a_new_mechanism_needs_a_failure_table_before_round_1(self):
        """sd:11508: a member that names a docs/work design (sd:15879) reaches no review without a failure table, even with no
        docs/work design.md; the body's table lets it through."""
        self.press()
        self.names_design(self.items[0])
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.calls("sd-review"), [], "no review ran")
        self.assertIn(f"sd:{self.items[0]} adds a new mechanism", self.latest()["detail"])

    def test_a_new_mechanism_with_a_failure_table_reaches_review(self):
        self.press()
        self.names_design(self.items[0])
        self.write_pr(body=f"## Summary\n\nx\n\n```\n{self.TABLE}```\n\n## Test plan\n\ny\n")
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)

    TABLE = "| Step | State moved | Failure | Recovery | Test |\n| --- | --- | --- | --- | --- |\n| w | n | c | r | t |\n"

    def blocked_twice(self, body):
        """Two blocking review rounds, then a clean one, with `body` as the PR body throughout."""
        self.press()
        self.write_pr(body=body)
        self.plan(claude=["pass", "fix", "fix", "fix", "fix"], sd_review=["blocking", "blocking", "clean"])
        return self.supervisor().run()

    def test_after_two_blocking_rounds_a_table_free_body_is_reviewed_and_enqueued(self):
        """sd:14520, operator ruling (fleet sd:14514): the failure-table gate from an item's 2nd blocking round
        (sd:12832) is gone, so a body with no table is reviewed a third time and enqueued."""
        ended = self.blocked_twice("## Summary\n\nx\n\n## Test plan\n\ny\n")
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(self.calls("sd-review")), 3)
        for call in self.calls("claude")[1:]:
            self.assertNotIn("failure table", call["argv"][call["argv"].index("-p") + 1])

    def test_precheck_fix_rounds_count_no_review_round(self):
        """sd:12987: an enqueue check that sends the head back runs no review, so it is no blocking review
        round: after two of them the head is reviewed and enqueued."""
        self.press()
        self.write_pr()
        refusals = [["the title is long"], ["the title is long"]]
        self.plan(claude=["pass", "fix", "fix", "fix"], sd_review=["clean"])
        ended = self.supervisor(checked=lambda *a: refusals.pop(0) if refusals else []).run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(self.calls("sd-review")), 1)
        self.assertEqual(self.latest()["review_round"] or 0, 0)

    def test_precheck_fix_rounds_are_bounded(self):
        """sd:12987: a precheck that refuses every head still ends the run, as review rounds did."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix"], sd_review=["clean"])
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = self.supervisor(checked=lambda *a: ["the title is long"]).run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("the title is long", self.latest()["detail"])
        self.assertEqual(self.calls("sd-review"), [])
        self.assertEqual(len(self.calls("claude")), 3, "the build, then REVIEW_ROUNDS + 1 fixes")

    def test_a_new_mechanism_takes_the_table_of_the_design_it_rides_with(self):
        """Lead review of sd:11216: a mechanism lead takes the design it waits on into its claim
        (`build.claim`), and that design's design.md names the design item, not the mechanism; its table counts."""
        self.press(count=2)
        mechanism, design = self.items
        self.names_design(mechanism)
        self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps({"blocked_by": [design]}), mechanism))
        (self.plans / "extra.json").write_text(json.dumps({"files": {
            "docs/work/2026-12-03-example/design.md": f"# Example\n\nitem: sd:{design}\n\n{self.TABLE}".encode().hex()}}))
        self.write_pr()
        self.plan(claude=["extra"], sd_review=["clean"])
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            self.supervisor().run()
        self.assertNotIn("adds a new mechanism", self.latest().get("detail") or "")
        self.assertEqual(len(self.calls("sd-review")), 1, "review ran")

    def test_a_slice_takes_the_table_of_the_design_it_names(self):
        """sd:15879: a slice names its parent's design, whose `item:` line holds another item; its table counts, and
        that design with no table does not."""
        path = "docs/work/2026-12-03-example/design.md"
        self.press()
        self.names_design(self.items[0], path)
        for table, bare in ((self.TABLE, []), ("Steps move state.\n", [f"sd:{self.items[0]} adds a new mechanism"])):
            with self.subTest(table=bool(table)):
                text = f"# Example\n\nitem: sd:999999\n\n{table}"
                with mock.patch.object(build_run_lane, "_read", return_value=f"{path}\0"), \
                        mock.patch.object(build_run_lane, "_read_bytes", return_value=text.encode()):
                    said = build_run_lane.unplanned(self.db, self.items, "", ["git"], "head")
                self.assertEqual([line.split(" (")[0] for line in said], bare)

    def test_one_named_designs_table_clears_no_other_named_design(self):
        """Review of sd:15879: an item naming two designs passed on the table of one, by its folder or by its `item:`
        line. Each needs its own; a named design the head does not hold takes no other's table."""
        first, second = (f"docs/work/2026-12-0{day}-example/design.md" for day in (3, 4))
        self.press()
        item = self.items[0]
        self.names_design(item, f"{first} and {second}")
        bare, tabled = "Steps move state.\n", f"item: sd:999999\n\n{self.TABLE}"
        own = f"item: sd:{item}\n\n{self.TABLE}"
        for tree, refused in (({first: tabled, second: tabled}, False), ({first: tabled, second: bare}, True),
                              ({first: bare, second: tabled}, True), ({first: own, second: bare}, True),
                              ({first: tabled}, True), ({first: own}, False)):
            with self.subTest(tree=tree), \
                    mock.patch.object(build_run_lane, "_read", return_value="\0".join([*tree, ""])), \
                    mock.patch.object(build_run_lane, "_read_bytes",
                                      side_effect=[text.encode() for text in tree.values()]):
                self.assertEqual(bool(build_run_lane.unplanned(self.db, self.items, "", ["git"], "head")), refused)

    def test_a_new_mechanism_takes_no_table_of_an_unrelated_members_design(self):
        """sd:12986: a design.md naming a bundle member the mechanism item does not wait on covers that member,
        not the mechanism; the mechanism still needs its own table before round 1."""
        self.press(count=2)
        mechanism, other = self.items
        self.names_design(mechanism)
        (self.plans / "extra.json").write_text(json.dumps({"files": {
            "docs/work/2026-12-03-example/design.md": f"# Example\n\nitem: sd:{other}\n\n{self.TABLE}".encode().hex()}}))
        self.write_pr()
        self.plan(claude=["extra"], sd_review=["clean"])
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            self.supervisor().run()
        self.assertIn(f"sd:{mechanism} adds a new mechanism", self.latest().get("detail") or "")
        self.assertEqual(self.calls("sd-review"), [], "no review ran")

    def designs_block(self, files, unadded=None, body="## Summary\n\nx\n\n## Test plan\n\ny\n"):
        (self.plans / "extra.json").write_text(json.dumps({
            "files": {name: text.encode().hex() for name, text in files.items()},
            "unadded": {name: text.encode().hex() for name, text in (unadded or {}).items()}}))
        self.press()
        self.write_pr(body=body)
        self.plan(claude=["extra"], sd_review=["clean"])
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.calls("sd-review"), [], "no review ran")
        return self.latest()["detail"]

    def test_each_changed_design_needs_its_own_failure_table(self):
        """Review of sd:9770: one design's table does not clear another design in the same bundle."""
        detail = self.designs_block({"docs/work/2026-11-21-a/design.md": f"# A\n\n{self.TABLE}",
                                     "docs/work/2026-11-21-b/design.md": "# B\n\nSteps move state.\n"})
        self.assertIn("docs/work/2026-11-21-b/design.md", detail)
        self.assertNotIn("docs/work/2026-11-21-a/design.md", detail)

    def test_a_non_ascii_design_path_needs_its_failure_table(self):
        """Lane review of sd:9770: git quotes a non-ASCII path in its listings unless told not to; a design in
        a folder named with one is still read, and blocks without a table."""
        detail = self.designs_block({"docs/work/2026-11-21-café/design.md": "# Café\n\nSteps move state.\n"})
        self.assertIn("docs/work/2026-11-21-café/design.md", detail)

    def test_a_body_table_covers_a_bundles_design_only_when_it_names_it(self):
        """Review of sd:9770: with two designs, the body's table covers only the design it names."""
        body = f"## Summary\n\nx\n\ndocs/work/2026-11-21-a\n\n```\n{self.TABLE}```\n\n## Test plan\n\ny\n"
        detail = self.designs_block({"docs/work/2026-11-21-a/design.md": "# A\n",
                                     "docs/work/2026-11-21-b/design.md": "# B\n"}, body=body)
        self.assertIn("docs/work/2026-11-21-b/design.md", detail)
        self.assertNotIn("docs/work/2026-11-21-a/design.md", detail)

    def test_an_uncommitted_design_does_not_satisfy_the_table(self):
        """Review of sd:9770: the precheck reads the committed head; an ignored design with a table, which the
        clean review worktree never sees, clears nothing."""
        detail = self.designs_block(
            {"docs/work/2026-11-21-a/design.md": "# A\n\nitem: sd:1\n", ".gitignore": "docs/work/2026-11-21-z/\n"},
            unadded={"docs/work/2026-11-21-z/design.md": f"# Z\n\nitem: sd:1\n\n{self.TABLE}"})
        self.assertIn("docs/work/2026-11-21-a/design.md", detail)
        self.assertNotIn("2026-11-21-z", detail)

    def test_deleting_a_finished_design_md_needs_no_failure_table(self):
        """Review of sd:9770: removing a done item's design.md moves no state; it reaches review untabled."""
        done = "docs/work/2026-10-01-done/design.md"
        (self.repo / done).parent.mkdir(parents=True)
        (self.repo / done).write_text("# Done\n\nitem: sd:1\n", encoding="utf-8")
        support.git(self.repo, "add", done)
        support.git(self.repo, "commit", "-qm", "docs: a finished design")
        support.git(self.repo, "push", "-q", "origin", "main")
        (self.plans / "extra.json").write_text(json.dumps({"remove": [done]}))
        self.press()
        self.write_pr(body="## Summary\n\nx\n\n## Test plan\n\ny\n")
        self.plan(claude=["extra"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(self.calls("sd-review")), 1)

    def test_a_question_on_one_member_keeps_the_class_pass_for_the_other(self):
        """Review of sd:9263: a question on a skipped member B must not park A, which the class pass can still fix."""
        R = build_run.REVIEW_ROUNDS
        self.press(2)
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), self.fixed_ruling()],
                  sd_review=["blocking"] * (R + 2))
        add_note(self.db, self.items[1], "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn(f"{R + 2} review rounds left blockers", self.latest()["detail"])
        self.assertEqual(len(self.calls("sd-review")), R + 2)

    def test_an_open_question_skips_the_class_pass(self):
        """sd:9263: no fix round answers a question, so a build that asked one parks at REVIEW_ROUNDS."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1))], sd_review=["blocking"] * (R + 1))
        add_note(self.db, self.items[0], "question", "Which option?\nOption: Yes (Recommended)\nOption: No")
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn(f"{R} review rounds left blockers: work.txt:1 a blocker", self.latest()["detail"])
        self.assertEqual(len(self.calls("sd-review")), R)

    def asked_and_resolved(self, item):
        """A question on `item` the operator closed with `sd note resolve`: it waits on no one, but it is still
        the evidence that the builder skipped the item (review round 3 of sd:9219)."""
        resolve_note(self.db, add_note(self.db, item, "question", "Which option?\nOption: Yes (Recommended)\nOption: No"))

    def test_a_resolved_question_still_skips_the_class_pass(self):
        """Class pass, instance `blocked_round`: the skipped item is still skipped, so no class pass fixes it."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1))], sd_review=["blocking"] * (R + 1))
        self.asked_and_resolved(self.items[0])
        self.supervisor().run()
        self.assertEqual(len(self.calls("sd-review")), R)

    def test_a_resolved_question_still_keeps_an_older_trailer_from_delivering(self):
        """Class pass, instance `enqueue` delivery: an older run's `Closes:` trailer cites the item, but this
        run's builder skipped it with a question since resolved; the merge must not close it."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.asked_and_resolved(self.items[0])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_a_resolved_question_still_blocks_a_skipped_member(self):
        """Class pass, instance `build.enqueued`: a member skipped with a question since resolved stays blocked
        for the operator, not returned to planning as one skipped with no word."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["skip"], sd_review=["clean"])
        self.asked_and_resolved(self.items[1])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        self.assertEqual(self.statuses(), ["in_progress", "blocked"])

    def test_a_fix_then_a_clean_review_enqueues(self):
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        self.assertEqual(self.latest()["review_round"], 1)

    def test_a_verify_review_with_no_answer_retries_in_full(self):
        """Review of sd:9769: `sd-review` can refuse a verify plan (a prior finding's file past its input bound);
        the retry reviews the branch in full instead of repeating the same refused plan."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "garbage", "clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued", self.latest()["detail"])
        _first, verify, retry = [call["argv"] for call in self.calls("sd-review")]
        self.assertIn("--verify-report", verify)
        self.assertNotIn("--verify-report", retry, "the retry repeated the refused verify plan")
        self.assertNotIn("--base", retry)

    def test_a_clean_delta_that_covers_no_branch_reviews_in_full(self):
        """Class pass, sd:9769 (a delta verdict stands for the branch only on a report that covers it): a clean
        verify whose own report covers nothing (another binding, a short round) is not the branch's pass."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "clean_uncovered", "clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued", self.latest()["detail"])
        _first, verify, full = [call["argv"] for call in self.calls("sd-review")]
        self.assertIn("--verify-report", verify)
        self.assertNotIn("--verify-report", full, "a clean delta covering no branch was taken as the branch's pass")

    def test_a_skipped_delta_after_a_blocking_round_reviews_in_full_and_stays_blocked(self):
        """Lead ruling on sd:9769 (deferral eligibility): a docs-only fix delta the router skips proves no
        prior code blocker fixed; the branch is reviewed in full, and its blocker still blocks."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "fix2"], sd_review=["blocking", "skip_route", "blocking", "clean"])
        self.supervisor().run()
        argvs = [call["argv"] for call in self.calls("sd-review")]
        self.assertGreater(len(argvs), 2, "a skipped delta was taken as the branch's pass")
        self.assertIn("--verify-report", argvs[1])
        self.assertNotIn("--verify-report", argvs[2], "the skipped delta was not reviewed in full")
        self.assertEqual(self.latest()["review_round"], 2, "the prior blocker did not stay blocked")

    def test_a_complete_blocking_delta_that_covers_no_branch_defers_nothing(self):
        """Lead ruling on sd:9769 (deferral eligibility): `sd-review` clears `covers_from` after a binding
        change; a full reader count does not restore branch coverage, so no blocker is filed away."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "fix2"], sd_review=["blocking", "offdelta_uncovered", "clean"])
        self.supervisor().run()
        filed = self.db.execute("SELECT id FROM item WHERE title LIKE 'Review follow-up%'").fetchall()
        self.assertEqual(filed, [], "a blocker from a delta covering no branch was filed as a follow-up")
        self.assertEqual(self.latest()["review_round"], 2, "the uncovered blocker did not block")

    def test_round_one_reviews_the_whole_branch_and_round_two_the_findings_and_delta(self):
        """Pack sd:9769: round 1 is the full branch review; round 2 verifies round 1's findings over the delta."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        first, second = [call["argv"] for call in self.calls("sd-review")]
        self.assertNotIn("--base", first, "round 1 is not the full branch review")
        self.assertNotIn("--verify-report", first)
        prior = json.loads(Path(second[second.index("--verify-report") + 1]).read_text(encoding="utf-8"))
        self.assertEqual(prior["status"], "blocking", "round 2 does not verify round 1's findings")
        self.assertEqual(second[second.index("--base") + 1], prior["subject"]["head"],
                         "round 2 does not review the delta since the last reviewed head")
        fix = [call["argv"] for call in self.calls("claude")][1]
        self.assertIn("instances: src.py:1", fix[fix.index("-p") + 1], "the fix brief lacks the instance list")

    def test_a_fix_with_no_commit_verifies_every_earlier_blocker_not_the_branch(self):
        """sd:10902: a fix round that commits nothing (a rebuttal) leaves the last report at the head. The
        next review verifies the older kept report over the same delta, with the last round's blockers
        carried in, instead of reviewing the whole branch again."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "asked"], sd_review=["blocking", "blocking2", "clean"])
        self.supervisor().run()
        argvs = [call["argv"] for call in self.calls("sd-review")]
        self.assertEqual(len(argvs), 3, self.latest()["detail"])
        first, second, third = argvs
        self.assertIn("--verify-report", third, "a fix with no commit reviewed the whole branch")
        self.assertEqual(third[third.index("--base") + 1], second[second.index("--base") + 1],
                         "the same delta was not verified")
        prior = json.loads(Path(third[third.index("--verify-report") + 1]).read_text(encoding="utf-8"))
        self.assertIn(("work.txt", 2), [(row["path"], row["line"]) for row in prior["findings"]],
                      "the last round's blocker was not carried into the verified report")
        self.assertEqual(sorted((row["path"], row["line"]) for row in prior["findings"]),
                         [("work.txt", 1), ("work.txt", 2)], "not one row, one verdict id, for each open blocker")

    def test_a_carried_blocker_keeps_its_own_identity_in_the_older_report(self):
        """Class pass on sd:10902: a blocker carried from the last report at the head into the older kept
        report keeps what makes it that blocker. An older row with the same place and words does not
        match it away; the older report's pass numbers do not read it as resolved; and its path is read
        at the head it was found at, not walked from the older head (a rename and a reused name)."""
        import importlib.machinery
        import types
        bin_dir = str(Path(build_run.__file__).resolve().parents[2] / "bin")
        sys.path.insert(0, bin_dir)
        try:
            loader = importlib.machinery.SourceFileLoader("sd_review_carry", os.path.join(bin_dir, "sd-review"))
            review = types.ModuleType(loader.name)
            review.__file__ = loader.path
            loader.exec_module(review)
        finally:
            sys.path.remove(bin_dir)
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        head, older = "a" * 40, "b" * 40
        row = {"path": "src.py", "line": 1, "summary": "a blocker", "severity": "high"}
        open_row, other = {**row, "disposition": "blocking"}, {**row, "line": 9, "summary": "another", "disposition": "blocking"}
        report = {"scope": "branch", "requested_reviews": 1, "completed_reviews": 1, "covers_from": "c" * 40}
        passes = [{"pass": 1, "head": older, "completed": True}, {"pass": 2, "head": older, "completed": True}]
        # name: the last report's rows, the kept report's rows, its history, whether the last report verified
        # the kept one, and the open blockers `sd-review` must read (None: no link, so a full review)
        cases = {
            "same place and words": ([open_row], [{**row, "disposition": "advisory"}], None, True, [1]),
            "older pass numbers": ([{**open_row, "prior_review": {"pass": 1, "head": head}}], [], passes, True, [1]),
            "path at its head": ([open_row], [], None, True, [1]),
            # One row, one verdict id, for a blocker both reports hold: the last report carried it (sd:10902).
            "still open in both": ([{**open_row, "evidence": "seen again"}], [open_row], None, True, [1]),
            # The last round's verdict stands: a blocker it cleared is not asked about again.
            "cleared last round": ([other], [open_row], None, True, [9]),
            "cleared, none left": ([], [open_row], None, True, []),
            # A last report that verified another prior, or none, says nothing of the kept report's blockers.
            "not its verification": ([other], [open_row], None, False, None),
        }
        # A short last round (a reader timed out), or one that covers no branch, cleared a blocker on part
        # of the answers: its verdicts replace nothing, and the branch is reviewed in full (ruling round).
        shorts: dict[str, dict] = {"short of a reader": {"completed_reviews": 0}, "a named shortfall": {"review_shortfall": "one timed out"},
                  "covers no branch": {"covers_from": None}}
        for name, short in shorts.items():
            kept = {**report, "status": "blocking", "subject": {"head": older}, "findings": [open_row]}
            supervisor.out("review").write_text(json.dumps(
                {**report, **short, "status": "blocking", "subject": {"head": head}, "findings": [other],
                 "verification_report_digest": hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest()}),
                encoding="utf-8")
            supervisor.out("prior").write_text(json.dumps(kept), encoding="utf-8")
            with self.subTest(name), mock.patch.object(supervisor, "fresh", return_value={"review_round": 2}), \
                    patch_family(build_run, "_read", return_value="100644 blob 0123\tsrc.py\0"):
                self.assertIsNone(supervisor.prior_review(head), "a short round's verdict dropped an open blocker")
        for name, (last_rows, kept_rows, history, linked, want) in cases.items():
            kept = {**report, "status": "blocking", "subject": {"head": older}, "findings": kept_rows,
                    **({"history": history} if history else {})}
            digest = hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest() if linked else None
            supervisor.out("review").write_text(json.dumps(
                {**report, "status": "blocking", "subject": {"head": head}, "findings": last_rows,
                 "verification_report_digest": digest}), encoding="utf-8")
            supervisor.out("prior").write_text(json.dumps(kept), encoding="utf-8")
            with self.subTest(name), mock.patch.object(supervisor, "fresh", return_value={"review_round": 2}), \
                    patch_family(build_run, "_read", return_value="100644 blob 0123\tsrc.py\0"):
                prior = supervisor.prior_review(head)
                if want is None:
                    self.assertIsNone(prior, "an unlinked last report was merged into the kept one")
                    continue
                self.assertIsNotNone(prior, "a fix with no commit dropped the chain")
                blockers = review.prior_blockers(prior)
                self.assertEqual([found["line"] for found in blockers], want,
                                 "not one row for each blocker the last round left open")
                self.assertEqual({(found.get("prior_review") or {}).get("head") for found in blockers},
                                 {head} if want else set(), "a carried path would be walked from the older head")
                again = supervisor.prior_review(head)  # a re-run reads the kept report it rewrote
                self.assertEqual([found["line"] for found in review.prior_blockers(again)], want,
                                 "a re-run changed the open blockers")

    def test_a_new_round_two_finding_on_unchanged_code_files_a_follow_up(self):
        """Pack sd:9769: a later round's finding off the delta and off the earlier findings is filed, not a block."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "offdelta"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued", "an off-delta finding blocked")
        self.assertEqual(self.latest()["review_round"], 1)
        filed = self.db.execute("SELECT id, title, repo FROM item WHERE title LIKE 'Review follow-up%'").fetchall()
        self.assertEqual(len(filed), 1, "no follow-up item was filed")
        self.assertIn("far.txt:1", filed[0]["title"])

    def test_a_deferral_that_clears_a_managed_review_runs_its_gate(self):
        """Class pass on sd:10286: a deferral turns a blocking report, on which `sd-review` ran no gate, into
        a pass; a managed run runs the repository's checks before it enqueues, and a failure goes back."""
        tools = self.root / "tools"
        (tools / "gate.py").write_text(FAKE, encoding="utf-8")
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(tools / "gate.py")],
                                         check=[sys.executable, "-c", "exit(3)"])  # the gate itself fails
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "fix"], sd_review=["blocking", "offdelta", "clean"])
        self.supervisor(checks=lambda work: [[sys.executable, "-c", "exit(0)"]]).run()  # bare entrypoints pass
        self.assertGreaterEqual(len(self.calls("gate")), 1, "the deferral's pass ran no gate")
        self.assertGreaterEqual(len(self.calls("claude")), 3, "the failing check did not go back to the builder")
        # sd:10914: the check still fails after the fix, so it runs again and no third review is spent.
        self.assertEqual(len(self.calls("sd-review")), 2)

    def test_a_gate_that_refused_to_run_is_no_fix_round(self):
        """Class pass on sd:10286: `sd gate check` that refuses (exit 1, no result) ran no check: unknown,
        for the reap's retry, never a blocker a paid fix round is sent to mend."""
        tools = self.root / "tools"
        (tools / "gate.py").write_text(FAKE, encoding="utf-8")
        refuse = [sys.executable, "-c", "import sys; sys.exit('sd: HEAD names no commit')"]
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(tools / "gate.py")], check=refuse)
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "fix"], sd_review=["blocking", "offdelta", "clean"])
        ended = self.supervisor(checks=lambda work: []).run()
        self.assertEqual((ended["outcome"], len(self.calls("claude"))), (None, 2), ended)
        self.assertIn("sd gate check gave no result", ended["why"])

    def gate_check_says(self, report: dict, summary: str):
        """A managed gate whose `sd gate check` waited out a busy slot on stderr, then printed `report`."""
        waits = "".join(f"still waiting for a gate slot after {n * 60}s: 2 of 2 in use; slot 1 held by tests "
                        f"(pid {n}) in example.test/worktree\n" for n in range(1, 40))
        said = json.dumps({"exit_code": 1, "status": "failure", "summary": summary, "report": report})
        tools = self.root / "tools"
        (tools / "check.py").write_text(f"import sys\nsys.stderr.write({waits!r})\nprint({said!r})\nsys.exit(1)\n",
                                        encoding="utf-8")
        check = [sys.executable, str(tools / "check.py")]
        (tools / "gate.py").write_text(FAKE, encoding="utf-8")
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(tools / "gate.py")], check=check)
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "fix"], sd_review=["blocking", "offdelta", "clean"])
        return self.supervisor(checks=lambda work: []).run()

    def test_a_failed_gate_s_finding_is_its_summary_not_its_slot_wait(self):
        """sd:15028: the gate waited 391 s for a busy slot, then a test failed; the finding kept the last 1500
        characters of stdout and stderr, which were the slot-wait lines, so the lead ruled a real failure gate
        contention. The finding is the gate's own summary."""
        failed = "sd-check fail (precheck pass, check fail: shard tests.test_example: 1s exit=1)"
        self.gate_check_says({"status": "fail", "gate_slot": {"timed_out": False, "waited_seconds": 391.0}}, failed)
        fix = self.calls("claude")[2]["argv"]
        prompt = fix[fix.index("-p") + 1]
        self.assertIn(failed, prompt)
        self.assertNotIn("still waiting for a gate slot", prompt)

    def test_a_gate_that_ran_out_its_slot_wait_is_no_fix_round(self):
        """sd:15028: a gate that found no free slot in its bound ran no check: unknown, never a code blocker."""
        ended = self.gate_check_says({"status": "fail", "gate_slot": {"timed_out": True}},
                                     "sd-check fail: no gate slot came free")
        self.assertEqual((ended["outcome"], len(self.calls("claude"))), (None, 2), ended)
        self.assertIn("no gate slot", ended["why"])

    TOO_NEW = "SchemaTooNew: the store is at schema 65, this library at 63"

    def refusing_gate(self, stderr: str, *, main_moves=False, conflicts=False, main_goes=False):
        """A managed gate whose `sd-check` ran no check: exit 2, no report, its reason on stderr (sd:15203).
        With `main_moves`, a later check runs and passes; with `main_goes`, origin loses main, so a fetch fails."""
        said = json.dumps({"exit_code": 2, "status": "failure", "summary": "sd-check error (exit 2)",
                           "report": None, "stderr": stderr})
        tools = self.root / "tools"
        # `main_moves`: the first check moves origin's main on, as a migration landing under the run does.
        origin, moved = str(self.root / "origin.git"), str(tools / "moved")
        move = (f"import os, subprocess\nif os.path.exists({moved!r}):\n    sys.exit(0)\n"
                f"if True:\n    open({moved!r}, 'w').close()\n"
                f"    git = ['git', '--git-dir', {origin!r}]\n"
                "    tree = subprocess.run([*git, 'rev-parse', 'main^{tree}'], capture_output=True, text=True).stdout\n"
                f"    if {conflicts!r}:\n"  # main then holds another work.txt than the builder's
                "        blob = subprocess.run([*git, 'hash-object', '-w', '--stdin'], input='theirs\\n',"
                " capture_output=True, text=True).stdout.strip()\n"
                "        tree = subprocess.run([*git, 'mktree'], input=f'100644 blob {blob}\\twork.txt\\n',"
                " capture_output=True, text=True).stdout\n"
                "    new = subprocess.run([*git, '-c', 'user.name=operator', '-c', 'user.email=operator@example.test',"
                " 'commit-tree', tree.strip(), '-p', 'main', '-m', 'chore: main moves on'], capture_output=True,"
                " text=True).stdout\n"
                "    subprocess.run([*git, 'update-ref', 'refs/heads/main', new.strip()], check=True)\n")
        if main_goes:
            move = ("import subprocess\nsubprocess.run(['git', '--git-dir', "
                    f"{origin!r}, 'update-ref', '-d', 'refs/heads/main'], check=True)\n")
        (tools / "check.py").write_text(f"import sys\n{move if main_moves or main_goes else ''}print({said!r})\nsys.exit(1)\n",
                                        encoding="utf-8")
        (tools / "gate.py").write_text(FAKE, encoding="utf-8")
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, str(tools / "gate.py")],
                                         check=[sys.executable, str(tools / "check.py")])

    def gate_check_refuses(self, stderr: str, *, marked=False, sd_review=("blocking", "offdelta", "clean"), **moves):
        self.refusing_gate(stderr, **moves)
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "fix"], sd_review=list(sd_review))
        supervisor = self.supervisor(checks=lambda work: [])
        if marked:  # as a replay restores it
            supervisor.marks.add("schema-merge:" + "a" * 40)
        return supervisor.run()

    def asked(self):
        return self.db.execute("SELECT COUNT(*) FROM note WHERE kind = 'question'").fetchone()[0]

    def test_a_check_that_could_not_run_ends_the_run_with_its_refusal(self):
        """sd:15203: `sd-check` answered exit 2 with no report, and the run took it for a review blocker: a
        round, then the round-cap question. A check that did not run is no code blocker."""
        ended = self.gate_check_refuses("sd-check: the configuration did not read")
        self.assertEqual((ended.get("outcome"), len(self.calls("claude"))), ("blocked", 2), ended)
        self.assertIn("the configuration did not read", self.latest()["detail"])
        self.assertEqual((self.latest()["review_round"], self.asked()), (1, 0))

    def test_schema_too_new_with_the_base_merged_already_ends_on_the_refusal(self):
        ended = self.gate_check_refuses("SchemaTooNew: the store is at schema 65, this library at 63")
        self.assertEqual((ended.get("outcome"), len(self.calls("claude"))), ("blocked", 2), ended)
        self.assertIn("SchemaTooNew", self.latest()["detail"])
        self.assertIn("merged already", self.latest()["detail"])
        self.assertEqual((self.latest()["review_round"], self.asked(), len(self.calls("gate"))), (1, 0, 1))

    def test_schema_too_new_whose_merge_conflicts_ends_blocked_with_the_branch_as_it_was(self):
        ended = self.gate_check_refuses("SchemaTooNew: the store is at schema 65, this library at 63",
                                        main_moves=True, conflicts=True)
        self.assertEqual((ended.get("outcome"), self.asked()), ("blocked", 0), ended)
        self.assertIn("SchemaTooNew", self.latest()["detail"])
        self.assertIn("did not complete", self.latest()["detail"])
        work = self.supervisor().work
        self.assertEqual(support.git(work, "status", "--porcelain"), "")
        self.assertEqual(support.git(work, "rev-list", "--merges", "--count", "HEAD"), "0")

    def test_schema_too_new_whose_fetch_fails_names_the_fetch_and_its_stderr_log(self):
        """sd:15540: a fetch that exited 128 read as a merge that did not complete, and named the empty stdout log."""
        ended = self.gate_check_refuses(self.TOO_NEW, main_goes=True)
        detail, errors = self.latest()["detail"], self.supervisor().out("worktree.err")
        self.assertEqual((ended.get("outcome"), self.asked()), ("blocked", 0), ended)
        self.assertIn(f"SchemaTooNew: the store is at schema 65, this library at 63; fetching origin/main failed, see {errors}",
                      detail)
        said = errors.read_text(encoding="utf-8")
        self.assertIn("couldn't find remote ref refs/heads/main", said)
        self.assertNotIn("no merge to abort", said)

    def test_a_replay_past_the_schema_merge_mark_merges_no_second_time(self):
        ended = self.gate_check_refuses("SchemaTooNew: the store is at schema 65, this library at 63",
                                        main_moves=True, marked=True)
        self.assertEqual((ended.get("outcome"), self.asked()), ("blocked", 0), ended)
        self.assertIn("SchemaTooNew", self.latest()["detail"])
        self.assertEqual(support.git(self.supervisor().work, "rev-list", "--merges", "--count", "HEAD"), "0")

    def test_schema_too_new_merges_the_base_once_and_reviews_the_merged_head(self):
        ended = self.gate_check_refuses("SchemaTooNew: the store is at schema 65, this library at 63",
                                        main_moves=True)
        self.assertEqual(ended.get("step"), "enqueued", ended)
        work = self.supervisor().work
        support.git(work, "merge-base", "--is-ancestor", "refs/remotes/origin/main", "HEAD")
        self.assertEqual((len(self.calls("claude")), len(self.calls("sd-review")), self.asked()), (2, 3, 0))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM note WHERE body LIKE '%checking again, once'"
                                         ).fetchone()[0], 1)

    def verified_since(self):
        """The head each review verified the delta from, None for one that read the whole branch."""
        return [call["argv"][call["argv"].index("--base") + 1] if "--verify-report" in call["argv"] else None
                for call in self.calls("sd-review")]

    def test_a_schema_merge_files_the_findings_the_review_deferred(self):
        """Review of build/sd-4673: the merge returned before the filing, and a clean review of the merged head
        then delivered the build with the deferred defect recorded nowhere."""
        ended = self.gate_check_refuses(self.TOO_NEW, main_moves=True)
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(follow_ups(self.db)), 1)

    def test_the_review_a_schema_merge_set_aside_is_no_prior_round(self):
        """Review of build/sd-4673: the raw report of the aborted head read as the last round's, so a finding it
        deferred was named by the prior and blocked at the merged head."""
        ended = self.gate_check_refuses(self.TOO_NEW, main_moves=True, sd_review=("blocking", "offdelta", "offdelta"))
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual((self.latest()["review_round"], len(self.calls("claude")), self.asked()), (1, 2, 0))
        first, second, third = self.verified_since()
        self.assertEqual((first, third), (None, second), "the merged head was verified against the aborted review")
        self.assertEqual(len(follow_ups(self.db)), 1, "the repeat was filed a second time")
        self.assertEqual(len(self.rebuttals()), 1, "the review that ends the round left the lane no rebuttal")

    def test_a_settled_review_a_schema_merge_set_aside_is_no_prior_round(self):
        """The same past the ruling round, whose settled blockers the raw report still holds as blocking."""
        self.refusing_gate(self.TOO_NEW, main_moves=True)
        ended = self.ruling_round([{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                   {"blocker": 2, "ruling": "reject", "reason": "no failing input"}],
                                  after=("repeat2", "clean"), checks=lambda work: [])
        self.assertEqual((ended.get("step"), self.asked()), ("enqueued", 0), ended)
        *_, settled, merged = self.verified_since()
        self.assertIsNotNone(settled)
        self.assertEqual(merged, settled)

    def test_a_filed_follow_up_is_a_rebuttal_the_lane_review_honours(self):
        """Review of sd:9769: the lane reviews the branch again; the same finding must not block it there."""
        import importlib.machinery
        import types
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "offdelta"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        bodies = [(row["body"],) for row in self.db.execute(
            "SELECT body FROM state WHERE kind = 'checkpoint' AND key LIKE 'ship-adjudication:%'")]
        bin_dir = str(Path(build_run.__file__).resolve().parents[2] / "bin")
        sys.path.insert(0, bin_dir)
        try:
            loader = importlib.machinery.SourceFileLoader("sd_review_lane", os.path.join(bin_dir, "sd-review"))
            review = types.ModuleType(loader.name)
            review.__file__ = loader.path
            loader.exec_module(review)
        finally:
            sys.path.remove(bin_dir)
        still_open = frozenset(row["id"] for row in self.db.execute("SELECT id FROM item WHERE status != 'done'"))
        far = {"path": "far.txt", "line": 1, "severity": "high", "instances": ["far.txt:1"],
               "summary": "an old defect", "family": "correctness"}
        # The filing holds while its follow-up is open, and no longer once it is done (sd:15846).
        for open_items, expected in ((still_open, "advisory"), (frozenset(), "blocking")):
            recorded = review.rebuttals(bodies, lambda head: True, lambda head, path: True, None, open_items)
            self.assertEqual([row["disposition"] for row in review.dispose([far], "high", recorded)], [expected],
                             "the lane would block on the finding the build filed")

    def test_a_round_that_still_blocks_records_no_rebuttal(self):
        """Review of sd:9769: a fix round follows a round that holds a blocker; a rebuttal written there would
        outlive the code its deferral judged, so the follow-up is filed and the lane review stays free to block."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "fix2"], sd_review=["blocking", "offdelta_held", "clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        filed = self.db.execute("SELECT title FROM item WHERE title LIKE 'Review follow-up%'").fetchall()
        self.assertEqual(len(filed), 1, "the deferred blocker was not filed")
        rebuttals = self.db.execute(
            "SELECT COUNT(*) FROM state WHERE kind = 'checkpoint' AND key LIKE 'ship-adjudication:%'").fetchone()[0]
        self.assertEqual(rebuttals, 0, "a round that still blocked recorded a rebuttal a later fix outlives")

    def test_a_short_blocking_report_is_never_made_advisory(self):
        """Review of sd:9769: a blocking report missing a reader's answer blocks, whatever the delta."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1", "fix2"], sd_review=["blocking", "offdelta_short", "clean"])
        self.supervisor().run()
        self.assertEqual(len(self.calls("sd-review")), 3, "a short report was taken as a pass")

    def test_an_absolute_blocker_path_reaches_the_next_round_relative(self):
        """Review of sd:9769: `sd-review` refuses an absolute prior path, so the kept report holds it relative."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["absolute", "clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        second = self.calls("sd-review")[1]["argv"]
        prior = json.loads(Path(second[second.index("--verify-report") + 1]).read_text(encoding="utf-8"))
        self.assertEqual(prior["findings"][0]["path"], "work.txt", "an absolute path reached the next round")

    def scratch_repo(self, **config):
        """A throwaway repository with `config` set in it, and a `git` runner over it."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        for name, value in config.items():
            run("config", name.replace("_", "."), value)
        return repo, run

    def test_an_external_diff_or_textconv_does_not_reach_the_delta(self):
        """Class pass, sd:9769: the operator's diff.external or a textconv driver must not shape the delta."""
        repo, run = self.scratch_repo(diff_external="true", diff_drop_textconv="sed 1d")
        (repo / ".gitattributes").write_text("conv.txt diff=drop\n")
        (repo / "plain.txt").write_text("a\nb\n")
        (repo / "conv.txt").write_text("a\nb\nc\n")
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "plain.txt").write_text("a\nB\n")
        (repo / "conv.txt").write_text("a\nb\nC\n")
        run("commit", "-qam", "change")
        self.assertEqual(build_run.changed_lines(["git"], str(repo), base, run("rev-parse", "HEAD")),
                         {"plain.txt": {2}, "conv.txt": {3}})

    def test_the_operator_s_diff_prefixes_do_not_reach_the_delta(self):
        """Class pass, sd:9769: diff.noprefix or diff.mnemonicPrefix must not make the delta unreadable."""
        for config in ({"diff_noprefix": "true"}, {"diff_mnemonicPrefix": "true"}):
            with self.subTest(config=config):
                repo, run = self.scratch_repo(**config)
                (repo / "a.txt").write_text("a\n")
                run("add", "-A")
                run("commit", "-q", "-m", "base")
                base = run("rev-parse", "HEAD")
                (repo / "a.txt").write_text("b\n")
                run("commit", "-qam", "change")
                self.assertEqual(build_run.changed_lines(["git"], str(repo), base, run("rev-parse", "HEAD")),
                                 {"a.txt": {1}})

    def test_output_with_no_file_header_reads_as_unknown(self):
        """Class pass, sd:9769: git output the parser names no file in is unknown, never an empty delta."""
        with patch_family(build_run, "_read", return_value="some driver's own rendering\n"):
            self.assertIsNone(build_run.changed_lines(["git"], "work", "a" * 40, "b" * 40))
        with patch_family(build_run, "_read", return_value=""):
            self.assertEqual(build_run.changed_lines(["git"], "work", "a" * 40, "b" * 40), {})

    def test_a_diff_in_a_legacy_encoding_reads_as_unknown(self):
        """Review of sd:9769: a raw Latin-1 byte in a hunk is an unknown delta that holds every blocker,
        never a decode error that stops the supervisor."""
        latin1 = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'diff --git a/x b/x\\n+caf\\xe9\\n')"]
        self.assertIsNone(build_run.changed_lines(latin1, "work", "a" * 40, "b" * 40))

    def test_a_mode_or_binary_change_reads_as_the_whole_file(self):
        """Review of sd:9769: git gives a mode-only or binary change no line range; any line of it is changed."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        (repo / "run.sh").write_text("#!/bin/sh\necho\n")
        (repo / "run.sh").chmod(0o755)
        (repo / "blob.bin").write_bytes(b"\0one")
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "run.sh").chmod(0o644)
        (repo / "blob.bin").write_bytes(b"\0two")
        run("add", "-A")
        run("commit", "-q", "-m", "mode")
        self.assertEqual(build_run.changed_lines(["git"], str(repo), base, run("rev-parse", "HEAD")),
                         {"run.sh": set(), "blob.bin": set()})
        self.press()
        _, kept = self.deferred([{"path": "run.sh", "line": 2, "summary": "lost its executable bit"}],
                                {"run.sh": set()})
        self.assertEqual(len(kept["blockers"]), 1, "a blocker on a mode change was deferred")

    def test_a_mode_change_with_a_content_hunk_reads_as_the_whole_file(self):
        """Review of sd:9769: a fix that edits a script and drops its executable bit changes every line of it,
        not only the edited ones: a blocker on the unchanged shebang is the change's own."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        (repo / "run.sh").write_text("#!/bin/sh\necho one\n")
        (repo / "run.sh").chmod(0o755)
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "run.sh").write_text("#!/bin/sh\necho two\n")
        (repo / "run.sh").chmod(0o644)
        run("add", "-A")
        run("commit", "-q", "-m", "edit and mode")
        self.assertEqual(build_run.changed_lines(["git"], str(repo), base, run("rev-parse", "HEAD")),
                         {"run.sh": set()}, "a mode change with a content hunk lost whole-file coverage")

    def test_a_path_with_a_space_reads_without_git_s_tab(self):
        """Review of sd:9769: git ends a header naming a path with a space with a tab."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        (repo / "a b.txt").write_text("x\n")
        (repo / "gone b.txt").write_text("y\n")
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "a b.txt").write_text("z\n")
        (repo / "gone b.txt").unlink()
        run("add", "-A")
        run("commit", "-q", "-m", "change")
        self.assertEqual(build_run.changed_lines(["git"], str(repo), base, run("rev-parse", "HEAD")),
                         {"a b.txt": {1}, "gone b.txt": {1}})

    PRIOR = {"subject": {"head": "b" * 40}, "findings": [{"path": "named.py", "line": 1}],
             "requested_reviews": 2, "completed_reviews": 2, "covers_from": "c" * 40}

    def test_a_blocker_on_a_line_the_branch_added_before_the_fix_still_blocks(self):
        """Class pass, sd:9769: deferral is for code the branch does not change, not code the fix did not touch."""
        self.press()
        supervisor = self.supervisor()
        early = {"path": "early.py", "line": 5, "summary": "round one's own defect"}

        def delta(_git, _work, base, _head, env=None):
            return {} if base == "b" * 40 else {"early.py": {5}, "whole.bin": set()}
        with patch_family(build_run, "changed_lines", side_effect=delta), \
                patch_family(build_run, "_read", return_value="f" * 40):  # the fork reads
            self.assertEqual(supervisor.branch_delta("b" * 40, "a" * 40),
                             {"early.py": {5}, "whole.bin": set()}, "the branch's own lines are not in the delta")
            kept = supervisor.file_new_findings({"status": "blocking", "blockers": [early]}, self.PRIOR, "a" * 40)
        self.assertEqual(kept["blockers"], [early], "a blocker on the branch's own line was deferred")

    def test_a_short_prior_report_defers_nothing(self):
        """Class pass, sd:9769: deferral trusts the last round's findings; a round short of a reader proves none."""
        self.press()
        supervisor = self.supervisor()
        row = {"path": "far.py", "line": 1, "summary": "a"}
        for short in ({"completed_reviews": 1}, {"requested_reviews": 0, "completed_reviews": 0},
                      {"requested_reviews": 1, "completed_reviews": 1,
                       "review_shortfall": {"requested": 2, "eligible": 1}}):
            with self.subTest(short=short), mock.patch.object(supervisor, "branch_delta", return_value={}):
                kept = supervisor.file_new_findings({"status": "blocking", "blockers": [row]},
                                                    {**self.PRIOR, **short}, "a" * 40)
                self.assertEqual(kept["blockers"], [row], "a short prior report deferred a blocker")

    def test_a_prior_report_covering_no_branch_defers_nothing(self):
        """Review of sd:9769: a patch-only reader's pass completes every review yet `sd-review` clears its
        `covers_from`; it read no whole file, so it proves no finding absent and every blocker holds."""
        self.press()
        supervisor = self.supervisor()
        row = {"path": "far.py", "line": 1, "summary": "a"}
        with mock.patch.object(supervisor, "branch_delta", return_value={}):
            kept = supervisor.file_new_findings({"status": "blocking", "blockers": [row]},
                                                {**self.PRIOR, "covers_from": None}, "a" * 40)
        self.assertEqual(kept["blockers"], [row], "a prior report covering no branch deferred a blocker")

    def test_a_blocking_answer_short_of_its_policy_is_not_complete(self):
        """Class pass, sd:9769: the capped `requested_reviews` hides a chain shorter than the policy asked."""
        self.press()
        supervisor = self.supervisor()
        out = Path(tempfile.mkdtemp(dir=self.root)) / "review.out"
        out.write_text(json.dumps({"status": "blocking", "requested_reviews": 1, "completed_reviews": 1,
                                   "review_shortfall": {"requested": 2, "eligible": 1},
                                   "subject": {"head": "a" * 40}, "findings": []}), encoding="utf-8")
        self.assertFalse(supervisor.review_answer(out, "a" * 40)["complete"],
                         "a round one reader short of its policy counts as complete")

    def test_a_builders_review_gate_runs_the_precheck_alone(self):
        """sd:11147: a builder's review gate runs `make precheck` only; the lane prepare runs the suites."""
        self.press()
        supervisor = self.supervisor()
        with mock.patch.object(supervisor, "prior_review", return_value=None):
            planned, _prior = supervisor.review_plan("a" * 40)
        self.assertEqual(planned[-1], "--precheck-only", planned)

    def test_a_replayed_delta_review_keeps_its_verify_arguments(self):
        """Review of sd:9769: a hub fault after a delta review wrote its report replays the step. The report at
        HEAD must not read as a fix with no commit: the held review's own arguments run, so it answers from its
        record instead of a full review appending a second JSON object."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        head, earlier = "a" * 40, "b" * 40
        prior = {**self.PRIOR, "status": "blocking", "scope": "branch", "subject": {"head": earlier}}
        supervisor.out("prior").write_text(json.dumps(prior), encoding="utf-8")
        supervisor.out("review").write_text(json.dumps(
            {**prior, "status": "advisory", "subject": {"head": head}}), encoding="utf-8")
        argv = [*supervisor.tools.review, "-C", str(supervisor.work), "--scope", "branch", "--json",
                "--precheck-only", "--verify-report", str(supervisor.out("prior")), "--base", earlier]
        supervisor.held = {"name": "review", "argv": argv, "exit": 0}
        with mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                patch_family(build_run, "_read", return_value=""):
            planned, chosen = supervisor.review_plan(head)
        self.assertEqual(planned, argv, "a replayed delta review dropped its verify arguments")
        self.assertEqual(chosen["subject"]["head"], earlier)

    def test_a_replay_held_at_the_checks_keeps_the_delta_review_s_prior(self):
        """Review of sd:9769: a hub fault during an unmanaged repo's checks replays the review step. The review's
        report sits at HEAD; the prior it verified must still decide, or deferred findings go back to the
        builder. A full review's report (no verified digest) keeps no prior."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        head, earlier = "a" * 40, "b" * 40
        prior = {**self.PRIOR, "status": "blocking", "scope": "branch", "subject": {"head": earlier}}
        supervisor.out("prior").write_text(json.dumps(prior), encoding="utf-8")
        digest = hashlib.sha256(json.dumps(prior, sort_keys=True).encode()).hexdigest()
        supervisor.held = {"name": "checks", "argv": ["checks"], "exit": 1}
        for verified, expected in ((digest, earlier), (None, None)):
            supervisor.out("review").write_text(json.dumps(
                {**prior, "subject": {"head": head}, "verification_report_digest": verified}), encoding="utf-8")
            with self.subTest(verified=bool(verified)), \
                    mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                    patch_family(build_run, "_read", return_value=""):
                _planned, chosen = supervisor.review_plan(head)
                self.assertEqual((chosen or {}).get("subject", {}).get("head"), expected,
                                 "a replay held at the checks lost the delta review's prior")

    def test_a_fresh_claim_reads_no_earlier_attempt_s_review(self):
        """Review of build/sd-1726 (pack sd:10236): the fallback to an earlier run's reports walked every run of
        the build, so a fresh claim with no report of its own verified an earlier attempt's, leaving the
        rest of the branch unreviewed. Only a run that resumed one reads back, and no further than a fresh one."""
        self.press()
        earlier = self.supervisor()
        earlier.logs.mkdir(parents=True, exist_ok=True)
        earlier.out("review").write_text(json.dumps(
            {**self.PRIOR, "status": "blocking", "scope": "branch"}), encoding="utf-8")
        ident = "f" * 32
        self.db.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                        "start_step, step, model, created_at, updated_at) SELECT ?, build, run + 1, repo, branch, "
                        "owner, work_path, retained_path, ?, step, model, created_at, updated_at FROM runner_run "
                        "WHERE id = ?", (ident, "claimed", self.bundle["id"]))
        self.db.commit()
        fresh = self.supervisor(ident)
        with mock.patch.object(fresh, "fresh", return_value={"review_round": 1}), \
                patch_family(build_run, "_read", return_value=""):
            self.assertIsNone(fresh.prior_review("a" * 40), "a fresh claim verified an earlier attempt's review")
        self.db.execute("UPDATE runner_run SET start_step = 'fixing' WHERE id = ?", (ident,))
        self.db.commit()
        resumed = self.supervisor(ident)
        with mock.patch.object(resumed, "fresh", return_value={"review_round": 1}), \
                patch_family(build_run, "_read", return_value=""):
            self.assertEqual((resumed.prior_review("a" * 40) or {}).get("subject"), self.PRIOR["subject"])

    def test_a_short_blocking_round_is_no_prior_to_verify(self):
        """Review of sd:9769: a blocking round short of a reader read part of the patch; the next round reviews
        the branch in full, not the delta since it."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        for short in ({"requested_reviews": 1, "completed_reviews": 1,
                       "review_shortfall": {"requested": 2, "eligible": 1}},
                      {"requested_reviews": 2, "completed_reviews": 1}):
            supervisor.out("prior").write_text("", encoding="utf-8")
            supervisor.out("review").write_text(json.dumps(
                {**self.PRIOR, **short, "status": "blocking", "scope": "branch", "subject": {"head": "b" * 40}}),
                encoding="utf-8")
            with self.subTest(short=short), mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                    patch_family(build_run, "_read", return_value=""):
                self.assertIsNone(supervisor.prior_review("a" * 40), "a short blocking round seeded a delta review")

    def test_a_round_covering_no_branch_is_no_prior_to_verify(self):
        """Class pass, sd:9769: a last round with no `covers_from` (patch-only, or under another binding) stands
        for no branch; a delta since it would leave the earlier commits unreviewed, so the next round is full."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        for status in ("blocking", "clean"):
            supervisor.out("prior").write_text("", encoding="utf-8")
            supervisor.out("review").write_text(json.dumps(
                {**self.PRIOR, "covers_from": None, "status": status, "scope": "branch", "subject": {"head": "b" * 40}}),
                encoding="utf-8")
            with self.subTest(status=status), mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                    patch_family(build_run, "_read", return_value=""):
                self.assertIsNone(supervisor.prior_review("a" * 40), "a round covering no branch seeded a delta review")

    def test_a_skipped_last_round_is_no_prior_to_verify(self):
        """Review of sd:9769: `sd-review` refuses a `skipped` report as `--verify-report`; the next round
        reviews in full instead of parking on that refusal twice."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        supervisor.out("review").write_text(json.dumps(
            {"status": "skipped", "scope": "branch", "subject": {"head": "b" * 40}, "findings": [],
             "route": {"tier": "skip"}}), encoding="utf-8")
        with mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                patch_family(build_run, "_read", return_value=""):
            self.assertIsNone(supervisor.prior_review("a" * 40), "a skipped report was chosen to verify")

    def test_a_prior_report_past_sd_reviews_bound_drops_to_a_full_review(self):
        """Review of sd:9769: `sd-review` refuses a prior report over its 2 MB input bound before it writes any
        JSON; the next round reviews in full rather than failing twice on that refusal."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        supervisor.out("review").write_text(json.dumps(
            {"status": "advisory", "scope": "branch", "subject": {"head": "b" * 40},
             "findings": [{"path": "src.py", "line": 1, "summary": "x" * 2_000_000}]}), encoding="utf-8")
        with mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                patch_family(build_run, "_read", return_value=""):
            self.assertTrue(supervisor.prior_review("a" * 40) is None, "a report sd-review refuses was chosen to verify")

    def test_a_prior_blocker_sd_review_would_refuse_drops_to_a_full_review(self):
        """Review of sd:9769: `sd-review` refuses a prior blocking path outside the checkout or not a tracked
        regular file; the next round reviews in full rather than failing twice on that refusal."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)

        def read(argv, env=None):
            return "040000 tree 0123\tsub\0" if "ls-tree" in argv and argv[-1].endswith("sub") else ""
        for path in ("/elsewhere/x.py", "../up.py", "sub"):
            supervisor.out("review").write_text(json.dumps(
                {"status": "blocking", "scope": "branch", "subject": {"head": "b" * 40},
                 "findings": [{"path": path, "line": 1, "disposition": "blocking"}]}), encoding="utf-8")
            with self.subTest(path=path), mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                    patch_family(build_run, "_read", side_effect=read):
                self.assertIsNone(supervisor.prior_review("a" * 40), f"{path} was handed to --verify-report")
        supervisor.out("review").write_text(json.dumps(
            {"status": "blocking", "scope": "branch", "subject": {"head": "b" * 40},
             "requested_reviews": 1, "completed_reviews": 1, "covers_from": "c" * 40,
             "findings": [{"path": "src.py", "line": 1, "disposition": "blocking"}]}), encoding="utf-8")
        with mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                patch_family(build_run, "_read", return_value="100644 blob 0123\tsrc.py\0"):
            self.assertIsNotNone(supervisor.prior_review("a" * 40), "a tracked file's blocker dropped the chain")
        # Each instance's file too: `sd-review` attaches and checks every one (lead ruling on sd:9769).
        supervisor.out("review").write_text(json.dumps(
            {"status": "blocking", "scope": "branch", "subject": {"head": "b" * 40},
             "requested_reviews": 1, "completed_reviews": 1, "covers_from": "c" * 40,
             "findings": [{"path": "src.py", "line": 1, "disposition": "blocking",
                           "instances": ["src.py:1", "/elsewhere/x.py:2"]}]}), encoding="utf-8")
        with mock.patch.object(supervisor, "fresh", return_value={"review_round": 1}), \
                patch_family(build_run, "_read", return_value="100644 blob 0123\tsrc.py\0"):
            self.assertIsNone(supervisor.prior_review("a" * 40), "an instance outside the checkout was handed on")

    def test_a_non_ascii_digit_line_reads_as_no_line(self):
        """Review of sd:9769: `str.isdigit` takes `²`, which `int` refuses; the place reads with no line."""
        self.press()
        self.assertEqual(self.supervisor().locations({"path": "src/file.py", "line": 1, "instances": ["src/file.py:\u00b2"]}),
                         [("src/file.py", 1), ("src/file.py:\u00b2", None)])

    def test_a_last_round_at_this_head_drops_to_a_full_review(self):
        """Review of sd:9769: a fix round with no commit leaves the last report at this head; the older kept
        report omits that round's blockers, so the next round reviews in full."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        for name, reviewed in (("review", "a" * 40), ("prior", "b" * 40)):
            supervisor.out(name).write_text(json.dumps(
                {"status": "blocking", "scope": "branch", "subject": {"head": reviewed}, "findings": []}),
                encoding="utf-8")
        with mock.patch.object(supervisor, "fresh", return_value={"review_round": 2}), \
                patch_family(build_run, "_read", return_value=""):
            self.assertIsNone(supervisor.prior_review("a" * 40), "the older report stood in for this head's")

    def test_a_last_report_that_fails_its_checks_drops_to_a_full_review(self):
        """Review of sd:9769: a last report off the ancestry (an amended fix) or with two JSON objects (a
        replay) must not hand the round to the older kept report, which omits the last round's blockers."""
        self.press()
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        report = {"status": "blocking", "scope": "branch", "findings": []}
        supervisor.out("prior").write_text(json.dumps({**report, "subject": {"head": "b" * 40}}),
                                           encoding="utf-8")
        last = json.dumps({**report, "subject": {"head": "c" * 40}})

        def ancestor(argv, **_kwargs):
            if "--is-ancestor" in argv and "c" * 40 in argv:
                raise build_run.Unread("not an ancestor")
            return ""

        for text, why in ((last, "an amended fix"), (last + "\n" + last, "two JSON objects")):
            with self.subTest(why=why), \
                    mock.patch.object(supervisor, "fresh", return_value={"review_round": 2}), \
                    patch_family(build_run, "_read", side_effect=ancestor):
                supervisor.out("review").write_text(text, encoding="utf-8")
                self.assertIsNone(supervisor.prior_review("a" * 40),
                                  "the older kept report stood in for a last report that failed its checks")

    def deferred(self, blockers, changed, words=frozenset(), defined=frozenset(), callees=False):
        """`file_new_findings` over `blockers` with the delta `changed`: the blockers it keeps. The places'
        enclosing functions call nothing changed unless `callees` reads them from git."""
        supervisor = self.supervisor()
        with mock.patch.object(supervisor, "branch_delta", return_value=changed), \
                (contextlib.nullcontext() if callees else mock.patch.object(supervisor, "scope", return_value=(set(), []))), \
                mock.patch.object(supervisor, "branch_words",
                                  return_value=None if words is None else (set(words), set(defined))):
            return supervisor, supervisor.file_new_findings({"status": "blocking", "blockers": blockers}, self.PRIOR,
                                                            "a" * 40)

    def test_a_blocker_on_a_changed_line_by_any_spelling_or_instance_still_blocks(self):
        """Review of sd:9769: an instance on the delta, `./` or an absolute spelling of a changed path, blocks."""
        self.press()
        work = str(self.supervisor().work)
        rows = [{"path": "far.py", "line": 9, "summary": "a", "instances": ["far.py:9", "src.py:5"]},
                {"path": "./src.py", "line": 5, "summary": "b"},
                {"path": f"{work}/src.py", "line": 5, "summary": "c"},
                {"path": "./named.py", "line": 40, "summary": "d"}]
        _, kept = self.deferred(rows, {"src.py": {5}})
        self.assertEqual(kept["blockers"], rows, "a blocker on changed code was deferred")

    def test_a_blocker_on_an_unchanged_line_of_a_changed_file_still_blocks(self):
        """Review of sd:9769: a reviewer's line can be off by a few, and a change can break unchanged code in a
        file it touches; a file the branch changes is the change's own at every line."""
        self.press()
        rows = [{"path": "src.py", "line": 8, "summary": "two lines below the edit"},
                {"path": "src.py", "line": 200, "summary": "an unchanged reader the edit broke"}]
        _, kept = self.deferred(rows, {"src.py": {5, 6}})
        self.assertEqual(kept["blockers"], rows, "a blocker in a changed file was deferred")

    def test_a_blocker_at_an_unchanged_callee_naming_a_changed_caller_still_blocks(self):
        """Class pass, sd:9769 (deferral by location, not causation): a reviewer that cites an unchanged callee
        but names the changed caller in its own words ties the defect to the branch, so it holds."""
        self.press()
        rows = [{"path": "lib/helper.py", "line": 3, "summary": "src/caller.py now passes None to parse()"},
                {"path": "lib/helper.py", "line": 7, "summary": "the new call in caller.py breaks this contract"},
                {"path": "lib/helper.py", "line": 9, "summary": "the branch's change breaks this",
                 "message": "src/caller.py:12 drops the default"}]
        _, kept = self.deferred(rows, {"src/caller.py": {12}})
        self.assertEqual(kept["blockers"], rows, "a blocker naming a changed caller was deferred")
        far = {"path": "lib/helper.py", "line": 3, "summary": "an old defect in parse()"}
        _, kept = self.deferred([far], {"src/caller.py": {12}})
        self.assertEqual(kept["blockers"], [], "a blocker naming no changed file was held")

    def test_a_conversion_broken_by_a_dropped_check_holds_on_its_repro(self):
        """Sd:9900 (ruling #68857): a fix drops validation in lib/check.py, and the unchanged conversion in
        lib/convert.py, which no call ties to it, raises. The reviewer cites the conversion; its `evidence`
        repro (pack sd:9867) routes the failing input through the dropped check, so the blocker holds."""
        self.press()
        row = {"path": "lib/convert.py", "line": 12, "severity": "high", "family": "correctness",
               "summary": "int(row[1]) raises ValueError on a non-numeric count",
               "evidence": "input count='abc' passes lib/check.py:4, where the fix dropped the digit check, "
                           "then lib/convert.py:12 int(row[1]) raises ValueError",
               "instances": ["lib/convert.py:12"]}
        _, kept = self.deferred([row], {"lib/check.py": {4}})
        self.assertEqual(kept["blockers"], [row], "a conversion the dropped check breaks was filed")
        uncited = dict(row, evidence="input count='abc': lib/convert.py:12 int(row[1]) raises ValueError")
        _, kept = self.deferred([uncited], {"lib/check.py": {4}})
        self.assertEqual(kept["blockers"], [], "a repro whose route skips the change held")

    def test_a_changed_caller_named_by_function_holds(self):
        """Lead ruling on sd:9769 (deferral eligibility): a reviewer can name the changed caller by its function
        alone; a name the branch's changed functions hold ties the blocker to the branch, so it is not filed."""
        self.press()
        rows = [{"path": "lib/helper.py", "line": 3, "summary": "review_plan now passes None to parse()"},
                {"path": "lib/helper.py", "line": 4, "summary": "the new call in `Supervisor.plan` breaks this"},
                {"path": "lib/helper.py", "line": 5, "summary": "buildPlan drops the default"}]
        _, kept = self.deferred(rows, {"src/caller.py": {12}}, {"review_plan", "plan", "buildPlan", "parse"})
        self.assertEqual(kept["blockers"], rows, "a blocker naming a changed caller by function was deferred")
        far = {"path": "lib/helper.py", "line": 3, "summary": "an old defect in old_reader()"}
        _, kept = self.deferred([far], {"src/caller.py": {12}}, {"review_plan"})
        self.assertEqual(kept["blockers"], [], "a blocker naming no changed function was held")
        _, kept = self.deferred([far], {"src/caller.py": {12}}, None)
        self.assertEqual(kept["blockers"], [far], "a function context git could not read deferred a blocker")

    def test_a_blocker_in_an_unchanged_callee_of_a_changed_caller_still_blocks(self):
        """Lead ruling on sd:9769 (15:20 local time): a changed caller can break an unchanged callee, as a crash on
        an empty value; a finding cited inside a function the changed code calls is in scope, even when its
        words name only the failing input, so its path does not defer it."""
        self.press()
        source = ("import os\n\n\ndef parse_row(value):\n    return value[0]\n\n\n"
                  "def old_reader():\n    return 1\n")

        def show(argv, **_kwargs):
            if "show" in argv and argv[-1] == f"{'a' * 40}:lib/parse.py":
                return source
            if "show" in argv and argv[-1] == f"{'a' * 40}:src/caller.py":
                return "def export():\n    return 1\n"
            raise build_run.Unread("no such file")

        rows = [{"path": "lib/parse.py", "line": 5, "summary": "an empty value crashes here"},
                {"path": "lib/other.py", "line": 1, "summary": "an empty value crashes here",
                 "instances": ["lib/parse.py:5"]},
                {"path": "lib/parse.py", "line": None, "summary": "an empty value crashes this module"}]
        far = {"path": "lib/parse.py", "line": 9, "summary": "an old defect"}
        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", return_value=""):
            _, kept = self.deferred([*rows, far], {"src/caller.py": {12}}, {"export", "parse_row", "row"},
                                    {"export"}, callees=True)
        self.assertEqual(kept["blockers"], rows, "a blocker in a callee of the changed caller was deferred")

        def broken(argv, **_kwargs):
            raise build_run.Unread("git gave no answer")

        with patch_family(build_run, "_read", side_effect=broken):
            _, kept = self.deferred([far], {"src/caller.py": {12}}, {"parse_row"}, {"export"}, callees=True)
        self.assertEqual(kept["blockers"], [far], "a callee git could not read deferred its blocker")

    def test_a_blocker_in_a_transitive_callee_of_a_changed_caller_still_blocks(self):
        """Review of sd:9769: a changed caller passes an empty value to an unchanged wrapper, which forwards
        it to a parser that crashes; a finding naming only the parser is in scope through the wrapper."""
        self.press()
        head = "a" * 40
        files = {"lib/parse.py": "def parse_row(value):\n    return value[0]\n\n\ndef old_reader():\n    return 1\n",
                 "lib/wrap.py": "from lib.parse import parse_row\n\n\ndef wrap(value):\n    return parse_row(value)\n",
                 "src/caller.py": "def export():\n    return 1\n"}

        def show(argv, **_kwargs):
            path = argv[-1].removeprefix(f"{head}:")
            if "show" in argv and path in files:
                return files[path]
            raise build_run.Unread("no such file")

        def grep(argv, **_kwargs):  # `git grep -n -z -w`: `head:path\0line\0text`
            return fake_grep(files, head, argv)

        deep = {"path": "lib/parse.py", "line": 2, "summary": "an empty value crashes the parser"}
        far = {"path": "lib/parse.py", "line": 6, "summary": "an old defect"}
        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", side_effect=grep):
            _, kept = self.deferred([deep, far], {"src/caller.py": {12}}, {"export", "wrap", "value"},
                                    {"export"}, callees=True)
        self.assertEqual(kept["blockers"], [deep], "a blocker in a transitive callee of the changed caller was deferred")

        def lost(argv, **_kwargs):
            raise build_run.Unread("git grep gave no answer")

        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", side_effect=lost):
            _, kept = self.deferred([far], {"src/caller.py": {12}}, {"wrap"}, {"export"}, callees=True)
        self.assertEqual(kept["blockers"], [far], "a caller search git could not answer deferred its blocker")

    def test_a_blocker_in_an_unchanged_consumer_of_a_changed_function_still_blocks(self):
        """Review of sd:9769: a fix makes `lookup()` return None; the unchanged consumer at `lookup().name`
        crashes, directly or through an unchanged helper, and a finding naming only the failing input is in
        scope through what the consumer calls."""
        self.press()
        head = "a" * 40
        files = {"lib/consume.py": "def show_name(key):\n    return lookup(key).name\n\n\n"
                                   "def label(key):\n    return middle(key).name\n\n\ndef plain():\n    return 1\n",
                 "lib/mid.py": "def middle(key):\n    return lookup(key)\n",
                 "lib/store.py": "def lookup(key):\n    return None\n"}

        def show(argv, **_kwargs):
            path = argv[-1].removeprefix(f"{head}:")
            if "show" in argv and path in files:
                return files[path]
            raise build_run.Unread("no such file")

        def grep(argv, **_kwargs):
            return fake_grep(files, head, argv)

        rows = [{"path": "lib/consume.py", "line": 2, "summary": "a missing key crashes here"},
                {"path": "lib/consume.py", "line": 6, "summary": "a missing key crashes here"}]
        far = {"path": "lib/consume.py", "line": 10, "summary": "an old defect"}
        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", side_effect=grep):
            _, kept = self.deferred([*rows, far], {"lib/store.py": {3}}, {"lookup", "key", "None"},
                                    {"lookup", "None"}, callees=True)
        self.assertEqual(kept["blockers"], rows, "a blocker in a consumer of the changed function was deferred")

    def test_a_module_level_line_below_a_function_is_not_inside_it(self):
        """Review of sd:9769: a changed API starts returning None; an unchanged module-level
        `result = changed_api().value` below an unrelated function is not that function's line, so the
        finding there holds through what the line calls."""
        self.press()
        head = "a" * 40
        body = "def unrelated():\n    return 1\n\n\nresult = changed_api().value\n"

        def show(argv, **_kwargs):
            if "show" in argv and argv[-1] == f"{head}:lib/mod.py":
                return body
            raise build_run.Unread("no such file")

        supervisor = self.supervisor()
        with patch_family(build_run, "_read", side_effect=show):
            self.assertEqual(supervisor.scope("lib/mod.py", 5, head, {}), (set(), ["result = changed_api().value"]),
                             "a module-level line read as part of the function above it")
            self.assertEqual(supervisor.scope("lib/mod.py", 2, head, {})[0], {"unrelated"})
        row = {"path": "lib/mod.py", "line": 5, "summary": "a None value crashes here"}
        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", return_value=""):
            _, kept = self.deferred([row], {"lib/api.py": {3}}, {"changed_api", "value"}, {"changed_api"},
                                    callees=True)
        self.assertEqual(kept["blockers"], [row], "a module-level consumer of the changed API was deferred")

    def test_an_import_alias_links_a_changed_function_both_ways(self):
        """Review of sd:9769: `from parser import parse as decode` hides the link between `decode()` and the
        changed `parse()`; the walk down from a consumer and the walk up from a callee both follow it."""
        self.press()
        head = "a" * 40
        files = {"lib/consume.py": "from parser import parse as decode\n\n\ndef show(text):\n    return decode(text).name\n",
                 "lib/rebind.py": "def show(text):\n    return load(text).name\n\n\nload = parse\n",
                 "lib/parser.py": "def parse(text):\n    return text[0]\n"}

        def show(argv, **_kwargs):
            path = argv[-1].removeprefix(f"{head}:")
            if "show" in argv and path in files:
                return files[path]
            raise build_run.Unread("no such file")

        def grep(argv, **_kwargs):
            return fake_grep(files, head, argv)

        consumers = [{"path": "lib/consume.py", "line": 5, "summary": "a None result crashes here"},
                     {"path": "lib/rebind.py", "line": 2, "summary": "a None result crashes here"}]
        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", side_effect=grep):
            _, kept = self.deferred(consumers, {"lib/store.py": {3}}, {"parse", "text"}, {"parse"}, callees=True)
        self.assertEqual(kept["blockers"], consumers, "a consumer calling the changed function by alias was deferred")
        callee = {"path": "lib/parser.py", "line": 2, "summary": "an empty value crashes here"}
        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", side_effect=grep):
            _, kept = self.deferred([callee], {"src/caller.py": {12}}, {"decode", "value"}, {"export"},
                                    callees=True)
        self.assertEqual(kept["blockers"], [callee], "a callee the changed code calls by alias was deferred")

    def test_a_multiline_signature_does_not_end_the_function(self):
        """Review of sd:9769: a Python signature split over lines closes with `):` at the definition's own
        indent; the function runs on past it, so `value = lookup(item)` above `return value.name` counts."""
        self.press()
        head = "a" * 40
        body = "def show(\n    item,\n):\n    value = lookup(item)\n    return value.name\n"

        def show(argv, **_kwargs):
            if "show" in argv and argv[-1] == f"{head}:lib/consume.py":
                return body
            raise build_run.Unread("no such file")

        supervisor = self.supervisor()
        with patch_family(build_run, "_read", side_effect=show):
            names, lines = supervisor.scope("lib/consume.py", 5, head, {})
        self.assertEqual((names, lines[-1]), ({"show"}, "    return value.name"),
                         "a multiline signature ended the function at its closing line")
        row = {"path": "lib/consume.py", "line": 5, "summary": "a missing item crashes here"}
        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", return_value=""):
            _, kept = self.deferred([row], {"lib/store.py": {3}}, {"lookup", "key"}, {"lookup"}, callees=True)
        self.assertEqual(kept["blockers"], [row], "a consumer with a multiline signature was deferred")

    def edges(self, files, rows, changed, words, defined):
        """`deferred` over `rows` with `git show` and `git grep` answered from `files` at one head."""
        head = "a" * 40

        def show(argv, **_kwargs):
            path = argv[-1].removeprefix(f"{head}:")
            if "show" in argv and path in files:
                return files[path]
            raise build_run.Unread("no such file")

        with patch_family(build_run, "_read", side_effect=show), \
                patch_family(build_run, "_grep", side_effect=lambda argv, **_: fake_grep(files, head, argv)):
            return self.deferred(rows, changed, words, defined, callees=True)[1]["blockers"]

    def test_a_changed_function_passed_as_a_value_is_an_edge(self):
        """Class pass, review of sd:9769 (a missed edge read as independence): a consumer that passes the
        changed handler as a value (`apply(rows, handler_a)`, `getattr(mod, "handler_a")`) depends on it."""
        self.press()
        files = {"lib/run.py": "def run(rows):\n    return apply(rows, handler_a).name\n\n\n"
                               "def named(mod):\n    return getattr(mod, \"handler_a\")().name\n"}
        rows = [{"path": "lib/run.py", "line": 2, "summary": "a missing result crashes here"},
                {"path": "lib/run.py", "line": 6, "summary": "a missing result crashes here"}]
        self.assertEqual(self.edges(files, rows, {"lib/handlers.py": {3}}, {"handler_a"}, {"handler_a"}), rows,
                         "a consumer referencing the changed function as a value was deferred")

    def test_a_table_bound_by_build_is_an_edge(self):
        """Class pass, review of sd:9769: `HANDLERS[key]()` reaches the changed handler through a table an
        build binds; the walk follows the build as it follows a definition."""
        self.press()
        files = {"lib/table.py": "HANDLERS = {\"a\": handler_a}\n",
                 "lib/dispatch.py": "def dispatch(key):\n    return HANDLERS[key]().name\n"}
        rows = [{"path": "lib/dispatch.py", "line": 2, "summary": "a missing result crashes here"}]
        self.assertEqual(self.edges(files, rows, {"lib/handlers.py": {3}}, {"handler_a"}, {"handler_a"}), rows,
                         "a dispatcher reaching the changed handler through a table was deferred")

    def test_a_statement_outside_any_function_spans_its_open_brackets(self):
        """Class pass, review of sd:9769: a table written over several lines is one statement; the scope of
        any of its lines is the whole statement, so the entry naming the changed handler is read."""
        self.press()
        files = {"lib/dispatch.py": "HANDLERS = {\n    \"a\": handler_a,\n    \"b\": handler_b,\n}\n\n\n"
                                    "def dispatch(key):\n    return HANDLERS[key]().name\n"}
        supervisor = self.supervisor()
        head = "a" * 40
        with patch_family(build_run, "_read", return_value=files["lib/dispatch.py"]):
            self.assertEqual(supervisor.scope("lib/dispatch.py", 1, head, {}),
                             (set(), files["lib/dispatch.py"].splitlines()[:4]),
                             "a statement over several lines read as its first line")
            self.assertEqual(supervisor.scope("lib/dispatch.py", 3, head, {})[1][0], "HANDLERS = {",
                             "a line inside a table read without its statement")
        rows = [{"path": "lib/dispatch.py", "line": 8, "summary": "a missing result crashes here"}]
        self.assertEqual(self.edges(files, rows, {"lib/handlers.py": {3}}, {"handler_a"}, {"handler_a"}), rows,
                         "a dispatcher reaching the changed handler through a multiline table was deferred")

    def test_a_reference_outside_any_function_passes_on_what_it_binds(self):
        """Class pass, review of sd:9769: walking up from an unchanged handler, a table entry outside any
        function names no caller; the name the table binds does, so the walk reaches the changed dispatcher."""
        self.press()
        files = {"lib/handlers.py": "def handler_a():\n    return lookup()\n",
                 "lib/table.py": "HANDLERS = {\n    \"a\": handler_a,\n}\n",
                 "lib/dispatch.py": "def dispatch(key):\n    return HANDLERS[key]().name\n"}
        rows = [{"path": "lib/handlers.py", "line": 2, "summary": "an empty value crashes here"}]
        self.assertEqual(self.edges(files, rows, {"lib/dispatch.py": {2}}, {"dispatch", "key"}, {"export"}), rows,
                         "a handler the changed dispatcher reaches through a table was deferred")

    def test_a_table_filled_by_mutation_is_an_edge(self):
        """Class pass, review of sd:9769: `HANDLERS["a"] = handler_a` or `HANDLERS.update(...)` fills the table
        `HANDLERS[key]()` reads; both walks follow the statement that mutates it, as one that binds it."""
        self.press()
        files = {"lib/table.py": "HANDLERS = {}\nHANDLERS[\"a\"] = handler_a\nHANDLERS.update({\"b\": handler_b})\n",
                 "lib/handlers.py": "def handler_b():\n    return lookup()\n",
                 "lib/dispatch.py": "def dispatch(key):\n    return HANDLERS[key]().name\n"}
        down = [{"path": "lib/dispatch.py", "line": 2, "summary": "a missing result crashes here"}]
        self.assertEqual(self.edges(files, down, {"lib/handlers.py": {3}}, {"handler_a"}, {"handler_a"}), down,
                         "a dispatcher reaching the changed handler through a mutated table was deferred")
        up = [{"path": "lib/handlers.py", "line": 2, "summary": "an empty value crashes here"}]
        self.assertEqual(self.edges(files, up, {"lib/dispatch.py": {2}}, {"dispatch", "key"}, {"export"}), up,
                         "a handler the changed dispatcher reaches through a mutated table was deferred")

    REGISTRY = {"lib/registry.py": "REGISTRY = {}\n\n\ndef register(name):\n    def wrap(fn):\n"
                                   "        REGISTRY[name] = fn\n        return fn\n    return wrap\n",
                "lib/handlers.py": "import functools\n\n\n@register(\n    \"a\",\n)\ndef handler_a():\n"
                                   "    return lookup()\n\n\n@functools.cache\ndef cached():\n    return lookup()\n",
                "lib/dispatch.py": "def dispatch(key):\n    return REGISTRY[key]().name\n"}

    def test_a_decorator_registry_is_an_edge(self):
        """sd:10027: `@register("a")` files `handler_a` in a table `dispatch` reads, an edge no name walk
        sees; both directions hold. A pure wrapper (`@functools.cache`) adds no edge."""
        self.press()
        up = [{"path": "lib/handlers.py", "line": 8, "summary": "an empty value crashes here"}]
        self.assertEqual(self.edges(self.REGISTRY, up, {"lib/dispatch.py": {2}}, {"dispatch", "key"}, {"dispatch"}),
                         up, "a handler the changed dispatcher reaches through a decorator registry was deferred")
        down = [{"path": "lib/dispatch.py", "line": 2, "summary": "a missing result crashes here"}]
        self.assertEqual(self.edges(self.REGISTRY, down, {"lib/handlers.py": {8}}, {"handler_a", "lookup"},
                                    {"handler_a"}),
                         down, "a dispatcher reaching a changed registered handler was deferred")
        wrapped = [{"path": "lib/handlers.py", "line": 13, "summary": "an empty value crashes here"}]
        self.assertEqual(self.edges(self.REGISTRY, wrapped, {"lib/dispatch.py": {2}}, {"dispatch", "key"},
                                    {"dispatch"}),
                         [], "a function behind a pure wrapper the change never reaches still held")

    def test_an_implicit_call_is_an_edge(self):
        """Lead scope on sd:10027: `table[key]` or `a == b` calls `__getitem__` or `__eq__` by no name; a
        finding in an unchanged one, or past a changed one, holds. A changed `__init__` is reached by name."""
        self.press()
        files = {"lib/table.py": "class Table:\n    def __getitem__(self, key):\n        return self.rows[key]\n\n"
                                 "    def __init__(self):\n        self.rows = {}\n\n    def size(self):\n"
                                 "        return len(self.rows)\n",
                 "lib/use.py": "def same(a, b):\n    return a == b\n"}
        up = [{"path": "lib/table.py", "line": 3, "summary": "a missing key crashes here"}]
        self.assertEqual(self.edges(files, up, {"lib/load.py": {4}}, {"load", "table"}, {"load"}), up,
                         "a finding in an unchanged __getitem__ was deferred")
        down = [{"path": "lib/use.py", "line": 2, "summary": "a None row now compares equal"}]
        self.assertEqual(self.edges(files, down, {"lib/table.py": {3}}, {"__getitem__", "rows"}, {"__getitem__"}),
                         down, "a finding past a changed __getitem__ was deferred")
        plain = [{"path": "lib/use.py", "line": 2, "summary": "a None row now compares equal"}]
        self.assertEqual(self.edges(files, plain, {"lib/table.py": {6}}, {"__init__", "rows"}, {"__init__"}), [],
                         "a changed __init__ held a finding that never names its class")

    def test_a_shared_artifact_key_is_an_edge(self):
        """Lead scope on sd:10027: an exporter that writes `"covers_from"` and an unchanged importer that reads
        it share a file format, not a name; the quoted key is the edge. Another key is none."""
        self.press()
        files = {"lib/importer.py": "def load(prior):\n    return prior.get(\"covers_from\").strip()\n",
                 "lib/other.py": "def load(prior):\n    return prior.get(\"unrelated\").strip()\n",
                 "lib/exporter.py": "def export(head):\n    row = {}\n    row[\"covers_from\"] = head\n"
                                    "    return row\n"}
        rows = [{"path": "lib/importer.py", "line": 2, "summary": "a missing key crashes here"}]
        self.assertEqual(self.edges(files, rows, {"lib/exporter.py": {4}}, {"export", "covers_from", '"covers_from"'},
                                    {"export"}), rows, "an importer of the key the changed exporter writes was deferred")
        other = [{"path": "lib/other.py", "line": 2, "summary": "a missing key crashes here"}]
        self.assertEqual(self.edges(files, other, {"lib/exporter.py": {4}}, {"export", "covers_from", '"covers_from"'},
                                    {"export"}), [], "an importer of another key held")

    def test_function_words_mark_each_quoted_literal(self):
        """sd:10027: the changed functions' quoted literals read as `"text"` among the words, so an unchanged
        reader of the same key is tied to the branch; an identifier never carries quotes."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        body = "def export(head):\n    return {'covers_from': head, \"x\": 1}\n"
        (repo / "exporter.py").write_text(body)
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "exporter.py").write_text(body.replace("1}", "2}"))
        run("add", "-A")
        run("commit", "-q", "-m", "change")
        read = build_run.function_words(["git"], str(repo), base, run("rev-parse", "HEAD"))
        assert read is not None, "git's function context did not read"
        self.assertIn('"covers_from"', read[0], read[0])

    def test_a_short_function_name_still_names_the_changed_caller(self):
        """Review of sd:9769: `go()` names a changed function; no length filter drops it."""
        self.press()
        rows = [{"path": "lib/helper.py", "line": 3, "summary": "go() now passes None here"},
                {"path": "lib/helper.py", "line": 4, "summary": "the new call in `go` crashes this"}]
        _, kept = self.deferred(rows, {"src/caller.py": {12}}, {"go"})
        self.assertEqual(kept["blockers"], rows, "a blocker naming a short changed function was deferred")

    def test_a_rebuttal_records_every_instance_of_the_finding(self):
        """Review of sd:9769: the lane holds a rebuttal back once any file the finding names changes, so the
        rebuttal carries each instance, not the primary path alone."""
        self.press()
        supervisor = self.supervisor()
        self.db.execute("UPDATE repo SET remote = 'https://github.com/example/repo.git'")
        row = {"path": "far.py", "line": 2, "summary": "a", "instances": ["far.py:2", "other.py:7"]}
        supervisor.file_follow_up(row, "a" * 40)
        body = self.db.execute("SELECT body FROM state WHERE key LIKE 'ship-adjudication:build-run:%'").fetchone()
        self.assertIsNotNone(body, "no rebuttal was recorded")
        raw = json.loads(body[0])["proposal"]["findings"][0]["raw_finding"]
        self.assertEqual(raw.get("instances"), ["far.py:2", "other.py:7"], "the rebuttal dropped the instances")

    def test_a_deferred_rebuttal_names_every_file_the_branch_changes(self):
        """Review of sd:9769: a managed build files a rebuttal before the lane gate runs; a gate fix that
        changes only the branch's own caller must lapse it, so the rebuttal names each file it was judged on."""
        self.press()
        self.db.execute("UPDATE repo SET remote = 'https://github.com/example/repo.git'")
        _, kept = self.deferred([{"path": "far.py", "line": 2, "summary": "a"}], {"src/caller.py": {12}})
        self.assertEqual(kept["blockers"], [])
        body = self.db.execute("SELECT body FROM state WHERE key LIKE 'ship-adjudication:build-run:%'").fetchone()
        self.assertIsNotNone(body, "no rebuttal was recorded")
        raw = json.loads(body[0])["proposal"]["findings"][0]["raw_finding"]
        self.assertIn("src/caller.py", raw.get("instances"), "a fix to the branch's caller keeps the rebuttal")

    def test_a_changed_function_named_in_plain_words_holds(self):
        """Review of sd:9769: a reviewer can name the changed caller as a plain word (`export`); a plain word
        that is the name of a function the branch changes ties the blocker to the branch."""
        self.press()
        rows = [{"path": "lib/parse.py", "line": 3, "summary": "export now passes an empty value; the parser crashes"}]
        _, kept = self.deferred(rows, {"src/caller.py": {12}}, {"export", "value"}, {"export"})
        self.assertEqual(kept["blockers"], rows, "a blocker naming a changed function in plain words was deferred")
        far = {"path": "lib/parse.py", "line": 3, "summary": "the parser crashes on an empty value"}
        _, kept = self.deferred([far], {"src/caller.py": {12}}, {"the", "parser", "value"}, {"export"})
        self.assertEqual(kept["blockers"], [], "a plain word that names no changed function held a blocker")

    def test_every_definition_form_and_changed_line_name_reads_as_defined(self):
        """Class pass, review of sd:9769: a caller defined by build (`const serialize = (row) => ...`),
        by any language's keyword, or named on a changed line reads as a name the branch defines."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        body = ("const serialize = (row) => sink(row)\nlet render = function (x) { return x }\n"
                "pick := func() {}\nloader = lambda path: open(path)\n")
        (repo / "caller.js").write_text(body)
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "caller.js").write_text(body.replace("sink(row)", "sink(row, flush)"))
        run("add", "-A")
        run("commit", "-q", "-m", "change")
        read = build_run.function_words(["git"], str(repo), base, run("rev-parse", "HEAD"))
        assert read is not None, "git's function context did not read"
        self.assertTrue({"serialize", "sink", "flush"} <= read[1], read[1])
        for line in ("let render = function (x) {", "pick := func() {}", "loader = lambda path: open(path)",
                     "export const build = async (a) => a", "fn emit(x: u8) {", "sub report {"):
            with self.subTest(line=line):
                self.assertTrue(build_run.defined_names(line), f"no name defined by {line!r}")

    def test_branch_words_hold_the_changed_function_and_what_it_calls(self):
        """Lead ruling on sd:9769: the branch's changed functions, read whole, name the caller and its callee."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        body = "class Plan:\n    def review_plan(self):\n        x = 1\n        return parse_row(x)\n\n\n" \
               "def untouched():\n    return 2\n"
        (repo / "caller.py").write_text(body)
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "caller.py").write_text(body.replace("x = 1", "x = None"))
        run("add", "-A")
        run("commit", "-q", "-m", "change")
        read = build_run.function_words(["git"], str(repo), base, run("rev-parse", "HEAD"))
        assert read is not None, "git's function context did not read"
        words, defined = read
        self.assertIn("review_plan", defined, "the changed function's own name is not a defined name")
        self.assertNotIn("parse_row", defined, "a called name read as a defined one")
        self.assertTrue({"review_plan", "parse_row"} <= words, words)
        self.assertNotIn("untouched", words)

    def test_a_change_outside_any_function_reads_as_no_function_words(self):
        """Class pass on sd:9769: a changed config value, module constant, binary or mode leaves a consumer's
        finding nothing to name, so the branch's words do not read and every blocker holds."""
        body = "def f():\n    return LIMIT\n"
        for name, before, after in (("conf.yaml", "items:\n  - a\nother: 1\n", "items: []\nother: 1\n"),
                                    ("mod.py", f"import os\nLIMIT = 3\n\n\n{body}",
                                     f"import os\nLIMIT = 0\n\n\n{body}"),
                                    ("blob.bin", b"\x00\x01", b"\x00\x02"), ("run.sh", "echo\n", None)):
            with self.subTest(name=name):
                repo = Path(tempfile.mkdtemp(dir=self.root))

                def run(*args, repo=repo):
                    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                           "-c", "user.email=operator@example.test", *args],
                                          check=True, capture_output=True, text=True).stdout.strip()

                run("init", "-q")
                path = repo / name
                path.write_bytes(before) if isinstance(before, bytes) else path.write_text(before)
                run("add", "-A")
                run("commit", "-q", "-m", "base")
                base = run("rev-parse", "HEAD")
                if after is None:
                    path.chmod(0o755)
                else:
                    path.write_bytes(after) if isinstance(after, bytes) else path.write_text(after)
                run("commit", "-q", "-am", "change")
                self.assertIsNone(build_run.function_words(["git"], str(repo), base, run("rev-parse", "HEAD")),
                                  "a change outside any function let a consumer's blocker be filed")

    def test_a_changed_caller_named_by_any_spelling_holds_and_a_lookalike_does_not(self):
        """Review of sd:9769: `./src/caller.py` or an absolute path names the changed caller and holds; a
        `src/caller.py.bak` is another file and does not."""
        self.press()
        work = str(self.supervisor().work)
        rows = [{"path": "lib/helper.py", "line": 3, "summary": "./src/caller.py now passes None to parse()"},
                {"path": "lib/helper.py", "line": 4, "summary": f"{work}/src/caller.py passes None."}]
        _, kept = self.deferred(rows, {"src/caller.py": {12}})
        self.assertEqual(kept["blockers"], rows, "a blocker naming a changed caller by another spelling was deferred")
        spaced = [{"path": "lib/parse.py", "line": 2, "summary": "bin/my tool now passes None to parse()"},
                  {"path": "lib/parse.py", "line": 3, "summary": f"{work}/bin/my tool passes None."}]
        _, kept = self.deferred(spaced, {"bin/my tool": {4}})
        self.assertEqual(kept["blockers"], spaced, "a blocker naming a changed caller with a space was deferred")
        _, kept = self.deferred([{"path": "lib/parse.py", "line": 2, "summary": "bin/my tool.bak is stale"}],
                                {"bin/my tool": {4}})
        self.assertEqual(kept["blockers"], [], "a lookalike of a spaced name held a blocker")
        far = {"path": "lib/helper.py", "line": 5, "summary": "src/caller.py.bak still holds the old parse()"}
        _, kept = self.deferred([far], {"src/caller.py": {12}})
        self.assertEqual(kept["blockers"], [], "a lookalike file name held a blocker")

    def test_a_blocker_outside_the_checkout_still_blocks(self):
        """Class pass, sd:9769: no delta of this checkout can show a path outside it unchanged."""
        self.press()
        rows = [{"path": "/elsewhere/x.py", "line": 1, "summary": "a"}, {"path": "../up.py", "line": 2, "summary": "b"},
                {"path": "src.py", "line": 9, "summary": "c", "instances": ["/elsewhere/y.py:3"]}]
        _, kept = self.deferred(rows, {})
        self.assertEqual(kept["blockers"], rows, "a blocker outside the checkout was deferred")

    def test_a_quoted_path_in_the_delta_reads_as_unknown(self):
        """Review of sd:9769: a non-ASCII path reads as itself; one git still quotes reads as unknown."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        run("commit", "-q", "--allow-empty", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "na\u00efve.txt").write_text("x\n")
        run("add", "-A")
        run("commit", "-q", "-m", "plain")
        plain = run("rev-parse", "HEAD")
        self.assertEqual(build_run.changed_lines(["git"], str(repo), base, plain), {"na\u00efve.txt": {1}})
        (repo / 'q"uote.txt').write_text("y\n")
        run("add", "-A")
        run("commit", "-q", "-m", "quoted")
        self.assertIsNone(build_run.changed_lines(["git"], str(repo), base, run("rev-parse", "HEAD")),
                          "a quoted path was read")

    def test_a_deletion_marks_the_surviving_line_and_a_deleted_file(self):
        """Review of sd:9769: git's zero-length range names the line before a deletion; a deleted file's
        new path is /dev/null; a deleted line reading `-- x` is not a header."""
        repo = Path(tempfile.mkdtemp(dir=self.root))

        def run(*args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=operator",
                                   "-c", "user.email=operator@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout.strip()

        run("init", "-q")
        (repo / "kept.txt").write_text("one\ntwo\n-- x\nfour\n")
        (repo / "gone.txt").write_text("a\nb\n")
        run("add", "-A")
        run("commit", "-q", "-m", "base")
        base = run("rev-parse", "HEAD")
        (repo / "kept.txt").write_text("one\ntwo\nfour\n")
        (repo / "gone.txt").unlink()
        run("add", "-A")
        run("commit", "-q", "-m", "delete")
        self.assertEqual(build_run.changed_lines(["git"], str(repo), base, run("rev-parse", "HEAD")),
                         {"kept.txt": {2, 3}, "gone.txt": {1, 2}})

    def test_each_follow_up_is_its_own_write(self):
        """Review of sd:9769: a lost answer on the first follow-up must not stand for the second."""
        rows = [{"path": "a.txt", "line": 1, "summary": "first"}, {"path": "b.txt", "line": 2, "summary": "second"}]
        self.press()
        supervisor = self.supervisor()
        real, lost = supervisor.file_follow_up, list[dict]()

        def committed_then_lost(row, head, **options):  # the first follow-up's transaction commits; its answer is lost
            real(row, head, **options)
            if not lost:
                lost.append(row)
                raise remote.UnknownOutcome("r" * 26, "the answer to COMMIT was lost")

        supervisor.db.outcome = mock.Mock(return_value="recorded")
        answer = {"status": "blocking", "blockers": rows}
        with mock.patch.object(supervisor, "branch_delta", return_value={}), \
                mock.patch.object(supervisor, "branch_words", return_value=(set(), set())), \
                mock.patch.object(supervisor, "scope", return_value=(set(), [])), \
                mock.patch.object(supervisor, "file_follow_up", committed_then_lost):
            with self.assertRaises(remote.UnknownOutcome):
                supervisor.file_new_findings(answer, self.PRIOR, "a" * 40)
            kept = supervisor.file_new_findings(answer, self.PRIOR, "a" * 40)
        self.assertEqual(kept["status"], "advisory")
        titles = [row[0] for row in self.db.execute("SELECT title FROM item WHERE title LIKE 'Review follow-up%'")]
        self.assertEqual(len(titles), 2, f"a deferred blocker was never filed: {titles}")

    def test_a_round_two_repeat_of_a_round_one_finding_still_blocks(self):
        self.press()
        self.plan(claude=["pass", "fix1", "fix2"], sd_review=["blocking", "blocking", "clean"])
        self.write_pr()
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        self.assertEqual(self.latest()["review_round"], 2, "a repeated blocker did not block")

    def test_a_failed_gate_goes_back_to_the_builder(self):
        """A review that cleared over a failed gate is a blocker to fix, not an unknown answer (runs 155-203)."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["gate_failed", "clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        self.assertEqual(len(self.calls("sd-review")), 2)
        fix = [call["argv"] for call in self.calls("claude")][1]
        self.assertIn("make target audit", fix[fix.index("-p") + 1], "the fix names the failed gate step")

    def test_a_review_the_router_skips_passes(self):
        """pack sd:8291: a README-only build ended blocked on a deliberate route skip."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["skip_route", "skip_route"])
        self.assertEqual(self.supervisor().run().get("step"), "enqueued", self.latest()["detail"])
        self.assertEqual(len(self.calls("sd-review")), 1)

    def test_a_skip_for_another_reason_still_blocks(self):
        self.press()
        self.plan(claude=["pass"], sd_review=["skip_other", "skip_other"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertIn("the review gave no answer twice", self.latest()["detail"])

    def test_an_unknown_review_is_retried_once(self):
        self.press()
        self.plan(claude=["pass"], sd_review=["garbage", "garbage"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual(len(self.calls("sd-review")), 2)
        self.assertIn("the review gave no answer twice", self.latest()["detail"])

    def test_a_review_refused_for_no_diff_says_so(self):
        """sd:11079: a branch that changes no file read as 'gave no answer twice'; it is no diff, asked once."""
        self.press()
        self.plan(claude=["pass"], sd_review=["subject_empty", "subject_empty"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual(len(self.calls("sd-review")), 1)
        detail = self.latest()["detail"]
        self.assertIn("changes no file against its base", detail)
        self.assertNotIn("gave no answer", detail)

    def test_a_rate_limited_review_waits_and_asks_again(self):
        """sd:9882: a rate limit blocked the build and parked its item; it waits the window out instead."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["rate_limited", "rate_limited", "clean"])
        with patch_family(build_run, "RATE_LIMIT_WAIT_SECONDS", 0.3):
            self.assertEqual(self.supervisor().run().get("step"), "enqueued", self.latest()["detail"])
        self.assertEqual(len(self.calls("sd-review")), 3)

    def test_a_review_still_rate_limited_after_every_wait_blocks(self):
        self.press()
        waits = build_run.RATE_LIMIT_WAITS
        self.plan(claude=["pass"], sd_review=["rate_limited"] * (waits + 1))
        with patch_family(build_run, "RATE_LIMIT_WAIT_SECONDS", 0.05):
            self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual(len(self.calls("sd-review")), waits + 1)
        self.assertIn("the review stayed rate_limited", self.latest()["detail"])

    def test_cancel_before_enqueuing_wins(self):
        """Failure table, Enqueuing CAS: a cancel asked during reviewing wins; no `sd-ship`, nothing pushed."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["cancel"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "cancelled")
        self.assertEqual(self.statuses(), ["ready"])
        self.assertEqual([m["status"] for m in build.run(self.db, self.bundle["id"])["members"]], ["cancelled"])
        self.assertEqual(self.calls("sd-ship"), [])
        self.assertEqual(self.remote_branches(), "main")
        self.assertTrue(Path(self.bundle["work_path"]).is_dir(), "the worktree is kept")

    def test_a_member_cancelled_on_its_own_is_neither_briefed_nor_delivered(self):
        """Review round 3 of sd:9222: run 1 commits `Closes:` for both items and ends cancelled; Retry queues both;
        the operator cancels the child, then the lead; Retry of the lead runs again on the same branch. Since
        pack sd:9709 round 21 the child's commits on that branch hold the run before a builder starts, as a
        subset Retry's do, so neither its work nor its trailer ships with the lead; Build takes the lead fresh."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["cancel"])
        self.assertEqual(self.supervisor().run()["outcome"], "cancelled")
        build.queue_again(self.db, [self.items[0]], who="operator")
        lead, child = (member["id"] for member in build.run(self.db, self.bundle["id"])["members"])
        for build_id in (child, lead):
            state = operations.build_state(self.db, build_id)
            operations.cancel_build(self.db, build_id, expected_revision=state["revision"], who="operator")
        self.assertEqual([entry["id"] for entry in build.queue_again(self.db, [self.items[0]], who="operator")],
                         [lead])
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.bundle = again
        self.plan(claude=["pass"], sd_review=["clean"])
        self.items = [self.items[0], self.items[0], self.items[1]]  # `assert_split_first` names the third
        self.assert_split_first(self.supervisor())
        self.assertNotIn("sd-ship", [call["argv"][0].rsplit("/", 1)[-1] for call in self.calls("sd-ship")
                                     if "enqueue" in call["argv"]])
        fresh = self.db.execute("SELECT id FROM build WHERE item = ? AND status = 'queued'", (self.items[0],))
        self.assertNotEqual([row["id"] for row in fresh], [lead], "the run Builds the lead fresh (sd:14262)")

    def left_out_of_a_retry(self, prepare=None, *, run=True, finding="", bound=False):
        """A three-item bundle ends cancelled, `run` once its builder committed for all three, else before any
        build; `prepare(worktree, commit)` then shapes the branch as a builder might; a Retry names the first two,
        so the third leaves the bundle; the next run is claimed. (The next run's supervisor.)"""
        self.press(3)
        self.write_pr()
        if run:
            self.plan(claude=["pass"], sd_review=["cancel"])
            self.assertEqual(self.supervisor().run()["outcome"], "cancelled")
        else:
            build.end(self.db, self.bundle["id"], "cancelled", "cancelled by operator")
        work = Path(self.bundle["work_path"])
        if prepare:
            prepare(work, support.git(work, "rev-parse", "HEAD").strip())
        self.assertEqual(sorted(entry["item"] for entry in build.queue_again(self.db, self.items[:2], who="operator",
                                                                             finding=finding, expected_branch=(
                                                                                 self.bundle["branch"] if bound
                                                                                 else None))),
                         sorted(self.items[:2]))
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.bundle = again
        self.plan(claude=["pass"], sd_review=["clean"])
        return self.supervisor()

    def assert_split_first(self, supervisor):
        """The run ends at its worktree step, before a builder starts, and names the left item; its kept items
        build fresh on a new branch at once (sd:14262), so it does not end blocked."""
        builders = len(self.calls("claude"))
        held = build.run(self.db, self.bundle["id"])
        ended = supervisor.run()
        self.assertEqual((ended["outcome"], len(self.calls("claude"))), ("cancelled", builders), ended)
        detail = build.run(self.db, self.bundle["id"])["detail"]
        self.assertIn(f"sd:{self.items[2]} left the bundle at a Retry", detail)
        kept = [member["item"] for member in held["members"]]
        fresh = self.db.execute(f"SELECT id, item FROM build WHERE status = 'queued' AND item IN "
                                f"({', '.join('?' for _ in kept)}) ORDER BY id", kept).fetchall()
        self.assertEqual(sorted(row["item"] for row in fresh), sorted(kept), "each kept item queued fresh")
        self.assertNotIn(held["build"], [row["id"] for row in fresh], "a new build, not the held bundle")
        self.assertEqual(ended["queued"], [row["id"] for row in fresh])

    def test_a_held_split_carries_what_the_retry_sent_to_the_fresh_builder(self):
        """Sd:14262 review: the Retry's Send to builder finding and its parked blockers (`REVIEWED`) sit before
        the fresh Build's queue note, where its brief's window does not reach; the run copies both after it."""
        supervisor = self.left_out_of_a_retry(finding="pin the clock")
        for item in self.items[:2]:
            add_note(self.db, item, "comment", build.REVIEWED + "a.py:2 pin check")
        self.assert_split_first(supervisor)
        self.release_all()
        fresh = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert fresh is not None
        self.bundle = fresh
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertIn("pin the clock", prompt)
        self.assertIn("a.py:2 pin check", prompt)

    def fresh_brief(self, supervisor) -> str:
        """The held split's run ends with its own Build; the brief of that fresh Build's first run."""
        self.assert_split_first(supervisor)
        self.release_all()
        fresh = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert fresh is not None
        self.bundle = fresh
        return build_run.BRIEF.format(**self.supervisor().brief())

    def test_a_held_split_briefs_the_retrys_standing_rulings(self):
        """Lane review of build/sd-4275: a lead ruling written after the bundle's queue, before the Retry, was in
        the Retry's brief and not in the fresh Build's, whose window opens at its own queue note."""
        def ruled(_work, _commit):
            add_note(self.db, self.items[0], "decision", "Lead ruling: FIX pin check")

        self.assertIn("Lead ruling: FIX pin check", self.fresh_brief(self.left_out_of_a_retry(ruled)))

    def test_a_held_split_briefs_the_retrys_earlier_findings(self):
        """The class's second instance: a Send to builder finding of an earlier Retry of the bundle, before
        this Retry's `queued again` note, was in this Retry's brief and not in the fresh Build's."""
        def sent(_work, _commit):
            add_note(self.db, self.items[1], "comment", build.FINDING + "drop the stale cache")

        self.assertIn("drop the stale cache", self.fresh_brief(self.left_out_of_a_retry(sent)))

    def claim_next(self) -> None:
        self.release_all()
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        self.bundle = claimed

    def test_a_second_held_split_briefs_the_first_retrys_rulings(self):
        """The fresh Build's own subset Retry held again: its fresh Build reads back through both held splits."""
        self.enterContext(patch_family(build, "bundle_max", return_value=4))
        self.press(4)
        self.write_pr()
        add_note(self.db, self.items[0], "decision", "Lead ruling: FIX pin check")
        for kept in (self.items[:3], self.items[:2]):
            self.plan(claude=["pass"], sd_review=["cancel"])
            self.assertEqual(self.supervisor().run()["outcome"], "cancelled")
            build.queue_again(self.db, kept, who="operator")
            self.claim_next()
            self.plan(claude=["pass"], sd_review=["clean"])
            ended = self.supervisor().run()
            self.assertEqual((ended["outcome"], len(ended.get("queued", ()))), ("cancelled", len(kept)), build.run(self.db, self.bundle["id"])["detail"])
            self.claim_next()
        self.assertEqual(sorted(member["item"] for member in self.bundle["members"]), self.items[:2])
        self.assertIn("Lead ruling: FIX pin check", build_run.BRIEF.format(**self.supervisor().brief()))

    def test_a_held_split_keeps_a_reversal_across_the_retry(self):
        """The window carries the reversal with its ruling: one reversed after the Retry stays out of the fresh
        brief, and the other ruling stands."""
        rulings = {}

        def ruled(_work, _commit):
            for text in ("Lead ruling: FIX keep this", "Lead ruling: FIX take this back"):
                rulings[text] = add_note(self.db, self.items[0], "decision", text)

        supervisor = self.left_out_of_a_retry(ruled)
        add_note(self.db, self.items[0], "decision",
                 f"Reversed ruling #{rulings['Lead ruling: FIX take this back']}: not needed")
        prompt = self.fresh_brief(supervisor)
        self.assertIn("Lead ruling: FIX keep this", prompt)
        self.assertNotIn("take this back", prompt)

    def assert_held_with_no_fresh_build(self, supervisor, outcome, said):
        builders = len(self.calls("claude"))
        ended = supervisor.run()
        self.assertEqual((ended["outcome"], len(self.calls("claude"))), (outcome, builders), ended)
        self.assertIn(said, build.run(self.db, self.bundle["id"])["detail"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM build WHERE status = 'queued'").fetchone()[0], 0)

    def test_a_retry_bound_to_its_branch_builds_nothing_on_another(self):
        """Sd:14262 review, rounds 1 and 2: `--expected-branch` binds the press to the branch the operator read
        (sd:10897); the held split's own Build queued the kept items on a new branch past it. A bound Retry
        ends blocked as before the ruling, naming the bound, and a later unbound Retry of another bundle is free."""
        supervisor = self.left_out_of_a_retry(bound=True)
        self.assert_held_with_no_fresh_build(supervisor, "blocked", f"bound to branch {self.bundle['branch']}")

    def child_bound_retry(self):
        """A committed two-item bundle ends cancelled; a Retry bound to its branch names the child alone, so
        it queues the whole bundle (`_part`). Returns the queued (lead, child) build ids."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["cancel"])
        self.assertEqual(self.supervisor().run()["outcome"], "cancelled")
        queued = build.queue_again(self.db, [self.items[1]], who="operator", expected_branch=self.bundle["branch"])
        self.assertEqual(sorted(entry["item"] for entry in queued), sorted(self.items))
        lead, child = (member["id"] for member in build.run(self.db, self.bundle["id"])["members"])
        return lead, child

    def test_a_bound_retry_of_the_child_binds_every_queued_member(self):
        """Lane blocker on build/sd-4275, build_lane.py:362: the bound note went on the named child alone,
        while the press queued the lead too; a later read of the lead found no bound."""
        self.child_bound_retry()
        bound = f"{build.BOUND}{self.bundle['branch']} by operator"
        for item in self.items:
            notes = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (item,))]
            self.assertIn(bound, notes, f"sd:{item} carries the bound")

    def test_a_bound_retry_holds_after_its_named_child_is_cancelled(self):
        """Lane blocker on build/sd-4275, build_run_build.py:281: the child of a bound Retry is cancelled
        while queued, so it leaves the bundle; the lead's held split read the bound on kept members only,
        found none, and Built the lead fresh on a new branch past the press's bound."""
        _lead, child = self.child_bound_retry()
        state = operations.build_state(self.db, child)
        operations.cancel_build(self.db, child, expected_revision=state["revision"], who="operator")
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.bundle = again
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assert_held_with_no_fresh_build(self.supervisor(), "blocked",
                                             f"bound to branch {self.bundle['branch']}")

    def test_a_bound_of_an_earlier_retry_does_not_hold_a_later_unbound_one(self):
        """The bound is the press's own: one an earlier Retry of the item wrote, before this Retry's
        `queued again` note, or one naming another branch, binds nothing."""
        def earlier(_work, _commit):
            for item in self.items:
                add_note(self.db, item, "comment", f"{build.BOUND}{self.bundle['branch']} by operator")

        supervisor = self.left_out_of_a_retry(earlier)
        for item in self.items:  # after the Retry, but another branch's
            add_note(self.db, item, "comment", f"{build.BOUND}{self.bundle['branch']}0 by operator")
        self.assert_split_first(supervisor)

    def test_a_cancel_asked_before_the_held_split_ends_queues_nothing(self):
        """Sd:14262 class pass: the operator's Cancel, asked while the run started, ended the run cancelled and
        the run's own Build then lifted the cancel's park and queued the kept items. The cancel wins."""
        supervisor = self.left_out_of_a_retry()
        read = build.split

        def asked_meanwhile(connection, lead):  # after the step's own cancel check, before the run's end
            self.db.execute("UPDATE runner_run SET cancel_requested = 'cancelled by operator' WHERE id = ?",
                            (self.bundle["id"],))
            return read(connection, lead)

        with mock.patch.object(build, "split", asked_meanwhile):
            self.assert_held_with_no_fresh_build(supervisor, "cancelled", "cancelled by operator")

    def test_a_held_split_builds_the_kept_items_fresh(self):
        """Sd:14262, the operator's ruling on note #134583: the run-start split check found held work and ended
        blocked, and 19 runs waited for the operator to press Build on the kept items. It Builds them itself."""
        self.assert_split_first(self.left_out_of_a_retry())
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        self.assertNotEqual(claimed["branch"], build.run(self.db, self.bundle["id"])["branch"], "a new branch")

    def test_a_subset_retry_on_a_branch_with_earlier_work_blocks_before_the_builder(self):
        """Pack sd:9581 class pass, row 1: run 1's commit closes all three items; no commit message can say which
        change is whose, so the run blocks for the operator's split instead of shipping the left item's work."""
        self.assert_split_first(self.left_out_of_a_retry())

    def test_a_reverted_earlier_commit_still_blocks(self):
        """Row 2: a revert message proved nothing about what it removed (a conflict may keep a change)."""
        def revert(work, commit):
            support.git(work, "-c", "commit.gpgsign=false", "revert", "--no-edit", commit)
        self.assert_split_first(self.left_out_of_a_retry(revert))

    def test_an_earlier_commit_naming_a_kept_item_in_its_body_still_blocks(self):
        """Row 3: a body `Refs:` paragraph is no trailer, and no trailer binds the content anyway."""
        def refs(work, commit):
            support.git(work, "-c", "commit.gpgsign=false", "revert", "--no-edit", commit)
            (work / "dropped.txt").write_text("the left item's work\n")
            support.git(work, "add", "dropped.txt")
            support.git(work, "-c", "commit.gpgsign=false", "commit", "-qm",
                        f"fix: tidy\n\nRefs: sd:{self.items[0]}\n\nThen the left item's file.")
        self.assert_split_first(self.left_out_of_a_retry(refs))

    def test_an_earlier_merge_resolution_still_blocks(self):
        """Row 4: a merge commit's own resolution carried work that a `--no-merges` read never saw."""
        def merge(work, commit):
            support.git(work, "-c", "commit.gpgsign=false", "revert", "--no-edit", commit)
            support.git(work, "checkout", "-q", "-b", "side", "origin/main")
            (work / "side.txt").write_text("kept\n")
            support.git(work, "add", "side.txt")
            support.git(work, "-c", "commit.gpgsign=false", "commit", "-qm", f"fix: kept\n\nCloses: sd:{self.items[0]}")
            support.git(work, "checkout", "-q", "-")
            support.git(work, "-c", "commit.gpgsign=false", "merge", "-q", "--no-ff", "--no-commit", "side")
            (work / "dropped.txt").write_text("the left item's work\n")
            support.git(work, "add", "dropped.txt")
            support.git(work, "-c", "commit.gpgsign=false", "commit", "-qm", "chore: merge side")
            support.git(work, "branch", "-q", "-D", "side")
        self.assert_split_first(self.left_out_of_a_retry(merge))

    def release_all(self):
        self.db.execute("UPDATE runner_run SET released_at = COALESCE(released_at, ?)", ("2026-01-01T00:00:00Z",))
        self.db.execute("UPDATE runner_lease SET released_at = COALESCE(released_at, ?)", ("2026-01-01T00:00:00Z",))

    def test_a_left_item_done_elsewhere_still_splits(self):
        """Row 20: the left item landed through another branch before the Retry; the branch still holds its
        earlier work, so the split is read against the bundle as it ended, done members included."""
        def landed(_work, _commit):
            self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.items[2],))
        self.assert_split_first(self.left_out_of_a_retry(landed))

    def moved_then_retried(self, target, *, cancelled=False, retried=2):
        """Round 11 class pass: who leaves the bundle is read from a filtered view of it, not from the members the
        retried run built. A three-item bundle commits for all three and ends blocked (or `cancelled`); the
        operator moves the third item to `target` through `transition`, which cancels a blocked member's
        build (`UNBUILT`); a Retry names the first `retried` items (one: the whole bundle)."""
        self.press(3)
        self.write_pr()
        if cancelled:
            self.plan(claude=["pass"], sd_review=["cancel"])
        else:
            self.plan(claude=["pass"] * 9, sd_review=["blocking"] * 9)
        self.assertEqual(self.supervisor().run()["outcome"], "cancelled" if cancelled else "blocked")
        self.release_all()
        writes.transition(self.db, self.items[2], target, who="operator", unpark=True)  # as change_status
        if not cancelled:
            self.assertEqual(self.db.execute("SELECT status FROM build WHERE item = ?",
                                             (self.items[2],)).fetchone()[0], "cancelled")
        build.queue_again(self.db, self.items[:retried], who="operator")
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.bundle = again
        self.plan(claude=["pass"], sd_review=["clean"])
        return self.supervisor()

    def test_a_subset_retry_after_a_move_to_planning_splits(self):
        """Row 21: the move cancelled the third member's build, so the blocked bundle's view lacks it."""
        self.assert_split_first(self.moved_then_retried("planning"))

    def test_a_subset_retry_after_a_move_to_done_splits(self):
        """Row 22: the same through done, the reviewer's case."""
        self.assert_split_first(self.moved_then_retried("done"))

    def test_a_whole_retry_after_a_move_to_planning_splits(self):
        """Row 23: Retry of the whole bundle drops the cancelled member the same way, with no `only` at all."""
        self.assert_split_first(self.moved_then_retried("planning", retried=1))

    def test_a_whole_retry_after_a_move_to_done_splits(self):
        """Row 24: a done member is dropped from a whole Retry too (sd:9015); its work is still on the branch."""
        self.assert_split_first(self.moved_then_retried("done", retried=1))

    def test_a_whole_retry_of_a_cancelled_bundle_with_a_done_member_splits(self):
        """Row 25: a cancelled bundle keeps the member's build, but the done filter drops it."""
        self.assert_split_first(self.moved_then_retried("done", cancelled=True, retried=1))

    def test_a_whole_retry_of_a_cancelled_bundle_with_a_planning_member_splits(self):
        """pack sd:10113: a cancelled bundle keeps a member moved to planning in its view, and Retry refused
        'item N is planning'; it leaves the bundle as a done one does, and stays planning."""
        self.assert_split_first(self.moved_then_retried("planning", cancelled=True, retried=1))
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (self.items[2],)).fetchone()[0],
                         "planning")

    def test_a_rebased_branch_after_a_split_cannot_be_retried(self):
        """Round 6, row 10: a rebase onto newer main gives the earlier commits new ids and keeps their changes, so
        no git state proves a split; once the guard found earlier work, Retry of that bundle refuses."""
        self.assert_split_first(self.left_out_of_a_retry())
        work = Path(self.bundle["work_path"])
        old = support.git(work, "rev-parse", "HEAD")
        support.git(work, "reset", "-q", "--hard", "origin/main")
        support.git(work, "-c", "commit.gpgsign=false", "cherry-pick", "--allow-empty", f"origin/main..{old}")
        self.release_all()
        with self.assertRaisesRegex(build.BuildRefused, "fresh"):
            build.retry(self.db, self.bundle["build"], who="operator")

    def test_a_retry_after_a_split_builds_the_kept_items_fresh(self):
        """Row 11: the kept items build on a new branch from main, never the held branch, whose tip may also be
        published (an unmanaged bundle parked after its push), so a rebuilt head would not push."""
        self.assert_split_first(self.left_out_of_a_retry())  # which queues the kept items fresh (sd:14262)
        held = (self.bundle["branch"], self.bundle["work_path"])
        self.release_all()
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.assertNotEqual((again["branch"], again["work_path"]), held)
        self.bundle = again
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        prompt = self.calls("claude")[-1]["argv"]
        self.assertNotIn(f"- sd:{self.items[2]}", prompt[prompt.index("-p") + 1])

    def test_a_pending_question_holds_a_build_of_a_held_split_until_resolved(self):
        """A held split's items build fresh, so a question still pending holds them as it holds any fresh build
        (sd:13626, reversing the lane review of build/sd-1867): its builder would only skip the item. The run's
        own Build of them (sd:14262) is refused too, so the run ends blocked as before, naming the refusal, and
        queues nothing: one transaction. Resolving the unrelated question lets the press take the held split."""
        supervisor = self.left_out_of_a_retry()
        asked = add_note(self.db, self.items[0], "question", "Unrelated?\nOption: A (Recommended)\nOption: B")
        self.assertEqual(supervisor.run()["outcome"], "blocked")
        detail = build.run(self.db, self.bundle["id"])["detail"]
        self.assertIn("Parallel work); Build refused: ", detail)
        self.assertIn(f"#{asked}", detail)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM build WHERE status = 'queued'").fetchone()[0], 0)
        self.release_all()
        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
            build.queue_again(self.db, self.items[:2], who="operator")
        resolve_note(self.db, asked)
        queued = build.queue_again(self.db, self.items[:2], who="operator")
        self.assertEqual(sorted(entry["item"] for entry in queued), sorted(self.items[:2]))

    def test_the_build_press_takes_a_held_bundles_items_fresh(self):
        """Row 12: the run Builds the held bundle's kept items itself (sd:14262); a press after it, from the
        dashboard's Build dialog (`_item`, `queue`) or `queue_again`, queues none of them a second time."""
        self.assert_split_first(self.left_out_of_a_retry())
        self.release_all()
        for item in self.items[:2]:
            with self.assertRaisesRegex(build.BuildRefused, f"item {item} has queued build"):
                build._item(self.db, item)
        for press in (build.queue, build.queue_again):
            with self.assertRaisesRegex(build.BuildRefused, "has queued build"):
                press(self.db, self.items[:2], who="dashboard")

    def blocked_elsewhere(self, index):
        """A bundle of three ends cancelled; its item `index` is then built on its own, and that newer build blocks."""
        self.press(3)
        item = self.items[index]
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["cancel"])
        self.assertEqual(self.supervisor().run()["outcome"], "cancelled")
        self.release_all()
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (item,))
        newer = build.queue(self.db, [item], who="operator")[0]["id"]
        self.db.execute("UPDATE build SET status = 'blocked', run_count = 1 WHERE id = ?", (newer,))
        self.db.execute("UPDATE item SET status = 'blocked' WHERE id = ?", (item,))
        return newer

    def test_a_subset_retry_leaves_a_left_items_newer_block_alone(self):
        """Round 8 class pass, row 13: a left-out member whose item a newer build owns keeps that build's state; the
        Retry ends the old membership only, never the newer block, and parks nothing."""
        self.blocked_elsewhere(2)
        build.retry(self.db, self.bundle["build"], who="operator", only=self.items[:2])
        row = self.db.execute("SELECT status FROM item WHERE id = ?", (self.items[2],)).fetchone()
        self.assertEqual(row["status"], "blocked")

    def test_a_subset_retry_refuses_a_kept_item_a_newer_build_owns(self):
        """Row 14: a kept member whose item a newer build owns would be queued twice; the Retry refuses."""
        newer = self.blocked_elsewhere(1)
        with self.assertRaisesRegex(build.BuildRefused, f"build {newer}"):
            build.retry(self.db, self.bundle["build"], who="operator", only=self.items[:2])
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (self.items[1],)).fetchone()[0],
                         "blocked")

    def leftover(self, kind):
        """`prepare` for a bundle cancelled before any commit that left `kind` of uncommitted state behind."""
        def shape(work, _commit):
            support.git(work, "reset", "-q", "--hard", "origin/main")
            if kind == "ignored":
                exclude(work, "local.conf\n")
                (work / "local.conf").write_text("the left item's setting\n")
            elif kind == "tagged":
                exclude(work, "config/\n")
                (work / "config").mkdir()
                (work / "config" / "CACHEDIR.TAG").write_text(CACHE_TAG)
                (work / "config" / "local.toml").write_text("the left item's setting\n")
            elif kind == "cache":
                exclude(work, "__pycache__/\n")
                (work / "__pycache__").mkdir()
                (work / "__pycache__" / "x.pyc").write_bytes(b"\0")
            elif kind == "unstaged":
                tracked = work / support.git(work, "ls-files", "--deduplicate").split()[0]
                tracked.write_text(tracked.read_text() + "the left item's work\n")
            else:
                (work / "dropped.txt").write_text("the left item's work\n")
                if kind == "staged":
                    support.git(work, "add", "dropped.txt")
        return shape

    def test_a_split_guard_holds_a_staged_leftover(self):
        """Round 9 class pass, the guard reads less than the worktree holds; row 15: a staged change."""
        self.assert_split_first(self.left_out_of_a_retry(self.leftover("staged")))

    def test_a_split_guard_holds_an_unstaged_leftover(self):
        """Row 16: a tracked file changed but not staged."""
        self.assert_split_first(self.left_out_of_a_retry(self.leftover("unstaged")))

    def test_a_split_guard_holds_an_untracked_leftover(self):
        """Row 17: a new file never added."""
        self.assert_split_first(self.left_out_of_a_retry(self.leftover("untracked")))

    def test_a_split_guard_holds_an_ignored_leftover(self):
        """Row 18: an ignored local config outside a `DISPOSABLE` folder, which `kept_files` counts."""
        self.assert_split_first(self.left_out_of_a_retry(self.leftover("ignored")))

    def test_a_split_guard_holds_config_in_a_tagged_folder(self):
        """Lead ruling on build/sd-1867: a cache tag alone never makes ignored files disposable."""
        self.assert_split_first(self.left_out_of_a_retry(self.leftover("tagged")))

    def pending(self, state):
        """`prepare` that leaves `state`, an unfinished Git operation, over a clean tree at the base: HEAD and
        `git status --porcelain` match a fresh start, so only the operation's state file tells."""
        def shape(work, commit):
            support.git(work, "reset", "-q", "--hard", "origin/main")
            if state == "MERGE_HEAD":
                # The finding's own form: `-s ours` keeps the tree; the next commit would take `commit` as a parent.
                support.git(work, "merge", "--no-commit", "--no-ff", "-s", "ours", commit)
            else:
                path = Path(work, support.git(work, "rev-parse", "--git-path", state).strip())
                if state.startswith("rebase-"):
                    path.mkdir()
                    (path / "head-name").write_text("refs/heads/example\n")
                else:
                    path.write_text(commit + "\n")
            self.assertEqual(support.git(work, "status", "--porcelain").strip(), "", "the tree must look clean")
        return shape

    def test_a_split_guard_holds_a_pending_merge(self):
        """Round 12 class pass, an unfinished Git operation the clean tree hides; row 20: MERGE_HEAD."""
        self.assert_split_first(self.left_out_of_a_retry(self.pending("MERGE_HEAD")))

    def test_a_split_guard_holds_a_pending_cherry_pick(self):
        """Row 21: CHERRY_PICK_HEAD."""
        self.assert_split_first(self.left_out_of_a_retry(self.pending("CHERRY_PICK_HEAD")))

    def test_a_split_guard_holds_a_pending_revert(self):
        """Row 22: REVERT_HEAD."""
        self.assert_split_first(self.left_out_of_a_retry(self.pending("REVERT_HEAD")))

    def test_a_split_guard_holds_a_pending_rebase_merge(self):
        """Row 23: rebase-merge/, an interactive or merge-backend rebase."""
        self.assert_split_first(self.left_out_of_a_retry(self.pending("rebase-merge")))

    def test_a_split_guard_holds_a_pending_rebase_apply(self):
        """Row 24: rebase-apply/, an apply-backend rebase or `git am`."""
        self.assert_split_first(self.left_out_of_a_retry(self.pending("rebase-apply")))

    def test_a_split_guard_holds_a_pending_bisect(self):
        """Row 25: BISECT_LOG, a bisect that checks out other commits."""
        self.assert_split_first(self.left_out_of_a_retry(self.pending("BISECT_LOG")))

    def test_a_split_guard_holds_a_real_rebase_off_its_branch(self):
        """Review of build/sd-1242: a real rebase stopped midway detaches HEAD, and the branch check ended the run
        before the guard, so no hold was recorded and each Retry blocked again. The guard reads first and holds."""
        def stopped(work, _commit):
            support.git(work, "reset", "-q", "--hard", "origin/main")
            done = subprocess.run(["git", "-C", str(work), "rebase", "--exec", "false", "--root"],
                                  capture_output=True, check=False)
            self.assertNotEqual(done.returncode, 0, "the rebase must stop")
            self.assertEqual(support.git(work, "branch", "--show-current").strip(), "", "HEAD is detached")
        self.assert_split_first(self.left_out_of_a_retry(stopped))
        self.assertEqual(build.split(self.db, self.bundle["build"]), "held")

    def test_a_split_guard_passes_an_ignored_cache(self):
        """Row 19: an ignored file under a `DISPOSABLE` folder is a cache no builder inherits as work."""
        supervisor = self.left_out_of_a_retry(self.leftover("cache"))
        self.assertEqual(supervisor.run()["step"], "enqueued")

    def test_a_subset_retry_with_no_earlier_work_builds_on(self):
        """Row 5, the guard: a bundle cancelled before any build holds no earlier commit, so the kept items build."""
        supervisor = self.left_out_of_a_retry(run=False)
        self.assertEqual(supervisor.run()["step"], "enqueued")
        prompt = self.calls("claude")[-1]["argv"]
        self.assertNotIn(f"- sd:{self.items[2]}", prompt[prompt.index("-p") + 1])

    def test_cancel_kills_the_active_group(self):
        """Failure table, Cancel: a cancel during building kills the builder's group at the next beat."""
        self.press()
        self.plan(claude=["hang"])

        def cancel():
            other = connect(self.database)
            try:
                self.wait_for_builder(other)
                state = operations.build_state(other, self.bundle["build"])
                operations.cancel_build(other, self.bundle["build"], expected_revision=state["revision"],
                                             who="operator")
            finally:
                other.close()

        thread = threading.Thread(target=cancel)
        thread.start()
        started = time.monotonic()
        ended = self.supervisor().run()
        thread.join()
        self.assertLess(time.monotonic() - started, 20, "the hang was cut short")
        self.assertEqual(ended["outcome"], "cancelled", self.latest()["detail"])
        self.assertTrue(group_gone(build.run(self.db, self.bundle["id"])["builder_pgid"]))
        self.assertEqual(self.statuses(), ["ready"])
        self.assertEqual(self.calls("sd-review"), [])

    def test_a_lost_run_stops_before_the_next_step(self):
        """Failure table, Any step: a run the reap ended mid-step; the beat changes no row, so the group is killed
        and nothing after it runs."""
        self.press()
        self.plan(claude=["slow"])

        def reaped():
            other = connect(self.database)
            try:
                self.wait_for_builder(other)
                other.execute("UPDATE runner_run SET outcome = 'interrupted' WHERE id = ?", (self.bundle["id"],))
                other.commit()
            finally:
                other.close()

        thread = threading.Thread(target=reaped)
        thread.start()
        ended = self.supervisor().run()
        thread.join()
        self.assertIsNone(ended["outcome"], ended)
        self.assertTrue(group_gone(build.run(self.db, self.bundle["id"])["builder_pgid"]), ended)
        self.assertEqual(self.calls("sd-review"), [])

    def test_a_child_runs_only_after_its_group_is_recorded(self):
        """Failure table, Child: a write that fails closes the gate; the child exits unrun."""
        self.press()
        build.write(self.db, self.bundle["id"], step="building")
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        with patch_family(build, "write", return_value=False):
            with self.assertRaises(build_run.Lost):
                supervisor.child([*self.tools.claude, "-p", "x"], cwd=self.root, name="gated")
        self.assertEqual(self.calls("claude"), [], "the fake never started")

    def test_a_locked_database_once_keeps_the_run_at_its_step(self):
        """pack sd:6588: the supervisor's group write meets one `database is locked`, retries, and the child runs."""
        self.press()
        build.write(self.db, self.bundle["id"], step="reviewing")

        class Locked:
            """The fixture connection whose next `BEGIN IMMEDIATE` fails once, as a held write lock does."""
            def __init__(self, connection):
                self.connection, self.armed = connection, False

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def execute(self, sql, parameters=()):
                if self.armed and sql == "BEGIN IMMEDIATE":
                    self.armed = False
                    raise sqlite3.OperationalError("database is locked")
                return self.connection.execute(sql, parameters)

        locked = Locked(self.db)
        supervisor = build_run.Supervisor(locked, self.bundle["id"], tools=self.tools, log_root=self.logs,
                                          environ=self.env, cited=ADAPTER.cited, beat_seconds=0.2, timeout=30,
                                          grace=0.5)
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        locked.armed = True
        with mock.patch.object(database, "LOCK_WAITS", (0.01,)):
            code = supervisor.child([*self.tools.claude, "-p", "x"], cwd=self.root, name="locked")
        self.assertFalse(locked.armed, "the lock was met")
        self.assertEqual(code, 0)
        self.assertEqual(len(self.calls("claude")), 1)
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["step"], row["outcome"]), ("reviewing", None))

    def test_a_beat_the_lock_refuses_skips_the_beat(self):
        """pack sd:6741: a beat whose lock outlasts every retry is skipped, not raised. Before, the
        `database is locked` escaped `child` and the supervisor died at reviewing (6 of 9 losses)."""
        self.press()
        build.write(self.db, self.bundle["id"], step="reviewing")
        self.plan(claude=["slow"])
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        real = build.beat
        refused: list[str] = []

        def beat(connection, ident):
            if not refused:
                refused.append(ident)
                raise sqlite3.OperationalError("database is locked")
            return real(connection, ident)

        with patch_family(build, "beat", beat):
            code = supervisor.child([*self.tools.claude, "-p", "x"], cwd=self.root, name="locked")
        self.assertEqual((refused, code), ([self.bundle["id"]], 0))
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["step"], row["outcome"]), ("reviewing", None))

    def test_a_second_supervisor_registers_nothing(self):
        self.press()
        self.assertTrue(build.register(self.db, self.bundle["id"], pid=4242, pgid=4242, start="x"))
        ended = self.supervisor().run()
        self.assertIn("another supervisor", ended["why"])
        self.assertEqual(build.run(self.db, self.bundle["id"])["supervisor_pid"], 4242)
        self.assertEqual(self.calls(), [])

    def test_a_long_title_blocks_before_the_lane(self):
        self.press()
        self.write_pr("feat(fixture): " + "x" * 60)
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_a_body_the_lane_refuses_blocks_with_its_reason(self):
        """Review round 1: the lane's own line check refuses a long body line; the run blocks naming it."""
        self.press()
        self.write_pr(body="## Summary\n\n" + "x" * 80 + "\n")
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("limit 72", ended["blocked"])
        self.assertIn("72 characters or less outside a code fence", build_run.BRIEF)

    def test_an_enqueue_refusal_goes_back_to_the_builder(self):
        """Pack sd:6926: run 14299dfe passed review, then enqueue refused its body lines; the builder fixes it."""
        self.press()
        self.write_pr(body="## Summary\n\n" + "x" * 80 + "\n")
        self.plan(claude=["pass", "fix1", "fix2"], sd_review=["clean"])
        ended = self.supervisor(checked=ADAPTER.enqueue_refusals).run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertEqual(self.calls("sd-review"), [], "no review is spent on a branch enqueue refuses")
        fix = [call["argv"] for call in self.calls("claude")][1]
        self.assertIn("body line 3 is 80 characters (limit 72)", fix[fix.index("-p") + 1])
        self.assertIn("Fence each failure table", build_run.BRIEF)
        self.assertIn("`example.test`", build_run.BRIEF)

    def test_a_lane_blocker_with_no_disposition_is_left_to_prepare(self):
        """Lane review of build/sd-1557: a preflight disposition read spent fix rounds on a finding main may
        fix, as prepare's catch-up moves the head. Prepare alone, at the final head, checks dispositions."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended.get("outcome"))
        # The fake `sd-ship` answers only `lane`: a disposition read would fail the run.
        self.assertEqual([call for call in self.calls("sd-ship") if "adjudicate" in call["argv"]], [])

    def test_a_usage_limit_in_a_fix_resumes_that_fix_without_a_round(self):
        """Review of build/sd-1557: a limit in the fix resumed at `reviewing`, which charged the same blockers
        another round. The claim resumes the fix itself, with the round's blockers and session."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "rate_limited"], sd_review=["blocking"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.assertEqual(build.run(self.db, again["id"])["step"], "fixing")
        self.plan(claude=["fix1"], sd_review=["clean"])
        self.assertEqual(self.supervisor(again["id"]).run()["step"], "enqueued")
        fix = [call["argv"] for call in self.calls("claude")][-1]
        self.assertEqual(fix[fix.index("--resume") + 1], "session-fixture")
        self.assertIn("- work.txt:1 a blocker", fix[fix.index("-p") + 1])
        self.assertEqual(build.run(self.db, again["id"])["review_round"], 1, "the resumed fix charged no round")

    def resume_limited(self):
        """The claim after the builder's usage limit resets: the build again, at its `fixing` step."""
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.assertEqual(build.run(self.db, again["id"])["step"], "fixing")
        return again

    def conflict_notes(self):
        return self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE ?",
                               (self.items[0], build_run.CONFLICT_FIX + "%")).fetchone()[0]

    def test_a_usage_limit_in_a_conflict_fix_resumes_that_conflict_fix(self):
        """Review of sd:12837: the conflict's blocker lived in memory alone, so the claim after a limit found
        no round's blockers at round 0 and skipped the fix: the next enqueue met the conflict again and
        spent another of its `CONFLICT_FIXES`. The claim resumes the conflict fix itself."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "rate_limited"], sd_review=["clean"], sd_ship=["default", "conflict"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        again = self.resume_limited()
        self.plan(claude=["fix1"], sd_review=["clean"], sd_ship=["default"])
        before = len(self.calls("claude"))
        self.assertEqual(self.supervisor(again["id"]).run().get("step"), "enqueued")
        resumed = [call["argv"] for call in self.calls("claude")][before:]
        self.assertEqual(len(resumed), 1, "the claim ran the limited conflict fix again")
        self.assertIn("conflicts with origin/main in work.txt", resumed[0][resumed[0].index("-p") + 1])
        self.assertEqual(self.conflict_notes(), 1, "the resumed fix spent no second conflict round")

    def test_a_usage_limit_in_a_late_conflict_fix_resumes_it_not_the_class_pass(self):
        """Review of sd:12837: past the review bound the claim resumed with the last review round's blockers
        and its class pass brief, not the conflict the limited fix was working on."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.write_pr()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), "rate_limited", "rate_limited"],
                  sd_review=["blocking"] * R + ["clean"], sd_ship=["default", "conflict"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        again = self.resume_limited()
        self.plan(claude=["fixz"], sd_review=["clean"], sd_ship=["default"])
        self.assertEqual(self.supervisor(again["id"]).run().get("step"), "enqueued")
        fix = [call["argv"] for call in self.calls("claude")][-1]
        prompt = fix[fix.index("-p") + 1]
        self.assertIn("conflicts with origin/main in work.txt", prompt)
        self.assertNotIn("do one class pass", prompt)
        self.assertNotIn("- work.txt:1 a blocker", prompt)

    def test_a_usage_limit_in_a_fix_keeps_the_prior_review_to_verify(self):
        """pack sd:10236: the resumed fix is a new run, whose own log names hold no review, so the next review
        lost the blocking round's report and reviewed the branch afresh, clearing without verifying it. The
        resumed run verifies the report the limited run's round left."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "rate_limited"], sd_review=["blocking"])
        first = self.supervisor()
        self.assertEqual(first.run()["outcome"], "rate_limited")
        blocking = json.loads(first.out("review").read_text(encoding="utf-8"))
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.plan(claude=["fix1"], sd_review=["clean"])
        resumed = self.supervisor(again["id"])
        self.assertEqual(resumed.run()["step"], "enqueued")
        review = [call["argv"] for call in self.calls("sd-review")][-1]
        self.assertIn("--verify-report", review, "the resumed fix's review verified no prior report")
        self.assertEqual(review[review.index("--base") + 1], blocking["subject"]["head"])
        self.assertEqual(json.loads(resumed.out("prior").read_text(encoding="utf-8")), blocking)

    def resumed_with_broken_report(self, broken: str):
        """A usage-limited blocking round resumed as a new run whose own review report cannot be read."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "rate_limited"], sd_review=["blocking"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        resumed = self.supervisor(again["id"])
        own = resumed.out("review")
        own.write_bytes(b'{"subject": "\xff\xfe"}' if broken == "bytes" else b"{}")
        if broken == "mode":
            own.chmod(0)
            self.addCleanup(own.chmod, 0o644)
        # A fix commit after the blocking round: the older report is then a verifiable prior.
        (resumed.work / "work.txt").write_text("fixed\n", encoding="utf-8")
        for argv in (["add", "work.txt"], ["-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qm", "fix"]):
            subprocess.run(["git", "-C", str(resumed.work), *argv], check=True)
        head = subprocess.run(["git", "-C", str(resumed.work), "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
        return resumed, head

    def test_an_own_report_not_utf8_reviews_in_full_not_an_older_runs(self):
        """Lane review of build/sd-1726 (pack sd:10235): a resumed run whose own report is not UTF-8 walked on
        to the earlier run's report and verified those stale findings. Its own report exists: review in full."""
        resumed, head = self.resumed_with_broken_report("bytes")
        self.assertIsNone(resumed.prior_review(head), "an older run's report stood in for an unreadable one")

    def resumed_with_no_report(self):
        """`resumed_with_broken_report` with no own report, after a control: the earlier run's report verifies."""
        resumed, head = self.resumed_with_broken_report("none")
        resumed.out("review").unlink()
        self.assertIsNotNone(resumed.prior_review(head), "control: the earlier run's report did not verify")
        resumed.out("prior").unlink()
        return resumed, head

    def test_an_earlier_runs_prior_alone_reviews_in_full(self):
        """Lane review of build/sd-1726 (pack sd:10235): the archive had moved the newest earlier run's
        `review.out` but not yet its `prior.out`, so the resume verified that older kept report, which omits
        the moved round's blockers. A run's prior with no last report beside it is no prior: review in full."""
        resumed, head = self.resumed_with_no_report()
        earlier = self.db.execute("SELECT id FROM runner_run WHERE build = ? AND run < ? ORDER BY run DESC",
                                  (resumed.row["build"], resumed.row["run"])).fetchone()[0]
        last, kept = (resumed.logs / f"{earlier}.{name}.out" for name in ("review", "prior"))
        kept.write_text(last.read_text(encoding="utf-8"), encoding="utf-8")
        last.unlink()
        self.assertIsNone(resumed.prior_review(head), "the archived round's older kept report was verified")

    def test_a_walk_stops_at_an_earlier_run_the_archive_may_have_emptied(self):
        """Lane review of build/sd-1726 (pack sd:10235): a run that ended other than rate_limited may have
        lost its reports to the archive before the resume; the walk went on to an older run's report.
        Only a rate_limited run, whose files the archive keeps while it is the last, lets the walk pass it."""
        resumed, head = self.resumed_with_no_report()
        build_id, number = resumed.row["build"], resumed.row["run"]
        self.db.execute("UPDATE runner_run SET run = ? WHERE id = ?", (number + 1, resumed.ident))
        columns = [row[1] for row in self.db.execute("PRAGMA table_info(runner_run)") if row[1] not in ("id", "run")]
        listed = ", ".join(columns)
        self.db.execute(f"INSERT INTO runner_run (id, run, {listed}) SELECT 'emptied', ?, {listed} FROM runner_run "
                        f"WHERE build = ? AND run = ?", (number, build_id, number - 1))
        self.db.execute("UPDATE runner_run SET outcome = 'blocked', start_step = 'fixing' WHERE id = 'emptied'")
        self.db.commit()
        resumed.row = build.run(self.db, resumed.ident)
        self.assertIsNone(resumed.prior_review(head), "the walk passed a run the archive may have emptied")

    def test_an_own_report_with_no_read_permission_reviews_in_full(self):
        """Lane review of build/sd-1726 (pack sd:10235): the same walk for a report the run cannot open."""
        resumed, head = self.resumed_with_broken_report("mode")
        self.assertIsNone(resumed.prior_review(head), "an older run's report stood in for an unreadable one")

    def test_a_resumed_fix_verifies_the_review_an_archive_tick_passed(self):
        """Review of build/sd-1726 (pack sd:10236): the archive moves a released run's own files to the bulk
        root, so a usage-limited run's review left before the resume and the resumed fix reviewed afresh. Its
        log moves and its review stays, so no `log_path` says where a moved review would be (class pass)."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "rate_limited"], sd_review=["blocking"])
        first = self.supervisor()
        self.assertEqual(first.run()["outcome"], "rate_limited")
        blocking = json.loads(first.out("review").read_text(encoding="utf-8"))
        bulk = self.root / "archive"  # the fixture's live root is named `bulk`
        moved = build_run.archive(self.db, self.logs, bulk, settle=-60)
        self.assertIn(str(bulk / first.log.relative_to(self.logs)), moved, "the limited run's log did not move")
        self.assertNotIn(str(bulk / first.out("review").relative_to(self.logs)), moved,
                         "the archive moved a review the resume reads")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.plan(claude=["fix1"], sd_review=["clean"])
        resumed = self.supervisor(again["id"])
        self.assertEqual(resumed.run()["step"], "enqueued")
        review = [call["argv"] for call in self.calls("sd-review")][-1]
        self.assertIn("--verify-report", review, "the resumed fix lost the review an archive tick passed")
        self.assertEqual(review[review.index("--base") + 1], blocking["subject"]["head"])

    def test_a_resumed_fix_keeps_every_blocker_whole(self):
        """Review of build/sd-1557: the resumed fix read its blockers back from the 4000-character note, so a
        multiline finding lost its tail, its bullet read as a blocker of its own and a later finding was cut.
        The resumed prompt is the interrupted one."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "rate_limited"], sd_review=["blocking-long"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.plan(claude=["fix1"], sd_review=["clean"])
        self.assertEqual(self.supervisor(again["id"]).run()["step"], "enqueued")
        limited, resumed = ([call["argv"] for call in self.calls("claude")][n] for n in (1, 2))
        said = resumed[resumed.index("-p") + 1]
        self.assertIn("later.txt:9 a later blocker", said)
        self.assertIn("x" * 4500, said)
        self.assertEqual(said, limited[limited.index("-p") + 1], "the same brief as the interrupted fix")

    def test_a_usage_limit_in_the_last_plain_fix_resumes_a_plain_fix(self):
        """Review of build/sd-1557: a limit in the round before the ruling round resumes with the brief it had,
        the plain FIX (sd:14520: no class pass), not the ruling round's."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.write_pr()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R)), "rate_limited", "rate_limited"], sd_review=["blocking"] * R)
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.plan(claude=["fixc"], sd_review=["clean"])
        self.assertEqual(self.supervisor(again["id"]).run()["step"], "enqueued")
        fix = [call["argv"] for call in self.calls("claude")][-1]
        self.assertIn("the instance reported", fix[fix.index("-p") + 1])
        self.assertNotIn("rule each numbered blocker", fix[fix.index("-p") + 1])
        self.assertEqual(build.run(self.db, again["id"])["review_round"], R)

    def test_a_usage_limit_in_the_ruling_round_resumes_the_ruling_round(self):
        """sd:10286: a limit in the ruling round resumes with RULING, not the class pass or a plain fix."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.write_pr()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), "rate_limited", "rate_limited"],
                  sd_review=["blocking"] * (R + 1))
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.plan(claude=[self.fixed_ruling()], sd_review=["clean"])
        self.assertEqual(self.supervisor(again["id"]).run()["step"], "enqueued")
        fix = [call["argv"] for call in self.calls("claude")][-1]
        self.assertIn("rule each numbered blocker", fix[fix.index("-p") + 1])
        self.assertEqual(build.run(self.db, again["id"])["review_round"], R + 1)

    def test_a_usage_limit_resume_keeps_the_ruling_rounds_rulings(self):
        """Review of sd:10286: the resumed run has a new id, so its own review file is not the review the
        rulings judged. A reject the resumed ruling round writes still applies, as in one run."""
        R = build_run.REVIEW_ROUNDS
        self.press()
        self.write_pr()
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), "rate_limited", "rate_limited"],
                  sd_review=[*["blocking"] * R, "blocking2"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        (self.plans / "rulings.txt").write_text(json.dumps([
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "no failing input"}]))
        self.plan(claude=["rule_apart"], sd_review=["repeat2"])
        ended = self.supervisor(again["id"]).run()
        self.assertNotIn("not applied", self.decisions()[1])
        self.assertEqual(ended.get("step"), "enqueued", ended)

    def test_a_retry_with_no_local_branch_starts_from_the_pushed_one(self):
        """sd:10143: a retry the hub built and the lane pushed goes back to its lane host, whose checkout has no
        such branch; the worktree started it from the base, without the bundle's commits. It starts from the push."""
        self.press()
        other = support.repository(self.root / "elsewhere")
        support.git(other, "remote", "add", "origin", str(self.root / "origin.git"))
        support.git(other, "fetch", "-q", "origin")
        support.git(other, "checkout", "-q", "-b", self.bundle["branch"], "origin/main")
        (other / "work.txt").write_text("built on the hub\n", encoding="utf-8")
        support.git(other, "add", "work.txt")
        support.git(other, "commit", "-qm", "feat: hub work")
        pushed = support.git(other, "rev-parse", "HEAD")
        support.git(other, "push", "-q", "origin", self.bundle["branch"])
        self.write_pr()  # the run's log folder
        self.assertEqual(self.supervisor().worktree(), "building")
        self.assertEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"), pushed)

    def test_a_retry_whose_work_is_on_another_host_and_not_pushed_blocks(self):
        """Review of build/sd-1688: a retry routed to its lane host after the hub built it started from the
        base when origin lacked the branch, and the builder rebuilt without the hub's commits. It blocks."""
        self.press()
        stamp = build.clock()
        self.db.execute("UPDATE runner_run SET outcome = 'blocked', step = 'enqueued', released_at = ? "
                        "WHERE id = ?", (stamp, self.bundle["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (stamp, self.bundle["id"]))
        self.db.execute("UPDATE build SET status = 'queued' WHERE id = ?", (self.bundle["build"],))
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (self.items[0],))
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = ?", (str(self.repo),))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees", hosts=frozenset({"work"}))
        assert again is not None and again["owner"] == "fixture@work", again
        self.write_pr()  # the run's log folder
        ended = self.supervisor(again["id"]).worktree()
        self.assertIsInstance(ended, dict, "the worktree was started from the base")
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn(f"{again['branch']} holds the work of a run on the hub", ended["blocked"])

    def test_a_second_retry_after_that_block_does_not_start_from_the_base_either(self):
        """Class pass, review of build/sd-1688: the guard read only the run before, so once one attempt on the
        lane host had blocked, the next read that attempt, on its own host, and started from the base."""
        self.test_a_retry_whose_work_is_on_another_host_and_not_pushed_blocks()
        first = self.latest()
        self.assertEqual(first["step"], "worktree")
        stamp = build.clock()  # released and queued again, as Retry does
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", (stamp, first["id"]))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (stamp, first["id"]))
        self.db.execute("UPDATE build SET status = 'queued' WHERE id = ?", (self.bundle["build"],))
        self.db.execute("UPDATE item SET status = 'ready', fields = json_remove(fields, '$.park') WHERE id = ?",
                        (self.items[0],))
        again = next(filter(None, (build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                               root=self.root / "worktrees", hosts=hosts)
                                   for hosts in (frozenset({"work"}), None))), None)
        assert again is not None
        self.db.execute("UPDATE runner_run SET owner = 'fixture@work' WHERE id = ?", (again["id"],))
        ended = self.supervisor(again["id"]).worktree()
        self.assertIsInstance(ended, dict, "the worktree was started from the base")
        self.assertIn("holds the work of a run on the hub", ended["blocked"])

    def requeue(self, run, *, lane_host):
        """`run` ended blocked while the lane held its pushed entry (not handed back, as a lane failure is) and
        queued again, as Retry does, the lane on `lane_host`."""
        stamp = build.clock()
        self.db.execute("UPDATE runner_run SET outcome = 'blocked', step = 'enqueued', released_at = ? "
                        "WHERE id = ?", (stamp, run))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (stamp, run))
        self.db.execute("UPDATE build SET status = 'queued' WHERE id = ?", (self.bundle["build"],))
        self.db.execute("UPDATE item SET status = 'ready', fields = json_remove(fields, '$.park') WHERE id = ?",
                        (self.items[0],))
        self.db.execute("UPDATE repo SET lane_host = ? WHERE path = ?", (lane_host, str(self.repo)))
        if lane_host:
            record_state(self.db, "heartbeat", key=f"build-dispatch@{lane_host}", body={})
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees", hosts=frozenset({lane_host}) if lane_host else None)
        assert again is not None, "the Retry was not claimed"
        return again

    def moved_back(self, *, narrow=False):
        """The hub built A in its worktree and the lane pushed it; a satellite's retry pushed B on top; the
        lane moved back to the hub, whose Retry run claims the bundle with its old worktree still at A.
        With `narrow`, the hub's checkout fetches only main from then on, so its tracking ref of the branch
        stays at A. The Retry run and B."""
        self.press()
        self.write_pr()
        self.assertEqual(self.supervisor().worktree(), "building")
        work = Path(self.bundle["work_path"])
        (work / "a.txt").write_text("hub work\n", encoding="utf-8")
        support.git(work, "add", "a.txt")
        support.git(work, "commit", "-qm", "feat: hub work")
        support.git(work, "push", "-q", "origin", self.bundle["branch"])
        if narrow:
            support.git(self.repo, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
        away = self.requeue(self.bundle["id"], lane_host="work")
        self.assertEqual(away["owner"], "fixture@work")
        other = support.repository(self.root / "elsewhere")
        support.git(other, "remote", "add", "origin", str(self.root / "origin.git"))
        support.git(other, "fetch", "-q", "origin")
        support.git(other, "checkout", "-q", "-b", self.bundle["branch"], f"origin/{self.bundle['branch']}")
        (other / "b.txt").write_text("satellite work\n", encoding="utf-8")
        support.git(other, "add", "b.txt")
        support.git(other, "commit", "-qm", "feat: satellite work")
        support.git(other, "push", "-q", "origin", self.bundle["branch"])
        newer = support.git(other, "rev-parse", "HEAD")
        back = self.requeue(away["id"], lane_host=None)
        self.assertEqual(back["owner"], "fixture")
        self.assertEqual(back["work_path"], self.bundle["work_path"])
        self.assertEqual(build.work_elsewhere(self.db, back["id"]), "work")
        return back, newer

    def test_a_retry_back_on_the_hub_resumes_its_kept_worktree_at_the_newer_push(self):
        """Review of build/sd-1688: a Retry routed back to a host whose kept worktree predates another
        host's push resumed it as it was, and the builder worked without that push."""
        back, newer = self.moved_back()
        self.assertEqual(self.supervisor(back["id"]).worktree(), "building")
        self.assertEqual(support.git(Path(back["work_path"]), "rev-parse", "HEAD"), newer)

    def test_a_retry_back_on_the_hub_starts_its_local_branch_at_the_newer_push(self):
        """Review of build/sd-1688: with the worktree gone, the local branch still at the older head won over
        the fetched one."""
        back, newer = self.moved_back()
        support.git(self.repo, "worktree", "remove", "--force", back["work_path"])
        self.assertEqual(self.supervisor(back["id"]).worktree(), "building")
        self.assertEqual(support.git(Path(back["work_path"]), "rev-parse", "HEAD"), newer)

    def test_a_retry_back_on_the_hub_whose_kept_worktree_diverged_blocks(self):
        """Review of build/sd-1688: a kept worktree with commits the newer push lacks cannot take it by a
        fast-forward; the run blocks and names both heads instead of building without the push."""
        back, _ = self.moved_back()
        work = Path(back["work_path"])
        (work / "c.txt").write_text("unpushed\n", encoding="utf-8")
        support.git(work, "add", "c.txt")
        support.git(work, "commit", "-qm", "feat: unpushed")
        ended = self.supervisor(back["id"]).worktree()
        self.assertIsInstance(ended, dict, "the run resumed without the newer push")
        self.assertIn("diverged", ended["blocked"])

    def test_a_retry_back_on_the_hub_keeps_an_ignored_file_the_push_would_overwrite(self):
        """Review of build/sd-1688: the fast-forward to the newer push overwrote an ignored local file the
        push tracks, as git does by default; the run blocks and the file keeps its content."""
        back, _ = self.moved_back()
        work = Path(back["work_path"])
        exclude = Path(support.git(work, "rev-parse", "--git-common-dir"))
        exclude = (exclude if exclude.is_absolute() else work / exclude) / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write("b.txt\n")
        (work / "b.txt").write_text("local only\n", encoding="utf-8")
        ended = self.supervisor(back["id"]).worktree()
        self.assertIsInstance(ended, dict, "the run overwrote the ignored file")
        self.assertIn("ignored", ended["blocked"])
        self.assertEqual((work / "b.txt").read_text(encoding="utf-8"), "local only\n")

    def test_a_moved_retry_reads_the_branch_from_origin_not_its_tracking_ref(self):
        """Class pass, review of build/sd-1688: the worktree step took origin's head of the branch from the
        tracking ref, which a fetch that does not name the branch leaves where it was. A kept worktree, a
        local branch and a start with neither all resumed at the older head."""
        for shape in ("kept worktree", "local branch", "neither"):
            with self.subTest(shape=shape):
                back, newer = self.moved_back(narrow=True)
                if shape != "kept worktree":
                    support.git(self.repo, "worktree", "remove", "--force", back["work_path"])
                if shape == "neither":
                    support.git(self.repo, "branch", "-qD", back["branch"])
                self.assertEqual(self.supervisor(back["id"]).worktree(), "building")
                self.assertEqual(support.git(Path(back["work_path"]), "rev-parse", "HEAD"), newer)
            self.tearDown()
            self.setUp()

    def test_a_moved_retry_starts_at_the_head_its_fetch_brought_not_the_one_listed(self):
        """Lane review of build/sd-1688: origin's head was read by ls-remote, then the branch fetched; a push
        between the two left the run at the listed, older head although the fetch brought the newer one."""
        back, _ = self.moved_back()
        other = self.root / "elsewhere"
        supervisor = self.supervisor(back["id"])
        child = supervisor.child
        latest: list[str] = []

        def push_first(argv, **kwargs):
            if "fetch" in argv and f"refs/heads/{back['branch']}" in " ".join(argv) and not latest:
                (other / "c.txt").write_text("later satellite work\n", encoding="utf-8")
                support.git(other, "add", "c.txt")
                support.git(other, "commit", "-qm", "feat: later satellite work")
                support.git(other, "push", "-q", "origin", back["branch"])
                latest.append(support.git(other, "rev-parse", "HEAD"))
            return child(argv, **kwargs)

        supervisor.child = push_first
        self.assertEqual(supervisor.worktree(), "building")
        self.assertEqual(support.git(Path(back["work_path"]), "rev-parse", "HEAD"), latest[0])

    def test_a_moved_retry_blocks_on_a_branch_origin_no_longer_has(self):
        """Class pass, review of build/sd-1688: a branch deleted on origin stays in the tracking ref, so the
        step read the stale ref as the push and built on it. Origin itself answers: the run blocks."""
        for shape in ("kept worktree", "neither"):
            with self.subTest(shape=shape):
                back, _ = self.moved_back()
                support.git(self.root / "origin.git", "update-ref", "-d", f"refs/heads/{back['branch']}")
                if shape == "neither":
                    support.git(self.repo, "worktree", "remove", "--force", back["work_path"])
                    support.git(self.repo, "branch", "-qD", back["branch"])
                ended = self.supervisor(back["id"]).worktree()
                self.assertIsInstance(ended, dict, "the run built on a branch origin lacks")
                self.assertIn("push it from work", ended["blocked"])
            self.tearDown()
            self.setUp()

    def subset_retry_of_work_pushed_elsewhere(self, kept):
        """A three-item bundle whose first run, on a satellite, pushed work for all three; a subset Retry on
        the hub leaves the third out. The hub's branch (and worktree, with `kept`) sits at the base, clean."""
        supervisor = self.left_out_of_a_retry(run=False)
        self.db.execute("UPDATE runner_run SET owner = 'fixture@work', step = 'enqueued' WHERE build = ? "
                        "AND id != ?", (self.bundle["build"], self.bundle["id"]))
        self.assertEqual(build.work_elsewhere(self.db, self.bundle["id"]), "work")
        branch = self.bundle["branch"]
        other = support.repository(self.root / "elsewhere")
        support.git(other, "remote", "add", "origin", str(self.root / "origin.git"))
        support.git(other, "fetch", "-q", "origin")
        support.git(other, "checkout", "-q", "-b", branch, "origin/main")
        (other / "b.txt").write_text("work for all three\n", encoding="utf-8")
        support.git(other, "add", "b.txt")
        support.git(other, "commit", "-qm", "feat: satellite work")
        support.git(other, "push", "-q", "origin", branch)
        support.git(self.repo, "fetch", "-q", "origin", "main")
        support.git(self.repo, "branch", "-q", branch, "origin/main")
        if kept:
            support.git(self.repo, "worktree", "add", "-q", self.bundle["work_path"], branch)
        return supervisor

    def test_a_subset_retry_counts_the_push_it_would_take_as_earlier_work(self):
        """Class pass, review of build/sd-1688: the split guard read the checkout before the fast-forward to
        the other host's push, recorded a clean start, and the builder inherited the left item's work."""
        for kept in (True, False):
            with self.subTest(kept=kept):
                self.assert_split_first(self.subset_retry_of_work_pushed_elsewhere(kept))
            self.tearDown()
            self.setUp()

    def test_a_cross_host_subset_retry_origin_lacks_keeps_the_split_guard_unread(self):
        """Review of build/sd-2394: with the other host's branch gone from origin, the hub's stale branch or
        worktree at the base read clean, so the split guard recorded a clean start, and only then did the
        step block on the missing push. The next Retry, the push restored, skipped the guard and inherited
        the left item's work. The step blocks before the guard reads anything."""
        for kept in (True, False):
            with self.subTest(kept=kept):
                supervisor = self.subset_retry_of_work_pushed_elsewhere(kept)
                support.git(self.root / "origin.git", "update-ref", "-d", f"refs/heads/{self.bundle['branch']}")
                ended = supervisor.worktree()
                self.assertIsInstance(ended, dict, "the run built on a branch origin lacks")
                self.assertIn("push it from work", ended["blocked"])
                self.assertEqual(build.split(self.db, self.bundle["build"]), "unread")
            self.tearDown()
            self.setUp()

    def test_a_usage_limit_reclaim_refuses_a_worktree_on_another_branch(self):
        """Review of build/sd-1557: the reclaim resumed at building or fixing, past the worktree step's branch
        guard, so a checkout switched during the hold took the builder's commits. The guard runs first."""
        self.press()
        self.write_pr()
        self.plan(claude=["rate_limited"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        support.git(Path(self.bundle["work_path"]), "checkout", "-q", "-b", "operator-side")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.assertEqual(build.run(self.db, again["id"])["step"], "building")
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(again["id"]).run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("is on operator-side, not build/sd-", ended["blocked"])
        self.assertEqual(len(self.calls("claude")), 1, "no builder ran on the switched checkout")

    def test_a_sent_finding_briefs_how_to_record_a_rejection(self):
        """sd:10010: a Send to builder note may reject a review finding; the brief says how to record it."""
        self.press()
        add_note(self.db, self.items[0], "comment", "Send to builder: reject a.py:2, the pin is checked in b.py:9")
        # Noted before this run started, as a Send to builder's note is.
        self.db.execute("UPDATE note SET timestamp = (SELECT created_at FROM runner_run WHERE id = ?) "
                        "WHERE body LIKE 'Send to builder: reject%'", (self.bundle["id"],))
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertIn("reject a.py:2", prompt)
        self.assertIn(f"adjudicate --item {self.items[0]} --expected-head <HEAD> --json", prompt)
        self.assertIn("`--dispositions-file /dev/stdin`", prompt)

    def test_the_leak_guard_is_checked_before_the_review(self):
        """Pack sd:6926: the pre-push leak guard refused a test's real first name only at enqueue."""
        system = self.root / "system"
        guard = system / "local-leak-guard" / "leak-guard.sh"
        guard.parent.mkdir(parents=True)
        guard.write_text('echo "  $(git rev-parse --short HEAD) added (path withheld: it matches)" >&2\nexit 1\n')
        head = support.git(self.repo, "rev-parse", "HEAD")
        environ = {**os.environ, "SYSTEM_TOOLS_ROOT": str(system)}
        self.assertEqual(ADAPTER.enqueue_refusals(self.repo, "origin/main", head, "fix: x", "", environ=environ), [],
                         "no leak-guard hook, no leak-guard check")
        hook = self.repo / ".git" / "hooks" / "pre-push"
        hook.write_text("#!/bin/sh\n# installed by local-leak-guard\n")
        found = ADAPTER.enqueue_refusals(self.repo, "origin/main", head, "fix: x", "", environ=environ)
        self.assertEqual(len(found), 1, found)
        self.assertIn("leak guard refuses these commits", found[0])
        self.assertIn("path withheld", found[0])

    def test_a_slow_leak_guard_adds_nothing(self):
        """Pack sd:9483: a guard scan past its timeout raised and ended the supervisor; the push still checks."""
        system = self.root / "system"
        guard = system / "local-leak-guard" / "leak-guard.sh"
        guard.parent.mkdir(parents=True)
        guard.write_text("exit 1\n")
        (self.repo / ".git" / "hooks" / "pre-push").write_text("#!/bin/sh\n# installed by local-leak-guard\n")
        head = support.git(self.repo, "rev-parse", "HEAD")
        environ = {**os.environ, "SYSTEM_TOOLS_ROOT": str(system)}
        real = subprocess.run

        def run(argv, *args, **kwargs):
            if argv[:2] == ["sh", str(guard)]:
                raise subprocess.TimeoutExpired(argv, 60)
            return real(argv, *args, **kwargs)
        with mock.patch.object(subprocess, "run", side_effect=run):
            self.assertEqual(ADAPTER.enqueue_refusals(self.repo, "origin/main", head, "fix: x", "",
                                                      environ=environ), [])

    def test_a_policy_read_the_hub_cannot_answer_goes_not_to_the_builder(self):
        """Review of build/sd-4275: a dispatcher that loaded sd_db before a migration read the policy as
        SchemaTooNew, and the check sent that `hub_unavailable` refusal to the builder, who has no fix for
        it; each round spent a fix round. The enqueue itself still reads the policy, and retries a hub."""
        sd_lane = importlib.import_module("sd_lane")  # lib/sd_pack, on the path the adapter set
        head = support.git(self.repo, "rev-parse", "HEAD")
        down = sd_lane.LaneError("the repository's policy was not read: SchemaTooNew", code="hub_unavailable")
        for name in ("imported", "check_convention"):
            with self.subTest(check=name), mock.patch.object(sd_lane, name, side_effect=down):
                self.assertEqual(ADAPTER.enqueue_refusals(self.repo, "origin/main", head, "fix: x", ""), [])

    def test_a_failed_build_is_pushed_once(self):
        """Pack sd:6946: the tick pushes a blocked run once on ntfy; a failed send is tried again."""
        self.press()
        build.end(self.db, self.bundle["id"], "blocked", "the review left blockers")
        sent = self.root / "sent.txt"
        notify = self.root / "notify"
        notify.write_text(f'#!/bin/sh\necho "$@" >> {sent}\nexit "${{FAKE_EXIT:-0}}"\n')
        notify.chmod(0o755)
        environ = {**os.environ, "SD_NOTIFY": str(notify)}
        self.assertEqual(ADAPTER.push_failures(self.db, {**environ, "FAKE_EXIT": "1"}), [])
        self.assertEqual(ADAPTER.push_failures(self.db, environ), [f"build:{self.bundle['id']}"])
        self.assertEqual(ADAPTER.push_failures(self.db, environ), [])
        lines = sent.read_text().splitlines()
        self.assertEqual(len(lines), 2, "one failed send, one that landed, none after")
        self.assertIn(f"-t Build blocked: sd:{self.items[0]} -c ntfy", lines[1])

    def test_a_body_the_lint_refuses_goes_back_to_the_builder_before_review(self):
        """sd:13230: the body lint ran only at enqueue, after the review, and blocked the run there: 41 items
        in 30 days (privacy patterns, mostly). The brief asked the builder to run it, in prose. It is now an
        enqueue check of the builder's report: a refusal is a fix round, and no review is spent first."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix"], sd_review=["clean"], sd_docs_lint=["refuse"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        fix = self.calls("claude")[1]["argv"]
        self.assertIn("line 3 matches a privacy pattern", fix[fix.index("-p") + 1])
        self.assertEqual(len(self.calls("sd-review")), 1)
        self.assertEqual(self.latest()["review_round"] or 0, 0, "a precheck fix counts no review round")

    def test_a_body_the_lint_refuses_blocks_naming_the_line(self):
        """Pack sd:6402: the lint's failures go to stderr; the block names them, and the brief warns. Its
        enqueue-time run stays the backstop for the body enqueue publishes (sd:13230): here it passed at the
        builder's report and refuses at enqueue."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"], sd_docs_lint=["default", "refuse"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("line 3 matches a privacy pattern", ended["blocked"])
        self.assertIn(".lint.err.out", ended["blocked"])
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])
        self.assertIn("names no local path", build_run.BRIEF)

    def test_the_brief_keeps_closes_lines_out_of_the_body(self):
        """Pack sd:6626: run 137 copied its commit's Closes: trailer into the body; enqueue refuses it."""
        self.assertIn("The body carries no `Closes:` line", build_run.BRIEF)

    def test_the_brief_cites_an_item_on_every_commit(self):
        """sd:10319: builders committed review fix-ups with no trailer, so a bundle drop refused: 'commit ... cites
        no item'. Each fix-up of a delivered item carries its `Closes:` trailer again (review); a fix brief says so
        again. A slice's commit says `Refs:` (sd:16349), and so does its fix: `Closes:` there closes the whole item."""
        self.assertIn("that item's `Closes: sd:N` trailer again", build_run.BRIEF)
        self.assertIn("only part of an item, one slice of a larger one, with a `Refs: sd:N` trailer",
                      " ".join(build_run.BRIEF.split()))
        for brief in (build_run.FIX, CAP_RULING):
            said = " ".join(brief.split())
            self.assertIn("its item's `Closes: sd:N` trailer on it, or `Refs: sd:N` when the branch's commits only "
                          "refer to that item", said)

    def test_the_brief_says_prepare_refuses_a_commit_naming_no_item(self):
        """sd:14753: `sd-ship prepare` refuses a commit below the tip that names no item, as a rebase lands it
        as it is; the brief says why each commit carries its trailer, so a lead need not squash after review."""
        self.assertIn("refuses a commit below the tip that names no item", " ".join(build_run.BRIEF.split()))

    def test_the_brief_runs_make_precheck_before_the_report(self):
        """sd:12840: the lane failed on precheck tests and the mypy ratchet a builder never ran; the brief
        has each builder run `make precheck`, which runs `make lint`, before its report."""
        rule = build_run.BRIEF.index("`make precheck`")
        self.assertIn("`make lint`", build_run.BRIEF[rule:rule + 300])
        self.assertIn("mypy ratchet", build_run.BRIEF[rule:rule + 300])
        self.assertLess(rule, build_run.BRIEF.index("Your final message is your report"))

    def test_the_brief_runs_a_delete_pass_before_the_body(self):
        """sd:14564: no step looked for code to delete before a reviewer saw a change; the builder runs
        ponytail-review on its own diff after the tests pass and lists each cut in the body's Summary."""
        self.assertLess(build_run.BRIEF.index("{cut}"), build_run.BRIEF.index("Write the pull-request body"))
        self.assertIn("`ponytail:ponytail-review`", build_run.CUT)
        for needle in ("`Cut: <what>`", "`Cut: nothing found`", "`Cut: skill not installed`",
                       "docs-only or deletion-only", "trust boundary"):
            with self.subTest(needle=needle):
                self.assertIn(needle, build_run.CUT)
        # Review round 1: a cut moves the head the gate runs, so precheck runs again after the cuts.
        self.assertIn("rerun the touched tests and `make precheck`", " ".join(build_run.CUT.split()))

    def test_the_brief_names_the_builds_own_base(self):
        """sd:14564 review round 1: the delete pass and the commit check read the diff against origin/main
        while a repository whose `policy.base` names another branch builds from that one."""
        self.assertNotIn("origin/main", build_run.BRIEF)
        self.press(1)
        repos.set_declaration(self.db, self.repo, "policy", {"base": "nightly"})
        prompt = " ".join(build_run.BRIEF.format(**self.supervisor().brief()).split())
        self.assertIn("skill on the diff against origin/nightly,", prompt)
        self.assertIn("check the commits since origin/nightly and the body", prompt)

    def test_the_brief_guesses_no_base_the_hub_refused(self):
        """sd:14564 review round 2: `brief()` reads the base on every call. A git that fails gives
        the default, as at the worktree step; a hub that refuses the row raises, never a guessed base."""
        self.press(1)
        self.tools = dataclasses.replace(self.tools, git=["false"])
        self.assertEqual(self.supervisor().brief()["base"], "origin/main")
        with mock.patch.object(build_run.repos, "declarations", side_effect=SdDbError("refused")), \
                self.assertRaises(SdDbError):
            self.supervisor().brief()

    def test_the_brief_forbids_a_kill_by_pattern(self):
        """Pack sd:6815: build 268's `pkill -f "sd-check --json"` ended the vault job's queued gate."""
        self.assertIn("never `pkill` or `killall`", build_run.BRIEF)

    def test_the_brief_keeps_test_runs_in_the_foreground(self):
        """Pack sd:9183: build 1105's suite hit the 120 s Bash default and moved to the background."""
        self.assertIn("`timeout: 600000`", build_run.BRIEF)
        self.assertIn("never `run_in_background`", build_run.BRIEF)

    def test_a_requeued_bundle_briefs_the_findings_sent_to_its_branch(self):
        """Pack sd:6020: Send to builder writes a finding note and queues the bundle again; the fresh builder's brief
        names the finding and the branch it resumes, and leaves out a note from before the bundle's first run."""
        self.press()
        item = self.items[0]
        add_note(self.db, item, "comment", "Send to builder: an older finding for another branch")
        self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:00+00:00' WHERE body LIKE '%older finding%'")
        build.end(self.db, self.bundle["id"], "cancelled", "the operator cancelled it")
        add_note(self.db, item, "comment", "Send to builder: the Retry label reads wrong on phones")
        lead = self.bundle["build"]
        runner.requeue(self.db, lead, expected_revision=runner.queue_state(self.db, lead)["revision"], who="operator")
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        prompt = build_run.BRIEF.format(**self.supervisor(again["id"]).brief())
        self.assertIn(f"- sd:{item}: the Retry label reads wrong on phones", prompt)
        self.assertIn(f"already holds the commits of an earlier run on {self.bundle['branch']}", prompt)
        self.assertNotIn("older finding", prompt)
        first = build_run.BRIEF.format(**self.supervisor(self.bundle["id"]).brief())
        self.assertNotIn("Send to builder", first)

    def test_a_fresh_build_with_a_finding_briefs_it(self):
        """sd:10320: `sd builds build N --finding TEXT` on a ready item with no build refused: "would be a
        fresh build, with no builder to send it to". It queues the build and its builder reads TEXT."""
        item = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready")
        queued = build.queue_again(self.db, [item], who="operator", finding="pin the clock\n<b>naïve</b>")
        self.assertEqual([(entry["item"], entry["status"]) for entry in queued], [(item, "queued")])
        with self.assertRaises(build.BuildRefused):  # a press repeated: no second build, no second note
            build.queue_again(self.db, [item], who="operator", finding="pin the clock\n<b>naïve</b>")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE ?",
                                         (item, build.FINDING + "%")).fetchone()[0], 1)
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        prompt = build_run.BRIEF.format(**self.supervisor(claimed["id"]).brief())
        self.assertIn(f"- sd:{item}: pin the clock\n<b>naïve</b>", prompt)

    def test_a_fresh_finding_reaches_a_bundle_a_later_item_leads(self):
        """Review of build/sd-1782: the brief read findings from its lead's queue note on; a later-queued item of a
        higher priority led the bundle, so the earlier member's finding note was dropped."""
        member = create_item(self.db, kind="task", title="Member", repo=str(self.repo), status="ready", priority=3)
        build.queue_again(self.db, [member], who="operator", finding="pin the clock")
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (member,))
        lead = create_item(self.db, kind="task", title="Lead", repo=str(self.repo), status="ready", priority=2)
        build.queue(self.db, [lead], who="operator")
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        self.assertEqual([entry["item"] for entry in claimed["members"]], [lead, member])
        prompt = build_run.BRIEF.format(**self.supervisor(claimed["id"]).brief())
        self.assertIn(f"- sd:{member}: pin the clock", prompt)

    def test_a_member_queue_note_written_before_051_still_opens_its_window(self):
        """Pack sd:11274: migration 054 leaves notes as written; a member queued before it keeps its finding."""
        member = create_item(self.db, kind="task", title="Member", repo=str(self.repo), status="ready", priority=3)
        build.queue_again(self.db, [member], who="operator", finding="pin the clock")
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00', body = replace(body, 'Build ', ?) "
                        "WHERE item = ?", ("Build " + "assign" "ment ", member))
        lead = create_item(self.db, kind="task", title="Lead", repo=str(self.repo), status="ready", priority=2)
        build.queue(self.db, [lead], who="operator")
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        prompt = build_run.BRIEF.format(**self.supervisor(claimed["id"]).brief())
        self.assertIn(f"- sd:{member}: pin the clock", prompt)

    def test_a_member_queued_earlier_does_not_revive_another_item_s_older_finding(self):
        """Class pass, review of build/sd-1782: one window for the bundle, opened by its earliest member, took in
        the finding of another member's cancelled build. Each item's window opens at its own queue note."""
        member = create_item(self.db, kind="task", title="Member", repo=str(self.repo), status="ready", priority=3)
        build.queue_again(self.db, [member], who="operator", finding="pin the clock")
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (member,))
        lead = create_item(self.db, kind="task", title="Lead", repo=str(self.repo), status="ready", priority=2)
        gone = build.queue_again(self.db, [lead], who="operator", finding="a cancelled build's order")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (gone,))
        self.db.execute("UPDATE note SET timestamp = '2026-01-02T00:00:00+00:00' WHERE item = ?", (lead,))
        build.queue(self.db, [lead], who="operator")
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        self.assertEqual([entry["item"] for entry in claimed["members"]], [lead, member])
        prompt = build_run.BRIEF.format(**self.supervisor(claimed["id"]).brief())
        self.assertIn(f"- sd:{member}: pin the clock", prompt)
        self.assertNotIn("a cancelled build's order", prompt)

    def test_a_lead_queued_earlier_does_not_revive_a_member_s_cancelled_finding(self):
        """Review of build/sd-1782, round 3: a member's window opened at the earlier of its own queue note and the
        lead's, so a lead queued first took in the finding of the member's cancelled build."""
        lead = create_item(self.db, kind="task", title="Lead", repo=str(self.repo), status="ready", priority=2)
        build.queue(self.db, [lead], who="operator")
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (lead,))
        member = create_item(self.db, kind="task", title="Member", repo=str(self.repo), status="ready", priority=3)
        gone = build.queue_again(self.db, [member], who="operator", finding="a cancelled build's order")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (gone,))
        self.db.execute("UPDATE note SET timestamp = '2026-01-02T00:00:00+00:00' WHERE item = ?", (member,))
        build.queue(self.db, [member], who="operator")
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        self.assertEqual([entry["item"] for entry in claimed["members"]], [lead, member])
        prompt = build_run.BRIEF.format(**self.supervisor(claimed["id"]).brief())
        self.assertNotIn("a cancelled build's order", prompt)

    def test_a_member_requeued_in_the_same_second_does_not_revive_its_cancelled_finding(self):
        """Review of build/sd-1782, round 4: note timestamps have whole seconds, so a member cancelled and queued
        again in the second of its cancelled finding read that finding as inside its window."""
        member = create_item(self.db, kind="task", title="Member", repo=str(self.repo), status="ready", priority=3)
        gone = build.queue_again(self.db, [member], who="operator", finding="a cancelled build's order")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (gone,))
        build.queue(self.db, [member], who="operator")
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (member,))
        lead = create_item(self.db, kind="task", title="Lead", repo=str(self.repo), status="ready", priority=2)
        build.queue(self.db, [lead], who="operator")
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        self.assertEqual([entry["item"] for entry in claimed["members"]], [lead, member])
        prompt = build_run.BRIEF.format(**self.supervisor(claimed["id"]).brief())
        self.assertNotIn("a cancelled build's order", prompt)

    def test_a_lead_requeued_in_the_same_second_does_not_revive_its_cancelled_finding(self):
        """Lane review of build/sd-1782: the lead's window opened at its queue note's whole-second timestamp, so
        a replacement build queued in the second of a cancelled build's finding read it as the operator's."""
        lead = create_item(self.db, kind="task", title="Lead", repo=str(self.repo), status="ready")
        gone = build.queue_again(self.db, [lead], who="operator", finding="a cancelled build's order")[0]["id"]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ?", (gone,))
        build.queue(self.db, [lead], who="operator")
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (lead,))
        claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert claimed is not None
        prompt = build_run.BRIEF.format(**self.supervisor(claimed["id"]).brief())
        self.assertNotIn("a cancelled build's order", prompt)

    def test_a_plain_retry_briefs_review_blockers_as_the_reviewer_s_not_the_operator_s(self):
        """Lead review of pack sd:9498: a plain Retry noted the parked run's blockers as Send to builder, which the
        brief presents as the operator's findings. They are the reviewer's text; only Send to builder is the
        operator's."""
        self.press()
        item = self.items[0]
        build.end(self.db, self.bundle["id"], "blocked", "3 review rounds left blockers: a.py:2 pin check; "
                                                       "check the group, then requeue or cancel; worktree kept")
        # The block holds the run until a reap reads its supervisor gone: release it as that reap does.
        self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (self.bundle["id"],))
        self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                        "WHERE run = ?", (self.bundle["id"], self.bundle["id"]))
        build.retry(self.db, self.bundle["build"], who="operator")
        add_note(self.db, item, "comment", "Send to builder: the Retry label reads wrong on phones")
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        prompt = build_run.BRIEF.format(**self.supervisor(again["id"]).brief())
        operator = prompt.index("The operator sent these findings")
        reviewer = prompt.index("They are the reviewer's text, not an operator")
        self.assertIn(f"- sd:{item}: the Retry label reads wrong on phones", prompt[operator:reviewer])
        self.assertNotIn("a.py:2 pin check", prompt[operator:reviewer])
        self.assertIn(f"- sd:{item}: The last review round left these blockers: a.py:2 pin check", prompt[reviewer:])

    def test_a_retry_briefs_the_lead_s_ruling_since_the_last_run(self):
        """sd:12644: the lead ruled a blocker FIX in a decision note and Retried; the brief carried only the
        parked run's own blockers, and the run reported done without the ruled fix. A ruling from before the
        bundle's window is not replayed."""
        self.press()
        item = self.items[0]
        add_note(self.db, item, "decision", "Lead ruling: the earlier round's pin check is FIX")
        self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:00+00:00' WHERE kind = 'decision'")
        build.end(self.db, self.bundle["id"], "blocked", "3 review rounds left blockers: a.py:2 pin check; "
                                                       "check the group, then requeue or cancel; worktree kept")
        self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (self.bundle["id"],))
        self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                        "WHERE run = ?", (self.bundle["id"], self.bundle["id"]))
        add_note(self.db, item, "decision", "Lead ruling, review of abc123: blocker FIX, the reuse email")
        build.retry(self.db, self.bundle["build"], who="operator")
        # The earlier run started a second after the old ruling, which its own brief carried.
        self.db.execute("UPDATE runner_run SET created_at = '2000-01-01T00:00:01+00:00' WHERE id = ?",
                        (self.bundle["id"],))
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        prompt = build_run.BRIEF.format(**self.supervisor(again["id"]).brief())
        ruled = prompt.index("The lead recorded these rulings")
        reviewer = prompt.index("They are the reviewer's text, not an operator")
        self.assertRegex(prompt[ruled:reviewer], rf"- sd:{item}, ruling #\d+: Lead ruling, review of abc123: "
                                                r"blocker FIX, the reuse email")
        self.assertNotIn("the earlier round's pin check", prompt)

    def test_a_member_built_apart_carries_the_lead_s_ruling_on_the_run_s_question(self):
        """Ruling #137151 on sd:13852: the run's question sits on the lead alone, so its answer is a decision note
        on the lead. A member the lead waits on leaves the bundle after the answer and builds on its own; its
        brief read only its own items' decisions, so the new builder never saw the ruling on its work. Each
        path that builds a member apart from its bundle carries it: Retry, a Build of the member, a Drop."""
        presses = {"retry": lambda lead, member: build.retry(self.db, self.bundle["build"], who="operator"),
                   "build member": lambda lead, member: build.queue_again(self.db, [member], who="operator"),
                   "retry the lead alone, then build member": lambda lead, member: (
                       build.retry(self.db, self.bundle["build"], who="operator", only=[lead]),
                       self.db.execute("UPDATE build SET status = 'cancelled' WHERE item = ? AND status = 'queued'",
                                       (lead,)),
                       build.queue_again(self.db, [member], who="operator"))}
        for name, press in presses.items():
            with self.subTest(name):
                self.setUp()
                self.press(2)
                lead, member = self.items
                build.write(self.db, self.bundle["id"], step="building")
                build.end(self.db, self.bundle["id"], "blocked", "the ruling round left 1 blocker(s): a.py:2",
                          question=f"Build run {self.bundle['id']} cannot rule on: a.py:2 check\n"
                                   "Option: Fix it (Recommended)\nOption: No")
                self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (self.bundle["id"],))
                self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run "
                                "WHERE id = ?) WHERE run = ?", (self.bundle["id"], self.bundle["id"]))
                asked = self.db.execute("SELECT id FROM note WHERE item = ? AND kind = 'question'",
                                        (lead,)).fetchone()[0]
                add_note(self.db, lead, "decision", f"Ruling on note #{asked}: Fix it - guard the a.py:2 check")
                if "alone" not in name:
                    workflow.edit_item(self.db, lead, {"blocked_by": [member]}, who="operator")
                press(lead, member)
                again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                    root=self.root / "worktrees")
                assert again is not None
                self.assertEqual([row["item"] for row in again["members"]], [member])
                prompt = build_run.BRIEF.format(**self.supervisor(again["id"]).brief())
                self.assertRegex(prompt, rf"- sd:{lead}, carried ruling #\d+: Ruling on note #{asked}: Fix it - guard the "
                                         r"a\.py:2 check \(question: Build run \S+ cannot rule on: a\.py:2 check\)")

    QUESTION = " cannot rule on: a.py:2 check\nOption: Fix it (Recommended)\nOption: No"

    def leave_apart(self, question: str, answer: str, *, members: int = 1) -> int:
        """The `members` the lead waits on leave by a Retry, queued to build apart, once the lead's `answer`
        ruled the run's `question`, whose note id this returns."""
        self.press(1 + members)
        lead = self.items[0]
        build.write(self.db, self.bundle["id"], step="building")
        build.end(self.db, self.bundle["id"], "blocked", "review rounds left blockers: a.py:2",
                  question=f"Build run {self.bundle['id']}{question}")
        self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (self.bundle["id"],))
        self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                        "WHERE run = ?", (self.bundle["id"], self.bundle["id"]))
        asked = self.db.execute("SELECT id FROM note WHERE item = ? AND kind = 'question'", (lead,)).fetchone()[0]
        add_note(self.db, lead, "decision", f"Ruling on note #{asked}: {answer}")
        workflow.edit_item(self.db, lead, {"blocked_by": self.items[1:]}, who="operator")
        build.retry(self.db, self.bundle["build"], who="operator")
        return asked

    def apart_brief(self) -> str:
        """The brief of the run that builds `leave_apart`'s members apart from their lead."""
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.assertEqual([row["item"] for row in again["members"]], self.items[1:])
        return build_run.BRIEF.format(**self.supervisor(again["id"]).brief())

    def test_a_carried_ruling_is_listed_by_its_note_s_age_among_the_member_s_own(self):
        """Blocker 1 of the round-cap ruling on sd:13852: the carried rulings were appended after the member's
        own, and the brief says the later ruling replaces the earlier, so the lead's older `Fix the check`
        replaced the newer `Reject the check instead` ruled on the member once it built apart."""
        self.leave_apart(self.QUESTION, "Fix the check")
        add_note(self.db, self.items[1], "decision", "Lead ruling: Reject the check instead")
        prompt = self.apart_brief()
        ruled = prompt[prompt.index("The lead recorded these rulings"):]
        self.assertLess(ruled.index("Fix the check"), ruled.index("Reject the check instead"))

    def test_a_member_built_apart_carries_no_round_cap_answer_of_its_former_bundle(self):
        """Blocker 2 of the round-cap ruling on sd:13852: a round cap's answer rules numbered blockers for the
        ruling round of its own build (`cap_answer`, `ruled`); a member built apart is another build, and read
        `1: fix - fix lead.py` as an ordinary ruling to carry out on its own branch."""
        self.leave_apart(": past the cap of 3 blocking review rounds per item (sd:1 4), so no fix round runs. "
                         "Rule every blocker below:\n1. lead.py:2 check\n"
                         "Option: Fix each blocker in the next build (Recommended)\n"
                         "Option: Reject each blocker and deliver", "1: fix - fix lead.py")
        prompt = self.apart_brief()
        self.assertNotIn("fix lead.py", prompt)
        self.assertNotIn("The lead recorded these rulings", prompt)

    def test_a_carried_ruling_is_briefed_as_it_stands_on_the_lead(self):
        """Class pass of the round-cap ruling on sd:13852: the carried path reads the former lead's decisions on
        its own, so it applies what the brief applies to the bundle's. An answer the lead took back is no
        ruling, and its question holds the member's claim again; the answer that follows replaces the first."""
        asked = self.leave_apart(self.QUESTION, "Fix the check")
        lead = self.items[0]
        first = self.db.execute("SELECT MAX(id) FROM note WHERE item = ? AND kind = 'decision'", (lead,)).fetchone()[0]
        add_note(self.db, lead, "decision", f"Reversed ruling #{first}: question #{asked} asks again.")
        self.assertEqual(build.carried_rulings(self.db, self.items[1], 0), [])
        add_note(self.db, lead, "decision", f"Ruling on note #{asked}: No, leave the check")
        prompt = self.apart_brief()
        self.assertIn("No, leave the check", prompt)
        for gone in ("Fix the check", "Reversed ruling"):
            self.assertNotIn(gone, prompt)

    def test_two_members_built_apart_together_carry_the_lead_s_ruling_once(self):
        """Class pass of the round-cap ruling on sd:13852: each member of the new bundle rode in the run that
        asked, so each carries the lead's answer; the brief lists a ruling once, by its note."""
        self.leave_apart(self.QUESTION, "Fix the check", members=2)
        self.assertEqual(self.apart_brief().count(": Fix the check"), 1)

    def parks(self, ident: str, detail: str, *, question: str = "", step: str = "building") -> None:
        """Run `ident` ends blocked at `step` with `detail`, asking `question` when one is given, and is released
        as the reap releases it."""
        build.write(self.db, ident, step=step)
        build.end(self.db, ident, "blocked", detail, question=f"Build run {ident}{question}" if question else None)
        self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (ident,))
        self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                        "WHERE run = ?", (ident, ident))

    def asked_then_ran_again(self) -> tuple[int, int]:
        """A bundle of two whose first run asks, the lead answers `Fix the check`, and whose Retry's run then
        blocks before its builder with no question of its own. (the question's note id, the answer's)."""
        self.press(2)
        lead = self.items[0]
        self.parks(self.bundle["id"], "the ruling round left 1 blocker(s): a.py:2", question=self.QUESTION)
        asked = self.db.execute("SELECT id FROM note WHERE item = ? AND kind = 'question'", (lead,)).fetchone()[0]
        answer = add_note(self.db, lead, "decision", f"Ruling on note #{asked}: Fix the check")
        build.retry(self.db, self.bundle["build"], who="operator")
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.assertEqual([row["item"] for row in again["members"]], self.items)
        self.parks(again["id"], "git fetch failed", step="worktree")
        return asked, answer

    def test_a_ruling_is_carried_past_a_later_run_of_the_bundle_that_asked_nothing(self):
        """Blocker 2 of the round-cap ruling #138947 on sd:13852: the carried path read the newest run the member
        rode in. The bundle's Retry ran once more and blocked at its worktree, with no question, so the member
        the lead then waited on built apart without the answer to the first run's question."""
        asked, _ = self.asked_then_ran_again()
        workflow.edit_item(self.db, self.items[0], {"blocked_by": self.items[1:]}, who="operator")
        build.retry(self.db, self.bundle["build"], who="operator")
        self.assertRegex(self.apart_brief(), rf"- sd:{self.items[0]}, carried ruling #\d+: Ruling on note "
                                             rf"#{asked}: Fix the check")

    def test_a_question_asked_again_holds_the_bundle_past_a_later_run(self):
        """Blocker 2 of the round-cap ruling #138947 on sd:13852, its sibling readers: the hold read the newest
        run alone too. The lead took its answer back after the bundle's Retry had run and blocked with no
        question, so the question waited again and nothing held: not the member built apart, not a Retry."""
        asked, answer = self.asked_then_ran_again()
        lead, member = self.items
        self.assertEqual(build_asked.bundle_asked(self.db, member), "")
        add_note(self.db, lead, "decision", f"Reversed ruling #{answer}: question #{asked} asks again.")
        self.assertEqual(build_asked.bundle_asked(self.db, member),
                         f"waits on question note #{asked} on its bundle's lead sd:{lead}")
        with self.assertRaisesRegex(build.BuildRefused, f"Retry refused: its lead sd:{lead} waits on question "
                                                        f"note #{asked}; answer it, then Retry"):
            build.retry(self.db, self.bundle["build"], who="operator")
        # A Build of the blocked member is a Retry of its bundle, so it is refused as one.
        with self.assertRaisesRegex(build.BuildRefused, f"its lead sd:{lead} waits on question note #{asked}"):
            build.queue_again(self.db, [member], who="operator")

    def test_a_delivered_item_built_again_carries_no_ruling_of_the_bundle_that_shipped_it(self):
        """Class pass of the round-cap ruling #138947 on sd:13852: every run an item rode in is read, so the
        read needs an end. A run that ended done with the item's row done landed its work: the answer ruled
        work that shipped, and a later build of the item is new work that carries none of it. The question
        of that bundle holds it no more either, whatever the lead does with its answer since."""
        self.press(2)
        lead, member = self.items
        self.parks(self.bundle["id"], "the ruling round left 1 blocker(s): a.py:2", question=self.QUESTION)
        asked = self.db.execute("SELECT id FROM note WHERE item = ? AND kind = 'question'", (lead,)).fetchone()[0]
        answer = add_note(self.db, lead, "decision", f"Ruling on note #{asked}: Fix the check")
        build.retry(self.db, self.bundle["build"], who="operator")
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.assertEqual([note["id"] for note in build.carried_rulings(self.db, member, 0)], [answer])
        self.assertTrue(build.enqueued(self.db, again["id"]))
        build.end(self.db, again["id"], "done", "landed")
        self.assertEqual(build.carried_rulings(self.db, member, 0), [])
        add_note(self.db, lead, "decision", f"Reversed ruling #{answer}: question #{asked} asks again.")
        self.assertEqual(build_asked.bundle_asked(self.db, member), "")
        # The member is built again, alone, and that run asks: read as the newest though every run here shares
        # one second, where the delivered run's higher number had sorted it first and ended the read.
        for item in self.items:
            writes.transition(self.db, item, "done", who="operator", reason="landed", unpark=True)
        writes.transition(self.db, member, "ready", who="operator", reason="built again")
        build.queue(self.db, [member], who="operator")
        fresh = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert fresh is not None
        self.assertEqual([row["item"] for row in fresh["members"]], [member])
        self.parks(fresh["id"], "the ruling round left 1 blocker(s): b.py:2", question=self.QUESTION)
        self.db.execute("UPDATE runner_run SET created_at = '2026-01-01T00:00:00+00:00'")
        again_asked = self.db.execute("SELECT MAX(id) FROM note WHERE item = ? AND kind = 'question'",
                                      (member,)).fetchone()[0]
        self.assertEqual(build_asked.bundle_asked(self.db, member), f"waits on question note #{again_asked}")
        self.assertEqual(build.carried_rulings(self.db, member, fresh["build"]), [])

    def test_a_former_lead_carries_its_own_run_s_ruling_into_another_bundle(self):
        """Blocker 1 of the round-cap ruling #138947 on sd:13852, the role test: the carried path left out the
        run's own lead, and the brief left out a carried note on an item the bundle holds. A former lead's
        answer predates its new build's window, so once it built under another lead, or under a new build of
        its own, neither path briefed the ruling: it was read through no path at all."""
        orders = {"under its former member": lambda lead, member: [member, lead],
                  "under a new build of its own": lambda lead, member: [lead, member],
                  "alone": lambda lead, member: [lead]}
        for name, order in orders.items():
            with self.subTest(name):
                self.setUp()
                self.press(2)
                lead, member = self.items
                self.parks(self.bundle["id"], "the ruling round left 1 blocker(s): a.py:2", question=self.QUESTION)
                asked = self.db.execute("SELECT id FROM note WHERE item = ? AND kind = 'question'",
                                        (lead,)).fetchone()[0]
                add_note(self.db, lead, "decision", f"Ruling on note #{asked}: Fix the check")
                # The operator cancels the blocked bundle and builds its items again, fresh.
                self.db.execute("UPDATE build SET status = 'cancelled' WHERE id = ? OR parent = ?",
                                (self.bundle["build"], self.bundle["build"]))
                fresh = order(lead, member)
                for item in self.items:
                    writes.transition(self.db, item, "ready", who="operator", reason="built again", unpark=True)
                build.queue(self.db, fresh, who="operator")
                again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                    root=self.root / "worktrees")
                assert again is not None
                self.assertEqual([row["item"] for row in again["members"]], fresh)
                prompt = build_run.BRIEF.format(**self.supervisor(again["id"]).brief())
                self.assertEqual(len(re.findall(rf"- sd:{lead}, carried ruling #\d+: Ruling on note #{asked}: "
                                                r"Fix the check", prompt)), 1, prompt)

    def under_another_lead(self) -> tuple[int, int, int, int]:
        """The member `leave_apart` released builds under another lead, whose bundle then blocks with no
        question, and the former lead takes its answer back. (the former lead, the member, the new lead,
        the question's note id)."""
        asked = self.leave_apart(self.QUESTION, "Fix the check")
        former, member = self.items
        answer = self.db.execute("SELECT MAX(id) FROM note WHERE item = ? AND kind = 'decision'",
                                 (former,)).fetchone()[0]
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE item = ? AND status = 'queued'", (member,))
        other = create_item(self.db, kind="task", title="Other lead", repo=str(self.repo), status="ready")
        build.queue(self.db, [other, member], who="operator")
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.assertEqual([row["item"] for row in again["members"]], [other, member])
        self.bundle = again
        self.parks(again["id"], "review rounds left blockers: b.py:2")
        add_note(self.db, former, "decision", f"Reversed ruling #{answer}: question #{asked} asks again.")
        return former, member, other, asked

    def test_a_member_s_former_bundle_question_holds_it_under_another_lead(self):
        """Blocker 1 of the round-cap ruling #139805 on sd:13852: Retry and Drop read the question of the
        bundle's own lead alone, and the claim of a retried bundle none. A member released from bundle A by
        A's answer and built under lead C rebuilt after A took the answer back: each path that queues or
        claims a member under a lead now reads that member's own bundle questions (`bundle_asked`)."""
        presses = {"retry": ("Retry", lambda other: build.retry(self.db, self.bundle["build"], who="operator")),
                   "build the member": ("Retry", lambda other: build.queue_again(self.db, [self.items[1]],
                                                                                 who="operator")),
                   "drop": ("Drop", lambda other: build.drop_plan(self.db, other)),
                   # Blocker 2 of ruling #140985: the dropped member builds alone, so its own question holds it.
                   "drop the member": ("Drop", lambda other: build.drop_plan(self.db, self.items[1]))}
        for name, (verb, press) in presses.items():
            with self.subTest(name):
                self.setUp()
                former, member, other, asked = self.under_another_lead()
                with self.assertRaisesRegex(build.BuildRefused, re.escape(
                        f"{verb} refused: item {member} waits on question note #{asked} on its bundle's lead "
                        f"sd:{former}")):
                    press(other)
        with self.subTest("claim"):
            self.setUp()
            former, member, other, asked = self.under_another_lead()
            last = self.db.execute("SELECT MAX(id) FROM note WHERE item = ? AND kind = 'decision'",
                                   (former,)).fetchone()[0]
            # Answered again, Retried, then taken back once more before the claim.
            add_note(self.db, former, "decision", f"Ruling on note #{asked}: Fix the check")
            build.retry(self.db, self.bundle["build"], who="operator")
            again = self.db.execute("SELECT MAX(id) FROM note WHERE item = ? AND kind = 'decision'",
                                    (former,)).fetchone()[0]
            self.assertGreater(again, last)
            add_note(self.db, former, "decision", f"Reversed ruling #{again}: question #{asked} asks again.")
            claimed = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                  root=self.root / "worktrees")
            self.assertIsNone(claimed)
            rows = self.db.execute("SELECT status, result FROM build WHERE id = ? OR parent = ? ORDER BY id",
                                   (self.bundle["build"],) * 2).fetchall()
            self.assertEqual({row["status"] for row in rows}, {"blocked"})
            self.assertIn(f"item {member} waits on question note #{asked} on its bundle's lead sd:{former}",
                          rows[-1]["result"])

    def test_the_brief_says_what_a_carried_ruling_rules(self):
        """Blocker 1 of the round-cap ruling #138947 on sd:13852, the dropped side: a carried ruling answered a
        bundle's question, so it may rule another item's work, and the brief told the builder to carry out each
        ruling. It is marked `carried`, and the brief says to carry out only what rules its own items' work;
        a ruling of the bundle's own is not marked, and without a carried one the brief does not say so."""
        self.leave_apart(self.QUESTION, "Fix lead.py")
        add_note(self.db, self.items[1], "decision", "Lead ruling: keep the member's check")
        prompt = self.apart_brief()
        self.assertRegex(prompt, rf"- sd:{self.items[0]}, carried ruling #\d+: Ruling on note #\d+: Fix lead\.py")
        self.assertRegex(prompt, rf"- sd:{self.items[1]}, ruling #\d+: Lead ruling: keep the member's check")
        self.assertIn("A carried ruling answered the question of a bundle", prompt)
        self.assertIn("carry out only what\nrules the work of this build's items", prompt)
        self.setUp()

        def ruled(item: int) -> None:
            add_note(self.db, item, "decision", "Lead ruling: FIX the pin")

        own = self.retried_brief(ruled)
        self.assertIn("Lead ruling: FIX the pin", own)
        self.assertNotIn("carried ruling", own)

    def retried_brief(self, rulings: Callable[[int], None], *, before_run: str | None = None,
                      claimed: Callable[[int], None] = lambda item: None) -> str:
        """The brief of a Retry's run after `rulings(item)` notes decisions; `before_run` dates the parked run."""
        self.press()
        item = self.items[0]
        build.end(self.db, self.bundle["id"], "blocked", "3 review rounds left blockers: a.py:2 pin check; "
                                                       "check the group, then requeue or cancel; worktree kept")
        self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (self.bundle["id"],))
        self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                        "WHERE run = ?", (self.bundle["id"], self.bundle["id"]))
        rulings(item)
        build.retry(self.db, self.bundle["build"], who="operator")
        if before_run is not None:
            self.db.execute("UPDATE runner_run SET created_at = ? WHERE id = ?", (before_run, self.bundle["id"]))
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        claimed(item)
        return build_run.BRIEF.format(**self.supervisor(again["id"]).brief())

    def test_a_ruling_taken_back_after_the_claim_is_not_briefed(self):
        """Review round 3 of sd:12644: the take-backs were read up to the run's start, so a reversal or withdrawal
        written between the claim and the brief left its cancelled ruling in the brief."""
        held: list[int] = []

        def rulings(item: int) -> None:
            held.append(add_note(self.db, item, "decision", "Ruling on note #1: FIX the pulled one"))
            held.append(add_note(self.db, item, "decision", "Lead ruling: FIX the reversed one"))
            add_note(self.db, item, "decision", "Lead ruling: FIX the standing one")

        def claimed(item: int) -> None:
            late = [add_note(self.db, item, "decision", f"Withdrawn: ruling #{held[0]} on note #1; sd:9 stays filed"),
                    add_note(self.db, item, "decision", f"Reversed ruling #{held[1]}: question #1 asks again.")]
            self.db.execute("UPDATE note SET timestamp = '2999-01-01T00:00:00+00:00' WHERE id IN (?, ?)", late)
        prompt = self.retried_brief(rulings, claimed=claimed)
        self.assertIn("Lead ruling: FIX the standing one", prompt)
        for gone in ("the pulled one", "the reversed one", "Withdrawn: ruling", "Reversed ruling"):
            self.assertNotIn(gone, prompt)

    def test_only_the_newest_answer_to_a_question_is_briefed(self):
        """Class pass, round 3 of sd:12644: a second `Ruling on note #Q:` replaces the first (as
        `needs_sweep.standing_ruling` reads it), yet the brief listed both as rulings to carry out. An answer
        ruled again after its reversal stands; one on another question is untouched."""
        def rulings(item: int) -> None:
            add_note(self.db, item, "decision", "Ruling on note #1: FIX the replaced answer")
            add_note(self.db, item, "decision", "Ruling on note #2: FIX the other question")
            add_note(self.db, item, "decision", "Ruling on note #1: REJECT, the newest answer")
            first = add_note(self.db, item, "decision", "Ruling on note #3: FIX before the reversal")
            add_note(self.db, item, "decision", f"Reversed ruling #{first}: question #3 asks again.")
            add_note(self.db, item, "decision", "Ruling on note #3: FIX ruled again")
        prompt = self.retried_brief(rulings)
        for kept in ("REJECT, the newest answer", "FIX the other question", "FIX ruled again"):
            self.assertIn(kept, prompt)
        for gone in ("the replaced answer", "before the reversal", "Reversed ruling"):
            self.assertNotIn(gone, prompt)

    def test_a_take_back_cancels_only_an_earlier_ruling_of_its_own_item(self):
        """Class pass, round 3 of sd:12644: a take-back matched by number alone would cancel a ruling it does
        not name: one on another item of the bundle, or one written after it."""
        rows = [{"id": 5, "item": 1, "body": "Reversed ruling #7: question #2 asks again."},
                {"id": 6, "item": 2, "body": "Lead ruling: FIX on the other item"},
                {"id": 7, "item": 1, "body": "Lead ruling: FIX written after the note that names it"},
                {"id": 8, "item": 1, "body": "Reversed ruling #6: question #2 asks again."},
                {"id": 9, "item": 1, "body": None},
                {"id": 10, "item": 1, "body": "Operator: not reversing ruling #7"}]
        self.assertEqual([row["id"] for row in build_run.standing_rulings(rows)], [6, 7, 10])

    def test_a_withdrawn_or_reversed_ruling_is_not_briefed(self):
        """Review of sd:12644: the brief listed every decision note, so a ruling the lead took back, and the
        note that took it back, both reached the builder as rulings to carry out."""
        def rulings(item: int) -> None:
            pulled = add_note(self.db, item, "decision", "Ruling on note #1: FIX the pulled one")
            reversed_ = add_note(self.db, item, "decision", "Lead ruling: FIX the reversed one")
            add_note(self.db, item, "decision", f"Withdrawn: ruling #{pulled} on note #1")
            add_note(self.db, item, "decision", f"Reversed ruling #{reversed_}: wrong blocker")
            add_note(self.db, item, "decision", "Lead ruling: FIX the standing one")
        prompt = self.retried_brief(rulings)
        self.assertIn("Lead ruling: FIX the standing one", prompt)
        for gone in ("the pulled one", "the reversed one", "Withdrawn: ruling", "Reversed ruling"):
            self.assertNotIn(gone, prompt)

    def test_an_answer_is_briefed_with_its_question(self):
        """Lane review of sd:12644 at 0bc4b529: `Ruling on note #Q: No` reached the builder bare, with nothing
        to say what the No answers. The brief carries the question's first line with the ruling; a question
        of another item lends none."""
        def rulings(item: int) -> None:
            asked = add_note(self.db, item, "question", "Keep the pin check?\nOption: Yes (Recommended)\nOption: No")
            add_note(self.db, item, "decision", f"Ruling on note #{asked}: No")
            other = create_item(self.db, kind="task", title="Other", repo=str(self.repo), status="ready")
            alien = add_note(self.db, other, "question", "An alien question\nOption: Yes (Recommended)\nOption: No")
            add_note(self.db, item, "decision", f"Ruling on note #{alien}: Yes")
        prompt = self.retried_brief(rulings)
        self.assertRegex(prompt, r"Ruling on note #\d+: No \(question: Keep the pin check\?\)")
        self.assertNotIn("An alien question", prompt)

    def test_a_first_run_briefs_a_ruling_without_earlier_commits_and_with_the_whole_question(self):
        """Lane review of sd:12643 at e69a9c8a: a first run with a standing ruling was told the worktree held
        an earlier run's commits, and a question's second line, which names what it asks, was dropped."""
        item = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready")
        build.queue(self.db, [item], who="operator")
        asked = add_note(self.db, item, "question", "Keep the pin check?\nIt guards a.py:2\nOption: Yes (Recommended)\nOption: No")
        add_note(self.db, item, "decision", f"Ruling on note #{asked}: No")
        run = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[], root=self.root / "worktrees")
        assert run is not None
        prompt = build_run.BRIEF.format(**self.supervisor(run["id"]).brief())
        self.assertIn("Ruling on note #", prompt)
        self.assertNotIn("already holds the commits of an earlier run", prompt)
        self.assertIn("It guards a.py:2", prompt)

    def test_free_prose_that_names_a_ruling_drops_nothing(self):
        """Review of sd:12644, last round: free prose was matched for `reverses ... ruling #N`, so `not
        reversing ruling #N, it stands` dropped both N and itself. Prose is not parsed: only the structured
        take-backs cancel. Each ruling is listed with its note number, and the brief says a later ruling that
        takes back or corrects one, by number or on the same point, replaces it."""
        held: list[int] = []

        def rulings(item: int) -> None:
            held.append(add_note(self.db, item, "decision", "Lead ruling: FIX the pin check"))
            add_note(self.db, item, "decision", f"Lead ruling: FIX the reuse email too; not reversing ruling "
                                                f"#{held[0]}, it stands")
            held.append(add_note(self.db, item, "decision", "Lead ruling: FIX the label"))
            add_note(self.db, item, "decision", f"Operator 2026-12-07: reverses ruling #{held[1]}.")
        prompt = self.retried_brief(rulings)
        for kept in (f"ruling #{held[0]}: Lead ruling: FIX the pin check", "FIX the reuse email too",
                     f"ruling #{held[1]}: Lead ruling: FIX the label", f"reverses ruling #{held[1]}.",
                     "by its number or on the same point"):
            self.assertIn(kept, prompt)

    def test_rulings_no_note_links_are_briefed_as_newest_wins(self):
        """Lane review of sd:12644 at 0bc4b529: FIX then REJECT on one point, neither naming the other, were
        both briefed under `Carry out each one`. No record links them, so the brief says the later of two
        rulings on one point replaces the earlier; a multi-line ruling stays one list entry."""
        def rulings(item: int) -> None:
            add_note(self.db, item, "decision", "Lead ruling: FIX the pin check")
            add_note(self.db, item, "decision", "Lead ruling: REJECT the pin check\n- the check is intentional")
        prompt = self.retried_brief(rulings)
        self.assertNotIn("Carry out each one", prompt)
        self.assertIn("the later one replaces the earlier", prompt)
        self.assertIn("REJECT the pin check\n  - the check is intentional", prompt)

    def test_a_ruling_before_a_run_that_never_briefed_still_briefs(self):
        """Review of sd:12644: the window started at the last run's start, so a ruling written in that second,
        or before a run that died or hit a usage limit before its builder read any brief, was dropped."""
        stamp = "2026-01-01T00:00:05+00:00"

        def rulings(item: int) -> None:
            ruling = add_note(self.db, item, "decision", "Lead ruling: FIX the reuse email")
            self.db.execute("UPDATE note SET timestamp = ? WHERE id = ?", (stamp, ruling))
            self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ? AND id < ?",
                            (item, ruling))
        self.assertIn("Lead ruling: FIX the reuse email", self.retried_brief(rulings, before_run=stamp))

    def test_a_second_retry_briefs_only_the_latest_park_s_blockers(self):
        """Pack sd:9593: the brief replayed the REVIEWED notes of every earlier Retry under "the last review round"."""
        self.press()
        item = self.items[0]

        def park_and_retry(run: dict, blockers: str) -> dict:
            build.end(self.db, run["id"], "blocked", f"3 review rounds left blockers: {blockers}; "
                                                     "check the group, then requeue or cancel; worktree kept")
            self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (run["id"],))
            self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                            "WHERE run = ?", (run["id"], run["id"]))
            build.retry(self.db, run["build"], who="operator")
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
            assert again is not None
            return again

        second = park_and_retry(self.bundle, "a.py:2 old pin check")
        # The first round's run, its Retry note, then the second run, each a second apart.
        self.db.execute("UPDATE runner_run SET created_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                        (self.bundle["id"],))
        self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:01+00:00' WHERE body LIKE '%old pin check%'")
        self.db.execute("UPDATE runner_run SET created_at = '2000-01-01T00:00:02+00:00' WHERE id = ?", (second["id"],))
        third = park_and_retry(second, "b.py:3 new pin check")
        prompt = build_run.BRIEF.format(**self.supervisor(third["id"]).brief())
        self.assertIn(f"- sd:{item}: The last review round left these blockers: b.py:3 new pin check", prompt)
        self.assertNotIn("old pin check", prompt)

    def test_a_run_recovered_after_a_retry_keeps_that_retry_s_blockers(self):
        """Review of sd:9593: a run that replaces a Retry's lost run, with no Retry between, briefed no blockers: its
        cutoff was the lost run's release, after the Retry's notes."""
        self.press()
        item = self.items[0]

        def release(run: dict) -> None:
            self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (run["id"],))
            self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                            "WHERE run = ?", (run["id"], run["id"]))

        def claim() -> dict:
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
            assert again is not None
            return again

        build.end(self.db, self.bundle["id"], "blocked", "3 review rounds left blockers: c.py:4 pin check; "
                                                       "check the group, then requeue or cancel; worktree kept")
        release(self.bundle)
        build.retry(self.db, self.bundle["build"], who="operator")
        lost = claim()
        # The Retry, then the lost run, each a second apart; the run that replaces it reads after both.
        self.db.execute("UPDATE runner_run SET created_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                        (self.bundle["id"],))
        self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:01+00:00' WHERE body LIKE '%c.py:4%'")
        self.db.execute("UPDATE runner_run SET created_at = '2000-01-01T00:00:02+00:00' WHERE id = ?", (lost["id"],))
        build.end(self.db, lost["id"], "cancelled", "the supervisor was lost before a builder session started")
        release(lost)
        lead = self.bundle["build"]
        runner.requeue(self.db, lead, expected_revision=runner.queue_state(self.db, lead)["revision"], who="recovery")
        prompt = build_run.BRIEF.format(**self.supervisor(claim()["id"]).brief())
        self.assertIn(f"- sd:{item}: The last review round left these blockers: c.py:4 pin check", prompt)

    def test_enqueue_resume_no_duplicate(self):
        """Failure table, Enqueuing (pack sd:6094 (a)): a run lost after the lane wrote its entry resumes at
        enqueuing, reads `lane list` first, finds the entry at its head and records `enqueued`; no second entry."""
        self.press()
        self.write_pr()
        work = Path(self.bundle["work_path"])
        support.git(self.repo, "worktree", "add", "-q", "-b", self.bundle["branch"], str(work), "origin/main")
        (work / "work.txt").write_text("done\n")
        support.git(work, "add", "work.txt")
        support.git(work, "-c", "commit.gpgsign=false", "commit", "-qm", f"fix: done\n\nCloses: sd:{self.items[0]}")
        head = support.git(work, "rev-parse", "HEAD")
        (self.plans / "lane.json").write_text(json.dumps([{"id": "e1", "item": self.items[0], "status": "pending",
                                                           "enqueue_seq": 1, "expected_head": head,
                                                           "branch": self.bundle["branch"]}]))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        self.assertEqual([call["argv"][-2:] for call in self.calls("sd-ship")], [["lane", "list"]])
        self.assertEqual(len(json.loads((self.plans / "lane.json").read_text())), 1)

    def legacy_resume(self, head_of=lambda head: head, status="pending"):
        """A run resumed at enqueuing whose item an earlier version's queue file holds pending, not imported:
        `lane list` shows only a cancelled entry, and the enqueue imports the file and then refuses the item."""
        self.press()
        self.write_pr()
        work = Path(self.bundle["work_path"])
        support.git(self.repo, "worktree", "add", "-q", "-b", self.bundle["branch"], str(work), "origin/main")
        (work / "work.txt").write_text("done\n")
        support.git(work, "add", "work.txt")
        support.git(work, "-c", "commit.gpgsign=false", "commit", "-qm", f"fix: done\n\nCloses: sd:{self.items[0]}")
        head = support.git(work, "rev-parse", "HEAD")
        (self.plans / "lane.json").write_text(json.dumps([{"id": "e1", "item": self.items[0], "status": "cancelled",
                                                           "enqueue_seq": 1, "expected_head": head}]))
        (self.plans / "legacy.json").write_text(json.dumps([{"id": "import-1", "item": self.items[0],
                                                             "status": status, "expected_head": head_of(head)}]))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        return self.supervisor().run()

    def test_enqueue_resume_records_a_legacy_entry_only_once_it_is_imported(self):
        """pack sd:10420 class pass: the run reads the shared queue alone. The enqueue imports the file, refuses
        the item it queued, and the entry now in the queue at this head is the run's; no second entry."""
        self.assertEqual(self.legacy_resume()["step"], "enqueued")
        self.assertEqual([call["argv"][call["argv"].index("lane") + 1] for call in self.calls("sd-ship")],
                         ["list", "enqueue", "list"])
        self.assertEqual([row["id"] for row in json.loads((self.plans / "lane.json").read_text())], ["e1", "import-1"])
        self.assertFalse((self.plans / "legacy.json").exists())

    def test_enqueue_resume_takes_a_legacy_entry_the_lane_failed_at_this_head(self):
        """pack sd:10420 review: the file failed this head; the run records it for the watch, never requeues it."""
        self.assertEqual(self.legacy_resume(status="failed")["step"], "enqueued")
        self.assertEqual([(row["id"], row["status"]) for row in json.loads((self.plans / "lane.json").read_text())],
                         [("e1", "cancelled"), ("import-1", "failed")])

    def test_enqueue_resume_blocks_on_a_legacy_entry_at_another_head(self):
        """The imported entry holds another head, so the refusal stands and the run is blocked on it."""
        answer = self.legacy_resume(lambda head: "f" * 40)
        self.assertEqual(answer["outcome"], "blocked")
        self.assertIn("already queued in this lane", answer["blocked"])

    def lane_verbs(self) -> list[str]:
        return [call["argv"][call["argv"].index("lane") + 1] for call in self.calls("sd-ship")]

    def test_an_enqueue_the_hub_dropped_is_asked_again_once_it_answers(self):
        """sd:11504: MWS runs 2631 and 2636 ended blocked at enqueuing on `hub_unavailable` with their work done."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"], sd_ship=["default", "hub_down"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(self.lane_verbs(), ["list", "enqueue", "list", "enqueue"])
        self.assertEqual(len(json.loads((self.plans / "lane.json").read_text())), 1)

    def test_a_hub_that_stays_down_is_asked_a_bounded_number_of_times(self):
        """sd:11504: the retry has a bound; the last `hub_unavailable` refusal ends the run as before."""
        self.press()
        self.write_pr()
        down = ["hub_down", "default"] * build_run.ENQUEUE_TRIES
        self.plan(claude=["pass"], sd_review=["clean"], sd_ship=["default", *down])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("HubUnreachable", ended["blocked"])
        self.assertEqual(self.lane_verbs().count("enqueue"), build_run.ENQUEUE_TRIES)

    def test_an_enqueue_refusal_other_than_the_hub_still_blocks(self):
        """sd:11504: only `hub_unavailable` is asked again."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"], sd_ship=["default", "refused"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("the fixture refuses", ended["blocked"])
        self.assertEqual(self.lane_verbs(), ["list", "enqueue", "list"])

    def test_an_enqueue_merge_conflict_goes_back_to_the_builder(self):
        """Review of sd:12837: a lane conflict queued a rebuild that merged main; enqueue's probe now refuses
        first, so the run hands the conflict to its builder as a fix round instead of ending blocked."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix1"], sd_review=["clean", "clean"], sd_ship=["default", "conflict"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        fix = [call["argv"] for call in self.calls("claude")][1]
        self.assertIn("conflicts with origin/main in work.txt", fix[fix.index("-p") + 1])
        self.assertEqual(self.lane_verbs().count("enqueue"), 2)

    def test_an_enqueue_merge_conflict_spends_no_review_round(self):
        """Ruling round of sd:12837: the hand-back counted a review round, so a run at its round bound ended
        blocked on a conflict the lane's rebuild used to recover. The conflict fix has its own bound."""
        self.press()
        self.write_pr()
        build.write(self.db, self.bundle["id"], review_round=build_run.REVIEW_ROUNDS)
        self.plan(claude=["pass", "fix1"], sd_review=["clean", "clean"], sd_ship=["default", "conflict"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(self.latest()["review_round"], build_run.REVIEW_ROUNDS)
        fix = [call["argv"] for call in self.calls("claude")][1]
        self.assertIn("conflicts with origin/main in work.txt", fix[fix.index("-p") + 1])

    def test_enqueue_merge_conflicts_past_their_bound_end_the_run_blocked(self):
        """The conflict fix is bounded as the lane's rebuild was (`build_run.CONFLICT_FIXES`), then the
        operator decides."""
        self.press()
        self.write_pr()
        tries = build_run.CONFLICT_FIXES + 1
        self.plan(claude=["pass", *["fix1"] * tries], sd_review=["clean"] * (tries + 1),
                  sd_ship=["default", "conflict", "default"] * tries)
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("conflicts with origin/main in work.txt", ended["blocked"])
        self.assertEqual(len(self.calls("claude")), 1 + build_run.CONFLICT_FIXES)

    def test_conflict_fixes_that_leave_the_head_unchanged_end_blocked_at_the_bound(self):
        """Lead ruling on sd:12837: a conflict fix that kept the head skipped the bound, as each was marked
        by its head, and looped. Every attempt counts, the head moved or not."""
        self.press()
        self.write_pr()
        tries = build_run.CONFLICT_FIXES + 2
        self.plan(claude=["pass", *["unchanged"] * tries], sd_review=["clean"] * (tries + 1),
                  sd_ship=["default", "conflict", "default"] * tries)
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn(f"after {build_run.CONFLICT_FIXES} conflict fix rounds", ended["blocked"])
        self.assertEqual(len(self.calls("claude")), 1 + build_run.CONFLICT_FIXES)

    def test_a_lost_answer_on_the_last_conflict_fix_note_still_runs_that_fix(self):
        """sd:13128: the note of the last allowed conflict fix committed, its answer lost; the replay counts
        that note, and must not read it as a fix already spent and end the run."""
        real, faults = add_note, list[str]()

        def note(connection, item, kind, body, *args, **kwargs):
            real(connection, item, kind, body, *args, **kwargs)
            last = f" {build_run.CONFLICT_FIXES} of {build_run.CONFLICT_FIXES} "
            if body.startswith(build_run.CONFLICT_FIX) and last in body and not faults:
                faults.append(body)
                raise remote.UnknownOutcome("r" * 26, "lost")

        self.press()
        self.write_pr()
        tries = build_run.CONFLICT_FIXES
        self.plan(claude=["pass", *["fix1"] * tries], sd_review=["clean"] * (tries + 1),
                  sd_ship=["default", "conflict", "default"] * tries)
        supervisor = self.supervisor()
        supervisor.db.outcome = mock.Mock(return_value="recorded")
        with patch_family(build_run, "add_note", note):
            ended = supervisor.run()
        self.assertEqual((len(faults), ended.get("step")), (1, "enqueued"), ended)
        self.assertEqual(len(self.calls("claude")), 1 + tries, "the last allowed fix ran")

    def test_an_unread_lane_at_enqueuing_writes_nothing(self):
        """An unknown `lane list` is no answer: the supervisor stops unwritten, and the reap retries it."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"], sd_ship=["unread"])
        ended = self.supervisor().run()
        self.assertEqual((ended["outcome"], self.latest()["step"]), (None, "enqueuing"))
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])

    def test_clean_keeps_dirty_worktree(self):
        """Failure table, Cleaning: a dirty worktree stays, with a note; the run ends done and releases."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        work = Path(self.bundle["work_path"])
        (work / "stray.txt").write_text("x")
        self.merge_to_cleaning()
        ended = self.supervisor().run()
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((ended["outcome"], row["outcome"], row["released_at"] is not None), ("done", "done", True))
        self.assertTrue(work.is_dir())
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn("kept worktree", note["body"])

    def test_cleaning_keeps_a_merged_worktree_that_holds_a_cargo_target(self):
        """Pack sd:10506, class pass of build/sd-1867: no place in a cargo target proves a file there can be
        rebuilt, so cleaning keeps the tree, and its note names the first file."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        work = Path(self.bundle["work_path"])
        cargo(work)
        exclude(work, "target/\n")
        (work / "target" / "debug").mkdir(parents=True)
        (work / "target" / "CACHEDIR.TAG").write_text(CACHE_TAG)
        (work / "target" / ".rustc_info.json").write_text("{}\n")
        (work / "target" / "debug" / "app").write_bytes(b"x")
        (work / "target" / "debug" / ".cargo-lock").write_bytes(b"")
        self.merge_to_cleaning()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual((work / "target" / "debug" / "app").read_bytes(), b"x")
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn("kept worktree", note["body"])

    def test_cleaning_keeps_an_ignored_local_file(self):
        """Review of build/sd-1867, pack sd:6979: `git worktree remove` deletes ignored files, and an ignored
        `.env` is local work, not build output: it keeps the tree, whatever build output sits beside it."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        work = Path(self.bundle["work_path"])
        exclude(work, "target/\n.env\n")
        (work / "target").mkdir()
        (work / "target" / "CACHEDIR.TAG").write_text(CACHE_TAG)
        (work / "target" / ".rustc_info.json").write_text("{}\n")
        (work / ".env").write_text("TOKEN=change-me\n")
        self.merge_to_cleaning()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual((work / ".env").read_text(), "TOKEN=change-me\n")
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn("!! .env", note["body"])

    def test_cleaning_keeps_ignored_config_beside_a_real_cache(self):
        """Lead ruling on build/sd-1867 (notes #82533, #82540, #82541): a cache tag alone never makes ignored
        files disposable. A hand-edited config in a tagged folder keeps the tree, as a cargo target does."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        work = Path(self.bundle["work_path"])
        cargo(work)
        exclude(work, "target/\nconfig/\n.ruff_cache/\n")
        for folder in (work / "target", work / "config"):
            folder.mkdir()
            (folder / "CACHEDIR.TAG").write_text(CACHE_TAG)
        (work / "target" / ".rustc_info.json").write_bytes(b"x")
        (work / "config" / "local.toml").write_text("token = \"change-me\"\n")
        (work / "target" / ".env").write_text("TOKEN=change-me\n")
        self.merge_to_cleaning()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual((work / "target" / ".env").read_text(), "TOKEN=change-me\n")
        self.assertEqual((work / "config" / "local.toml").read_text(), "token = \"change-me\"\n")
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn("kept worktree", note["body"])

    def test_cleaning_keeps_an_untracked_file(self):
        """An untracked file is work no merge carried: cleaning still keeps its tree."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        work = Path(self.bundle["work_path"])
        exclude(work, "target/\n")
        (work / "target").mkdir()
        (work / "target" / "CACHEDIR.TAG").write_text(CACHE_TAG)
        (work / "target" / "out.bin").write_bytes(b"x")
        (work / "notes.txt").write_text("x\n")
        self.merge_to_cleaning()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertTrue((work / "notes.txt").exists())
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn("?? notes.txt", note["body"])

    def test_cleaning_deletes_declared_generated_paths_then_removes_the_tree(self):
        """sd:10752: after the merge a declared gate stub is no reason to keep the worktree."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        work = Path(self.bundle["work_path"])
        exclude(work, ".ci/\n")
        (work / ".ci" / "bin").mkdir(parents=True)
        (work / ".ci" / "bin" / "launchctl").write_text("stub\n")
        repos.set_declaration(self.db, self.repo, "generated", {"paths": [".ci/bin/launchctl"]})
        self.merge_to_cleaning()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertFalse(work.exists())

    def test_cleaning_a_tree_git_refuses_to_remove_keeps_its_declared_files(self):
        """sd:10752 class pass: a locked worktree stays after the merge, with its declared gate stub."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        work = Path(self.bundle["work_path"])
        exclude(work, ".ci/\n")
        (work / ".ci" / "bin").mkdir(parents=True)
        (work / ".ci" / "bin" / "launchctl").write_text("stub\n")
        repos.set_declaration(self.db, self.repo, "generated", {"paths": [".ci/bin/launchctl"]})
        support.git(self.repo, "worktree", "lock", str(work))
        self.merge_to_cleaning()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual((work / ".ci" / "bin" / "launchctl").read_text(), "stub\n")

    def test_cleaning_removes_a_clean_worktree(self):
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        self.merge_to_cleaning()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertFalse(Path(self.bundle["work_path"]).exists())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM runner_run WHERE released_at IS NULL").fetchone()[0], 0)

    def checks(self, sync=0, health=0):
        """`checking`'s tools: each logs its argv to `checks.log` and exits with the code given."""
        log = self.root / "checks.log"
        for name, code in (("sync", sync), ("health", health)):
            script = self.root / "tools" / f"{name}.py"
            script.write_text(f"import sys\nopen({str(log)!r}, 'a').write({name!r} + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
                              f"sys.exit({code})\n")
            setattr(self.tools, name, [sys.executable, str(script)])
        return log

    def picked_to_checking(self):
        self.items = [create_item(self.db, kind="task", title="Picked", repo=str(self.repo), status="ready")]
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        build.queue(self.db, self.items, who=build.PICKUP)
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.bundle = bundle
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        entries = json.loads((self.plans / "lane.json").read_text())
        (self.plans / "lane.json").write_text(json.dumps([{**row, "status": "merged"} for row in entries]))
        self.assertTrue(build.merged(self.db, build.run(self.db, self.bundle["id"])))
        self.assertEqual(build.run(self.db, self.bundle["id"])["step"], "checking")

    def test_checking_refreshes_then_checks_health_then_cleans(self):
        """pack sd:6097: after an auto-pickup merge, repo-sync refresh, then dashboard health, then cleaning."""
        log = self.checks()
        self.picked_to_checking()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual(log.read_text().splitlines(), [f"sync refresh {self.repo}", "health health"])
        self.assertTrue(build.pickup_state(self.db)["on"], "a passing check leaves auto-pickup on")
        self.assertFalse(Path(self.bundle["work_path"]).exists())

    def test_a_failed_health_check_turns_auto_pickup_off_and_files(self):
        """Failure table, Checking: a non-zero exit turns auto-pickup off and files an item; no revert."""
        log = self.checks(health=1)
        self.picked_to_checking()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual(len(log.read_text().splitlines()), 2)
        self.assertFalse(build.pickup_state(self.db)["on"])
        filed = self.db.execute("SELECT title FROM item WHERE title LIKE ?", (build.HEALTH + "%",)).fetchall()
        self.assertEqual([row["title"] for row in filed], [build.HEALTH + self.bundle["branch"]])
        self.assertFalse(Path(self.bundle["work_path"]).exists(), "the run still cleans up")

    def test_a_failed_refresh_skips_the_health_check(self):
        log = self.checks(sync=2)
        self.picked_to_checking()
        self.supervisor().run()
        self.assertEqual(log.read_text().splitlines(), [f"sync refresh {self.repo}"])
        self.assertFalse(build.pickup_state(self.db)["on"])

    def test_a_refresh_refused_busy_is_no_answer_and_files_nothing(self):
        """sd:11068: a refresh that outwaited the gate refused with nothing moved; that is no answer, so the
        run writes nothing and the reap retries it. Auto-pickup stays on and nothing is filed. A stale busy
        line from an earlier attempt does not excuse a later failure, nor does another refusal."""
        self.checks(sync=1)
        script = self.root / "tools" / "sync.py"
        busy = "repo-sync.sh refresh: refused, nothing moved: still waiting for the gate after 2700s"
        script.write_text(f"import sys\nprint({busy!r}, file=sys.stderr)\nsys.exit(1)\n")
        self.picked_to_checking()
        ended = self.supervisor().run()
        self.assertIsNone(ended["outcome"], ended)
        self.assertIn("still waiting for the gate", ended["why"])
        self.assertTrue(build.pickup_state(self.db)["on"], "a busy refusal leaves auto-pickup on")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM item WHERE title LIKE ?",
                                         (build.HEALTH + "%",)).fetchone()[0], 0)
        self.assertEqual(build.run(self.db, self.bundle["id"])["step"], "checking")
        # The log appends across attempts: a retry that fails silently is not excused by the old busy line.
        errors = self.root / "sync.err"
        errors.write_text(busy + "\n")
        self.assertEqual(build_run._busy_refusal(errors, 0), "the gate after 2700s")
        self.assertIsNone(build_run._busy_refusal(errors, errors.stat().st_size))
        errors.write_text(busy + "\nTraceback: later\n")
        self.assertIsNone(build_run._busy_refusal(errors, 0), "the busy line must be the last")

    def test_a_refresh_refused_for_another_reason_still_turns_auto_pickup_off(self):
        """sd:11068: only the busy refusal is no answer; a refusal that names a fault is a health failure."""
        self.checks(sync=1)
        script = self.root / "tools" / "sync.py"
        script.write_text("import sys\nprint('repo-sync.sh refresh: refused, nothing moved: cannot open lock', "
                          "file=sys.stderr)\nsys.exit(1)\n")
        self.picked_to_checking()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertFalse(build.pickup_state(self.db)["on"])

    def hold(self, session: str) -> None:
        work = Path(self.bundle["work_path"])
        sessions.beat(self.db, session, machine=this_host(), cwd=None, found=sessions.worktrees([str(work)]))

    def test_a_session_that_holds_the_tree_during_the_clean_check_keeps_it(self):
        """Review of build/sd-2103: a session that registers the tree after the first hold check, while
        git status runs, still keeps it; the hold is read again with the remove."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        read = build_run.kept_files

        def arriving(*args, **kwargs):
            self.hold("session-other")
            return read(*args, **kwargs)

        self.merge_to_cleaning()
        with patch_family(build_run, "kept_files", arriving):
            ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "done")
        self.assertTrue(Path(self.bundle["work_path"]).is_dir())
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn("a live session holds it: session-", note["body"])

    def to_cleaning(self) -> Path:
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        self.merge_to_cleaning()
        return Path(self.bundle["work_path"])

    def test_cleaning_whose_lock_is_lost_at_the_commit_keeps_the_tree(self):
        """Class pass, build/sd-2103: a hub closes a satellite's transaction after `serve.IDLE_TIMEOUT`, so
        the lock may be gone before git answers; a commit that fails proves no hold, and the tree stays."""
        work = self.to_cleaning()
        real = build_run.transaction
        back: list[bool | None] = []

        @contextlib.contextmanager
        def lost_once(connection):
            if back:  # the walk runs again after the hub fault, and its lock holds this time
                back.append((work / ".git").is_file())
                with real(connection):
                    yield connection
                return
            back.append(None)
            yield connection
            raise remote.TransactionLost("01LOST")

        with patch_family(build_run, "transaction", lost_once):
            self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual(back[:2], [None, True], "put back after the lost lock, for the next walk to judge")

    def test_cleaning_keeps_a_tree_an_ignored_file_reaches_after_the_clean_check(self):
        """Class pass: the clean check is read again once the tree is aside, before git deletes it."""
        work = self.to_cleaning()
        exclude(work, "late.cfg\n")
        with patch_family(build_run, "kept_files", arriving_file(work / "late.cfg")):
            self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertEqual((work / "late.cfg").read_text(), "mine\n")

    def test_cleaning_keeps_a_tree_a_hold_reaches_after_the_move(self):
        """Review of build/sd-2103: a beat found under the tree's first name, committed once it is aside."""
        work = self.to_cleaning()
        with patch_family(build_run, "_read", late_beat(self.db, work)):
            self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertTrue((work / ".git").is_file())

    def test_cleaning_keeps_a_tree_held_by_its_aside_name(self):
        """Class pass: a session that found the tree aside holds it by that name once it is put back."""
        work = self.to_cleaning()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "move", str(work), str(aside))
        sessions.beat(self.db, "session-other", machine=this_host(), cwd=None,
                      found=sessions.worktrees([str(aside)]))
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertTrue((work / ".git").is_file())

    def test_cleaning_puts_back_a_tree_git_never_recorded_aside_and_removes_it(self):
        """Review of build/sd-2103: a move killed after its rename left git's record at the first name."""
        work = self.to_cleaning()
        aside = Path(str(work) + build_run.ASIDE)
        os.rename(work, aside)
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertFalse(aside.exists() or work.exists())

    def test_cleaning_whose_move_dies_after_the_rename_puts_the_tree_back(self):
        """Class pass: the move that fails is the one cleaning ran, so no later pass is needed."""
        work = self.to_cleaning()
        with patch_family(build_run, "_read", killed_move(work)):
            self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertTrue((work / ".git").is_file())
        self.assertTrue(registered(self.repo, work))

    def test_cleaning_that_cannot_put_a_tree_back_says_it_kept_it(self):
        """Class pass: a tree left aside that git will not repair is kept and named, not called removed."""
        work = self.to_cleaning()
        aside = Path(str(work) + build_run.ASIDE)
        os.rename(work, aside)
        read = build_run._read

        def refused(argv, *args, **kwargs):
            if "repair" in argv:
                raise build_run.Unread("git worktree repair failed: exit 1")
            return read(argv, *args, **kwargs)

        with patch_family(build_run, "_read", refused):
            self.assertEqual(self.supervisor().run()["outcome"], "done")
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn("kept worktree", note["body"])

    def test_cleaning_repairs_a_tree_put_back_on_disk_but_recorded_aside(self):
        """Review of build/sd-2103: a put-back killed after its rename left git's record at the aside name."""
        work = self.to_cleaning()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "move", str(work), str(aside))
        os.rename(aside, work)
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertFalse(aside.exists() or work.exists())

    def test_cleaning_puts_back_a_tree_a_crash_left_aside_and_removes_it(self):
        """Class pass: a run that died between the move aside and the remove left the tree aside."""
        work = self.to_cleaning()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "move", str(work), str(aside))
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertFalse(aside.exists() or work.exists())

    def test_a_held_build_worktree_is_kept(self):
        """pack sd:6024: a session other than the run's builder holds the worktree, so cleaning keeps it."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        self.hold("session-other")
        self.merge_to_cleaning()
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "done")
        self.assertTrue(Path(self.bundle["work_path"]).is_dir())
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn("a live session holds it: session-", note["body"])

    def test_the_builders_own_session_does_not_keep_its_worktree(self):
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor().run()
        self.hold("session-fixture")
        self.merge_to_cleaning()
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertFalse(Path(self.bundle["work_path"]).exists())

    def merge_to_cleaning(self):
        entries = json.loads((self.plans / "lane.json").read_text())
        (self.plans / "lane.json").write_text(json.dumps([{**row, "status": "merged"} for row in entries]))
        lane = lambda row, items: build_run.lane_entry(self.tools.ship, self.repo, items)  # noqa: E731
        exited = build.Probe()
        exited.alive = lambda pid: False if pid == os.getpid() else build.Probe.alive(pid)  # type: ignore[method-assign]
        exited.group = lambda pgid: False if pgid == os.getpgrp() else build.Probe.group(pgid)  # type: ignore[method-assign]
        with mock.patch.dict(os.environ, {"FAKE_PLANS": str(self.plans), "FAKE_BIN": str(BIN)}):
            moved = build_run.watch(self.db, lane=lane, probe=exited)
        self.assertEqual(moved, [{"run": self.bundle["id"], "step": "cleaning"}])


#: An unmanaged repository's check: it passes once the builder's fix round wrote `fix` into work.txt.
CHECK = [sys.executable, "-c", "import sys; sys.exit(0 if 'fix' in open('work.txt').read() else 1)"]
PASS = [sys.executable, "-c", "print('ok')"]
#: A supervisor in a process of its own, as `spawn` starts one, so a test can SIGKILL or pause it mid-check.
SUPERVISE = textwrap.dedent("""\
    import json, os, sys
    from pathlib import Path
    spec = json.loads(sys.argv[1])
    sys.path[:0] = spec["path"]
    import sd_operations
    from sd_db import build_run
    from sd_db.database import connect
    build_run.Supervisor(connect(spec["db"]), spec["ident"], tools=build_run.Tools(**spec["tools"]),
                         log_root=Path(spec["logs"]), environ=dict(os.environ), cited=sd_operations.cited,
                         checks=lambda work: [spec["check"]], beat_seconds=0.2, timeout=90, grace=0.5).run()
""")


class ItemCap(Case):
    """Pack sd:13825: an item's blocking review rounds count over all its build runs. Past `ITEM_ROUNDS` a run
    starts no fix round and asks the lead to rule each blocker; `REVIEW_ROUNDS` reset with each run, so
    sd:13543 reached 17 rounds over 4 runs."""

    item_rounds = None

    def setUp(self):
        super().setUp()
        # Past the cap a data-loss or secret-leak blocker, or one with no known trigger, still blocks
        # (sd:14520): each case here asks the lead about one, but the ones that name another trigger.
        (self.plans / "trigger.txt").write_text("loss_or_leak")

    def follow_ups(self):
        return [row[0] for row in self.db.execute(
            "SELECT title FROM item WHERE title LIKE 'Review follow-up from build %' ORDER BY id")]

    def test_past_the_cap_a_blocker_on_no_loss_or_leak_path_is_filed_and_the_build_enqueues(self):
        """sd:14520, operator ruling (fleet sd:14514): past 3 blocking rounds, builder and lane together, a
        blocker on no data-loss or secret-leak path is filed as a follow-up item, held back in the lane by
        its ruled rebuttal, and the build enqueues: no fix round, no question."""
        (self.plans / "trigger.txt").write_text("caller")
        self.runs_before(2, 1)
        self.plan(claude=["pass"], sd_review=["blocking"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(len(self.calls("claude")), 1, "no fix round past the cap")
        self.assertEqual(self.questions(), [])
        [filed] = self.follow_ups()
        self.assertIn("work.txt:1 a blocker", filed)
        head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
        [proposal] = [json.loads(body)["proposal"] for (body,) in self.db.execute(
            "SELECT body FROM state WHERE kind = 'checkpoint' AND key LIKE 'ship-adjudication:build-run:%'")]
        self.assertEqual(proposal["bindings"]["head"], head)
        [finding] = proposal["findings"]
        self.assertIs(finding["ruled"], True, "the lane's review holds back its cited repeat too")
        self.assertIn("filed as follow-up sd:", finding["reason"])

    def test_past_the_cap_a_blocker_with_no_trigger_still_asks_the_lead(self):
        """sd:14520 review: a finding whose `trigger` is missing or unknown may be on a data-loss or secret-leak
        path, so past the cap it is not filed: it blocks, fail closed, and asks the lead."""
        for trigger in (None, "a made-up trigger"):
            with self.subTest(trigger=trigger):
                self.setUp()
                if trigger is None:
                    (self.plans / "trigger.txt").unlink()
                else:
                    (self.plans / "trigger.txt").write_text(trigger)
                self.capped_run()
                self.assertEqual(self.follow_ups(), [])
                self.assertEqual(len(self.questions()), 1)

    def test_past_the_cap_a_repeat_after_a_schema_merge_is_filed_once(self):
        """Review of build/sd-4673: the review of the merged head repeats what the one set aside filed."""
        (self.plans / "trigger.txt").write_text("caller")
        self.runs_before(2, 1)
        Supervise.refusing_gate(self, Supervise.TOO_NEW, main_moves=True)  # type: ignore[arg-type]
        self.plan(claude=["pass"], sd_review=["blocking", "blocking"])
        ended = self.supervisor(checks=lambda work: []).run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual((len(self.calls("sd-review")), len(self.follow_ups()), self.questions()), (2, 1, []))

    def test_past_the_cap_a_loss_or_leak_blocker_still_asks_the_lead(self):
        """sd:14520: a data-loss or secret-leak blocker past the cap files nothing and asks the lead."""
        self.capped_run()
        self.assertEqual(self.follow_ups(), [])
        self.assertEqual(len(self.questions()), 1)

    def test_past_the_cap_a_blocker_whose_own_words_say_loss_still_asks_the_lead(self):
        """sd:15852: `trigger` says where the input comes from, so `caller` fits a loss a real caller reaches. The
        build filed such a blocker past the cap and enqueued; its own summary now keeps it for the lead."""
        (self.plans / "trigger.txt").write_text("caller")
        (self.plans / "summary.txt").write_text("a retry deletes the notes file of its caller")
        self.capped_run()
        self.assertEqual(self.follow_ups(), [])
        self.assertEqual(len(self.questions()), 1)

    def test_a_blocker_is_fileable_by_its_trigger_and_never_past_its_own_words(self):
        """sd:15852: the floor under `FILED_TRIGGERS`, one rule for the build and the lane."""
        row = {"trigger": "caller", "family": "correctness", "summary": "the exit code is 0 after a failed read"}
        self.assertTrue(build_run_review.fileable(row))
        for change in ({"trigger": "loss_or_leak"}, {"trigger": "untrusted"}, {"trigger": None}, {"trigger": "other"},
                       {"family": "data-loss"}, {"summary": "the token leaks into the log"},
                       {"summary": "a second run overwrites the receipt"}, {"summary": "Data loss on a retry"}):
            with self.subTest(change):
                self.assertFalse(build_run_review.fileable({**row, **change}))
        for change in ({"family": None}, {"summary": None}, {"summary": "the keyword table and the closest match"}):
            with self.subTest(change):
                self.assertTrue(build_run_review.fileable({**row, **change}))

    def test_the_items_third_round_is_its_ruling_round_whatever_the_run(self):
        """sd:14520: the item's 3rd blocking round, here this run's first after 2 in an earlier run, is the
        ruling round: fix a data-loss, secret-leak or normal-path blocker, file the rest. A finding the review
        after it raises is filed too, and the build enqueues."""
        (self.plans / "trigger.txt").write_text("caller")
        self.runs_before(2)
        (self.plans / "rulings.txt").write_text(json.dumps([
            {"blocker": 1, "ruling": "fix", "reason": "a normal path"},
            {"blocker": 2, "ruling": "file", "reason": "a rare path"}]))
        self.plan(claude=["pass", "rule_apart"], sd_review=["blocking2", "blocking"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        ruling = self.calls("claude")[1]["argv"]
        prompt = " ".join(ruling[ruling.index("-p") + 1].split())
        self.assertIn("rule each numbered blocker", prompt)
        self.assertIn("a data-loss, secret-leak or normal-path", prompt)
        self.assertEqual(ruling[ruling.index("--model") + 1], build_run.STRONGEST, "the ruling runs on fable")
        self.assertEqual(len(self.follow_ups()), 2, "the FILE ruling and the finding after the fix")
        self.assertEqual(self.questions(), [])

    def release(self):
        """The block holds the run until a reap reads its supervisor gone: release it as that reap does."""
        self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (self.bundle["id"],))
        self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                        "WHERE run = ?", (self.bundle["id"], self.bundle["id"]))

    def claim_again(self):
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.bundle = bundle

    def runs_before(self, *rounds, members=1, parked="a.py:2 pin check"):
        """A build of `members` items blocked in earlier runs, `rounds` blocking review rounds each, each run its
        own builder session, that left the blockers `parked`; then the Retry's run, claimed."""
        self.press(members)
        for at, count in enumerate(rounds):
            self.db.execute("UPDATE runner_run SET review_round = ?, session_id = ? WHERE id = ?",
                            (count, f"session-{at}", self.bundle["id"]))
            build.end(self.db, self.bundle["id"], "blocked", f"{count} review rounds left blockers: {parked}")
            self.release()
            build.retry(self.db, self.bundle["build"], who="operator")
            self.claim_again()
        self.write_pr()

    def questions(self):
        return [dict(row) for row in self.db.execute(
            "SELECT id, body FROM note WHERE item = ? AND kind = 'question' ORDER BY id", (self.items[0],))]

    def capped_run(self, review="blocking", members=1, **before):
        """A run after 3 blocking rounds over 2 runs whose first review blocks: past the cap."""
        self.runs_before(2, 1, members=members, **before)
        self.plan(claude=["pass", "fix1"], sd_review=[review, "clean"])
        return self.supervisor().run()

    def test_three_blocking_rounds_over_two_runs_start_no_fix(self):
        """The fail-first case: the run's own count read 1, under `REVIEW_ROUNDS`, so it started a fix round."""
        ended = self.capped_run()
        self.assertEqual(len(self.calls("claude")), 1, "no fix round ran past the cap")
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(reads.review_costs(self.db, self.items)[self.items[0]]["blocking"], 4)
        detail = self.latest()["detail"]
        self.assertIn("past the cap of 3 blocking review rounds per item", detail)
        self.assertEqual(build.parked_finding(detail), "", "a Retry sends no class pass against the ruling")
        [question] = self.questions()
        self.assertIn("one line each, `N: fix|file|reject - reason`", question["body"])
        self.assertIn("\n1. work.txt:1 a blocker", question["body"])
        self.assertIn("\nOption: Fix each blocker in the next build (Recommended)", question["body"])

    def test_two_builder_and_two_lane_blocking_rounds_trip_the_cap(self):
        """The cap counts builder and lane rounds together, as the review-round rule does: sd:13543's last rounds
        were the lane's. One earlier blocked run, two blocking lane passes, then this run's first blocking round."""
        self.runs_before(1)
        record_state(self.db, "checkpoint", key="ship:fixture/repo:build/lane", body={
            "item": self.items[0], "passes": [{"report": {"status": "blocking"}}] * 2})
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "clean"])
        ended = self.supervisor().run()
        costs = reads.review_costs(self.db, self.items)[self.items[0]]
        self.assertEqual((costs["blocking"], costs["lane_blocking"]), (2, 2))
        self.assertEqual(len(self.calls("claude")), 1, "no fix round ran past the cap")
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("past the cap of 3 blocking review rounds per item (sd:", self.latest()["detail"])
        self.assertEqual(len(self.questions()), 1)

    def lead_capped(self, drop_item, members=2, builder="pass", end=build.end):
        """A run of `members` items past the cap on its lead alone (two lane rounds of the lead's), its builder
        `builder`, then the dispatch tick's round-cap split, handed to `drop_item`, before and after the reap
        releases the run (sd:15113). `end` stands in for `build.end`, the run's last write."""
        self.runs_before(1, members=members)
        record_state(self.db, "checkpoint", key="ship:fixture/repo:build/lane", body={
            "item": self.items[0], "passes": [{"report": {"status": "blocking"}}] * 2})
        self.plan(claude=[builder, "fix1"], sd_review=["blocking", "clean"])
        drop = mock.Mock(DropRefused=type("DropRefused", (Exception,), {}))
        drop.drop_item.side_effect = drop_item(drop)
        hosts = build.lane_hosts(self.db)
        with mock.patch.object(build_run_dispatch, "bundle_drop", return_value=drop), \
                mock.patch.object(build, "end", end):
            ended = self.supervisor().run()
            self.assertEqual(ended["outcome"], "blocked", ended)
            self.assertEqual(build_run_dispatch.split_capped(self.db, hosts), [], "the run holds its lease")
            drop.drop_item.assert_not_called()
            self.release()
            build_run_dispatch.split_capped(self.db, hosts)
            build_run_dispatch.split_capped(self.db, hosts)
        return drop

    def test_past_the_cap_the_uncapped_member_leaves_in_one_drop_once_released(self):
        drop = self.lead_capped(lambda drop: None)
        [question] = self.questions()
        drop.drop_item.assert_called_once_with(mock.ANY, build, self.items[1], also=(), asked=question["id"],
                                               who=f"build run {self.bundle['id']}", design={})

    def test_past_the_cap_a_member_the_run_skipped_goes_back_to_ready(self):
        """sd:15286: the builder skipped the last member. The round-cap question on the lead held it blocked
        with the capped lead, as a run's question holds its bundle, though it carries no blocker to rule."""
        drop = self.lead_capped(lambda drop: None, builder="skip")
        drop.drop_item.assert_not_called()
        self.assertEqual(self.statuses(), ["blocked", "ready"])
        self.assertNotEqual(item_state(self.db, self.items[1])["item"]["status"], "parked")
        self.assertIsNone(self.db.execute("SELECT resolved_at FROM note WHERE id = ?",
                                          (self.questions()[0]["id"],)).fetchone()[0], "the fixture: it waits")
        # Review of build/sd-4688: nor does that question hold a fresh build of it.
        build.queue(self.db, [self.items[1]], who="operator")

    def test_past_the_cap_the_split_takes_the_uncapped_member_and_frees_the_skipped_one(self):
        """sd:15286: lead capped, the second member delivered, the third skipped: the split drops the second
        alone and the third is back at ready, not kept on the capped lead."""
        drop = self.lead_capped(lambda drop: None, members=3, builder="skip")
        [question] = self.questions()
        drop.drop_item.assert_called_once_with(mock.ANY, build, self.items[1], also=(), asked=question["id"],
                                               who=f"build run {self.bundle['id']}", design={})
        self.assertEqual(self.statuses(), ["blocked", "blocked", "ready"])
        # Review of build/sd-4688: nor does that question hold a fresh build of it.
        build.queue(self.db, [self.items[2]], who="operator")

    def test_a_refused_round_cap_split_leaves_the_question_for_the_bundle(self):
        drop = self.lead_capped(lambda drop: drop.DropRefused("a commit cites no item"))
        self.assertEqual(drop.drop_item.call_count, 1, "a refused split is tried once")
        [question] = self.questions()
        self.assertIsNone(self.db.execute("SELECT resolved_at FROM note WHERE id = ?", (question["id"],)).fetchone()[0])
        said = self.db.execute("SELECT body FROM note WHERE item = ? AND body LIKE '%round-cap split%'",
                               (self.items[0],)).fetchone()["body"]
        self.assertIn(f"split of sd:{self.items[1]} refused: a commit cites no item", said)
        self.assertIn(f"Question note #{question['id']} holds the whole bundle", said)

    def test_a_tick_before_the_run_ends_leaves_its_split_for_later(self):
        """sd:15193, advisory 1: `capped_end` records the split before `finish` ends the run, so a tick in that
        window read a run with no outcome, resolved the record and dropped nothing, ever."""
        hosts = build.lane_hosts(self.db)
        real = build.end

        def end(*args, **kwargs):
            self.assertEqual(build_run_dispatch.split_capped(self.db, hosts), [], "a live run splits nothing")
            return real(*args, **kwargs)

        drop = self.lead_capped(lambda drop: None, end=end)
        [question] = self.questions()
        drop.drop_item.assert_called_once_with(mock.ANY, build, self.items[1], also=(), asked=question["id"],
                                               who=f"build run {self.bundle['id']}", design={})

    def test_a_split_refused_by_an_answer_says_the_answer_rules_the_bundle(self):
        """sd:15193, advisory 2: an answer given before the tick refuses the split, and the note said the
        answered question still held the bundle."""
        def answered(drop):
            def refuse(*args, asked, **kwargs):
                add_note(self.db, self.items[0], "decision", f"Ruling on note #{asked}: 1: fix - an input")
                raise drop.DropRefused(f"Drop refused: note #{asked} is no open round-cap question")
            return refuse

        self.lead_capped(answered)
        [question] = self.questions()
        said = self.db.execute("SELECT body FROM note WHERE item = ? AND body LIKE '%round-cap split%'",
                               (self.items[0],)).fetchone()["body"]
        self.assertNotIn("holds the whole bundle", said)
        self.assertIn(f"Question note #{question['id']} is answered: its ruling covers the whole bundle", said)

    def repeating(self, owner, other, last="own_rule"):
        """A run of two items whose reviews each block in `work.txt`, which only `owner`'s commits touch, up to the
        cap: two fixes, the ruling round, the capped end. Then the reap and the tick's split, by the real drop."""
        self.press(2)
        self.write_pr()
        owner, other = self.items[owner], self.items[other]
        (self.plans / "own.txt").write_text(f"{other} {owner}")
        (self.plans / "rulings.txt").write_text(json.dumps([{"blocker": 1, "ruling": "fix", "reason": "an input"}]))
        self.plan(claude=["own", "own1", "own2", last], sd_review=["blocking"] * 4)
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(len(self.calls("sd-review")), 4)
        self.release()
        # The next run is claimed a tick later, not in the second the question was asked (`open_question`'s since).
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE kind = 'question'")
        return owner, other, build_run_dispatch.split_capped(self.db, build.lane_hosts(self.db))

    def open_questions(self, item):
        return [body for (body,) in self.db.execute("SELECT body FROM note WHERE item = ? AND kind = 'question' "
                                                    "AND resolved_at IS NULL", (item,))]

    def test_at_the_cap_the_item_with_repeat_blockers_leaves_with_a_design_question(self):
        """sd:16342: an item that drew a blocker in one file each round up to the cap held its whole bundle on
        one question about patches. It leaves with one design question; the other goes on to the lane."""
        for owner, other in ((1, 0), (0, 1)):
            with self.subTest(owner=owner):
                self.setUp()
                owner, other, split = self.repeating(owner, other)
                self.assertEqual(split, [self.bundle["id"]])
                [question] = self.open_questions(owner)
                self.assertIn("work.txt", question)
                self.assertIn("1. work.txt:1 a blocker", question)
                self.assertIn(f"sd task edit {owner} --work-kind design", question)
                self.assertIn("\nOption: Park it", question)
                self.assertEqual(self.open_questions(other), [])
                self.assertEqual(item_state(self.db, owner)["item"]["status"], "parked")
                with self.assertRaisesRegex(build.BuildRefused, "waits on question note"):
                    build.queue(self.db, [owner], who="operator")
                self.claim_again()
                self.assertEqual([each["item"] for each in self.bundle["members"]], [other])
                self.write_pr()
                self.plan(claude=["pass"], sd_review=["clean"])
                ended = self.supervisor().run()
                self.assertEqual(ended.get("step"), "enqueued", ended)
                self.assertEqual(self.open_questions(other), [])

    def test_a_repeat_blocker_no_one_item_owns_keeps_the_bundle_on_the_cap_question(self):
        """sd:16342: a file two items' commits touch, or a round with no blocker there, names no item to take out:
        the cap question holds the bundle, as before."""
        for name in ("shared", "one round apart"):
            with self.subTest(name):
                self.setUp()
                if name == "shared":
                    owner, other, split = self.repeating(1, 0, last="rule_here")
                else:
                    real = build_run.Supervisor.blocked_round

                    def moved(supervisor, blockers, head, real=real):
                        if (supervisor.fresh()["review_round"] or 0) == 2:  # the third round blocks elsewhere
                            blockers = [{**blockers[0], "path": "other.txt"}]
                        return real(supervisor, blockers, head)

                    with mock.patch.object(build_run.Supervisor, "blocked_round", moved):
                        owner, other, split = self.repeating(1, 0)
                self.assertEqual(split, [])
                self.assertEqual(self.open_questions(owner), [])
                self.assertEqual(len(self.open_questions(self.items[0])), 1)

    def test_an_earlier_builds_rounds_of_the_lead_are_no_repeat_of_a_new_member(self):
        """Review of build/sd-5245: the repeat read took the lead's last notes whatever build wrote them, so a
        member of one round here left on a design question for rounds an earlier bundle of the lead's had."""
        self.press(2)
        self.write_pr()
        lead, member = self.items
        for _ in range(2):
            add_note(self.db, lead, "comment", f"{build.ROUND_BLOCKERS}- work.txt:1 a blocker")
        self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (lead,))
        record_state(self.db, "checkpoint", key="ship:fixture/repo:build/lane", body={
            "item": lead, "passes": [{"report": {"status": "blocking"}}] * 3})
        (self.plans / "own.txt").write_text(f"{lead} {member}")
        self.plan(claude=["own"], sd_review=["blocking"])
        ended = self.supervisor().run()
        self.assertIn("past the cap", self.latest()["detail"], ended)
        self.release()
        self.assertEqual(build_run_dispatch.split_capped(self.db, build.lane_hosts(self.db)), [self.bundle["id"]])
        self.assertEqual(self.open_questions(member), [], "one round here is no repeat")
        self.assertNotEqual(item_state(self.db, member)["item"]["status"], "parked")

    def test_all_capped_drops_nothing(self):
        """sd:15113, lane review of build/sd-4600: past the cap on every member, `capped_end` leaves no split for
        the tick, so its released run drops nothing and the question holds the whole bundle."""
        drop = mock.Mock(DropRefused=type("DropRefused", (Exception,), {}))
        with mock.patch.object(build_run_dispatch, "bundle_drop", return_value=drop):
            ended = self.capped_run(members=2)
            self.assertEqual(ended["outcome"], "blocked", ended)
            self.release()
            self.assertEqual(build_run_dispatch.split_capped(self.db, build.lane_hosts(self.db)), [])
        drop.drop_item.assert_not_called()
        self.assertIn(f"sd:{self.items[1]} 4", self.latest()["detail"], "both members are past the cap")
        [question] = self.questions()
        self.assertIsNone(self.db.execute("SELECT resolved_at FROM note WHERE id = ?", (question["id"],)).fetchone()[0])
        self.assertIsNone(self.db.execute("SELECT 1 FROM state WHERE kind = 'checkpoint' AND key = ?",
                                          (f"{build_run_dispatch.CAP_SPLIT}{self.bundle['id']}",)).fetchone())

    def test_one_run_fixes_twice_rules_at_round_3_then_asks(self):
        """Within one run, round 2 takes a plain fix and round 3 the ruling round (sd:14520: no class pass);
        a data-loss or secret-leak blocker at the 4th blocking round is past the cap, and asks the lead."""
        R = build_run.REVIEW_ROUNDS
        self.assertEqual(R + 1, build_run.ITEM_ROUNDS, "the ruling round is the item's 3rd fix")
        self.press()
        # The ruling round's child rules its one blocker FIX, as `Supervise.fixed_ruling` writes it.
        (self.plans / "rulings.txt").write_text(json.dumps([{"blocker": 1, "ruling": "fix", "reason": "an input"}]))
        self.plan(claude=["pass", *(f"fix{n}" for n in range(1, R + 1)), "rule_apart"],
                  sd_review=["blocking"] * (R + 2))
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(len(self.calls("sd-review")), R + 2)
        prompts = [call["argv"][call["argv"].index("-p") + 1] for call in self.calls("claude")[1:]]
        self.assertEqual(len(prompts), R + 1, "two fixes, the ruling round")
        self.assertFalse(any("class" in prompt.replace("(class correctness", "") for prompt in prompts[:-1]))
        self.assertIn("rule each numbered blocker", prompts[-1])
        self.assertIn("past the cap", self.latest()["detail"])
        self.assertEqual(len(self.questions()), 1)

    #: A whole answer in the one form (operator ruling, pack sd:13655): one `N: verb - reason` line per blocker.
    MIXED = "1: fix - a failing input\n2: reject - the pin is checked in b.py:9"
    BOTH = "1: fix - a failing input\n2: fix - a failing input"

    def answered(self, ruling, rulings, *, review="blocking2", members=1):
        """A capped run whose question the lead answers with `ruling`, then the Retry's run, claimed; its
        builder writes `rulings` as the ruling round's file."""
        self.capped_run(review, members=members)
        self.release()
        [question] = self.questions()
        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{question['id']}"):
            build.retry(self.db, self.bundle["build"], who="operator")
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: {ruling}")
        build.retry(self.db, self.bundle["build"], who="operator")
        self.claim_again()
        (self.plans / "rulings.txt").write_text(json.dumps(rulings))
        return question

    def test_a_mixed_ruling_fixes_one_then_rebuts_the_other_at_the_fixed_head(self):
        """Round 1 review, instance 1: FIX 1 and REJECT 2 in one answer. The ruling round fixes 1; the
        supervisor rebuts 2 at the head after that fix, where the brief's adjudicate step could not."""
        question = self.answered(self.MIXED, [
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "the pin is checked in b.py:9"}])
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertIn(f"the answer to question #{question['id']}", prompt)
        self.assertIn(self.MIXED, prompt)
        self.assertIn("1. work.txt:1 a blocker", prompt)
        self.assertIn("2. work.txt:2 a later", prompt)
        self.assertNotIn("adjudicate", prompt, "the supervisor records the reject, not the builder")
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        head = support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD").strip()
        rulings = [body for (body,) in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND body GLOB 'Build run * ruling [0-9]* at *' ORDER BY id",
            (self.items[0],))]
        self.assertEqual(len(rulings), 2, rulings)
        self.assertIn(f"ruling 1 at {head[:12]}: FIX", rulings[0])
        self.assertIn(f"ruling 2 at {head[:12]}: REJECT", rulings[1])
        [proposal] = [json.loads(body)["proposal"] for (body,) in self.db.execute(
            "SELECT body FROM state WHERE kind = 'checkpoint' AND key LIKE 'ship-adjudication:build-run:%'")]
        self.assertEqual(proposal["bindings"]["head"], head, "the rebuttal is at the head after the fix")

    def test_the_ruling_round_sends_no_older_review_blockers(self):
        """Round 1 review, other bypass: the brief listed an older park's blockers with a class pass beside the
        lead's ruling, a fix round the cap stopped."""
        self.answered(self.BOTH, [])
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertIn("This is a ruling round", prompt)
        self.assertNotIn("a.py:2 pin check", prompt)
        self.assertNotIn("Class pass", prompt)

    def test_a_file_ruling_files_an_item(self):
        """Round 1 review, instance 3: a FILE answer files the blocker as an item; it never came back filed."""
        self.answered("1: file - it predates this change\n2: file - it predates this change", [
            {"blocker": 1, "ruling": "file", "reason": "it predates this change"},
            {"blocker": 2, "ruling": "file", "reason": "it predates this change"}])
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        filed = [row[0] for row in self.db.execute(
            "SELECT title FROM item WHERE title LIKE 'Review follow-up from build %' ORDER BY id")]
        self.assertEqual(len(filed), 2, filed)
        self.assertIn("work.txt:1 a blocker", filed[0])

    def test_a_ruled_blocker_the_first_review_repeats_clears(self):
        """Round 1 review, other bypass: the review after the cap's ruling round settles a repeat of a
        rejected blocker, as the review after a run's own ruling round does."""
        self.answered(self.MIXED, [
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "the pin is checked in b.py:9"}])
        self.plan(claude=["rule_apart"], sd_review=["repeat2"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        self.assertEqual(len(self.questions()), 1, "no question asked again")

    def test_a_round_file_the_archive_moved_still_rules(self):
        """sd:13886: the capped run ended and was released, so `archive` moved its round file to the bulk
        root; the Retry's ruling round read none locally and ended "the round's blockers did not read",
        though the lead had ruled every blocker. The round file reads from the bulk copy too."""
        question = self.answered(self.MIXED, [
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "the pin is checked in b.py:9"}])
        local = self.supervisor().round_file
        bulk = self.root / "archive"
        moved = build_run.log_dir(bulk, self.bundle["repo"]) / local.name
        moved.parent.mkdir(parents=True)
        local.rename(moved)
        config = self.root / "config"
        (config / "sd-ai-command-pack").mkdir(parents=True)
        (config / "sd-ai-command-pack" / "config.json").write_text(
            json.dumps({"config": {"sd": {"bulk_storage_root": str(bulk)}}}), encoding="utf-8")
        self.env["XDG_CONFIG_HOME"] = str(config)
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertIn(f"the answer to question #{question['id']}", prompt)
        self.assertIn("1. work.txt:1 a blocker", prompt)
        self.assertIn("2. work.txt:2 a later", prompt)
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertNotIn("did not read", self.latest()["detail"] or "")
        self.assertEqual(ended.get("step"), "enqueued", ended)

    def test_a_hung_archive_mount_does_not_stall_the_round_file_read(self):
        """sd:13886 review: the bulk root may be a network mount that hangs; the supervisor's read of the
        archived round file waited on it with no deadline. It gives up after `BULK_READ_SECONDS`, reads as
        no blocker (fail closed: the ruling round ends blocked), and asks the mount no second time."""
        self.answered(self.BOTH, [])
        supervisor = self.supervisor()
        supervisor.round_file.unlink()
        bulk = self.root / "archive"
        config = self.root / "config"
        (config / "sd-ai-command-pack").mkdir(parents=True)
        (config / "sd-ai-command-pack" / "config.json").write_text(
            json.dumps({"config": {"sd": {"bulk_storage_root": str(bulk)}}}), encoding="utf-8")
        supervisor.env["XDG_CONFIG_HOME"] = str(config)
        hung, reads, real = threading.Event(), [], Path.read_text

        def read_text(path, *args, **kwargs):
            if str(path).startswith(str(bulk)):
                reads.append(path)
                hung.wait(10)
            return real(path, *args, **kwargs)

        self.addCleanup(hung.set)
        with mock.patch.object(Path, "read_text", read_text), \
                patch_family(build_run, "BULK_READ_SECONDS", 0.2):
            started = time.monotonic()
            self.assertEqual(supervisor.round_blockers(), [])
            self.assertEqual(supervisor.round_blockers(), [])
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2, "the read waited on the hung mount")
        self.assertEqual(len(reads), 1, "the hung mount was asked again")

    def test_no_rulings_file_holds_every_blocker(self):
        """A ruling round that writes no file applies nothing: the run ends blocked before a review that
        could omit a ruled-fix blocker, as a run's own ruling round does (sd:10913)."""
        self.answered(self.BOTH, [])
        (self.plans / "rulings.txt").unlink()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("wrote no rulings file", self.latest()["detail"])
        self.assertEqual([call for call in self.calls("sd-review") if "--precheck-only" not in call["argv"]], [],
                         "no review spent past an unruled blocker")

    def test_a_bundle_asks_its_lead_alone_and_retry_keeps_every_member(self):
        """Round 1 review, instance 2: the cap asks once, on the lead. A copy on a member stayed open after the
        lead's answer, so Retry left that member out with its commits on the branch."""
        self.capped_run(members=2)
        other = self.items[1]
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT id FROM note WHERE item = ? AND kind = 'question'", (other,))], [], "one question per bundle")
        self.release()
        [question] = self.questions()
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: 1: fix - a failing input")
        build.retry(self.db, self.bundle["build"], who="operator")
        self.claim_again()
        built = {row[0] for row in self.db.execute(
            "SELECT item FROM build WHERE (id = ? OR parent = ?) AND status = 'running'",
            (self.bundle["build"], self.bundle["build"]))}
        self.assertEqual(built, set(self.items), "Retry keeps every member")

    def test_an_asked_question_is_not_asked_twice(self):
        """A walk that starts again without its marks (a new image) finds the question by its opening."""
        self.runs_before(2, 1)
        add_note(self.db, self.items[0], "question",
                 f"Build run {self.bundle['id']}: past the cap of 3 blocking review rounds per item (sd:1 4)"
                 "\nOption: Fix (Recommended)\nOption: Reject")
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual(len(self.questions()), 1)

    def test_a_skipped_members_lane_rounds_do_not_cap_the_bundle(self):
        """Round 2 review: a member the builder skipped leaves the bundle at the block, yet its 4 blocking lane
        passes on an earlier branch tripped the cap and parked the lead, whose own count was 1."""
        self.press(2)
        self.write_pr()
        record_state(self.db, "checkpoint", key=f"ship:fixture/repo:old:{self.items[1]}", body={
            "item": self.items[1], "passes": [{"head": "a" * 40, "report": {"status": "blocking"}}] * 4})
        self.plan(claude=["skip", "fix1"], sd_review=["blocking", "clean"])
        ended = self.supervisor().run()
        self.assertEqual(len(self.calls("claude")), 2, "the lead's fix round runs")
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(self.questions(), [])

    def test_an_incomplete_cap_answer_leaves_the_question_open(self):
        """Round 2 review: an answer that rules only some blockers led the ruling round to `ask`; the follow-up
        answer was never read, as `cap_answer` kept the first, so Retry looped. Now the CLI and Decisions
        refuse it and the question stays open; one written another way does not stand: Retry refuses and
        names the blockers left, and the whole follow-up is the one the next run carries out."""
        self.capped_run("blocking2")
        self.release()
        [question] = self.questions()
        with self.assertRaisesRegex(workflow.WorkflowError, r"blocker\(s\) 2 have no line; answer one line per "
                                                            r"blocker, `N: fix\|file\|reject - reason`, for "
                                                            r"example: 1: fix - <reason> / 2: fix - <reason>"):
            workflow.add_item_note(self.db, self.items[0], kind="decision", who="operator",
                                   body=f"Ruling on note #{question['id']}: 1: fix - a failing input")
        self.assertIsNone(self.db.execute("SELECT resolved_at FROM note WHERE id = ?", (question["id"],)).fetchone()[0])
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: 1: fix - a failing input")
        with self.assertRaisesRegex(build.BuildRefused, r"rules nothing: blocker\(s\) 2 have no line"):
            build.retry(self.db, self.bundle["build"], who="operator")
        whole = add_note(self.db, self.items[0], "decision",
                         f"Ruling on note #{question['id']}: 1: fix - a failing input\n2: file - it predates")
        build.retry(self.db, self.bundle["build"], who="operator")
        self.claim_again()
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertIn("2: file - it predates", prompt)
        self.assertIn(f"in note #{whole}, the answer", prompt)

    def fresh_build_after_answer(self, ruling):
        """Build A stops past the cap and the lead answers its question with `ruling`; then a fresh Build B of
        the item, not A's Retry, is claimed. Returns the question and B's brief."""
        self.capped_run("blocking2")
        self.release()
        [question] = self.questions()
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: {ruling}")
        first = self.bundle["build"]
        # The operator cancels blocked A and moves the item back to ready, then presses Build: a fresh build.
        state = operations.build_state(self.db, first)
        operations.cancel_build(self.db, first, expected_revision=state["revision"], who="operator")
        writes.transition(self.db, self.items[0], "ready", who="operator")
        build.queue(self.db, [self.items[0]], who="operator")
        self.claim_again()
        self.assertNotEqual(self.bundle["build"], first, "a fresh build, not A's Retry")
        return question, build_run.BRIEF.format(**self.supervisor().brief())

    def test_a_fresh_build_carries_the_older_builds_cap_rulings(self):
        """Sd:14275: a fresh Build after an answered round cap read neither the answer as its ruling round (it
        is another build's question) nor as a standing ruling (the window opens at its queue note, and every
        cap answer was left out), so B's builder never saw A's rulings, strict ones too."""
        for ruling in (self.MIXED, "Fix each blocker in the next build"):
            with self.subTest(ruling=ruling):
                self.setUp()
                question, prompt = self.fresh_build_after_answer(ruling)
                self.assertIn(f"Ruling on note #{question['id']}: {ruling.splitlines()[0]}", prompt)
                self.assertIn("1. work.txt:1 a blocker", prompt)

    def test_a_fresh_build_leaves_out_cap_rulings_a_run_applied(self):
        """Sd:14275, the other side: once a ruling round recorded its rulings, a later fresh Build carries
        them no more, as `test_an_applied_cap_ruling_is_no_standing_ruling_after` holds for the same build."""
        question, _prompt = self.fresh_build_after_answer(self.MIXED)
        [asker] = re.findall(r"\ABuild run ([0-9a-f]{32}): ", question["body"])
        add_note(self.db, self.items[0], "comment", f"Build run {asker} ruling 1 at {'a' * 40}: FIX, x")
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertNotIn(f"Ruling on note #{question['id']}", prompt)

    def test_a_reopened_item_carries_no_cap_ruling_of_shipped_work(self):
        """Sd:14952: fresh Build B carried A's cap answer and shipped; reopened, the item's next Build C read
        the same answer, unapplied by any ruling round, as a standing ruling on new work."""
        question, prompt = self.fresh_build_after_answer(self.MIXED)
        self.assertIn(f"Ruling on note #{question['id']}", prompt)
        # B lands: its run ends done, its row and the item with it (`build_lane.enqueued`).
        self.db.execute("UPDATE runner_run SET outcome = 'done', released_at = created_at WHERE id = ?",
                        (self.bundle["id"],))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (build.clock(), self.bundle["id"]))
        self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (self.bundle["build"],))
        self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (self.items[0],))  # reopened
        build.queue(self.db, [self.items[0]], who="operator")
        self.claim_again()
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertNotIn(f"Ruling on note #{question['id']}", prompt)

    def test_a_held_split_after_a_cap_answer_sends_no_older_review_blockers(self):
        """Lane review of build/sd-4275: a subset Retry after an answered cap held its split; the fresh Build's
        window, opened at the Retry's, took in the parked blockers the cap stopped, with a class pass, beside
        the lead's reject of them. Only the carried answer rules them."""
        self.capped_run(members=3)
        self.release()
        [question] = self.questions()
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: 1: reject - covered")
        build.queue_again(self.db, self.items[:2], who="operator")
        self.claim_again()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "cancelled", self.latest()["detail"])
        self.release()
        self.claim_again()
        self.assertEqual(sorted(member["item"] for member in self.bundle["members"]), self.items[:2])
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertIn("1: reject - covered", prompt)
        self.assertNotIn("a.py:2 pin check", prompt)
        self.assertNotIn("Class pass", prompt)

    def held_split_brief(self, *, between=None, members=3, ruling="1: reject - covered", **before):
        """The capped bundle's lead answers its question, `between` writes after the answer, then a subset
        Retry holds its split, and the fresh Build's brief."""
        self.capped_run(members=members, **before)
        self.release()
        [question] = self.questions()
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: {ruling}")
        if between:
            between()
        build.queue_again(self.db, self.items[:2], who="operator")
        self.claim_again()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "cancelled", self.latest()["detail"])
        self.release()
        self.claim_again()
        return build_run.BRIEF.format(**self.supervisor().brief())

    def test_a_held_split_after_an_applied_cap_answer_sends_no_older_review_blockers(self):
        """Pack sd:14790: once a ruling round applied the answer, `older_cap_answers` dropped it, the bound
        fell to 0, and the held split's window revived the parked blockers the answer ruled."""
        prompt = self.held_split_brief(between=lambda: add_note(
            self.db, self.items[0], "comment",
            f"Build run {'a' * 32} ruling 1 at {'b' * 12}: REJECT, covered. Blocker: work.txt:1 a blocker"))
        self.assertNotIn("a.py:2 pin check", prompt)

    #: The blocker `capped_run`'s last review finds, as a parked run's detail words it (`summary`).
    RULED = "work.txt:1 a blocker (class correctness; instances: src.py:1)"

    def held_split_apart_brief(self, *, between=None, ruling="1: reject - covered", **before):
        """`held_split_brief`, with the held split's member claimed in a bundle of its own: its brief.
        `between` writes once the held split queued its kept items, before their claims."""
        self.capped_run(members=3, **before)
        self.release()
        [question] = self.questions()
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: {ruling}")
        build.queue_again(self.db, self.items[:2], who="operator")
        self.claim_again()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "cancelled", self.latest()["detail"])
        self.release()
        if between:
            between()
        with mock.patch("sd_db.build_claim.bundle_max", return_value=1):
            self.claim_again()
            self.assertEqual([member["item"] for member in self.bundle["members"]], self.items[:1])
            self.release()  # one run per repository at once: the lead's ends first
            self.claim_again()
        self.assertEqual([member["item"] for member in self.bundle["members"]], self.items[1:2])
        return build_run.BRIEF.format(**self.supervisor().brief())

    def test_a_held_split_member_claimed_apart_carries_the_cap_answer(self):
        """Pack sd:14933: a held split's member claimed in a bundle of its own read cap questions on its own
        items alone; the question sits on the lead, so the member lost the lead's answer, and its window,
        reaching back to the Retry's, sent the parked blockers that answer rejected."""
        prompt = self.held_split_apart_brief(parked=self.RULED)
        self.assertIn("1: reject - covered", prompt)
        self.assertNotIn("The last review round left these blockers", prompt)

    def test_an_unrelated_ruling_on_the_former_lead_hides_nothing_of_the_member(self):
        """Lane review of build/sd-4579: any later ruling on the former lead read as the cap answer applied, so
        the member's fix was dropped, and its parked blocker, one the answer never named, stayed hidden."""
        def elsewhere():
            # The lead's separate build rules another blocker in its own ruling round (`rule`).
            lead = self.db.execute("INSERT INTO build (item, role, scope, status, run_count) SELECT item, role, "
                                   "scope, 'cancelled', 1 FROM build WHERE id = ?",
                                   (self.bundle["build"],)).lastrowid
            run = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (self.bundle["id"],)).fetchone())
            run.update(id="c" * 32, build=lead, run=1, branch="build/elsewhere")
            self.db.execute(f"INSERT INTO runner_run ({', '.join(run)}) VALUES ({', '.join('?' for _ in run)})",
                            tuple(run.values()))
            add_note(self.db, self.items[0], "comment",
                     f"Build run {'c' * 32} ruling 1 at {'b' * 12}: REJECT, moved. Blocker: c.py:3 another blocker")
        prompt = self.held_split_apart_brief(between=elsewhere, ruling="1: fix - check the pin")
        self.assertIn("1: fix - check the pin", prompt)
        self.assertIn(f"- sd:{self.items[1]}: The last review round left these blockers: a.py:2 pin check", prompt)

    def test_a_cap_answer_hides_a_members_parked_blockers_only_when_it_names_each(self):
        """The same review: two parked blockers, one of them ruled; the note stays, as the other has no ruling."""
        prompt = self.held_split_apart_brief(parked=f"{self.RULED}; a.py:2 pin check")
        self.assertIn("1: reject - covered", prompt)
        self.assertIn(f"left these blockers: {self.RULED}; a.py:2 pin check", prompt)

    def test_a_cut_question_line_loses_no_blocker_of_a_held_split(self):
        """Review of build/sd-4601: the question cuts a long blocker (`CAP_LINE`), and the answer hid its parked
        note, so a FIX ruling reached the builder without the blocker's end, its failing input: first for a
        member built apart, then for a split that keeps its lead. The ruling carries the round's note, which
        holds the blocker whole; with that note cut or lost, the parked one stays."""
        rounds = "UPDATE note SET body = {} WHERE body LIKE 'Review round blockers: %'"
        lost = {"whole": None, "cut": rounds.format(f"substr(body || printf('%{build.FINDING_MAX}s', 'x'), 1, "
                                                    f"{build.FINDING_MAX})"),
                "lost": rounds.format("'Review round blockers: - b.py:9 another round'")}
        for brief in (self.held_split_brief, self.held_split_apart_brief):
            for case, change in lost.items():
                with self.subTest(brief=brief.__name__, round_note=case):
                    self.setUp()
                    with patch_family(build_run, "CAP_LINE", 20):
                        prompt = brief(parked=self.RULED, ruling="1: fix - check the pin",
                                       between=(lambda sql=change: self.db.execute(sql)) if change else None)
                    self.assertIn("1: fix - check the pin", prompt)
                    parked = f"- sd:{self.items[1]}: The last review round left these blockers: {self.RULED}"
                    if change:
                        self.assertIn(parked, prompt)
                    else:
                        self.assertNotIn(parked, prompt)
                        self.assertIn(f"Review round blockers: - {self.RULED}", prompt)

    def test_a_cut_round_note_revives_no_blocker_an_applied_ruling_ruled(self):
        """Sd:15172, from the review of build/sd-4601: with the round's note cut at `FINDING_MAX`, the answer
        named no parked blocker whole, so it bounded none; once a run of the asking build applied it, it was
        no carried ruling either, and the held split's brief sent the ruled blockers back as parked."""
        def applied():
            self.db.execute("UPDATE note SET body = substr(body || printf('%{0}s', 'x'), 1, {0}) "
                            "WHERE body LIKE 'Review round blockers: %'".format(build.FINDING_MAX))
            [question] = self.questions()
            [asker] = re.findall(r"\ABuild run ([0-9a-f]{32}): ", question["body"])
            add_note(self.db, self.items[0], "comment",
                     f"Build run {asker} ruling 1 at {'b' * 12}: FIX, check the pin. Blocker: {self.RULED}")
        for brief in (self.held_split_brief, self.held_split_apart_brief):
            with self.subTest(brief=brief.__name__):
                self.setUp()
                with patch_family(build_run, "CAP_LINE", 20):
                    prompt = brief(parked=self.RULED, ruling="1: fix - check the pin", between=applied)
                self.assertNotIn("The last review round left these blockers", prompt)
                self.assertNotIn("1: fix - check the pin", prompt)

    def test_an_applied_ruling_hides_no_parked_blocker_it_never_ruled(self):
        """Review of build/sd-4668: an applied answer bounded each held item whatever its parked note held, so
        a split member's blocker no ruling named left its own fresh build's brief. Only the blockers the ruling
        round's notes name whole are hidden."""
        def applied():
            [question] = self.questions()
            [asker] = re.findall(r"\ABuild run ([0-9a-f]{32}): ", question["body"])
            add_note(self.db, self.items[0], "comment",
                     f"Build run {asker} ruling 1 at {'b' * 12}: REJECT, covered. Blocker: {self.RULED}")
        parked = f"{self.RULED}; a.py:2 pin check"
        prompt = self.held_split_apart_brief(parked=parked, between=applied)
        self.assertIn(f"- sd:{self.items[1]}: The last review round left these blockers: {parked}", prompt)

    def test_a_ruling_not_applied_hides_no_parked_blocker(self):
        """Sd:15410, from the review of build/sd-4668: a ruling its own note says was not applied bounded its
        blocker, so the split member's brief left out one the round had left unresolved. A note cut in the
        blocker, or before it, hides none either; a lapse on another blocker keeps a ruled one hidden."""
        def applied(rulings):
            [question] = self.questions()
            [asker] = re.findall(r"\ABuild run ([0-9a-f]{32}): ", question["body"])
            for number, said in enumerate(rulings, 1):
                add_note(self.db, self.items[0], "comment", f"Build run {asker} ruling {number} at {'b' * 12}: {said}")
        lapse = "REJECT, covered; not applied: the round changed work.txt"
        cases = {"whole": ([f"{lapse}. Blocker: {self.RULED}"], True),
                 "cut in the blocker": ([f"{lapse}. Blocker: {self.RULED[:20]}"], True),
                 "cut before it": ([f"{lapse}, {'a.py, ' * 9}"], True),
                 "another's": ([f"FIX, pin. Blocker: {self.RULED}", f"{lapse}. Blocker: c.py:3 another"], False)}
        for brief in (self.held_split_brief, self.held_split_apart_brief):
            for case, (rulings, shown) in cases.items():
                with self.subTest(brief=brief.__name__, case=case):
                    self.setUp()
                    prompt = brief(parked=self.RULED, between=functools.partial(applied, rulings))
                    parked = f"- sd:{self.items[1]}: The last review round left these blockers: {self.RULED}"
                    (self.assertIn if shown else self.assertNotIn)(parked, prompt)

    def test_a_held_split_member_carries_no_other_bundles_cap_answer(self):
        """Review of sd:14933: the member read the newest cap question of any run it rode in, so a newer
        answer of another bundle that held it, not the held split's, was carried and bounded its blockers."""
        def elsewhere():
            # Another capped bundle, led by another item, that held items[1]; its question is newer.
            [question] = self.questions()
            other = create_item(self.db, kind="task", title="Build me elsewhere", repo=str(self.repo), status="ready")
            lead = self.db.execute("INSERT INTO build (item, role, scope, status, run_count) SELECT ?, role, "
                                   "scope, 'cancelled', 1 FROM build WHERE id = ?",
                                   (other, self.bundle["build"])).lastrowid
            self.db.execute("INSERT INTO build (item, parent, role, scope, status, run_count) SELECT ?, ?, role, "
                            "scope, 'cancelled', 1 FROM build WHERE id = ?", (self.items[1], lead, lead))
            run = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (self.bundle["id"],)).fetchone())
            run.update(id="c" * 32, build=lead, run=1, branch="build/elsewhere")
            self.db.execute(f"INSERT INTO runner_run ({', '.join(run)}) VALUES ({', '.join('?' for _ in run)})",
                            tuple(run.values()))
            asked = add_note(self.db, other, "question", re.sub(r"\A(Build run )[0-9a-f]{32}", r"\g<1>" + "c" * 32,
                                                                question["body"]))
            add_note(self.db, other, "decision", f"Ruling on note #{asked}: 1: reject - moved")
        prompt = self.held_split_apart_brief(between=elsewhere)
        self.assertNotIn("1: reject - moved", prompt)
        self.assertIn("1: reject - covered", prompt)

    def test_a_carried_cap_answer_bounds_only_the_items_its_bundle_held(self):
        """Pack sd:14790, from sd:11230's question #142504: the newest carried answer bounded every item's
        review blockers, so an item the capped bundle never held lost blockers parked before the answer.
        Also the regression check of sd:14934, the same defect filed from build/sd-4275's review."""
        def elsewhere():
            # A newer cap question on items[0], asked by another bundle that never held items[1], answered.
            [question] = self.questions()
            other = create_item(self.db, kind="task", title="Build me elsewhere", repo=str(self.repo), status="ready")
            lead = self.db.execute("INSERT INTO build (item, role, scope, status, run_count) SELECT ?, role, "
                                   "scope, 'cancelled', 1 FROM build WHERE id = ?",
                                   (other, self.bundle["build"])).lastrowid
            run = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (self.bundle["id"],)).fetchone())
            run.update(id="c" * 32, build=lead, run=1, branch="build/elsewhere")
            self.db.execute(f"INSERT INTO runner_run ({', '.join(run)}) VALUES ({', '.join('?' for _ in run)})",
                            tuple(run.values()))
            asked = add_note(self.db, self.items[0], "question",
                             question["body"].replace(self.bundle["id"], "c" * 32))
            add_note(self.db, self.items[0], "decision", f"Ruling on note #{asked}: 1: reject - moved")
        prompt = self.held_split_brief(between=elsewhere)
        self.assertEqual([line for line in prompt.splitlines() if "a.py:2 pin check" in line],
                         [f"- sd:{self.items[1]}: The last review round left these blockers: a.py:2 pin check"])

    def test_a_cap_ruling_round_takes_no_ask(self):
        """Round 2 review: a cap answer is whole, so its ruling round offers no `ask`, and an `ask` row in its
        file does not read: the run ends blocked with no per-member question (sd:13852)."""
        self.answered(self.BOTH, [{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                      {"blocker": 2, "ruling": "ask", "reason": "unsure"}])
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertIn("The ruling is complete", prompt)
        self.assertNotIn('"ask"', prompt)
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("do not rule every blocker", self.latest()["detail"])
        self.assertEqual(len(self.questions()), 1, "no ask question")

    def test_an_applied_cap_ruling_is_no_standing_ruling_after(self):
        """Round 2 review, the other reader of an answer: once its ruling round applied it, a later brief
        listed the cap answer as a standing ruling for the builder to carry out again."""
        self.answered(self.MIXED, [
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "the pin is checked in b.py:9"}])
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        prompt = build_run.BRIEF.format(**self.supervisor().brief())
        self.assertNotIn("2: reject - the pin", prompt)

    def test_a_rulings_file_that_turns_the_leads_fix_into_a_reject_is_refused(self):
        """Pack sd:13858: the builder copies the lead's cap answer to the rulings file, and nothing checked the
        copy, so a builder could rule a FIX reject and deliver around it. A copy that differs applies nothing."""
        self.answered(self.MIXED, [
            {"blocker": 1, "ruling": "reject", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "the pin is checked in b.py:9"}])
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        detail = self.db.execute("SELECT detail FROM runner_run WHERE id = ?", (self.bundle["id"],)).fetchone()[0]
        self.assertIn("blocker(s) 1 differently from the lead's answer", detail)

    def records_the_leads_reasons(self, first, second):
        """The lead rejects 1 and files 2, each with its own reason; the builder's copy keeps the verbs and gives
        `first` and `second` as its reasons. The run goes on, and the ruling notes, the filed item and both
        rebuttals hold the lead's reasons, never the copy's."""
        self.answered("1: REJECT - the pin is  checked in b.py:9\n2: file - no caller reaches it", [
            {"blocker": 1, "ruling": "reject", **first}, {"blocker": 2, "ruling": "file", **second}])
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", self.latest()["detail"])
        lead = ("the pin is checked in b.py:9", "no caller reaches it")
        notes = [body for (body,) in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND body GLOB 'Build run * ruling [0-9]* at *' ORDER BY id",
            (self.items[0],))]
        self.assertEqual(len(notes), 2, notes)
        self.assertIn(f": REJECT, {lead[0]}. Blocker: ", notes[0])
        self.assertRegex(notes[1], f": FILE as sd:[0-9]+, {lead[1]}. Blocker: ")
        [(filed, said)] = self.db.execute(
            "SELECT item.id, note.body FROM item JOIN note ON note.item = item.id AND note.kind = 'comment' "
            "WHERE item.title LIKE 'Review follow-up from build %'").fetchall()
        self.assertIn(f"not caused by its change ({lead[1]})", said)
        rebutted = [json.loads(body)["proposal"]["findings"][0]["reason"] for (body,) in self.db.execute(
            "SELECT body FROM state WHERE kind = 'checkpoint' AND key LIKE 'ship-adjudication:build-run:%' ORDER BY key")]
        self.assertEqual(rebutted, [lead[0], f"filed as follow-up sd:{filed}: {lead[1]}"])

    def test_a_file_ruling_that_cites_a_filed_item_files_no_second(self):
        """sd:14780: the lead filed the blocker itself and ruled `file - filed as system sd:N`; the run filed a
        duplicate per ruling (sd:14661 beside sd:14660). Only a reason that starts `filed as sd:N`, N open, is
        the filing (lead 2026-12-19, round 9); any other wording still files one."""
        from sd_db.writes import create_item

        for reason, reused in (("filed as sd:{} per rule", True),
                               ("rare shape; filed as system sd:{} per rule", False),
                               ("same class, already filed as sd:{}", False),
                               ("added to system sd:{} per rule", False),
                               ("filed as sd:999999 per rule", False),
                               ("see sd:{}", False)):
            with self.subTest(reason=reason):
                self.setUp()
                cited = create_item(self.db, kind="task", title="the lead's own filing", repo=str(self.repo))
                reason = reason.format(cited)
                self.answered(f"1: REJECT - the pin is checked in b.py:9\n2: file - {reason}", [
                    {"blocker": 1, "ruling": "reject"}, {"blocker": 2, "ruling": "file"}])
                self.plan(claude=["rule_apart"], sd_review=["clean"])
                ended = self.supervisor().run()
                self.assertEqual(ended.get("step"), "enqueued", self.latest()["detail"])
                titles = [title for (title,) in self.db.execute(
                    "SELECT title FROM item WHERE title LIKE 'Review follow-up from build %'")]
                self.assertEqual(len(titles), 0 if reused else 1, titles)
                [note] = [body for (body,) in self.db.execute(
                    "SELECT body FROM note WHERE item = ? AND body GLOB 'Build run * ruling 2 at *'", (self.items[0],))]
                if reused:
                    self.assertIn(f": FILE as sd:{cited}, ", note)
                    rebutted = [json.loads(body)["proposal"]["findings"][0]["reason"] for (body,) in self.db.execute(
                        "SELECT body FROM state WHERE kind = 'checkpoint' AND key LIKE "
                        "'ship-adjudication:build-run:%:ruling:%:2'")]
                    self.assertEqual(rebutted, [f"filed as follow-up sd:{cited}: {reason}"])

    def test_a_file_ruling_whose_cite_the_reason_cut_ends_on_files_no_wrong_item(self):
        """Review of build 4456 (sd:14822): a FILE reason cut at REASON_MAX can end inside its cite, so
        `filed as sd:14660` read as an open sd:1466: the blocker went to the wrong item and its follow-up
        was dropped. A cite past the reason's start is no filing (lead 2026-12-19, round 9): it files one."""
        cited, prefix, reason = boundary_cite(self.db, self.repo)
        self.answered(f"1: REJECT - the pin is checked in b.py:9\n2: file - {reason}", [
            {"blocker": 1, "ruling": "reject"}, {"blocker": 2, "ruling": "file"}])
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", self.latest()["detail"])
        self.assertEqual(len(follow_ups(self.db)), 1)
        self.assertEqual(ruled_on(self.db, prefix), [])
        self.assertEqual(ruled_on(self.db, cited), [])

    def test_a_file_ruling_citing_an_item_the_build_delivers_files_one(self):
        """Review of build 4456 (sd:14780): `filed as sd:<lead>` cited an open item this build closes; the
        blocker went there as a comment, and the merge closed it, so no open follow-up held the blocker."""
        for member in (0, 1):
            with self.subTest(member=member):
                self.setUp()
                self.capped_run("blocking2", members=2)
                self.release()
                [question] = self.questions()
                reason = f"filed as sd:{self.items[member]}, track this separately"
                add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: "
                                                             f"1: REJECT - the pin is checked in b.py:9\n2: file - {reason}")
                build.retry(self.db, self.bundle["build"], who="operator")
                self.claim_again()
                (self.plans / "rulings.txt").write_text(json.dumps([
                    {"blocker": 1, "ruling": "reject"}, {"blocker": 2, "ruling": "file"}]))
                self.plan(claude=["rule_apart"], sd_review=["clean"])
                ended = self.supervisor().run()
                self.assertEqual(ended.get("step"), "enqueued", self.latest()["detail"])
                self.assertEqual(len(follow_ups(self.db)), 1)

    def test_a_cited_item_reads_only_a_whole_citation_of_a_stored_item(self):
        """sd:14780: extreme reasons cite nothing, never raise: empty, huge ids, markup, newlines, non-ASCII.
        Only a reason that starts with the exact form `filed as sd:N` cites (lead 2026-12-19, round 9)."""
        from sd_db.build_run_review import cited_item
        from sd_db.writes import create_item

        cited = create_item(self.db, kind="task", title="filed", repo=str(self.repo))
        for reason, expected in (("", None), (" " * 10000, None), ("filed as sd:" + "9" * 40, None),
                                 ("filed as sd:9223372036854775808", None), (f"filed as sd:{cited}0", None),
                                 (f"refiled as sd:{cited}", None), (f"filed as sd:{cited}x", None),
                                 (f"filed as sd:{cited}", cited), (f"filed as sd:{cited}; déjà <b>vu</b>", cited),
                                 (f"<b>filed as sd:{cited}</b>", None), (f"x\nFiled As fleet sd:{cited}", None),
                                 (f"Filed as sd:{cited}", None), (f"filed as fleet sd:{cited}", None),
                                 (f"added to sd:{cited}", None), (f"déjà filed as système sd:{cited}", None),
                                 (f"filed as\nsd:{cited}", None), (f"not filed as sd:{cited}, track this", None),
                                 (f"original issue filed as sd:{cited}, this recurrence added to sd:{cited}", None),
                                 (f"was filed as sd:{cited} earlier", None)):
            with self.subTest(reason=reason[:40]):
                self.assertEqual(cited_item(self.db, reason), expected)

    def test_a_cited_item_that_is_closed_is_no_filing(self):
        """Lane review of bundle 4398: a reason citing a done item (`filed as sd:N, fixed; track this recurrence`)
        left the blocker with no open follow-up; only an open item is the filing, and no later cite stands in."""
        from sd_db.build_run_review import cited_item
        from sd_db.writes import create_item

        done = create_item(self.db, kind="task", title="fixed before", repo=str(self.repo))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (done,))
        open_one = create_item(self.db, kind="task", title="filed", repo=str(self.repo))
        self.assertIsNone(cited_item(self.db, f"filed as sd:{done}, fixed; track this recurrence"))
        self.assertIsNone(cited_item(self.db, f"filed as sd:{done}; filed as sd:{open_one}"))
        self.assertEqual(cited_item(self.db, f"filed as sd:{open_one}"), open_one)

    def test_a_copy_that_swaps_the_reasons_records_the_leads(self):
        """Lead review at f65bd958c: `cap_differs` read the verbs alone, so swapped reasons went into the notes
        and the lane rebuttals as the lead's."""
        self.records_the_leads_reasons({"reason": "no caller reaches it"}, {"reason": "the pin is checked in b.py:9"})

    def test_a_copy_that_paraphrases_a_reason_records_the_leads_and_goes_on(self):
        self.records_the_leads_reasons({"reason": "b.py pins it"}, {"reason": "unreachable"})

    def test_a_copy_with_an_empty_or_no_reason_records_the_leads_and_goes_on(self):
        self.records_the_leads_reasons({"reason": " "}, {})

    def test_a_cap_answer_taken_back_during_the_ruling_round_applies_nothing(self):
        """The reasons come from the answer, so none standing leaves the copy nothing to stand on: it read as
        agreeing with an answer that was gone, and its rulings applied."""
        question = self.answered(self.MIXED, [])
        run = self.supervisor()
        run.rulings.parent.mkdir(parents=True, exist_ok=True)
        run.rulings.write_text(json.dumps([{"blocker": 1, "ruling": "reject", "reason": "x"},
                                           {"blocker": 2, "ruling": "reject", "reason": "y"}]))
        answer = run.cap_answer()
        assert answer is not None
        self.assertEqual(answer["question"], question["id"])
        add_note(self.db, self.items[0], "decision", f"Reversed ruling #{answer['id']}")
        ended = run.ruled("a" * 40)
        self.assertEqual((ended or {}).get("outcome"), "blocked", ended)
        self.assertIn("the lead's answer no longer stands", self.latest()["detail"])
        self.assertFalse(run.rulings_applied())

    def test_the_cap_counts_the_lead_even_when_the_builder_skipped_it(self):
        """Pack sd:13858: `item_rounds` (then `capped`) dropped every member `skipped` listed, the lead too; the lead never leaves its
        bundle, so its rounds past the cap went uncounted and a fix round ran."""
        self.press(2)
        self.write_pr()
        record_state(self.db, "checkpoint", key=f"ship:fixture/repo:old:{self.items[0]}", body={
            "item": self.items[0], "passes": [{"head": "a" * 40, "report": {"status": "blocking"}}] * 4})
        supervisor = self.supervisor()
        with mock.patch.object(type(supervisor), "skipped", return_value=[self.items[0]]):
            self.assertEqual(supervisor.item_rounds()[self.items[0]], 4)

    def test_a_cap_question_resolved_without_a_ruling_lets_retry_go(self):
        """Lead review at 54cf05360 (operator ruling, pack sd:13655): `sd note resolve` on an unanswered
        round-cap question held Retry for good, while Decisions lists no resolved question and `--answers`
        refuses one. Resolved through that verb, the question waits on no one: Retry builds, the run asks
        again at its next blocking round."""
        self.capped_run("blocking2")
        self.release()
        [question] = self.questions()
        self.assertEqual(resolve_note(self.db, question["id"]), 1)  # what `sd note resolve` runs (sd_notes)
        self.assertIsNone(build.open_question(self.db, [self.items[0]], "0", pending=True))
        build.retry(self.db, self.bundle["build"], who="operator")
        self.claim_again()
        self.plan(claude=["pass"], sd_review=["clean"])
        before = len(self.calls("claude"))
        ended = self.supervisor().run()
        self.assertEqual(len(self.calls("claude")), before + 1, ended)
        self.assertNotIn("does not stand", str(ended))

    def test_a_queued_run_whose_cap_ruling_no_longer_stands_blocks_before_building(self):
        """Blocker 2, the other reader: a run queued while a ruling stood, then the ruling taken back (which
        reopens the question), built with no ruling round. It blocks before the builder runs, naming it."""
        question = self.answered(self.MIXED, [
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "the pin is checked in b.py:9"}])
        ruling = needs_sweep.standing_ruling(self.db, self.db.execute(
            "SELECT id, item, body FROM note WHERE id = ?", (question["id"],)).fetchone())
        add_note(self.db, self.items[0], "decision", f"Reversed ruling #{ruling}")
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        before = len(self.calls("claude"))
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(len(self.calls("claude")), before, "no builder ran around the cap")
        self.assertIn(f"question #{question['id']}", self.latest()["detail"])

    #: A saved answer in words, as rulings before the one form were written: it rules nothing now.
    APART = "FIX 1, and 2, though I would reject 2"

    def test_a_saved_answer_in_words_holds_retry(self):
        """Blocker 1 of build/sd-3759's round-cap review, and the operator's strict form (pack sd:13655): a
        saved answer in words is read by no parser, so Retry never turns a FIX into a REJECT: it refuses and
        says the answer rules nothing, with the form."""
        self.capped_run("blocking2")
        self.release()
        [question] = self.questions()
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: {self.APART}")
        self.assertIsNone(needs_sweep.cap_reading(question["body"], self.APART))
        with self.assertRaisesRegex(build.BuildRefused, r"rules nothing: the line 'FIX 1, and 2, though I would "
                                                         r"reject 2' is not `N: fix\|file\|reject - reason`"):
            build.retry(self.db, self.bundle["build"], who="operator")

    #: What an older version left on a round-cap question: its decision notes (`{q}` the question, `{n}` the
    #: note before), whether the question is resolved, and whether a run may build on it.
    OLDER = {
        "no ruling, resolved": ([], True, True),
        "old button text": (["Ruling on note #{q}: Fix each blocker in the next build (Recommended)"], True, True),
        "old prose": ([f"Ruling on note #{{q}}: {APART}"], True, False),
        "strict ruling": ([f"Ruling on note #{{q}}: {MIXED}"], True, True),
        "ruling taken back": ([f"Ruling on note #{{q}}: {MIXED}", "Reversed ruling #{n}"], False, False),
        "prose taken back, resolved": ([f"Ruling on note #{{q}}: {APART}", "Reversed ruling #{n}"], True, True),
        "replaced by prose": ([f"Ruling on note #{{q}}: {MIXED}", f"Ruling on note #{{q}}: {APART}"], True, False),
        "prose replaced by strict": ([f"Ruling on note #{{q}}: {APART}", f"Ruling on note #{{q}}: {MIXED}"], True, True),
    }

    def test_each_older_answer_builds_or_waits_with_retry_before_and_after_the_upgrade(self):
        """Lead review at bd0266331: an answer saved before the strict form sits on a resolved question, so
        Retry went, the run read no ruling and built, and the operator's answer was dropped with no word. A run
        builds only on an answer that reads, or on a question closed with none; else the question waits again.
        `before`: the older version queued and claimed the Retry. `after`: this one takes the Retry."""
        self.capped_run("blocking2")
        self.release()
        [question] = self.questions()
        asked = question["id"]

        def older(notes, resolved):
            last = 0
            for body in notes:
                last = add_note(self.db, self.items[0], "decision", body.format(q=asked, n=last))
            self.db.execute("UPDATE note SET resolved_at = ? WHERE id = ?",
                            ("2026-12-14T00:00:00+00:00" if resolved else None, asked))

        def retry():
            build.retry(self.db, self.bundle["build"], who="operator")
            self.claim_again()

        first = self.bundle
        for name, (notes, resolved, builds) in self.OLDER.items():
            for when in ("before", "after"):
                with self.subTest(name, retry=when):
                    self.bundle = first
                    self.db.execute("BEGIN")  # each row reads the same blocked build
                    try:
                        if when == "before":
                            resolve_note(self.db, asked)
                            retry()
                        older(notes, resolved)
                        if when == "after" and not resolved:
                            with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
                                retry()
                            continue
                        if when == "after":
                            retry()
                        waits = self.supervisor().cap_unanswered()
                        self.assertEqual(waits == "", builds, waits)
                        held = self.db.execute("SELECT resolved_at FROM note WHERE id = ?", (asked,)).fetchone()[0]
                        self.assertEqual(held is None, not builds, "a held question is open to an answer")
                        if not builds:
                            self.assertIn(f"question #{asked}", waits)
                        if name == "old button text":
                            answer = self.supervisor().cap_answer() or {"body": ""}
                            self.assertEqual(needs_sweep.cap_reading(question["body"], answer["body"]),
                                             {1: "fix", 2: "fix"})
                    finally:
                        self.db.execute("ROLLBACK")

    def test_an_older_prose_answer_asks_again_and_a_strict_one_then_builds(self):
        """The whole way: the run blocks with no builder and says why, the question is open again, a strict
        answer is written through the same checks the CLI and Decisions use, and the next run carries it out."""
        self.capped_run("blocking2")
        self.release()
        [question] = self.questions()
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: {self.APART}")
        resolve_note(self.db, question["id"])
        build.retry(self.db, self.bundle["build"], who="operator")
        self.claim_again()
        self.plan(claude=["rule_apart"], sd_review=["clean"])
        before = len(self.calls("claude"))
        real = build.end
        fired: list[str] = []

        def faulty(*args: Any, **kwargs: Any) -> Any:  # stopped between the reopening and the blocked end
            if not fired:
                fired.append("end")
                raise HubFaults.UNREACHABLE
            return real(*args, **kwargs)

        with patch_family(build, "end", faulty):
            ended = self.supervisor().run()
        self.assertEqual((ended["outcome"], len(self.calls("claude")), fired), ("blocked", before, ["end"]), ended)
        self.assertIn("rules nothing: the line 'FIX 1, and 2, though I would reject 2' is not", self.latest()["detail"])
        self.assertIn("for example: 1: fix - <reason> / 2: fix - <reason>", self.latest()["detail"])
        self.release()
        writes.park(self.db, self.items[0], who="build")  # as the reap parks a blocked build's item
        self.assertIn(question["id"], [row["id"] for row in reads.open_notes(self.db, "question", limit=None)],
                      "Decisions and Today read the parked item's question here")
        with self.assertRaisesRegex(workflow.WorkflowError, "for example: 1: fix"):
            workflow.add_item_note(self.db, self.items[0], kind="decision", who="operator",
                                   body=f"Ruling on note #{question['id']}: {self.APART}")
        workflow.add_item_note(self.db, self.items[0], kind="decision", who="operator",
                               body=f"Ruling on note #{question['id']}: {self.MIXED}")
        self.assertIsNotNone(workflow.resolve_item_note(self.db, question["id"], who="operator")["note"]["resolved_at"])
        build.retry(self.db, self.bundle["build"], who="operator")
        self.claim_again()
        (self.plans / "rulings.txt").write_text(json.dumps([
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "the pin is checked in b.py:9"}]))
        self.assertIn(self.MIXED, build_run.BRIEF.format(**self.supervisor().brief()))

    def test_an_older_prose_answer_already_carried_out_asks_nothing(self):
        """Live data: older rulings a run applied before the upgrade. The answer was used, not dropped, so a
        later Retry of the build does not ask for it again."""
        self.capped_run("blocking2")
        self.release()
        [question] = self.questions()
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{question['id']}: {self.APART}")
        resolve_note(self.db, question["id"])
        build.retry(self.db, self.bundle["build"], who="operator")
        self.claim_again()
        run = self.supervisor()
        record_state(self.db, "checkpoint", key=f"{build_run_base.RULINGS_APPLIED}{self.bundle['build']}",
                     body=run.round_mark())
        self.assertEqual(run.cap_unanswered(), "")
        self.assertIsNotNone(self.db.execute("SELECT resolved_at FROM note WHERE id = ?",
                                             (question["id"],)).fetchone()[0])

    def test_a_blocking_round_after_the_ruling_asks_again(self):
        """Every blocking round past the cap goes to the lead: the run after a ruling starts no fix either."""
        self.answered(self.BOTH, [{"blocker": 1, "ruling": "fix", "reason": "a failing input"},
                                      {"blocker": 2, "ruling": "fix", "reason": "a failing input"}])
        self.plan(claude=["rule_apart", "fix1"], sd_review=["blocking", "clean"])
        self.assertEqual(self.supervisor().run()["outcome"], "blocked")
        self.assertEqual(len(self.calls("claude")), 2, "one builder per run, no fix round")
        self.assertEqual(len(self.questions()), 2)

    def test_the_cap_holds_on_a_replay_after_the_count(self):
        """A hub fault at the blocked end: the replay walks the held review again, counts its round once and
        asks once."""
        self.runs_before(2, 1)
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "clean"])
        real = build.end
        fired: list[str] = []

        def faulty(*args: Any, **kwargs: Any) -> Any:
            if not fired:
                fired.append("end")
                raise HubFaults.UNREACHABLE
            return real(*args, **kwargs)

        with patch_family(build, "end", faulty):
            ended = self.supervisor().run()
        self.assertEqual(fired, ["end"])
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(self.latest()["review_round"], 1, "one round counted")
        self.assertEqual(len(self.calls("claude")), 1)
        self.assertEqual(len(self.questions()), 1)

    def test_a_fault_reading_the_rounds_starts_no_fix(self):
        """An unread count is no count under the cap: the read is asked again, and the run still asks."""
        self.runs_before(2, 1)
        self.plan(claude=["pass", "fix1"], sd_review=["blocking", "clean"])
        real = reads.review_costs
        fired: list[int] = []

        def faulty(*args: Any, **kwargs: Any) -> Any:
            if not fired:
                fired.append(1)
                raise HubFaults.UNREACHABLE
            return real(*args, **kwargs)

        with mock.patch.object(reads, "review_costs", faulty):
            ended = self.supervisor().run()
        self.assertEqual(fired, [1])
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertEqual(len(self.calls("claude")), 1, "no fix round on an unread count")
        self.assertEqual(len(self.questions()), 1)

    def test_long_blockers_each_keep_a_line_in_the_question(self):
        """A blocker past a note's length is cut to its line: the question still names the next one."""
        self.capped_run("blocking-long")
        [question] = self.questions()
        self.assertLessEqual(len(question["body"]), build.FINDING_MAX)
        self.assertIn("\n1. work.txt:1 a long blocker", question["body"])
        self.assertIn("\n2. later.txt:9 a later blocker", question["body"])


class Unmanaged(Case):
    """Pack sd:7868: an unmanaged repository's run ends in a pushed branch and a draft pull request, no lane."""

    def setUp(self):
        super().setUp()
        self.db.execute("UPDATE repo SET managed = 0")
        tools = self.root / "tools"
        for role in ("gh", "gate", "guard"):
            (tools / f"{role}.py").write_text(FAKE, encoding="utf-8")
        self.tools = dataclasses.replace(self.tools, gh=[sys.executable, str(tools / "gh.py")],
                                         gate=[sys.executable, str(tools / "gate.py")],
                                         guard=[sys.executable, str(tools / "guard.py")])

    def pulls(self):
        path = self.plans / "pulls.json"
        return json.loads(path.read_text()) if path.exists() else []

    def contribution(self, item):
        return json.loads(item_state(self.db, item)["item"]["fields"] or "{}").get("contribution") or {}

    def test_a_clean_run_pushes_the_branch_and_opens_one_draft(self):
        self.press(2)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended, {"run": self.bundle["id"], "outcome": None, "step": "enqueued"})
        branch = self.bundle["branch"]
        self.assertEqual(self.calls("sd-ship"), [], "no lane: not even its list")
        self.assertIn(branch, self.remote_branches().split())
        url = "https://github.com/fixture/repo/pull/1"
        self.assertEqual([(row["url"], row["head"], row["base"]) for row in self.pulls()], [(url, branch, "main")])
        create = next(call["argv"] for call in self.calls("gh") if call["argv"][:2] == ["pr", "create"])
        self.assertEqual(create[create.index("--title") + 1], "feat(fixture): build the fixture")
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["step"], row["detail"], build.draft_pull(row)), ("enqueued", build.DRAFT_PULL + url, url))
        self.assertEqual([m["status"] for m in row["members"]], ["done", "done"])
        self.assertEqual(self.statuses(), ["in_progress", "in_progress"], "open until the owners merge")
        self.assertEqual(self.contribution(self.items[0]).get("pull_url"), url)
        self.assertEqual(build.pull_url(self.db, self.bundle["repo"], branch, self.items), url)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM runner_lease WHERE released_at IS NULL").fetchone()[0], 0)
        notes = [r["body"] for r in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]
        self.assertTrue(any(f"`{sd_quote(PASS)}` passed at" in body for body in notes), notes)
        self.assertTrue(any(url in body and "owners merge" in body for body in notes), notes)

    def test_a_failing_check_goes_back_to_the_builder(self):
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix"], sd_review=["clean", "clean"])
        self.assertEqual(self.supervisor(checks=lambda work: [CHECK]).run()["step"], "enqueued")
        self.assertEqual(len(self.calls("claude")), 2)
        fix = self.calls("claude")[1]["argv"]
        self.assertIn("exit 1", fix[fix.index("-p") + 1])
        self.assertEqual(build.run(self.db, self.bundle["id"])["review_round"], 1)
        self.assertEqual(len(self.pulls()), 1)

    def test_a_failing_check_after_a_deferral_records_no_rebuttal(self):
        """Review of sd:9769: an unmanaged repository's own check runs after the review; when it fails, a fix
        round follows, so the round's deferral records no rebuttal that the fix would outlive."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "mend", "fix"], sd_review=["blocking", "offdelta", "clean"])
        self.assertEqual(self.supervisor(checks=lambda work: [CHECK]).run()["step"], "enqueued")
        self.assertEqual(len(self.calls("claude")), 3, "the failing check did not go back to the builder")
        filed = self.db.execute("SELECT title FROM item WHERE title LIKE 'Review follow-up%'").fetchall()
        self.assertEqual(len(filed), 1, "the deferred blocker was not filed")
        rebuttals = self.db.execute(
            "SELECT COUNT(*) FROM state WHERE kind = 'checkpoint' AND key LIKE 'ship-adjudication:%'").fetchone()[0]
        self.assertEqual(rebuttals, 0, "a round whose check failed recorded a rebuttal a later fix outlives")

    def test_a_check_that_edits_a_tracked_file_is_a_failure_not_a_pass(self):
        """Lane review of b64873f13: a check that rewrites a tracked file and exits 0 tested a tree the head does
        not hold; it goes back to the builder naming the path, and nothing is published."""
        edit = [sys.executable, "-c", "open('README.md', 'a').write('regenerated\\n')"]
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix", "fix", "fix"], sd_review=["clean"] * 4)
        ended = self.supervisor(checks=lambda work: [edit]).run()
        self.assertNotEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(self.pulls(), [])
        self.assertNotIn(self.bundle["branch"], self.remote_branches().split())
        fix = self.calls("claude")[1]["argv"]
        self.assertIn("README.md", fix[fix.index("-p") + 1])
        notes = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]
        self.assertFalse([body for body in notes if "passed at" in body], notes)

    def test_a_check_that_ignores_sigterm_ends_with_the_run(self):
        """Review of 8fa8c7cca: `sd gate run` puts the check in a group of its own; a timeout ends that group too."""
        pid_file = self.root / "check.pid"
        hang = [sys.executable, "-c", "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(120)"]
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [hang], timeout=4).run()
        pid = int(pid_file.read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(pid)], capture_output=True, check=False))
        self.assertEqual(ended["outcome"], "timed_out")
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        self.assertFalse(alive, f"the check {pid} outlived the run it was ended with")
        self.assertEqual(self.pulls(), [])

    def lose_the_supervisor_during_a_check(self, number):
        """Run a supervisor in a process of its own up to a check that ignores SIGTERM, send it `number`, then
        reap past a stale beat as the dispatcher's tick does; the check's pid and the reap's answer."""
        pid_file = self.root / "check.pid"
        hang = [sys.executable, "-c", "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(120)"]
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        script = self.root / "supervise.py"
        script.write_text(SUPERVISE, encoding="utf-8")
        spec = {"path": [str(Path(build_run.__file__).resolve().parents[1]), str(BIN), str(BIN.parent / "lib" / "sd_pack")],
                "db": str(self.database),
                "ident": self.bundle["id"], "tools": dataclasses.asdict(self.tools), "logs": str(self.logs),
                "check": hang}
        with open(self.root / "supervise.err", "wb") as errors:
            supervisor = subprocess.Popen([sys.executable, str(script), json.dumps(spec)], env=self.env,
                                          stdin=subprocess.DEVNULL, stdout=errors, stderr=errors,
                                          start_new_session=True)
        self.addCleanup(end, supervisor)
        deadline = time.monotonic() + 60
        while not (pid_file.exists() and pid_file.read_text()):
            self.assertIsNone(supervisor.poll(), (self.root / "supervise.err").read_text())
            self.assertLess(time.monotonic(), deadline, "the check never started")
            time.sleep(0.05)
        check = int(pid_file.read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(check)], capture_output=True, check=False))
        os.kill(supervisor.pid, number)
        if number == signal.SIGKILL:
            supervisor.wait()
        beat = datetime.fromisoformat(self.latest()["heartbeat_at"])
        settled = build.reap(self.db, now=(beat + timedelta(seconds=build.STALE_SECONDS + 30)).isoformat())
        return check, settled

    def assert_ended(self, pid):
        """`pid` ends within 5 s: a killed check is a zombie until its reparented parent reaps it."""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
            if done.returncode != 0 or done.stdout.strip().startswith("Z"):
                return
            time.sleep(0.05)
        self.fail(f"the check {pid} outlived the reaped run, beside its retry")

    def test_a_supervisor_killed_during_a_check_leaves_no_check_for_the_retry(self):
        """Review of 4773ed48a: SIGKILL on the supervisor, then the reap; the check's own group goes too."""
        check, settled = self.lose_the_supervisor_during_a_check(signal.SIGKILL)
        self.assert_ended(check)
        self.assertIsNotNone(settled[0]["retry"], settled)

    def test_a_supervisor_whose_beat_stopped_during_a_check_leaves_no_check(self):
        """Review of 4773ed48a: a paused supervisor (no beat), then the reap; the check's own group goes too."""
        check, settled = self.lose_the_supervisor_during_a_check(signal.SIGSTOP)
        self.assert_ended(check)
        self.assertIsNotNone(settled[0]["retry"], settled)

    def test_a_group_the_check_started_and_that_ended_is_not_signalled(self):
        """Review of 4773ed48a: a pgid read during the run is no proof at its end, when the pid may be reused."""
        pid_file = self.root / "short.pid"
        hang = [sys.executable, "-c", "import os, signal, subprocess, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "short = subprocess.Popen(['sleep', '1.5'], process_group=0); "
                f"open({str(pid_file)!r}, 'w').write(str(short.pid)); short.wait(); time.sleep(120)"]
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        with mock.patch("os.killpg", wraps=os.killpg) as killpg:
            ended = self.supervisor(checks=lambda work: [hang], timeout=5).run()
        self.assertEqual(ended["outcome"], "timed_out")
        short = int(pid_file.read_text())
        self.assertEqual([call.args for call in killpg.call_args_list if call.args[0] == short and call.args[1]],
                         [], "the ended group was signalled")

    def test_a_recorded_group_now_led_by_another_process_is_left_alone(self):
        """Review of 4773ed48a: a recorded group whose leader started at another time is not the run's."""
        self.press()
        other = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(end, other)
        leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(end, leader)
        supervisor = self.supervisor()
        supervisor.groups = {other.pid: "Thu Jan  1 00:00:00 2026"}
        self.assertTrue(supervisor.end_group(leader.pid, leader))
        self.assertIsNone(other.poll(), "a process the run did not start was signalled")

    def test_a_recorded_group_that_ended_leaves_at_the_next_poll(self):
        """sd:7909: a recorded group is dropped once it ends, so a later pid wrap cannot make it a Survivor."""
        self.press()
        ended = subprocess.Popen(["true"], start_new_session=True)
        ended.wait()
        reads = iter([{ended.pid: ""}])
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        with patch_family(build, "descendant_groups", side_effect=lambda pgid: next(reads, {})):
            code = supervisor.child([sys.executable, "-c", "import time; time.sleep(2.5)"], cwd=self.root,
                                    name="poll", descendants=True)
        self.assertEqual(code, 0)
        self.assertNotIn(ended.pid, supervisor.groups)

    def test_a_cancel_during_a_check_ends_the_checks_own_group(self):
        """End paths, cancel: the beat's cancel ends the gate's group and the check's, which ignores SIGTERM."""
        pid_file = self.root / "check.pid"
        hang = [sys.executable, "-c", "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(120)"]
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])

        def cancel():
            other = connect(self.database)
            try:
                for _ in range(600):
                    if pid_file.exists() and pid_file.read_text():
                        break
                    time.sleep(0.05)
                state = operations.build_state(other, self.bundle["build"])
                operations.cancel_build(other, self.bundle["build"], expected_revision=state["revision"],
                                             who="operator")
            finally:
                other.close()

        thread = threading.Thread(target=cancel)
        thread.start()
        ended = self.supervisor(checks=lambda work: [hang]).run()
        thread.join()
        check = int(pid_file.read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(check)], capture_output=True, check=False))
        self.assertEqual(ended["outcome"], "cancelled", self.latest()["detail"])
        self.assert_ended(check)
        self.assertEqual(self.pulls(), [])

    def test_a_check_that_exits_leaves_no_process_of_its_group(self):
        """End paths, normal exit: a process the check left in its own group goes once the gate returns."""
        pid_file = self.root / "left.pid"
        leave = [sys.executable, "-c", "import subprocess, time; left = subprocess.Popen(['sleep', '60']); "
                 f"open({str(pid_file)!r}, 'w').write(str(left.pid)); time.sleep(1)"]
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [leave]).run()
        left = int(pid_file.read_text())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(left)], capture_output=True, check=False))
        self.assertEqual(ended["step"], "enqueued", self.latest()["detail"])
        self.assert_ended(left)

    def test_a_gate_that_starts_no_check_leaves_no_group(self):
        """End paths, gate refusal: `sd gate run` exits 125 with nothing started; its group reads gone."""
        pid_file = self.root / "check.pid"
        refuse = f"import sys; print({build_run.GATE_NOT_STARTED!r}, file=sys.stderr); sys.exit(125)"
        self.tools = dataclasses.replace(self.tools, gate=[sys.executable, "-c", refuse])
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [[sys.executable, "-c",
                                                      f"open({str(pid_file)!r}, 'w').write('ran')"]]).run()
        self.assertFalse(pid_file.exists(), "the check ran")
        self.assertTrue(group_gone(self.latest()["builder_pgid"]), ended)
        self.assertEqual(self.pulls(), [])

    def test_a_check_that_itself_exits_125_goes_back_to_the_builder(self):
        """Pack sd:7899: the gate passes a check's own 125 through. With no refusal on the gate's stderr it
        is a failure of the code, sent to the builder, not an unknown the run retries."""
        own = [sys.executable, "-c", "import sys; sys.exit(0 if 'fix' in open('work.txt').read() else 125)"]
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix"], sd_review=["clean", "clean"])
        ended = self.supervisor(checks=lambda work: [own]).run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        fix = self.calls("claude")[1]["argv"]
        self.assertIn("exit 125", fix[fix.index("-p") + 1])

    def test_only_the_check_gets_github_token_from_the_pat(self):
        """sd:8515: the check sees GITHUB_TOKEN; the supervisor env, which gh and git push read, does not."""
        self.env["GITHUB_PERSONAL_ACCESS_TOKEN"] = "example-pat"
        self.env.pop("GITHUB_TOKEN", None)
        token = [sys.executable, "-c", "import os, sys; sys.exit(os.environ.get('GITHUB_TOKEN') != 'example-pat')"]
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        supervisor = self.supervisor(checks=lambda work: [token])
        self.assertIsNone(supervisor.env.get("GITHUB_TOKEN"))  # not assertNotIn: it would print the env
        self.assertEqual(supervisor.run()["step"], "enqueued")

    def test_no_check_entrypoint_runs_none_and_says_so(self):
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor(checks=lambda work: []).run()["step"], "enqueued")
        self.assertEqual(self.calls("gate"), [])
        note = self.db.execute("SELECT body FROM note WHERE item = ? AND body LIKE '%no check entrypoint%'",
                               (self.items[0],)).fetchone()
        self.assertIsNotNone(note)

    def test_a_refused_push_blocks_and_opens_nothing(self):
        self.press()
        self.write_pr()
        support.git(self.repo, "remote", "set-url", "--push", "origin", str(self.root / "missing.git"))
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("git push", ended["blocked"])
        self.assertEqual(([c for c in self.calls("gh") if "--head" in c["argv"]], self.pulls()), ([], []))

    def test_a_refused_create_blocks(self):
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"], gh=["list", "refuse"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("gh pr create refused", ended["blocked"])
        self.assertEqual(self.contribution(self.items[0]), {})

    def test_a_draft_with_an_uncited_commit_holds_its_skipped_member(self):
        """Review of sd:11248: the draft pull request holds an uncited commit that may be the skipped member's
        unfinished work, so that member stays blocked rather than back at ready for a pickup to rebuild."""
        self.press(2)
        self.write_pr()
        self.plan(claude=["skip-partial"], sd_review=["clean"])
        self.assertEqual(self.supervisor(checks=lambda work: [PASS]).run()["step"], "enqueued")
        self.assertEqual(self.statuses(), ["in_progress", "blocked"])

    def test_a_retry_reuses_the_draft_a_lost_run_opened(self):
        """Lost after the create (its url unread): the retry lists the branch's open pull request, opens none."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"], gh=["list", "mute"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended["outcome"], None)
        self.assertIn("printed no pull-request url", ended["why"])
        self.assertEqual(len(self.pulls()), 1)
        row = self.latest()
        build.end(self.db, row["id"], "interrupted", "lost after the create")
        retry = self.latest()
        self.assertEqual((retry["step"], retry["id"] != row["id"]), ("enqueuing", True))
        self.assertEqual(self.supervisor(retry["id"], checks=lambda work: [PASS]).run()["step"], "enqueued")
        self.assertEqual(len(self.pulls()), 1, "one draft, never two")
        self.assertEqual(self.contribution(self.items[0]).get("pull_url"), self.pulls()[0]["url"])

    def seed_pull(self, **row):
        """An open pull request already on GitHub for the run's branch: the fake gh's `pulls.json` row."""
        url = f"https://github.com/fixture/repo/pull/{len(self.pulls()) + 1}"
        (self.plans / "pulls.json").write_text(json.dumps(self.pulls() + [
            {"url": url, "head": self.bundle["branch"], "state": "open", "base": "main", "title": "x", **row}]))
        return url

    def test_a_forks_pull_request_on_the_branch_name_is_never_linked(self):
        """Review of b34af431e: `gh pr list --head` matches a fork's branch of the same name; its merge
        must not close the tasks. The run opens its own draft and links that."""
        self.press()
        fork = self.seed_pull(fork=True, sha="0" * 40)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        own = self.pulls()[-1]["url"]
        self.assertNotEqual(own, fork)
        self.assertEqual(self.contribution(self.items[0]).get("pull_url"), own)
        self.observed(fork, "merged")
        self.assertEqual(self.watched(), [])
        self.assertEqual(self.statuses(), ["in_progress"])

    def test_a_pull_request_into_another_base_is_not_linked(self):
        """Review of b34af431e: the sole pull request on the branch targets another base: blocked, unlinked."""
        self.press()
        other = self.seed_pull(base="release")
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("targets 'release', not 'main'; it was not linked", ended["blocked"])
        self.assertEqual((self.contribution(self.items[0]), len(self.pulls())), ({}, 1))
        self.observed(other, "merged")
        self.assertEqual(self.watched(), [])
        self.assertEqual(self.statuses(), ["blocked"], "the blocked run's task, never done")

    def test_a_pull_request_on_another_head_is_unread_and_not_linked(self):
        """Review of b34af431e: the pull request reads a head that is not the pushed one: unknown, unlinked."""
        self.press()
        self.seed_pull(sha="f" * 40)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended["outcome"], None, ended)
        self.assertIn("not the pushed", ended["why"])
        self.assertEqual(self.contribution(self.items[0]), {})

    def test_check_entrypoints_that_do_not_read_end_the_run_not_a_fix_round(self):
        """Review of b34af431e: a declaration fault (CLAUDE.local.md) is the operator's, not the builder's."""
        def broken(work):
            raise ValueError("CLAUDE.local.md: the sd-check block does not parse")
        self.press()
        self.write_pr()
        self.plan(claude=["pass", "fix"], sd_review=["clean", "clean"])
        ended = self.supervisor(checks=broken).run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("configuration fault", ended["blocked"])
        self.assertIn("CLAUDE.local.md", ended["blocked"])
        self.assertEqual((len(self.calls("claude")), self.pulls()), (1, []), "no paid fix round, nothing published")

    def test_a_git_that_gave_no_answer_to_the_entrypoints_is_unread(self):
        """Review of b34af431e: `GitUnavailable` is transient: Unread, for the reap's retry, not a fix round."""
        with mock.patch.object(SD_LIB, "detect_entrypoints", side_effect=SD_LIB.GitUnavailable("git timed out")):
            with self.assertRaises(build_run.Unread):
                ADAPTER.own_checks(self.root)
            self.press()
            self.write_pr()
            self.plan(claude=["pass", "fix"], sd_review=["clean", "clean"])
            ended = self.supervisor(checks=ADAPTER.own_checks).run()
        self.assertEqual(ended["outcome"], None, ended)
        self.assertIn("git timed out", ended["why"])
        self.assertEqual((len(self.calls("claude")), self.pulls()), (1, []))

    def test_a_private_value_in_a_commit_blocks_before_the_push(self):
        """Review of 8fa8c7cca: an unmanaged repository has no leak-guard hook; the scan runs before the push."""
        (self.plans / "visibility.txt").write_text("public")
        self.press()
        self.write_pr()
        self.plan(claude=["PRIVATE"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("nothing was pushed: a privacy pattern matches the commits", ended["blocked"])
        self.assertNotIn(self.bundle["branch"], self.remote_branches().split())
        self.assertEqual((self.pulls(), [c for c in self.calls("gh") if c["argv"][:2] == ["pr", "create"]]), ([], []))
        scanned = (self.plans / "guard.txt").read_text()
        self.assertIn("feat(fixture): build the fixture", scanned.splitlines()[0], "the title is line 1")
        self.assertIn("work.txt", scanned, "the paths each commit touches")

    def extra(self, files=None, message=None, move=None, merge=None):
        """A builder commit with `files` (name to bytes), `message` lines and `move`s (old to new path), then a
        `merge` of main (`file`, `theirs`, `resolved` bytes) when given, through the public scan."""
        (self.plans / "extra.json").write_text(json.dumps({
            "files": {name: data.hex() for name, data in (files or {}).items()}, "message": message or [],
            "move": move or {},
            "merge": merge and {"file": merge["file"], "theirs": merge["theirs"].hex(),
                                "resolved": merge["resolved"].hex()}}))
        self.press()
        self.write_pr()
        self.plan(claude=["extra"], sd_review=["clean"])
        return self.supervisor(checks=lambda work: [PASS]).run()

    def scan_blocks(self, **case):
        ended = self.extra(**case)
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("nothing was pushed: a privacy pattern matches the commits", ended["blocked"])
        self.assertNotIn(self.bundle["branch"], self.remote_branches().split())

    # Review of ac8175265, class: the scan's diff parse. Each holds PRIVATE where only a misread drops it.

    def test_the_scan_reads_an_added_line_that_starts_with_plus_plus(self):
        """An added `++PRIVATE` shows as `+++PRIVATE`: a hunk line, not the `+++ ` file header."""
        self.scan_blocks(files={"plus.txt": b"++PRIVATE\n"})

    def test_the_scan_reads_a_file_that_is_not_utf8(self):
        """A Latin-1 file: `git log -p` is no UTF-8, and a strict decode crashed the supervisor."""
        self.scan_blocks(files={"latin.txt": b"caf\xe9 PRIVATE\n"})

    def test_the_scan_keeps_a_line_whole_across_a_cr_or_form_feed(self):
        """splitlines cut a line at CR or form feed, and the part after lost its `+`; only LF ends a line now."""
        self.scan_blocks(files={"cr.txt": b"ok\rPRIVATE\n"})
        self.assertIn(b"ok\rPRIVATE", (self.plans / "guard.txt").read_bytes())

    def test_the_scan_reads_a_message_line_that_looks_like_a_diff_header(self):
        """A message line `diff --git ...` ended the message for the mixed parse; messages are read apart now."""
        self.scan_blocks(message=["diff --git a/x b/x\nPRIVATE"])

    def test_the_scan_reads_a_binary_files_path(self):
        """A binary file has no `+++` line; its path still reaches the scan."""
        self.scan_blocks(files={"PRIVATE.bin": b"\x00\xff\x00"})

    # Review of 5a5adca64, class: every git read the scan makes, for merge, root and renamed commits.

    def test_the_scan_reads_a_value_only_a_conflict_resolution_adds(self):
        """`git log -p` and `--name-only` print no diff for a merge, so a value typed while resolving a
        conflict with main was pushed unscanned."""
        self.scan_blocks(files={"conflict.txt": b"ours\n"},
                         merge={"file": "conflict.txt", "theirs": b"theirs\n", "resolved": b"PRIVATE\n"})
        commits = support.git(Path(self.bundle["work_path"]), "rev-list", "--merges", "origin/main..HEAD")
        self.assertTrue(commits, "the branch holds a merge commit")

    def test_a_merge_that_takes_one_side_passes(self):
        """A clean resolution adds no new bytes beyond main's, which is the target repository's own text."""
        ended = self.extra(files={"conflict.txt": b"ours\n"},
                           merge={"file": "conflict.txt", "theirs": b"theirs\n", "resolved": b"ours\n"})
        self.assertEqual(ended.get("step"), "enqueued", ended)

    def test_the_scan_reads_a_renamed_files_new_path(self):
        """With renames off a move reads as a delete and an add: the new path reaches the scan."""
        self.scan_blocks(move={"README.md": "PRIVATE.md"})

    def test_binary_content_and_a_missing_final_newline_are_not_scanned(self):
        """Binary content is not read, as `leak-guard.sh check` reads none; `\\ No newline` is git's marker."""
        ended = self.extra(files={"bin.dat": b"\x00PRIVATE\x00", "tail.txt": b"no newline"})
        self.assertEqual(ended.get("step"), "enqueued", ended)

    def test_a_body_that_is_not_utf8_blocks_and_does_not_crash(self):
        """Review of ac8175265: the body read caught only OSError, so a Latin-1 body killed the supervisor."""
        self.press()
        self.write_pr()
        logs = build_run.log_dir(self.logs, self.bundle["repo"])
        (logs / f"sd-{self.bundle['build']}.body.md").write_bytes(b"## Summary\n\ncaf\xe9\n")
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("is not UTF-8 text", ended["blocked"])
        self.assertEqual(self.pulls(), [])

    def test_a_private_repository_publishes_without_the_scan(self):
        """Operator ruling on sd:7868: a private repository's owners see work names already, so no scan runs."""
        (self.plans / "visibility.txt").write_text("private")
        self.press()
        self.write_pr()
        self.plan(claude=["PRIVATE"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(self.calls("guard"), [])
        self.assertIn(self.bundle["branch"], self.remote_branches().split())
        self.assertEqual(len(self.pulls()), 1)

    def test_an_unread_visibility_scans_as_public(self):
        """Fail closed: a visibility `gh repo view` did not read is public, so the scan runs and blocks."""
        (self.plans / "visibility.txt").write_text("unread")
        self.press()
        self.write_pr()
        self.plan(claude=["PRIVATE"], sd_review=["clean"])
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("nothing was pushed: a privacy pattern matches the commits", ended["blocked"])
        self.assertNotIn(self.bundle["branch"], self.remote_branches().split())

    def scan_refused(self, title, guard, said):
        self.press()
        self.write_pr(title=title)
        self.plan(claude=["pass"], sd_review=["clean"], guard=guard)
        ended = self.supervisor(checks=lambda work: [PASS]).run()
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn(said, ended["blocked"])
        self.assertNotIn(self.bundle["branch"], self.remote_branches().split())
        self.assertEqual(self.pulls(), [])

    def test_a_private_title_blocks_before_the_push(self):
        self.scan_refused("feat(fixture): PRIVATE", [], "nothing was pushed: a privacy pattern matches the title")

    def test_a_scan_with_no_pattern_file_blocks_before_the_push(self):
        """Unknown is not clean: a scan that cannot check (no pattern file, exit 3) is a refusal, not a pass."""
        self.scan_refused("feat(fixture): build the fixture", ["none"], "could not check the text (exit 3")

    def test_a_retry_at_enqueuing_reviews_and_tests_before_it_publishes(self):
        """Review of 8fa8c7cca: no lane gate re-checks an unmanaged head, so a retry never publishes it untested."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"], gh=["list", "mute"])
        self.supervisor(checks=lambda work: [PASS]).run()
        row = self.latest()
        build.end(self.db, row["id"], "interrupted", "lost after the create")
        retry = self.latest()
        self.assertEqual(retry["step"], "enqueuing")
        self.assertEqual(self.supervisor(retry["id"], checks=lambda work: [PASS]).run()["step"], "enqueued")
        self.assertEqual((len(self.calls("sd-review")), len(self.calls("gate"))), (2, 2),
                         "the retry reviewed and tested the head it published")

    def test_the_body_lint_skips_a_foreign_docs_tree(self):
        """Review of 8fa8c7cca: `--body-only` in an unmanaged repository; a managed one keeps the tree rules."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor(checks=lambda work: [PASS]).run()["step"], "enqueued")
        lints = self.calls("sd-docs-lint")
        self.assertEqual(len(lints), 2, "the builder's report, then enqueue (sd:13230)")
        for lint in lints:
            self.assertIn("--body-only", lint["argv"])

    def test_a_managed_run_never_calls_gh_or_its_checks(self):
        """No origin branch but the default base sits under the head: no stack, no gh read (sd:14233)."""
        self.db.execute("UPDATE repo SET managed = 1")
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor(checks=lambda work: [CHECK]).run()["step"], "enqueued")
        self.assertEqual((self.calls("gh"), self.calls("gate"), self.calls("guard")), ([], [], []))
        self.assertIsNone(build.run(self.db, self.bundle["id"])["detail"])
        self.assertTrue(all("--body-only" not in call["argv"] for call in self.calls("sd-docs-lint")))

    def observed(self, url, state):
        from sd_db import contributions
        with database.transaction(self.db):
            snapshot = contributions.snapshot(self.db, "github:" + url)
            snapshot["observation"] = {"state": state}
            contributions._save(self.db, snapshot)

    def watched(self):
        def lane(row, items):
            raise AssertionError("an unmanaged run reads no lane")
        exited = build.Probe()
        exited.alive = lambda pid: False if pid == os.getpid() else build.Probe.alive(pid)  # type: ignore[method-assign]
        exited.group = lambda pgid: False if pgid == os.getpgrp() else build.Probe.group(pgid)  # type: ignore[method-assign]
        return build_run.watch(self.db, lane=lane, probe=exited)

    def test_the_owners_merge_closes_the_tasks_and_cleans(self):
        self.press(2)
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor(checks=lambda work: [PASS]).run()
        url = self.pulls()[0]["url"]
        self.assertEqual(self.watched(), [], "unobserved: nothing moves")
        self.observed(url, "open")
        self.assertEqual(self.watched(), [])
        self.observed(url, "merged")
        self.assertEqual(self.watched(), [{"run": self.bundle["id"], "step": "cleaning"}])
        self.assertEqual(self.statuses(), ["done", "done"])
        self.assertEqual(build.run(self.db, self.bundle["id"])["step"], "cleaning", "never checking")
        self.assertEqual(self.supervisor().run()["outcome"], "done")
        self.assertFalse(Path(self.bundle["work_path"]).exists())

    def test_another_pull_requests_merge_moves_nothing(self):
        """Evidence: the watch reads the url the run recorded; a merge observed on any other url is not this run's."""
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor(checks=lambda work: [PASS]).run()
        url = self.pulls()[0]["url"]
        self.observed(url.replace("/pull/1", "/pull/2"), "merged")
        self.observed("https://github.com/other/repo/pull/1", "merged")
        self.assertEqual(self.watched(), [])
        self.assertEqual((build.run(self.db, self.bundle["id"])["step"], self.statuses()), ("enqueued", ["in_progress"]))

    def test_a_draft_closed_without_a_merge_ends_lane_failed(self):
        self.press()
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.supervisor(checks=lambda work: [PASS]).run()
        url = self.pulls()[0]["url"]
        self.observed(url, "closed")
        self.assertEqual(self.watched(), [{"run": self.bundle["id"], "outcome": "lane_failed"}])
        row = build.run(self.db, self.bundle["id"])
        self.assertEqual((row["outcome"], self.statuses()), ("lane_failed", ["in_progress"]))
        self.assertIn("closed without a merge", row["detail"])

    def test_own_checks_pick_as_sd_check_does(self):
        """The adapter's `own_checks`: the aggregate `check` alone, else each of `test` and `lint`, else none."""
        work = self.root / "checks"
        work.mkdir()
        self.assertEqual(ADAPTER.own_checks(work), [])
        (work / "package.json").write_text(json.dumps({"scripts": {"test": "node t.js", "lint": "eslint ."}}))
        self.assertEqual(len(ADAPTER.own_checks(work)), 2)
        (work / "Makefile").write_text("check:\n\ttrue\ntest:\n\ttrue\n")
        self.assertEqual(ADAPTER.own_checks(work), [["make", "check"]])

    def test_own_checks_run_the_precheck_the_gate_runs(self):
        """A Makefile `precheck` runs first, as `sd-check` runs it: a pass built from a blocking review
        runs these, and a failing precheck must not reach enqueue (sd:10286)."""
        work = self.root / "prechecks"
        work.mkdir()
        (work / "Makefile").write_text("precheck:\n\ttrue\ncheck:\n\ttrue\n")
        self.assertEqual(ADAPTER.own_checks(work), [["make", "precheck"], ["make", "check"]])


def sd_quote(argv):
    import shlex
    return shlex.join(argv)


class TargetSize(Case):
    """sd:10384: a run that ends blocked or done notes the size of the Rust `target/` its kept worktree holds.

    Ruling #91707 on #89515 dropped the automatic `cargo clean`: no file test tells a capture under
    `target/debug/` from cargo's output, and the lane may still hold the worktree, so the run deletes nothing.
    """

    def setUp(self):
        super().setUp()
        self.press()
        self.work = Path(self.bundle["work_path"])

    def rust(self):
        """The run's worktree, holding a `Cargo.toml`, cargo's output and a capture under `target/debug/`."""
        support.git(self.repo, "worktree", "add", "-q", "-b", self.bundle["branch"], str(self.work), "origin/main")
        exclude(self.work, "target/\n")
        (self.work / "Cargo.toml").write_text('[package]\nname = "fixture"\n')
        (self.work / "target" / "debug" / "deps").mkdir(parents=True)
        (self.work / "target" / "debug" / "deps" / "big.rlib").write_bytes(b"x" * 4096)
        (self.work / "target" / "debug" / "repro.log").write_text("capture")
        (self.work / "target" / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")

    def notes(self):
        return [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]

    def sized(self):
        return [body for body in self.notes() if "Rust target/" in body]

    def test_the_note_warns_that_a_clean_deletes_what_target_holds(self):
        """Review of build/sd-1798: the note advised `cargo clean`, which deletes a capture saved under
        `target/` too; on both paths, measured and unread, it says so and asks to move such files first."""
        self.rust()
        self.supervisor().note_target()
        with patch_family(build_run, "target_kib", side_effect=OSError("du")):
            supervisor = self.supervisor()
            supervisor.marks.clear()
            supervisor.note_target()
        self.assertEqual(len(self.sized()), 2, self.notes())
        for body in self.sized():
            self.assertNotIn("run cargo clean there", body)
            self.assertIn("deletes every file in it", body)
            self.assertIn("move out any file you keep first", body)

    def capture_survives(self, outcome):
        """Ruling #83955: target/debug/repro.log stays; the lead gets a note naming the size and the cleanup."""
        self.rust()
        self.assertEqual(self.supervisor().finish(outcome, "fixture end")["outcome"], outcome)
        self.assertEqual((self.work / "target" / "debug" / "repro.log").read_text(), "capture")
        self.assertTrue((self.work / "target" / "debug" / "deps" / "big.rlib").is_file())
        sized = self.sized()
        self.assertTrue(sized and all("GiB" in body and str(self.work) in body for body in sized), self.notes())

    def test_a_capture_survives_a_blocked_run_and_the_size_is_noted(self):
        self.capture_survives("blocked")

    def test_a_capture_survives_a_done_run_and_the_size_is_noted(self):
        self.capture_survives("done")

    def test_a_replayed_end_notes_once(self):
        self.rust()
        supervisor = self.supervisor()
        supervisor.note_target()
        supervisor.note_target()
        self.assertEqual(len(self.sized()), 1, self.notes())

    def test_cancelled_and_timed_out_note_nothing(self):
        self.rust()
        for outcome in ("cancelled", "timed_out"):
            self.supervisor().finish(outcome, "fixture end")
        self.assertEqual(self.sized(), [])

    def test_no_rust_no_target_a_linked_target_or_no_worktree_notes_nothing(self):
        self.supervisor().note_target()  # no worktree
        support.git(self.repo, "worktree", "add", "-q", "-b", self.bundle["branch"], str(self.work), "origin/main")
        self.supervisor().note_target()  # no Cargo.toml
        (self.work / "Cargo.toml").write_text("")
        self.supervisor().note_target()  # no target/
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.work / "target").symlink_to(elsewhere)
        self.supervisor().note_target()  # a linked target/ is someone else's
        self.assertEqual(self.sized(), [])

    def test_an_unread_size_still_notes_and_the_run_ends(self):
        self.rust()
        with patch_family(build_run, "target_kib", side_effect=subprocess.TimeoutExpired(["du"], 300)):
            self.assertEqual(self.supervisor().finish("blocked", "fixture block")["outcome"], "blocked")
        self.assertTrue(any("size unread" in body for body in self.sized()), self.notes())


class Tick(Case):
    def setUp(self):
        super().setUp()
        self.spawned: list[str] = []
        self.entries: dict[int, Any] = {}

    def lane(self, row, items):
        answer = next((self.entries[item] for item in items if item in self.entries), None)
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:  # the lane's own store holds what `sd-ship lane list` reads (pack sd:8601)
            self.store(answer, row["branch"])
        return answer

    def store(self, entry, branch):
        """A lane entry as `sd_lane.store` writes it, a new `checkpoint` row of its key, unless that row is newest."""
        body = json.dumps({"branch": branch, **entry}, sort_keys=True)
        key = f"lane:v1:example/repo:{entry['id']}"
        newest = self.db.execute("SELECT body FROM state WHERE key = ? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        if newest is None or newest[0] != body and json.loads(newest[0]).get("status") != "cancelled":
            with self.db:
                self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                (key, build.clock(), body))

    def stored(self, ident):
        found = self.db.execute("SELECT body FROM state WHERE key = ? ORDER BY id DESC LIMIT 1",
                                (f"lane:v1:example/repo:{ident}",)).fetchone()
        return json.loads(found[0]) if found else None

    def tick(self, **inputs):
        return build_run.dispatch(self.db, owner="fixture", spawn=self.spawned.append, lane=self.lane,
                                  root=self.root / "worktrees",
                                  **{"load": 1.0, "load_cap": 40.0, "interactive": [], **inputs})

    def enqueued(self, count=1, skip_lead=False, who="operator"):
        self.items = [create_item(self.db, kind="task", title="Built", repo=str(self.repo), status="ready")
                      for _ in range(count)]
        build.queue(self.db, self.items, who=who)
        self.tick()
        run = next(row for row in build.open_runs(self.db) if row["step"] != "enqueued")  # this item's, not an older
        build.write(self.db, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.db, run["id"], self.items[1:] if skip_lead else None))
        self.spawned.clear()
        return run

    def test_the_stop_rule_reads_the_blocked_rows_before_the_cap_split_cancels_them(self):
        """Review of build/sd-4600: a round-cap split cancels the blocked rows of its bundle, so a tick that
        split first hid a second blocked auto-pickup bundle from `stop_on_blocks`, which counts blocked leads."""
        steps = mock.Mock()
        steps.split.return_value, steps.stop.return_value = [], None
        with mock.patch.object(build_run_dispatch, "split_capped", steps.split), \
                mock.patch.object(build, "stop_on_blocks", steps.stop):
            self.tick()
        self.assertEqual([call[0] for call in steps.mock_calls], ["stop", "split"])

    def test_a_tick_claims_spawns_and_beats(self):
        items = [create_item(self.db, kind="task", title="Built", repo=str(self.repo), status="ready")
                 for _ in range(2)]
        build.queue(self.db, items, who="operator")
        result = self.tick()
        self.assertEqual((len(result["claimed"]), result["spawned"]), (1, result["claimed"]))
        beat = self.db.execute("SELECT * FROM state WHERE kind = 'heartbeat' AND key = ?",
                               (build_run.HEARTBEAT,)).fetchone()
        self.assertIsNotNone(beat)
        # sd:10934: the beat names the sd_db build the tick loaded, so the hub can tell a mismatch from a loss.
        from sd_db import remote

        self.assertEqual(json.loads(beat["body"])["build"], remote.build_digest())
        build.register(self.db, result["claimed"][0], pid=os.getpid(), pgid=os.getpgrp(),
                       start=build.Probe.started(os.getpid()))
        again = self.tick()
        self.assertEqual((again["claimed"], again["spawned"]), ([], []), "a registered run is not spawned again")

    def test_a_tick_returns_a_stale_claim_to_ready(self):
        """sd:11251: an in_progress item with no build and no note for 2 h goes ready on the hub's tick."""
        stale = create_item(self.db, kind="task", title="Claimed", repo=str(self.repo), status="in_progress")
        with self.db:
            self.db.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (stale,))
        self.assertEqual(self.tick()["released"], [stale])
        self.assertEqual(item_state(self.db, stale)["item"]["status"], "ready")

    def test_a_tick_starts_one_bundle_so_the_next_load_read_sees_it(self):
        """Pack sd:8747: one tick claimed a bundle per repository on one quiet load read, eight builds at once, and
        the load went to 300. A tick claims one; the next tick reads the load again before it claims another."""
        repos = [str(self.repo)]
        for name in ("second", "third"):
            other = support.repository(self.root / name, bare=self.root / f"{name}.git")
            upsert_repo(self.db, str(other), remote=f"https://github.com/fixture/{name}.git", managed=1)
            repos.append(str(other))
        build.queue(self.db, [create_item(self.db, kind="task", title="Built", repo=repo, status="ready")
                              for repo in repos], who="operator")
        self.assertEqual(len(self.tick()["claimed"]), 1, "one start per tick")
        self.assertEqual(len(self.tick()["claimed"]), 1, "the next tick takes the next")
        self.assertEqual(self.tick(load=50.0)["claimed"], [], "a load above the cap starts none")

    def test_pressed_builds_start_within_the_machine_and_repo_caps(self):
        """sd:13775: five presses in each of three repositories, a bundle of one each, start at most
        `sd.repo_cap` (2) in a repository and `sd.machine_cap` (4) on the machine, however many ticks run."""
        repos = [str(self.repo)]
        for name in ("second", "third"):
            other = support.repository(self.root / name, bare=self.root / f"{name}.git")
            upsert_repo(self.db, str(other), remote=f"https://github.com/fixture/{name}.git", managed=1)
            repos.append(str(other))
        for repo in repos:
            for _ in range(5):  # one `sd builds build N` each
                build.queue(self.db, [create_item(self.db, kind="task", title="Pressed", repo=repo,
                                                  status="ready")], who="operator")
        with (patch_family(build, "bundle_max", return_value=1), patch_family(build, "bundle_max_low", return_value=1),
              patch_family(build, "machine_cap", return_value=4), patch_family(build, "repo_cap", return_value=2)):
            started = [ident for _ in range(10) for ident in self.tick()["claimed"]]
        per_repo = self.db.execute("SELECT repo, COUNT(*) FROM runner_lease WHERE released_at IS NULL "
                                   "GROUP BY repo").fetchall()
        self.assertEqual(len(started), 4, "the machine cap")
        self.assertLessEqual(max(count for _, count in per_repo), 2, "the repository cap")

    def test_an_unread_load_says_why(self):
        """Pack sd:7933, failure table Claim, load unread: no claim, and the tick names the unread input."""
        build.queue(self.db, [create_item(self.db, kind="task", title="Built", repo=str(self.repo),
                                          status="ready")], who="operator")
        for inputs, why in (({"load": None}, "the load was not read"),
                            ({"interactive": None}, "the interactive builders were not counted")):
            with self.subTest(inputs=inputs):
                result = self.tick(**inputs)
                self.assertEqual((result["claimed"], result["why"]), ([], why))

    def test_an_unread_input_claims_nothing(self):
        build.queue(self.db, [create_item(self.db, kind="task", title="Built", repo=str(self.repo),
                                          status="ready")], who="operator")
        for inputs in ({"load": None}, {"interactive": None}, {"why": "the log folder is not writable"}):
            with self.subTest(inputs=inputs):
                self.assertEqual(self.tick(**inputs)["claimed"], [])
        self.assertEqual(self.spawned, [])

    def test_a_tick_picks_up_ready_items_while_on_and_claims_them(self):
        """pack sd:6097: each tick while on queues ready items as auto-pickup, and the same tick claims them."""
        items = [create_item(self.db, kind="task", title="Ready", repo=str(self.repo), status="ready")
                 for _ in range(2)]
        self.assertEqual(self.tick()["picked"], [], "off picks nothing")
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        self.assertEqual(self.tick(load=None)["picked"], [], "an unread load picks nothing")
        result = self.tick()
        self.assertEqual((result["picked"], len(result["claimed"])), (items, 1))
        self.assertEqual([item_state(self.db, item)["item"]["status"] for item in items], ["in_progress"] * 2)

    def test_a_merged_entry_moves_the_run_to_cleaning(self):
        """Failure table, Lane watch: on `merged` the run goes to cleaning with a fresh beat and gets a supervisor."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "merged"}
        result = self.tick()
        row = build.run(self.db, run["id"])
        self.assertEqual((row["step"], row["supervisor_pid"], row["outcome"]), ("cleaning", None, None))
        self.assertEqual((result["moved"], self.spawned), ([{"run": run["id"], "step": "cleaning"}], [run["id"]]))

    def test_clean_only_after_merge(self):
        """Failure table, Cleaning removal: a pending or running entry leaves the run at enqueued, unspawned."""
        run = self.enqueued()
        for status in ("pending", "running"):
            self.entries[self.items[0]] = {"id": "e1", "status": status}
            self.tick()
            self.assertEqual(build.run(self.db, run["id"])["step"], "enqueued")
        self.assertEqual(self.spawned, [])

    def test_a_failed_entry_ends_the_run_lane_failed(self):
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        row = build.run(self.db, run["id"])
        self.assertEqual((row["outcome"], row["released_at"] is not None), ("lane_failed", True))
        self.assertIn("gate red", row["detail"])
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.statuses(), ["in_progress"], "only a catch-up conflict goes back to a builder")

    BREAKER = {"round": 6, "held": "held by the lane circuit breaker at round 6 (from round 6): split the item"}

    def tripped_bundle(self):
        """The lead review's fixture (round 7 of pack sd:13602): bundle {0, 1} failed in the lane on its branch,
        member 1 split off and tripped on split/11, and ready item 12 tripped on feat/12."""
        run = self.enqueued(2)
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        bundle = build.run(self.db, run["id"])["branch"]
        split = self.items[1]
        self.store({"id": "e6", "item": split, "closes": [split], "status": "tripped", "breaker": self.BREAKER},
                   "split/11")
        ready = create_item(self.db, kind="task", title="Ready", repo=str(self.repo), status="ready")
        self.store({"id": "e7", "item": ready, "closes": [ready], "status": "tripped", "breaker": self.BREAKER},
                   "feat/12")
        return run, bundle, split, ready

    def test_a_tripped_entry_reserves_its_item_member_and_branch(self):
        """Lead review round 7 of pack sd:13602: `LANE_HOLDS` and `LANE_LIVE` left `tripped` out, so a tripped
        item read as free: auto-pickup and Build with a finding started a build whose enqueue the lane then
        refused, and a tripped split read as back in its bundle. Each reservation reader counts it, as the base
        encoding (pending, held) was counted, until its release or cancel."""
        from sd_db import build_base, build_queue

        run, bundle, split, ready = self.tripped_bundle()

        def fix_refused():
            try:
                build.lane_fix_check(self.db, run["id"])
            except build.BuildRefused as refused:
                return "left the bundle" in str(refused)
            return False
        # One subtest per reader, so a run at the base names each one that reads the trip as free.
        for name, found, want in (
                ("lane_waits (auto-pickup, Build with a finding)", build.lane_waits(self.db, ready), True),
                ("held_elsewhere", build_queue.held_elsewhere(self.db, split, bundle), True),
                ("left_bundle", build_queue.left_bundle(self.db, split, bundle), True),
                ("rides_elsewhere", build_queue.rides_elsewhere(self.db, split, bundle), True),
                ("split_left", build.split_left(self.db, self.items[0]), bundle),
                ("lane_fix_check", fix_refused(), True),
                ("_lane_holds (Retry)", build_base._lane_holds(self.db, "feat/12"), "tripped"),
                ("held_work", "sd-ship lane release" in build_base.held_work(self.db, ready), True)):
            with self.subTest(name):
                self.assertEqual(found, want)

    def test_fix_on_a_bundle_whose_lead_tripped_elsewhere_names_the_release(self):
        """Round 7 of pack sd:13602: with `tripped` in `LANE_HOLDS`, Fix's `_moved_on` reaches a lead split to a
        tripped entry of its own. It names the step that ends the trip, not a Retry the lane refuses."""
        from sd_db import build_lane

        run, bundle, _split, _ready = self.tripped_bundle()
        lead = self.items[0]
        self.store({"id": "e8", "item": lead, "closes": [lead], "status": "tripped", "breaker": self.BREAKER},
                   "split/10")
        said = build_lane._moved_on(self.db, {"build": build.run(self.db, run["id"])["build"], "branch": bundle})
        self.assertIn("is tripped and holds its work; release or cancel it in the lane", said)

    def test_a_tripped_entry_holds_a_teammate_run_off_its_item(self):
        """Lead review advisory, round 7 of pack sd:13602: `teammate.lane_holding` read `LANE_LIVE` only, so a
        teammate run could start on an item a tripped entry still delivers once released."""
        from sd_db import teammate

        _run, _bundle, split, ready = self.tripped_bundle()
        for item in (split, ready):
            said = teammate.lane_holding(self.db, item)
            self.assertIn("tripped", said or "")
            self.assertIn("sd-ship lane release", said or "")

    def test_a_breaker_held_entry_ends_the_run_naming_the_hold(self):
        """Lane review of pack sd:13602: the breaker adds a build's 6th entry tripped, and the watch
        ended an enqueued run only on a merge or a `LANE_ENDED` status, so the run sat at `enqueued` for
        good. A breaker hold ends it `lane_failed`, released, its detail naming the hold; an operator's hold,
        with no breaker, still waits, as any pending entry does."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "pending", "held": True}
        self.tick()
        self.assertEqual((build.run(self.db, run["id"])["step"], build.run(self.db, run["id"])["outcome"]),
                         ("enqueued", None), "an operator's hold waits")
        reason = "held by the lane circuit breaker at round 6 (from round 6): split the item"
        self.entries[self.items[0]] = {"id": "e1", "status": "tripped", "breaker": {"round": 6, "held": reason}}
        self.tick()
        row = build.run(self.db, run["id"])
        self.assertEqual((row["outcome"], row["released_at"] is not None), ("lane_failed", True))
        self.assertIn(reason, row["detail"])
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.statuses(), ["in_progress"], "no rebuild: the lead splits or releases")

    def tripped_run(self, count=1, skip_lead=False):
        """An auto-pickup run its entry's breaker trip ended `lane_failed`, released (pack sd:13602)."""
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        run = self.enqueued(count, skip_lead, who=build.PICKUP)
        self.entries[self.items[-1]] = {"id": "e1", "status": "tripped", "breaker": self.BREAKER}
        self.tick()
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
        return run

    def test_a_released_trip_that_merges_reaches_the_health_check(self):
        """sd:14558: a breaker hold ended the run `lane_failed`, released; the lead's `sd-ship lane release`
        let the entry merge, and no tick read a released run, so the merge got no refresh or health check.
        The release puts the run back at `enqueued`, and the merge then moves it to `checking`."""
        run = self.tripped_run()
        entry = {**self.stored("e1"), "status": "pending", "released_trip": self.BREAKER}
        entry.pop("breaker")
        self.store(entry, entry["branch"])
        self.assertEqual(build.reattach(self.db, entry), run["id"])
        self.assertEqual(build.reattach(self.db, entry), None, "a second release reopens nothing")
        self.entries[self.items[0]] = {"id": "e1", "status": "merged"}
        self.tick()
        row = build.run(self.db, run["id"])
        self.assertEqual((row["step"], row["outcome"], row["released_at"]), ("checking", None, None))
        self.assertIn(run["id"], self.spawned)

    def test_a_release_reopens_a_run_whose_lead_item_was_skipped(self):
        """Review of sd:14558: `reattach` asked the lead build to be `done`, but a lead item the enqueue skipped
        leaves the lead build `cancelled` while its bundle's other member rides the entry. Any delivered
        member is enough."""
        run = self.tripped_run(2, skip_lead=True)
        self.assertEqual(build.run(self.db, run["id"])["members"][0]["status"], "cancelled")
        self.assertEqual(build.reattach(self.db, self.stored("e1")), run["id"])

    def test_a_release_reopens_only_the_run_its_trip_ended(self):
        """sd:14558: another entry, another branch, or a newer run of the lead reopens nothing."""
        run = self.tripped_run()
        entry = self.stored("e1")
        for name, other in (("entry", {**entry, "id": "e2"}), ("branch", {**entry, "branch": "build/sd-other"}),
                            ("no id", {**entry, "id": None}), ("no branch", {"id": "e1"})):
            with self.subTest(name):
                self.assertIsNone(build.reattach(self.db, other))
        row = dict(self.db.execute("SELECT * FROM runner_run WHERE id = ?", (run["id"],)).fetchone())
        newer = {**row, "id": "newer", "run": row["run"] + 1, "step": "claimed", "outcome": "cancelled"}
        with self.db:
            self.db.execute(f"INSERT INTO runner_run ({', '.join(newer)}) VALUES ({', '.join('?' * len(newer))})",
                            tuple(newer.values()))
        self.assertIsNone(build.reattach(self.db, entry), "a newer run of the lead holds the bundle")

    def test_a_release_before_the_tick_reads_the_trip_leaves_the_run_open(self):
        """sd:14558: the tick read the entry tripped from `sd-ship lane list`, then the lead's release landed
        before the tick's write. The write reads the stored entry again and ends nothing, so the run waits on
        the lane as any; a release that reopened nothing would otherwise leave the merge unchecked."""
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        run = self.enqueued(who=build.PICKUP)
        tripped = {"id": "e1", "status": "tripped", "breaker": self.BREAKER}

        def lane(row, items):
            self.store(tripped, row["branch"])
            self.store({"id": "e1", "status": "pending", "released_trip": self.BREAKER}, row["branch"])
            return tripped
        build_run.watch(self.db, lane=lane)
        row = build.run(self.db, run["id"])
        self.assertEqual((row["step"], row["outcome"], row["released_at"]), ("enqueued", None, None))

    def test_a_cancelled_entry_frees_the_branch_at_the_next_tick(self):
        """sd:11628: the branch edit said "reconcile it", which refuses an enqueued run with no PR receipt. It
        names the lane entry that holds the run; once that is cancelled, the next tick frees the branch."""
        run = self.enqueued()
        with self.assertRaisesRegex(workflow.WorkflowError, rf"build run {run['id']} waits on its lane entry; "
                                    rf"`sd-ship lane cancel {self.items[0]}`"):
            workflow.edit_item(self.db, self.items[0], {"branch": "build/sd-split"}, who="operator")
        self.entries[self.items[0]] = {"id": "e1", "status": "cancelled", "reason": "cancelled by the operator"}
        self.tick()
        workflow.edit_item(self.db, self.items[0], {"branch": "build/sd-split"}, who="operator")
        self.assertEqual(item_state(self.db, self.items[0])["item"]["branch"], "build/sd-split")

    def test_a_press_settles_its_items_ended_run_without_a_dispatch_tick(self):
        """sd:13404: a run at `enqueued` whose lane entry failed held its items until the next tick's watch, so
        `sd builds build` refused them. The press settles the runs that hold what it names first, as the tick
        would, and Fix queues at once; a run that holds none of its items stays for the tick."""
        other = self.enqueued()
        others = self.items
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.entries[others[0]] = {"id": "e0", "status": "failed", "reason": "gate red"}
        writes.transition(self.db, self.items[0], "ready", who="operator")  # as sd:13237 stood at its press
        with self.assertRaisesRegex(build.BuildRefused, "releases once its process groups read gone"):
            build.queue_again(self.db, self.items, who="operator")
        moved, queued = build_run.settle_pressed(self.db, self.items, lane=self.lane,
                                                 press=lambda: build.queue_again(self.db, self.items, who="operator"))
        self.assertEqual(moved, [{"run": run["id"], "outcome": "lane_failed"}])
        self.assertIsNone(build.run(self.db, other["id"])["outcome"], "a run no pressed item names waits")
        self.assertEqual([(entry["item"], entry["status"]) for entry in queued], [(self.items[0], "queued")])

    def test_a_press_that_refuses_leaves_its_items_run_unsettled(self):
        """sd:14567: the press settled its items' ended run, a lane failure that queues a rebuild, and only
        then did `queue_again` check the branch, so a refused press still moved the run. The settle and the
        press are one transaction now; the lane is read before it, as no write lock may wait on a process."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        writes.transition(self.db, self.items[0], "ready", who="operator")
        locked: list[bool] = []

        def lane(row, items):
            locked.append(self.db.in_transaction)
            return self.lane(row, items)
        with self.assertRaises(build.BuildRefused):
            build_run.settle_pressed(self.db, self.items, lane=lane, press=lambda: build.queue_again(
                self.db, self.items, who="operator", expected_branch="build/sd-elsewhere"))
        self.assertEqual((build.run(self.db, run["id"])["outcome"], locked), (None, [False]))

    def test_a_press_leaves_an_ended_run_whose_supervisor_still_lives(self):
        """sd:13404: a run whose group still lives keeps its items; the press refuses as before."""
        run = self.enqueued()
        build.register(self.db, run["id"], pid=os.getpid(), pgid=os.getpgrp(),
                       start=build.Probe.started(os.getpid()))
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        writes.transition(self.db, self.items[0], "ready", who="operator")
        with self.assertRaisesRegex(build.BuildRefused, "releases once its process groups read gone"):
            build_run.settle_pressed(self.db, self.items, lane=self.lane,
                                     press=lambda: build.queue_again(self.db, self.items, who="operator"))

    def test_build_again_on_a_failed_lane_entry_is_fix(self):
        """pack sd:8791: `sd builds build N` on a lane_failed run is the panel's Fix: the entry handed back,
        the bundle queued again under its lead with the lane's reason as the finding. It refused before."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        queued = build.queue_again(self.db, self.items, who="operator")
        self.assertEqual([(entry["id"], entry["item"], entry["status"]) for entry in queued],
                         [(run["build"], self.items[0], "queued")])
        self.assertEqual(self.statuses(), ["ready"])
        handed = self.stored("e1")
        self.assertEqual((handed["status"], handed["handed_back"]["by"]), ("cancelled", "operator"))
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", self.items)]
        self.assertTrue(any(body.startswith(build.FINDING) and "gate red" in body for body in notes), notes)

    def test_build_again_with_a_finding_on_a_failed_lane_entry_sends_it(self):
        """pack sd:8792: `--finding` on a Fix is the note the builder reads, in place of the lane's reason."""
        self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        build.queue_again(self.db, self.items, who="operator", finding="pin the fixture clock")
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", self.items)]
        self.assertIn(build.FINDING + "pin the fixture clock", notes)

    def test_fix_bound_to_another_branch_is_refused(self):
        """sd:10897: a Fix bound to a branch read before another writer moved the bundle refuses, writing nothing."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        with self.assertRaisesRegex(build.BuildRefused, "not the expected branch build/sd-0"):
            build.queue_again(self.db, self.items, who="operator", finding="x", expected_branch="build/sd-0")
        self.assertFalse(self.stored("e1").get("handed_back"))
        build.queue_again(self.db, self.items, who="operator", finding="x", expected_branch=run["branch"])
        self.assertTrue(self.stored("e1").get("handed_back"))

    def rebuilt_after_lane_failure(self, count, *, lost=False, trimmed=False, closes=False, extra=False,
                                   outsider=None, left_out=False, reverted=None, rebundled=False,
                                   other_failed=False, claimed=False, newer=False, imported=False,
                                   retried=False, jammed=False, made=False, branchless=False):
        """sd:10379: a bundle of two fails in the lane; the operator moves its first `count` items back to ready and
        builds them again, a fresh press. Answers the failed branch's head and the new run's started worktree."""
        run = self.enqueued(2)
        support.git(self.repo, "checkout", "-q", "-b", run["branch"])
        (self.repo / "work.txt").write_text("the bundle's work\n", encoding="utf-8")
        support.git(self.repo, "add", "work.txt")
        trailers = "".join(f"\nCloses: sd:{item}" for item in self.items) if closes else ""
        if outsider is not None:  # a trailer for an item outside the bundle, kept open by the failed entry
            trailers += f"\nCloses: sd:{outsider}"
        support.git(self.repo, "commit", "-qm", f"feat: the bundle's work\n{trailers}")
        if reverted is not None:  # a commit that closes an item outside the bundle, reverted on the failed branch
            (self.repo / "other.txt").write_text("another item's work\n", encoding="utf-8")
            support.git(self.repo, "add", "other.txt")
            support.git(self.repo, "commit", "-qm", f"feat: another item's work\n\nCloses: sd:{reverted}")
            support.git(self.repo, "revert", "--no-edit", "HEAD")
        head = support.git(self.repo, "rev-parse", "HEAD")
        support.git(self.repo, "checkout", "-q", "main")
        self.failed_branch = run["branch"]
        if lost:  # the failed branch is gone and its entry names a commit this checkout lacks
            support.git(self.repo, "branch", "-D", run["branch"])
            head = "0" * 40
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red", "expected_head": head,
                                       **({"imported_from": "queue.json"} if imported else {})}
        self.tick()
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
        if branchless:  # the lane kept the imported entry with no branch: its worktree was gone (sd:10960)
            with self.db:
                self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                                ("lane:v1:example/repo:e1", build.clock(),
                                 json.dumps({k: v for k, v in self.stored("e1").items() if k != "branch"})))
        if trimmed:  # the operator drops the failed branch's commit after the failure; the entry still names it
            support.git(self.repo, "branch", "-f", run["branch"], f"{head}~1")
            head = support.git(self.repo, "rev-parse", run["branch"])
        rebuild = self.items[:count]
        self.db.execute(f"UPDATE item SET status = 'ready' WHERE id IN ({', '.join('?' for _ in rebuild)})",
                        rebuild)
        queued = build.queue_again(self.db, rebuild, who="operator")
        self.assertNotIn(run["build"], [entry["id"] for entry in queued], "a fresh press, not Fix")
        if rebundled:  # that press is cancelled before a claim and pressed again: a bundle that never ran
            self.db.execute(f"UPDATE build SET status = 'cancelled' WHERE id IN "
                            f"({', '.join('?' for _ in queued)})", [entry["id"] for entry in queued])
            build.queue(self.db, rebuild, who="operator")
        if claimed:  # that press is claimed and cancelled before its builder ran: a run that built nothing
            first = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
            assert first is not None
            self.assertEqual(build.run(self.db, first["id"])["step"], "claimed")
            self.assertIsNotNone(build.end(self.db, first["id"], "cancelled", "fixture: cancelled at its claim"))
            with self.db:  # as the reap releases it once its groups read gone
                stamp = build.clock()
                self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", (stamp, first["id"]))
                self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (stamp, first["id"]))
                for item in rebuild:
                    build.unpark(self.db, item)
            build.queue(self.db, rebuild, who="operator")
        if newer:  # the lead was built since in a bundle of its own, which ran its builder and ended blocked
            with self.db:
                ran = self.db.execute("INSERT INTO build (item, role, status, lane, scope, run_count) "
                                      "VALUES (?, 'author', 'blocked', 'parallel', ?, 1)",
                                      (self.items[0], build.SCOPE)).lastrowid
                self.db.execute(
                    "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                    "step, outcome, released_at, created_at, updated_at) VALUES ('newer', ?, 1, ?, "
                    "'build/sd-newer', 'fixture', '', '', 'building', 'blocked', '2999-01-01T00:00:00Z', "
                    "'2999-01-01T00:00:00Z', '2999-01-01T00:00:00Z')", (ran, str(self.repo)))
        if extra:  # an unrelated item, never built, queued beside them: the claim bundles it in
            fresh = create_item(self.db, kind="task", title="Unrelated", repo=str(self.repo), status="ready")
            if other_failed:  # its own bundle, with an item left out here, failed in the lane before
                gone = create_item(self.db, kind="task", title="Left behind", repo=str(self.repo), status="ready")
                build.queue(self.db, [fresh, gone], who="operator")
                lead = self.db.execute("SELECT id FROM build WHERE item = ?", (fresh,)).fetchone()[0]
                self.db.execute("UPDATE build SET status = 'done', parent = ? WHERE item = ?", (lead, gone))
                self.db.execute("UPDATE build SET status = 'done' WHERE id = ?", (lead,))
                self.db.execute(
                    "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                    "outcome, released_at, created_at, updated_at) VALUES ('other', ?, 1, ?, 'build/sd-other', "
                    "'fixture', '', '', 'lane_failed', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', "
                    "'2026-01-01T00:00:00Z')", (lead, str(self.repo)))
                self.assertEqual(len(build.run(self.db, "other")["members"]), 2)
            build.queue(self.db, [fresh], who="operator")
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        self.bundle = again
        self.assertNotEqual(self.bundle["branch"], run["branch"])
        if left_out:  # a member cancelled out of the new bundle before its worktree: not selected
            self.db.execute("UPDATE build SET status = 'cancelled', result = ? WHERE parent = ? AND item = ?",
                            (f"{build.ALONE}operator: left out", self.bundle["build"], self.items[1]))
        if retried:  # a lane Retry of the failed entry since, on the same branch, which failed too
            self.store({"id": "e2", "item": self.items[0], "status": "failed", "reason": "gate red again",
                        "expected_head": head}, self.failed_branch)
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        if jammed:  # a file where the worktree goes: `git worktree add` fails
            Path(self.bundle["work_path"]).parent.mkdir(parents=True, exist_ok=True)
            Path(self.bundle["work_path"]).write_text("in the way\n", encoding="utf-8")
            self.assertEqual(supervisor.worktree().get("outcome"), "blocked")
            return head, supervisor
        if made:  # an earlier try of this start made the worktree, then stopped before anything else
            support.git(self.repo, "worktree", "add", "-q", "-b", self.bundle["branch"], self.bundle["work_path"],
                        support.git(self.repo, "rev-parse", self.failed_branch))
        self.assertEqual(supervisor.worktree(), "building")
        return head, supervisor

    def test_a_fresh_build_after_a_lane_failure_starts_from_the_failed_head(self):
        """sd:10379: it started from origin/main and dropped the bundle's commits; it starts from the branch tip."""
        head, supervisor = self.rebuilt_after_lane_failure(2)
        work = Path(self.bundle["work_path"])
        self.assertEqual(support.git(work, "rev-parse", "HEAD"), head)
        self.assertIn("whose lane entry failed", supervisor.brief()["findings"])
        self.assertIn("gate red", supervisor.brief()["findings"])

    def test_a_failed_gh_listing_warns_and_the_builder_of_a_failed_branchs_rebuild_still_starts(self):
        """sd:15024: the failed branch's origin copy sits under the rebuild's head, so its brief asked GitHub for
        a stack and an outage ended the run before its builder. The review still refuses a guessed base."""
        self.rebuilt_after_lane_failure(2, closes=True)
        support.git(self.repo, "push", "-q", "origin", self.failed_branch)
        self.tools = dataclasses.replace(self.tools, gh=[sys.executable, "-c", "import sys; sys.exit('gh: HTTP 502')"])
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(len(self.calls("claude")), 1, ended)
        self.assertEqual((ended["outcome"], self.calls("sd-review")), (None, []), ended)
        self.assertIn("HTTP 502", ended["why"])
        [warned] = [body for body in self.notes(self.items[0]) if "pull requests were not listed" in body]
        self.assertIn("HTTP 502", warned)

    def test_a_fresh_build_starts_from_the_failed_branch_as_the_operator_left_it(self):
        """Review of build/sd-1808: it preferred the entry's head, so a commit the operator removed from the failed
        branch came back. It starts from the branch's tip now."""
        head, _ = self.rebuilt_after_lane_failure(2, trimmed=True)
        self.assertEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"), head)

    def test_a_fresh_build_at_the_failed_head_enters_the_lane_again(self):
        """Review of build/sd-1808: the rebuilt branch starts at the failed head, so the old failed entry matched
        its head, and the run took it as its own enqueue: it ended lane_failed again, never in the lane. Only an
        entry of this run's branch is its own."""
        head, supervisor = self.rebuilt_after_lane_failure(2, closes=True)
        self.write_pr()
        old = {"id": "e1", "item": self.items[0], "status": "failed", "enqueue_seq": 1,
               "branch": self.failed_branch, "expected_head": head}
        (self.plans / "lane.json").write_text(json.dumps([old]))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        entries = json.loads((self.plans / "lane.json").read_text())
        self.assertEqual([(row["status"], row["expected_head"]) for row in entries],
                         [("failed", head), ("pending", head)])

    def test_an_unchanged_rebuild_of_an_imported_failed_entry_enters_the_lane(self):
        """Lead review of build/sd-1808: an earlier version's entry failed head H on a flaky gate; the rebuild
        started at H and changed nothing. The lane's guard (`sd_lane.refuse_ran`) refused H as already run, and
        the recovery reads only this run's branch, so the run blocked. The rebuild that starts at the failed head
        hands that entry back, as Fix does, and the same head enters the lane again."""
        head, _ = self.rebuilt_after_lane_failure(2, closes=True, imported=True)
        self.write_pr()
        old = {"id": "e1", "item": self.items[0], "status": "failed", "enqueue_seq": 1,
               "branch": self.failed_branch, "expected_head": head, "imported_from": "queue.json"}
        (self.plans / "lane.json").write_text(json.dumps([old]))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        self.assertEqual(self.stored("e1")["status"], "cancelled")
        self.assertTrue(self.stored("e1")["handed_back"])
        # A second try of the same start (a crash before its worktree) finds it handed back and writes nothing.
        before = self.stored("e1")
        failed = build.lane_failed_start(self.db, self.bundle["build"])
        assert failed is not None
        self.assertIn("cancelled", build.take_over(self.db, failed, self.bundle["id"]))
        self.assertEqual(self.stored("e1"), before)

    def test_a_rebuild_never_adopts_a_branchless_imported_failed_entry(self):
        """sd:10960: an imported failed entry names head H and no branch (its worktree was gone). The rebuild
        starts at H, `take_over` finds no entry on the failed branch, and the lookup took the branchless entry
        as the rebuild's own: marked enqueued with nothing submitted, then failed from the stale entry. A
        branchless entry is never a rebuild's own: the run submits its head, and the lane's refusal of a head
        an import ended blocks it by name, with the Retry that recovers it."""
        head, supervisor = self.rebuilt_after_lane_failure(2, closes=True, imported=True, branchless=True)
        self.assertEqual(self.stored("e1")["status"], "failed", "take_over found no entry on the failed branch")
        self.write_pr()
        old = {"id": "e1", "item": self.items[0], "status": "failed", "enqueue_seq": 1,
               "expected_head": head, "imported_from": "queue.json"}
        (self.plans / "lane.json").write_text(json.dumps([old]))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("already ran in this lane", ended["blocked"])
        self.assertNotEqual(build.run(self.db, self.bundle["id"])["step"], "enqueued")

    def test_a_rebuild_hands_back_only_the_entry_its_failed_run_recorded(self):
        """Lead review of build/sd-1808: a lane Retry of the failed entry e1 queued e2 on the same branch, which
        failed too, and the rebuild handed back e2, an attempt its failed run never read. Only the recorded
        entry is handed back; another newest entry is left as it is."""
        self.rebuilt_after_lane_failure(2, retried=True)
        self.assertEqual(self.stored("e2")["status"], "failed")
        self.assertNotIn("handed_back", self.stored("e2"))
        self.assertNotIn("handed_back", self.stored("e1"))

    def test_a_failed_worktree_add_hands_nothing_back(self):
        """Lead review of build/sd-1808: the hand-back ran before `git worktree add`; the add failed, and the
        failed entry was cancelled with no checkout to replace it, so Retry of it was refused. It runs after."""
        self.rebuilt_after_lane_failure(2, jammed=True)
        self.assertEqual(self.stored("e1")["status"], "failed")
        self.assertNotIn("handed_back", self.stored("e1"))

    def test_a_resumed_start_with_its_worktree_made_hands_the_entry_back(self):
        """Lead review of build/sd-1808: a try that made the worktree and stopped before the hand-back left the
        entry failed; the next try finds the worktree and hands it back then."""
        self.rebuilt_after_lane_failure(2, made=True)
        self.assertEqual(self.stored("e1")["status"], "cancelled")
        self.assertTrue(self.stored("e1")["handed_back"])

    def test_a_changed_rebuild_of_an_imported_failed_entry_enters_the_lane(self):
        """Class pass of the lead review of build/sd-1808: a rebuild that moved the head past the imported
        entry's enters the lane as a new head, the old entry handed back."""
        head, _ = self.rebuilt_after_lane_failure(2, closes=True, imported=True)
        work = Path(self.bundle["work_path"])
        (work / "fix.txt").write_text("the gate's fix\n", encoding="utf-8")
        support.git(work, "add", "fix.txt")
        support.git(work, "-c", "commit.gpgsign=false", "commit", "-qm", "fix: the gate's fix")
        self.write_pr()
        old = {"id": "e1", "item": self.items[0], "status": "failed", "enqueue_seq": 1,
               "branch": self.failed_branch, "expected_head": head, "imported_from": "queue.json"}
        (self.plans / "lane.json").write_text(json.dumps([old]))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        ended = self.supervisor().run()
        self.assertEqual(ended.get("step"), "enqueued", ended)
        entries = json.loads((self.plans / "lane.json").read_text())
        self.assertEqual(entries[-1]["expected_head"], support.git(work, "rev-parse", "HEAD"))
        self.assertNotEqual(entries[-1]["expected_head"], head)

    def test_a_refused_rebuild_enqueue_never_adopts_the_failed_branchs_entry(self):
        """Review of build/sd-1808: the enqueue refused, and its recovery took the newest entry at this head as the
        run's own, the failed branch's included. Only an entry of this run's branch is its own: the run blocks."""
        head, _ = self.rebuilt_after_lane_failure(2, closes=True)
        self.write_pr()
        old = {"id": "e1", "item": self.items[0], "status": "pending", "enqueue_seq": 1,
               "branch": self.failed_branch, "expected_head": head}
        (self.plans / "lane.json").write_text(json.dumps([old]))
        build.write(self.db, self.bundle["id"], step="enqueuing")
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "blocked", ended)
        self.assertIn("already queued in this lane", ended["blocked"])

    def test_a_rebuilt_failed_bundle_with_an_unrelated_item_beside_it_starts_from_the_failed_head(self):
        """Lane review of build/sd-1808: an item never built, bundled in with the whole failed bundle, sent the
        branch to main and dropped the bundle's commits. Its commits cite only items this bundle holds."""
        head, supervisor = self.rebuilt_after_lane_failure(2, extra=True)
        self.assertEqual(len(build.run(self.db, self.bundle["id"])["members"]), 3, "the unrelated item rides along")
        self.assertEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"), head)
        self.assertIn("whose lane entry failed", supervisor.brief()["findings"])

    def test_a_rebuild_bundled_afresh_twice_starts_from_the_failed_head(self):
        """Lane review of build/sd-1808: a press cancelled before its claim left each item a newer build that
        never ran, so the read found no lane-failed build and the branch started from main. The newest build
        that ran is the one that counts."""
        head, _ = self.rebuilt_after_lane_failure(2, rebundled=True)
        self.assertEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"), head)

    def test_a_rebuild_claimed_and_cancelled_before_its_builder_keeps_the_failed_head(self):
        """Lane review of build/sd-1808: a fresh bundle of a whole failed bundle, claimed and cancelled before its
        builder ran, left each item a newer run that built nothing, and the next fresh bundle started from main
        without the failed bundle's commits. A run that never reached its builder hides no failed bundle."""
        head, _ = self.rebuilt_after_lane_failure(2, claimed=True)
        self.assertEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"), head)
        self.assertEqual(build.outside_rebuild(self.db, self.bundle["build"], [99999]), [99999],
                         "the delivery keeps a citation outside the bundle open as well")

    def test_a_failed_bundle_whose_item_was_built_since_starts_from_main(self):
        """Lane review of build/sd-1808: the lead was built again after its bundle failed in the lane; the other
        member's last build named the failed bundle, so the fresh bundle started there, from the lead's older
        commits. A failed bundle sets the start only when it is the last build of every item it built."""
        head, _ = self.rebuilt_after_lane_failure(2, newer=True)
        self.assertEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"),
                         support.git(self.repo, "rev-parse", "main"))
        self.assertNotEqual(head, support.git(self.repo, "rev-parse", "main"))

    def test_a_rebuild_beside_an_item_of_another_failed_bundle_starts_from_the_whole_one(self):
        """Lane review of build/sd-1808: an item whose own earlier bundle failed in the lane, bundled in with a
        whole failed bundle, named two runs, and the branch started from main. The whole one wins."""
        head, _ = self.rebuilt_after_lane_failure(2, extra=True, other_failed=True)
        self.assertEqual(len(build.run(self.db, self.bundle["id"])["members"]), 3)
        self.assertEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"), head)

    def test_a_failed_branch_that_closes_an_item_outside_the_bundle_starts_from_main(self):
        """Review of build/sd-1808: the failed branch's commit closes an open item this bundle does not hold, one the
        failed entry kept open; its merge would close it unselected. It starts from main and says why."""
        kept = create_item(self.db, kind="task", title="Kept open", repo=str(self.repo), status="ready")
        head, supervisor = self.rebuilt_after_lane_failure(2, closes=True, outsider=kept)
        self.assertNotEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"), head)
        self.assertEqual(supervisor.brief()["findings"].count("whose lane entry failed"), 0)
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]
        self.assertTrue(any(f"sd:{kept}" in body for body in notes), notes)

    def test_a_member_that_leaves_mid_run_turns_no_delivery_check_off(self):
        """Class pass of build/sd-1808: the delivery's read of the rebuild is history alone, so a member cancelled
        out since the start (`lane_failed_start` then answers None) still leaves the outside citation open."""
        self.test_a_citation_revived_after_the_start_stays_open_at_delivery(leaves=True)

    def test_a_citation_revived_after_the_start_stays_open_at_delivery(self, leaves=False):
        """Class pass of build/sd-1808: the start read the failed branch's citations once. One a revert hid there
        came back when the rebuild reverted the revert, and the merge would close an item no one selected. The
        delivery reads them again and keeps each outside the bundle open with a `Refs:` line."""
        kept = create_item(self.db, kind="task", title="Kept open", repo=str(self.repo), status="ready")
        head, _ = self.rebuilt_after_lane_failure(2, closes=True, reverted=kept)
        work = Path(self.bundle["work_path"])
        self.assertEqual(support.git(work, "rev-parse", "HEAD"), head, "the hidden citation passes the start")
        support.git(work, "revert", "--no-edit", "HEAD")
        if leaves:
            self.db.execute("UPDATE build SET status = 'cancelled', result = ? WHERE parent = ? AND item = ?",
                            (f"{build.ALONE}operator: left out", self.bundle["build"], self.items[1]))
            self.assertIsNone(build.lane_failed_start(self.db, self.bundle["build"]))
        self.write_pr()
        build.write(self.db, self.bundle["id"], step="enqueuing")
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        logs = build_run.log_dir(self.logs, self.bundle["repo"])
        body = (logs / f"sd-{self.bundle['build']}.body.md").read_text(encoding="utf-8")
        self.assertIn(f"Refs: sd:{kept}", body.splitlines())
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]
        self.assertTrue(any(f"sd:{kept}" in note and "outside" in note for note in notes), notes)

    def test_a_fenced_refs_line_keeps_no_outside_citation_open(self):
        """Ruling on sd:10379: a `Refs:` line inside a code fence names nothing (`sd_ship_body.referenced_ids`),
        so the delivery still adds a live one for a citation outside the bundle."""
        kept = create_item(self.db, kind="task", title="Kept open", repo=str(self.repo), status="ready")
        self.rebuilt_after_lane_failure(2, closes=True, reverted=kept)
        support.git(Path(self.bundle["work_path"]), "revert", "--no-edit", "HEAD")
        self.write_pr(body=f"## Summary\n\nx\n\n## Test plan\n\n```\nRefs: sd:{kept}\n```\n")
        build.write(self.db, self.bundle["id"], step="enqueuing")
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        logs = build_run.log_dir(self.logs, self.bundle["repo"])
        body = (logs / f"sd-{self.bundle['build']}.body.md").read_text(encoding="utf-8")
        self.assertTrue(body.endswith(f"```\n\nRefs: sd:{kept}\n"), body)

    def test_the_refs_lines_a_delivery_adds_pass_the_lane_line_check(self):
        """Review of build/sd-1808: one `Refs:` line for many items ran past the lane's 72 characters, and
        enqueue refused the body. Each added line keeps to the limit, and together they name every item."""
        ship = build_run._ship_body()
        items = list(range(10001, 10013))
        body = build_run.with_refs("## Summary\n\nx\n", items)
        assert body is not None
        self.assertEqual(ship.long_lines(body), [])
        self.assertEqual(ship.referenced_ids(body), set(items))
        self.assertEqual(build_run.with_refs(body, items), body, "a second pass adds nothing")

    def test_a_body_left_in_an_open_fence_gets_no_dead_refs_line(self):
        """Review of build/sd-1808: a line added after an unclosed fence names nothing, so the merge would close
        the item. The helper answers None; the delivery blocks rather than enqueue."""
        self.assertIsNone(build_run.with_refs("## Summary\n\n```\nx\n", [10001]))

    def test_a_member_cancelled_out_of_the_new_bundle_sends_it_to_main(self):
        """Review of build/sd-1808: the bundle read counted a member cancelled out of it (`ALONE`) as selected."""
        head, _ = self.rebuilt_after_lane_failure(2, left_out=True)
        self.assertNotEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"), head)

    def test_a_fresh_build_of_part_of_a_lane_failed_bundle_starts_from_main(self):
        """sd:10379: the failed branch's commits cite an item this bundle leaves out, so it starts from main."""
        head, supervisor = self.rebuilt_after_lane_failure(1)
        work = Path(self.bundle["work_path"])
        self.assertNotEqual(support.git(work, "rev-parse", "HEAD"), head)
        self.assertEqual(supervisor.brief()["findings"].count("whose lane entry failed"), 0)

    def test_a_failed_branch_that_does_not_read_starts_from_main_and_says_so(self):
        """sd:10379: a fallback to main is no silent loss of the bundle's commits: a note on the lead says why."""
        self.rebuilt_after_lane_failure(2, lost=True)
        self.assertEqual(support.git(Path(self.bundle["work_path"]), "rev-parse", "HEAD"),
                         support.git(self.repo, "rev-parse", "main"))
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]
        self.assertTrue(any("did not read here" in body for body in notes), notes)

    def reopened_dependency(self):
        """The bundle's lead waits on an item reopened since its build: the dependency is open again."""
        first = create_item(self.db, kind="task", title="Prerequisite", repo=str(self.repo), status="ready")
        with self.db:
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (json.dumps({"blocked_by": [first]}),
                                                                        self.items[0]))
        return first

    def test_fix_on_a_failed_lane_entry_refuses_while_a_dependency_is_open(self):
        """Review of build/sd-1306: Fix handed back the lane entry and queued the bundle past the check Retry
        runs; dispatch then blocked and parked it. It refuses first and writes nothing."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        first = self.reopened_dependency()
        with self.assertRaisesRegex(build.BuildRefused, f"item {self.items[0]} waits on sd:{first}"):
            build.lane_fix_check(self.db, run["id"])
        with self.assertRaisesRegex(build.BuildRefused, f"waits on sd:{first}"):
            build.queue_again(self.db, self.items, who="operator")
        self.assertNotIn("handed_back", self.stored("e1"))
        self.assertEqual(self.statuses(), ["in_progress"])

    def lane_failed_bundle(self, waiter, on):
        """A two-item bundle whose lane entry failed; then item `waiter` waits on item `on`, both its members."""
        run = self.enqueued(2)
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        with self.db:
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                            (json.dumps({"blocked_by": [self.items[on]]}), self.items[waiter]))
        return run

    def queued_builds(self, item):
        return self.db.execute("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'queued'",
                               (item,)).fetchone()[0]

    def lead_waits_on_its_member(self, pressed):
        """Review of build/sd-1306: the lead waits on its member. Fix refused the bundle until the member was
        done, and a Build of the member refused the same way. The member leaves and builds on its own."""
        run = self.lane_failed_bundle(0, 1)
        build.queue_again(self.db, [self.items[one] for one in ([pressed] if type(pressed) is int else pressed)],
                          who="operator")
        self.assertEqual(self.queued_builds(self.items[1]), 1, "the member builds")
        self.assertEqual(self.queued_builds(self.items[0]), 0, "the lead waits")
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
        self.assertEqual(self.statuses(), ["in_progress", "ready"])

    def test_a_build_of_the_member_a_lane_failed_lead_waits_on_builds_it_alone(self):
        self.lead_waits_on_its_member(1)

    def test_a_build_of_a_lane_failed_lead_that_waits_on_its_member_builds_the_member(self):
        self.lead_waits_on_its_member(0)

    def test_a_build_of_a_lane_failed_lead_keeps_a_member_parked_by_hand(self):
        """sd:11402: the Build path's split (`_free`) cancelled a parked member out of the bundle and queued
        nothing. It refuses, names the park, and the member keeps its place."""
        self.lane_failed_bundle(0, 1)
        workflow.edit_item(self.db, self.items[1], {"parked": True}, who="operator",
                           park_reason="hold")
        with self.assertRaisesRegex(build.BuildRefused, f"sd:{self.items[1]} .is parked: Parked by operator"):
            build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'cancelled'",
                                         (self.items[1],)).fetchone()[0], 0)

    def cancelled_builds(self, item):
        return self.db.execute("SELECT COUNT(*) FROM build WHERE item = ? AND status = 'cancelled'",
                               (item,)).fetchone()[0]

    def asked_lead_failed(self, status="failed", asking=(0,), count=2):
        """sd:13711: a bundle of `count` whose lead, and each other item `asking` places, waits on an operator
        question at enqueue, so the run blocks each skipped one (`enqueued`); then its lane entry fails. Answers the
        lead's question note's id."""
        self.items = [create_item(self.db, kind="task", title="Built", repo=str(self.repo), status="ready")
                      for _ in range(count)]
        build.queue(self.db, self.items, who="operator")
        self.tick()
        run = next(row for row in build.open_runs(self.db) if row["step"] != "enqueued")
        asked = [self.ask(self.items[at]) for at in asking][0]
        build.write(self.db, run["id"], step="enqueuing")
        delivered = [item for at, item in enumerate(self.items) if at not in asking]
        self.assertTrue(build.enqueued(self.db, run["id"], delivered))
        self.spawned.clear()
        self.entries[self.items[1]] = {"id": "e1", "item": self.items[1], "status": status, "reason": "gate red"}
        self.tick()
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
        self.assertEqual(self.statuses(), ["blocked" if at in asking else "in_progress" for at in range(count)])
        return asked

    def ask(self, item):
        return add_note(self.db, item, "question", "Which option?\nOption: Yes (Recommended)\nOption: No")

    def test_fix_of_a_member_whose_lead_waits_on_a_question_names_it(self):
        """sd:13711: Fix needs the lead in_progress, so a press on a member fell through to a fresh Build and
        refused with the misleading in_progress error. It refuses with the real reason, the lead and its
        question named, and queues nothing; the entry stays the lane's."""
        asked = self.asked_lead_failed()
        with self.assertRaisesRegex(build.BuildRefused,
                                    rf"its lead sd:{self.items[0]} waits on question note #{asked}; answer it, "
                                    rf"then Build sd:{self.items[0]} \(Retry\)"):
            build.queue_again(self.db, [self.items[1]], who="operator")
        # A finding would set the member ready and build it fresh past the question: refused the same way.
        with self.assertRaisesRegex(build.BuildRefused, rf"waits on question note #{asked}"):
            build.queue_again(self.db, [self.items[1]], who="operator", finding="pin the clock")
        # Tasks' Build (`queue`) names the same reason, and Fix's check, which the Queue's Fix reads.
        with self.assertRaisesRegex(build.BuildRefused, rf"waits on question note #{asked}"):
            build.queue(self.db, [self.items[1]], who="operator")
        run = build.run(self.db, self.latest()["id"])
        with self.assertRaisesRegex(build.BuildRefused, rf"its lead sd:{self.items[0]} waits on question"):
            build.lane_fix_check(self.db, run["id"])
        self.assertEqual((self.queued_builds(self.items[0]), self.queued_builds(self.items[1])), (0, 0))
        self.assertNotIn("handed_back", self.stored("e1"))
        self.assertEqual(self.statuses(), ["blocked", "in_progress"])

    def test_a_member_moved_back_to_ready_builds_fresh_past_its_leads_question(self):
        """Review of build/sd-3798: the question refusal read the lead alone, so a member the operator moved back
        to ready, which the bundle no longer holds, refused its own fresh Build. Every press of it builds it."""
        presses = {"build": lambda item: build.queue_again(self.db, [item], who="operator"),
                   "finding": lambda item: build.queue_again(self.db, [item], who="operator", finding="pin it"),
                   "tasks": lambda item: build.queue(self.db, [item], who="operator")}
        for name, press in presses.items():
            with self.subTest(press=name):
                self.setUp()
                self.asked_lead_failed()
                writes.transition(self.db, self.items[1], "ready", who="operator")
                press(self.items[1])
                self.assertEqual((self.queued_builds(self.items[0]), self.queued_builds(self.items[1])), (0, 1))

    def answer(self, asked, item=None):
        add_note(self.db, self.items[0] if item is None else item, "decision", f"Ruling on note #{asked}: Yes")

    def notes(self, item):
        return [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id", (item,))]

    def refused_hint(self, item):
        with self.assertRaises(build.BuildRefused) as refused:
            build.queue_again(self.db, [item], who="operator")
        return str(refused.exception)

    def test_the_step_the_question_refusal_names_brings_the_failed_member_back(self):
        """Lane review of build/sd-3798: the refusal says answer, then Retry of the lead, and that Retry queued the
        blocked lead alone: the member whose lane entry failed stayed done and in_progress, its failure sent to no
        builder. Retry queues it too, however it is pressed, and the next claim runs both on the bundle's branch."""
        presses = {
            "lead": (lambda: build.queue_again(self.db, [self.items[0]], who="operator"), "gate red"),
            "member": (lambda: build.queue_again(self.db, [self.items[1]], who="operator"), "gate red"),
            "both": (lambda: build.queue_again(self.db, self.items, who="operator"), "gate red"),
            "finding": (lambda: build.queue_again(self.db, [self.items[1]], who="operator", finding="pin the clock"),
                        "pin the clock"),
            "panel": (lambda: build.retry(self.db, self.latest()["build"], who="operator")["queued"], "gate red")}
        for name, (press, told) in presses.items():
            for status in ("failed", "skipped", "cancelled"):
                with self.subTest(press=name, entry=status):
                    self.setUp()
                    asked = self.asked_lead_failed(status)
                    self.assertIn(f"answer it, then Build sd:{self.items[0]} (Retry)", self.refused_hint(self.items[1]))
                    self.answer(asked)
                    before = self.latest()
                    queued = press()
                    self.assertEqual(sorted(row["item"] for row in queued), self.items)
                    self.assertEqual([self.queued_builds(item) for item in self.items], [1, 1])
                    self.assertEqual(self.statuses(), ["ready", "ready"])
                    self.assertEqual(self.stored("e1")["handed_back"]["run"], before["id"])
                    self.assertTrue(any(note.startswith(build.FINDING) and told in note
                                        for note in self.notes(self.items[1])), self.notes(self.items[1]))
                    self.tick()
                    again = self.latest()
                    self.assertEqual((again["build"], again["branch"]), (before["build"], before["branch"]))
                    self.assertNotEqual(again["id"], before["id"])
                    self.assertEqual([member["item"] for member in build.run(self.db, again["id"])["members"]],
                                     self.items)
                    self.assertEqual(self.statuses(), ["in_progress", "in_progress"])
                    self.assertIn(told, self.supervisor(again["id"]).brief()["findings"])

    def cancelled_entry_bundle(self, skipped):
        """A three-item bundle whose run skipped lead 1 (`skipped`, built anew while the entry waited) or delivered
        it, and delivered 2 and 3 on one entry led by 2; the entry failed, then was cancelled."""
        self.setUp()
        self.items = [create_item(self.db, kind="task", title="Built", repo=str(self.repo),
                                  status="ready") for _ in range(3)]
        build.queue(self.db, self.items, who="operator")
        self.tick()
        run = next(row for row in build.open_runs(self.db) if row["step"] != "enqueued")
        if skipped:
            self.answer(self.ask(self.items[0]))
        build.write(self.db, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.db, run["id"], self.items[1:] if skipped else None))
        if skipped:
            build.queue_again(self.db, [self.items[0]], who="operator")
        entry = {"id": "e1", "item": self.items[1], "closes": self.items[2:], "reason": "merge conflict"}
        self.entries[self.items[1]] = {**entry, "status": "failed"}
        self.tick()
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
        self.store({**entry, "status": "cancelled"}, run["branch"])

    def test_a_press_after_a_cancelled_entry_builds_every_member_it_carried(self):
        """sd:15144: the run skipped lead 1 and delivered 2 and 3 on one entry; lead 1 built anew while the entry
        waited, the entry failed and was cancelled. A press of 2 rebuilt 2 alone, and 3 stayed in_progress with
        neither a build nor an entry. The press builds every member the entry carried, a delivered lead's too;
        a member parked by hand keeps its park."""
        for skipped, finding, parked in itertools.product((True, False), ("merge origin/main", ""), (False, True)):
            with self.subTest(skipped_lead=skipped, finding=finding, parked=parked):
                self.cancelled_entry_bundle(skipped)
                if parked:
                    workflow.edit_item(self.db, self.items[2], {"parked": True}, who="operator",
                                       park_reason="hold")
                if not finding:  # a plain press takes a ready item: set ready by hand first
                    writes.transition(self.db, self.items[1], "ready", who="operator")
                if parked and not skipped:  # Fix's own check names the park first, as before
                    with self.assertRaisesRegex(build.BuildRefused, f"item {self.items[2]} is parked"):
                        build.queue_again(self.db, [self.items[1]], who="operator", finding=finding)
                    self.assertEqual(self.builds(), [0, 0, 0])
                    continue
                build.queue_again(self.db, [self.items[1]], who="operator", finding=finding)
                self.assertEqual(self.builds()[1:], [1, 0 if parked else 1])
                self.assertEqual(self.builds()[0], 0 if skipped else 1)
                self.assertEqual(self.statuses()[1:], ["ready", "in_progress" if parked else "ready"])
                if finding and not parked:
                    self.assertTrue(any(finding in note for note in self.notes(self.items[2])))

    def test_a_carried_member_that_waits_on_the_pressed_item_stays_out(self):
        """Review of build/sd-4686: member 3 waits on 2, so its own press refuses until 2 is done. Carried with the
        press of 2, it refused the whole press, and 2, its prerequisite, never built. It stays out, as it was,
        with a note that says why, and 2 builds."""
        for finding in ("merge origin/main", ""):
            with self.subTest(finding=finding):
                self.cancelled_entry_bundle(True)
                self.wait_on(2, 1)
                if not finding:
                    writes.transition(self.db, self.items[1], "ready", who="operator")
                build.queue_again(self.db, [self.items[1]], who="operator", finding=finding)
                self.assertEqual(self.builds()[1:], [1, 0])
                self.assertEqual(self.statuses()[1:], ["ready", "in_progress"])
                self.assertTrue(any(f"waits on sd:{self.items[1]}" in note for note in self.notes(self.items[2])),
                                self.notes(self.items[2]))

    def test_a_press_carries_nothing_across_repositories(self):
        """Lane review of build/sd-4686: once the entry was cancelled, an item it carried moved to another repository.
        The old bundle still named it, so the press queued a build no one asked for: of a moved member 3 in its new
        repository, or of 3 in the old one beside a moved pressed item 2. Each press builds only the item it names."""
        for moved, finding in itertools.product((1, 2), ("merge origin/main", "")):
            with self.subTest(moved=moved, finding=finding):
                self.cancelled_entry_bundle(True)
                other = str(self.repo) + "-moved"
                upsert_repo(self.db, other, remote="https://github.com/fixture/moved.git", managed=1)
                with self.db:
                    self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (other, self.items[moved]))
                if not finding:
                    writes.transition(self.db, self.items[1], "ready", who="operator")
                build.queue_again(self.db, [self.items[1]], who="operator", finding=finding)
                self.assertEqual(self.builds()[1:], [1, 0])
                self.assertEqual(self.statuses()[1:], ["ready", "in_progress"])
                self.assertFalse(any(note.startswith(build.FINDING) for note in self.notes(self.items[2])))

    def test_a_carried_member_builds_with_the_design_it_waits_on_when_that_rides_the_press(self):
        """Review of build/sd-4686: the bundle carried written design 1 and code 3, which waits on it. A press
        takes code with the design that rides it (`_pressed_rides`), but the carry check read 3 alone, so it left
        3 out as waiting. Each carried member is read as the press reads it, the rest pressed with it. A member
        marked design since, with no design yet, stays out, as Retry leaves it (`lane_failed_beside`): its design
        run reads no finding, which refused the whole press; so does the code that waits on it."""
        for finding, written in itertools.product(("merge origin/main", ""), (True, False)):
            with self.subTest(finding=finding, written=written):
                self.cancelled_entry_bundle(False)
                with self.db:
                    self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                                    (json.dumps({"work_kind": "design"}), self.items[0]))
                    if written:
                        self.db.execute("INSERT INTO build (item, role, scope, status, run_count) "
                                        "VALUES (?, 'author', ?, 'done', 1)", (self.items[0], draft.SCOPE))
                if written:
                    add_note(self.db, self.items[0], "comment", "Design:\n\nProblem: x", session="draft:fixture")
                self.wait_on(2, 0)
                if not finding:
                    writes.transition(self.db, self.items[1], "ready", who="operator")
                build.queue_again(self.db, [self.items[1]], who="operator", finding=finding)
                self.assertEqual(self.builds(), [1, 1, 1] if written else [0, 1, 0], self.notes(self.items[2]))
                self.assertEqual(self.statuses(), ["ready"] * 3 if written else ["in_progress", "ready", "in_progress"])

    def test_the_question_refusal_names_retry_only_where_retry_takes_the_bundle(self):
        """Class pass of build/sd-3798: each other state a press of the member reaches. A lead delivered and blocked
        by hand has no Retry; an entry the lane holds again, or merged, is the lane's, and its own step is named."""
        def by_hand():
            self.items = []
            self.enqueued(2)
            self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
            self.tick()
            writes.transition(self.db, self.items[0], "blocked", who="operator")
            add_note(self.db, self.items[0], "question", "Which option?\nOption: Yes (Recommended)\nOption: No")

        def entry(status):
            self.asked_lead_failed()
            self.store({"id": "e2", "item": self.items[1], "status": status}, self.latest()["branch"])

        for name, made, said in (("by hand", by_hand, "is in_progress; a build takes a ready item"),
                                 ("pending", lambda: entry("pending"), "waits until it ends"),
                                 ("running", lambda: entry("running"), "waits until it ends"),
                                 ("merged", lambda: entry("merged"), "newest lane entry is merged")):
            with self.subTest(state=name):
                self.setUp()
                made()
                refused = self.refused_hint(self.items[1])
                self.assertIn(said, refused)
                self.assertNotIn("(Retry)", refused)
                self.assertEqual([self.queued_builds(item) for item in self.items], [0, 0])
                if name in ("pending", "running"):  # the step named: once that entry ends, the refusal names Retry
                    self.store({"id": "e2", "item": self.items[1], "status": "failed"}, self.latest()["branch"])
                    self.assertIn("(Retry)", self.refused_hint(self.items[1]))
                    self.answer(self.db.execute("SELECT id FROM note WHERE kind = 'question'").fetchone()[0])
                    build.queue_again(self.db, [self.items[0]], who="operator")
                    self.assertEqual([self.queued_builds(item) for item in self.items], [1, 1])
                    self.assertIn("handed_back", self.stored("e2"))
                elif name == "by hand":  # the step named: a ready item builds, fresh and alone
                    writes.transition(self.db, self.items[1], "ready", who="operator")
                    build.queue_again(self.db, [self.items[1]], who="operator")
                    self.assertEqual([self.queued_builds(item) for item in self.items], [0, 1])

    def test_a_pause_on_the_failed_member_holds_the_retry_of_its_lead(self):
        """As Fix: the branch holds the member's work, so a Retry under its park by hand or its open dependency
        refuses with that pause and writes nothing; once it ends, the same Retry brings both back."""
        def park(on):
            workflow.edit_item(self.db, self.items[1], {"parked": on}, who="operator", park_reason="hold" if on else None)

        def depend(on):
            first = create_item(self.db, kind="task", title="First", repo=str(self.repo), status="ready") if on else None
            with self.db:
                self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                                (json.dumps({"blocked_by": [first]} if on else {}), self.items[1]))

        for name, pause, said in (("park", park, "is parked"), ("dependency", depend, "waits on sd:")):
            with self.subTest(pause=name):
                self.setUp()
                self.answer(self.asked_lead_failed())
                pause(True)
                with self.assertRaisesRegex(build.BuildRefused, f"Retry refused: item {self.items[1]} .*{said}"):
                    build.queue_again(self.db, [self.items[0]], who="operator")
                self.assertEqual([self.queued_builds(item) for item in self.items], [0, 0])
                self.assertNotIn("handed_back", self.stored("e1"))
                pause(False)
                build.queue_again(self.db, [self.items[0]], who="operator")
                self.assertEqual([self.queued_builds(item) for item in self.items], [1, 1])

    def wait_on(self, waiter, on):
        with self.db:
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                            (json.dumps({"blocked_by": [self.items[on]]}), self.items[waiter]))

    def builds(self):
        return [self.queued_builds(item) for item in self.items]

    def test_a_press_of_the_lead_and_a_failed_member_leaves_the_unnamed_blocked_member_out(self):
        """Lead review of build/sd-3798: the part a press names counted only the blocked rows, so the lead and its
        delivered member read as one item, the whole bundle's Retry, and an unnamed blocked member was queued too."""
        for name, pressed, queued in (("part", [0, 1], [1, 1, 0]), ("reversed", [1, 0], [1, 1, 0]),
                                      ("lead", [0], [1, 1, 1]), ("all", [0, 1, 2], [1, 1, 1])):
            with self.subTest(press=name):
                self.setUp()
                asked = self.asked_lead_failed(asking=(0, 2), count=3)
                self.answer(asked)
                self.answer(asked + 1, self.items[2])
                before = self.latest()
                build.queue_again(self.db, [self.items[one] for one in pressed], who="operator")
                self.assertEqual(self.builds(), queued)
                self.tick()
                again = self.latest()
                self.assertEqual((again["branch"], again["id"] != before["id"]), (before["branch"], True))
                self.assertEqual([member["item"] for member in build.run(self.db, again["id"])["members"]],
                                 [item for item, one in zip(self.items, queued, strict=True) if one])
                if not queued[2]:
                    self.assertTrue(any("left its bundle" in note for note in self.notes(self.items[2])))
        # Two delivered members are a part with no lead, as two blocked ones are: refused, its lead named.
        self.setUp()
        self.answer(self.asked_lead_failed(count=3))
        with self.assertRaisesRegex(build.BuildRefused, f"names its lead sd:{self.items[0]}"):
            build.queue_again(self.db, self.items[1:], who="operator")
        self.assertEqual(self.builds(), [0, 0, 0])

    def test_a_question_on_the_failed_member_holds_the_retry_of_its_lead(self):
        """Lead review of build/sd-3798: Retry read the pending questions of the blocked rows only, so it queued a
        delivered member past its own. The branch holds its work, so Retry refuses, names it and writes nothing."""
        presses = {"lead": lambda: build.queue_again(self.db, [self.items[0]], who="operator"),
                   "member": lambda: build.queue_again(self.db, [self.items[1]], who="operator"),
                   "both": lambda: build.queue_again(self.db, self.items, who="operator"),
                   "panel": lambda: build.retry(self.db, self.latest()["build"], who="operator")}
        for name, press in presses.items():
            with self.subTest(press=name):
                self.setUp()
                self.answer(self.asked_lead_failed())
                asked = self.ask(self.items[1])
                with self.assertRaisesRegex(build.BuildRefused, f"Retry refused: item {self.items[1]} waits on "
                                                                f"question note #{asked}"):
                    press()
                self.assertEqual((self.builds(), self.statuses()), ([0, 0], ["blocked", "in_progress"]))
                self.assertNotIn("handed_back", self.stored("e1"))
                self.answer(asked, self.items[1])
                press()
                self.assertEqual(self.builds(), [1, 1])

    def test_a_lead_that_waits_on_its_failed_member_frees_it(self):
        """Class pass of build/sd-3798: the dependency split read the blocked rows only, so Retry refused a lead that
        waits on its delivered member, whose own press needs the lead. The member leaves and builds on its own, as
        Fix's split frees it, past a cancelled press of the lead too; a press that leaves it out still refuses."""
        def press(*places):
            return build.queue_again(self.db, [self.items[one] for one in places], who="operator")

        for name, pressed, count in (("lead", (0,), 2), ("member", (1,), 2), ("both", (0, 1), 2), ("other", (2,), 3)):
            for cancelled in (False, True):
                with self.subTest(press=name, cancelled_press=cancelled):
                    self.setUp()
                    self.answer(self.asked_lead_failed(count=count))
                    self.wait_on(0, 1)
                    if cancelled:
                        with self.db:
                            self.db.execute(
                                "INSERT INTO build (item, role, scope, status, run_count) "
                                "SELECT item, role, scope, 'cancelled', 0 FROM build WHERE id = ?",
                                (self.latest()["build"],))
                    press(*pressed)
                    self.assertEqual(self.builds(), [0, 1, 0][:count])
                    self.assertEqual(self.statuses(), ["blocked", "ready", "in_progress"][:count])
                    self.assertNotIn("handed_back", self.stored("e1"))
                    if name == "other":  # its press goes ahead, and says when its own turn comes
                        self.assertTrue(any(f"Build sd:{self.items[2]} again" in note
                                            for note in self.notes(self.items[2])), self.notes(self.items[2]))
        self.setUp()
        asked = self.asked_lead_failed(asking=(0, 2), count=3)
        self.answer(asked)
        self.answer(asked + 1, self.items[2])
        self.wait_on(0, 1)
        with self.assertRaisesRegex(build.BuildRefused, f"waits on sd:{self.items[1]}"):
            press(0, 2)
        self.assertEqual(self.builds(), [0, 0, 0])

    def test_a_merged_member_its_lead_waits_on_is_not_built_again(self):
        """The split frees a delivered member only while its lane entry reads as failed: a merged one is landed work
        whose item closes on its own, so the lead waits for that."""
        self.answer(self.asked_lead_failed())
        self.wait_on(0, 1)
        self.store({"id": "e2", "item": self.items[1], "status": "merged"}, self.latest()["branch"])
        with self.assertRaisesRegex(build.BuildRefused, f"waits on sd:{self.items[1]}"):
            build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual((self.builds(), self.statuses()), ([0, 0], ["blocked", "in_progress"]))

    def test_a_blocked_member_that_waits_on_a_failed_one_leaves_the_retry(self):
        """Class pass of build/sd-3798: the same split, the other way: a blocked member that waits on a delivered one
        refused the whole Retry. It leaves, parked, as one that waits on a blocked member does."""
        asked = self.asked_lead_failed(asking=(0, 2), count=3)
        self.answer(asked)
        self.answer(asked + 1, self.items[2])
        self.wait_on(2, 1)
        build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual(self.builds(), [1, 1, 0])
        self.assertEqual(item_state(self.db, self.items[2])["item"]["status"], "parked")

    #: The two ways member 3 leaves the bundle: its delivered work split by hand onto an entry of its own, or
    #: rebuilt by a newer build on its own branch (lead review at 43ee9ad55). Either entry merged.
    LEAVES = ("split", "rebuilt")

    def split_after_failure(self, answered, how="split"):
        """Lead review at 82a75cedd: the run blocked lead 1 on a question and delivered 2 and 3; the lane entry
        failed; then 3 left (`how`), merged on its own branch, and closed. The old branch holds 3's commits, so
        every press builds fresh on a new branch (`split_left`). Answers the old run and the lead's note id."""
        asked = self.asked_lead_failed(count=3)
        if answered:
            self.answer(asked)
        if how == "rebuilt":  # a newer build of 3 owns it now (`_current` reads the old one as not current)
            with self.db:
                self.db.execute("INSERT INTO build (item, role, scope, status, run_count) "
                                "SELECT item, role, scope, 'done', 1 FROM build WHERE item = ?", (self.items[2],))
        self.store({"id": "e3", "item": self.items[2], "status": "merged"}, "build/sd-elsewhere")
        writes.transition(self.db, self.items[2], "done", who="operator")
        return self.latest(), asked

    def assert_fresh(self, run, items):
        """`items` queued fresh, none in the old bundle, and the claim takes them on a new branch."""
        rows = self.db.execute("SELECT id, item, parent FROM build WHERE status = 'queued' ORDER BY id").fetchall()
        self.assertEqual(sorted(row["item"] for row in rows), sorted(items))
        self.assertNotIn(run["build"], [row["parent"] for row in rows])
        self.assertNotIn("handed_back", self.stored("e1"))
        self.tick()
        claimed = self.db.execute("SELECT branch FROM runner_run WHERE build = ?", (rows[0]["id"],)).fetchone()
        self.assertNotEqual(claimed["branch"], run["branch"])

    def test_a_press_after_a_hand_split_builds_fresh_whatever_the_lead_asks(self):
        """A press of the member resumed the old branch once the question was answered (`lane_failed_beside`
        took it into the lead's Retry), and refused on the lead's question before it read the split. The split
        decides first: the member builds fresh, answered or not, as on main; so does the lead once answered, and
        its own question still holds it, the press writing nothing."""
        for answered, how in itertools.product((True, False), self.LEAVES):
            for name, places in (("member", [1]), ("finding", [1]), ("lead", [0]), ("both", [0, 1])):
                with self.subTest(answered=answered, leaves=how, press=name):
                    self.setUp()
                    run, asked = self.split_after_failure(answered, how)
                    pressed = [self.items[place] for place in places]
                    finding = "pin it" if name == "finding" else ""
                    if self.items[0] in pressed and not answered:
                        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
                            build.queue_again(self.db, pressed, who="operator", finding=finding)
                        self.assertEqual(self.builds(), [0, 0, 0])
                        continue
                    build.queue_again(self.db, pressed, who="operator", finding=finding)
                    self.assert_fresh(run, pressed)

    def test_tasks_build_after_a_hand_split_builds_fresh_the_blocked_lead_too(self):
        """Tasks' Build read the split first for an in_progress member (`_item`), but refused the blocked lead as
        "is blocked; a build takes a ready item", though Retry and Fix name that Build (lead review at 43ee9ad55).
        Every item builds fresh; the lead's own question still holds the lead, and the press writes nothing."""
        for answered, how in itertools.product((True, False), self.LEAVES):
            for name, places in (("member", [1]), ("lead", [0]), ("both", [0, 1])):
                with self.subTest(answered=answered, leaves=how, press=name):
                    self.setUp()
                    run, asked = self.split_after_failure(answered, how)
                    pressed = [self.items[place] for place in places]
                    if self.items[0] in pressed and not answered:
                        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
                            build.queue(self.db, pressed, who="operator")
                        self.assertEqual(self.builds(), [0, 0, 0])
                        continue
                    build.queue(self.db, pressed, who="operator")
                    self.assert_fresh(run, pressed)

    def test_a_split_lead_whose_own_pull_request_is_open_stays_held(self):
        """Lead review at 35f1fd0c8: the blocked lead of a split bundle built fresh past its own open pull request,
        which the in_progress hold (`_split_holds`) refuses for a member: Tasks and Build queued it, and the claim
        opened a second branch beside that pull request. Every press refuses it with that hold and writes nothing."""
        presses = {"tasks": lambda items: build.queue(self.db, items, who="operator"),
                   "build": lambda items: build.queue_again(self.db, items, who="operator")}
        for how, (name, press), places in itertools.product(self.LEAVES, presses.items(), ([0], [0, 1])):
            with self.subTest(leaves=how, press=name, places=places):
                self.setUp()
                run, _ = self.split_after_failure(True, how)
                with self.db:
                    self.db.execute("UPDATE item SET fields = json_set(COALESCE(fields, '{}'), '$.contribution', "
                                    "json(?)) WHERE id = ?", (json.dumps({"pull_url": "https://github.com/example/repo/pull/9"}), self.items[0]))
                with self.assertRaisesRegex(build.BuildRefused,
                                            f"sd:{self.items[0]} is blocked and its lane entry or open pull request "
                                            "holds its work"):
                    press([self.items[place] for place in places])
                self.assertEqual((self.builds(), self.statuses()), ([0, 0, 0], ["blocked", "in_progress", "done"]))

    def test_retry_and_fix_of_a_bundle_after_a_hand_split_name_the_fresh_build(self):
        """The Queue's Retry of the answered lead resumed the old branch, and Fix's refusal named that Retry while
        the question waited. Both refuse with the split's own words, which name the fresh Build, and write nothing."""
        for answered, how in itertools.product((True, False), self.LEAVES):
            with self.subTest(answered=answered, leaves=how):
                self.setUp()
                run, _ = self.split_after_failure(answered, how)
                said = re.escape(f"sd:{self.items[2]} left the bundle after it queued, and branch {run['branch']} "
                                 "holds its commits; Build the other items again")
                with self.assertRaisesRegex(build.BuildRefused, said):
                    build.retry(self.db, run["build"], who="operator")
                with self.assertRaisesRegex(build.BuildRefused, said):
                    build.lane_fix_check(self.db, run["id"])
                self.assertEqual((self.builds(), self.statuses()), ([0, 0, 0], ["blocked", "in_progress", "done"]))
                self.assertNotIn("handed_back", self.stored("e1"))

    def test_an_open_run_on_the_failed_member_holds_the_retry_of_its_lead(self):
        """Lead review at 350a43fae: a teammate run may start on the delivered member once its lane entry failed,
        and the Retry of the answered lead skipped the press's ownership check for it: it cancelled the lane entry
        and queued the member under that run, which the claim then refused. Every press refuses, names the run's
        build, and moves nothing: no build queued or cancelled, no status changed, the entry the lane's."""
        from sd_db import teammate

        presses = {"lead": lambda: build.queue_again(self.db, [self.items[0]], who="operator"),
                   "member": lambda: build.queue_again(self.db, [self.items[1]], who="operator"),
                   "both": lambda: build.queue_again(self.db, self.items, who="operator"),
                   "panel": lambda: build.retry(self.db, self.latest()["build"], who="operator")}
        for name, press in presses.items():
            with self.subTest(press=name):
                self.setUp()
                asked = self.asked_lead_failed()
                run = self.latest()
                teammate.start(self.db, [self.items[1]], worktree=str(self.root / "teammate"), branch="tm/sd-2",
                               budget_minutes=30, owner="fixture")
                owner = self.db.execute("SELECT id FROM build WHERE item = ? AND scope = 'teammate'",
                                        (self.items[1],)).fetchone()["id"]
                self.answer(asked)
                rows = self.db.execute("SELECT id, status, result FROM build ORDER BY id").fetchall()
                with self.assertRaisesRegex(build.BuildRefused, f"item {self.items[1]} has \\w+ build {owner}"):
                    press()
                self.assertEqual([tuple(row) for row in self.db.execute(
                    "SELECT id, status, result FROM build ORDER BY id")], [tuple(row) for row in rows])
                self.assertEqual(self.statuses(), ["blocked", "in_progress"])
                self.assertEqual(self.stored("e1")["status"], "failed")
                self.assertNotIn("handed_back", self.stored("e1"))
                self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")

    def test_a_member_retry_cannot_take_stays_and_the_lead_goes_on(self):
        """A member that waits on its lead, or whose lane entry does not read as ended, stays as it is with a note
        that says why: the lead's Retry queues the lead, as before, and hands nothing back."""
        def waits():
            with self.db:
                self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                                (json.dumps({"blocked_by": [self.items[0]]}), self.items[1]))

        def merged():
            self.store({"id": "e2", "item": self.items[1], "status": "merged"}, self.latest()["branch"])

        def merged_elsewhere():  # lead review at f0f177183: its own entry on another branch landed it
            self.store({"id": "e3", "item": self.items[1], "status": "merged"}, "build/sd-elsewhere")

        def moved():
            other = support.repository(self.root / "other", bare=self.root / "other.git")
            upsert_repo(self.db, str(other), remote="https://github.com/fixture/other.git", managed=1)
            with self.db:
                self.db.execute("UPDATE item SET repo = (SELECT path FROM repo WHERE remote LIKE '%/other.git') "
                                "WHERE id = ?", (self.items[1],))

        def newer():
            with self.db:
                self.db.execute("INSERT INTO build (item, role, scope, status, run_count) "
                                "SELECT item, role, scope, 'done', 1 FROM build WHERE item = ?", (self.items[1],))

        def design():
            with self.db:
                self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                                (json.dumps({"work_kind": "design"}), self.items[1]))

        for name, made, said in (("waits", waits, "waits on its bundle"), ("merged", merged, "lane entry is merged"),
                                 ("merged elsewhere", merged_elsewhere, ""),
                                 ("moved", moved, ""), ("newer build", newer, ""), ("design", design, "")):
            with self.subTest(state=name):
                self.setUp()
                self.answer(self.asked_lead_failed())
                made()
                build.queue_again(self.db, [self.items[0]], who="operator")
                self.assertEqual([self.queued_builds(item) for item in self.items], [1, 0])
                self.assertEqual(self.statuses(), ["ready", "in_progress"])
                self.assertNotIn("handed_back", self.stored("e1"))
                self.assertTrue(any(said in note for note in self.notes(self.items[1])), self.notes(self.items[1]))

    def test_a_closed_draft_pull_request_sends_the_member_back_with_no_lane_entry(self):
        """An unmanaged repository's run has no lane entry to hand back: its draft pull request closed unmerged."""
        asked = self.asked_lead_failed()
        with self.db:
            self.db.execute("DELETE FROM state WHERE key LIKE 'lane:v1:%'")
            self.db.execute("UPDATE runner_run SET detail = ? WHERE id = ?", (
                f"{build.DRAFT_PULL}https://github.com/fixture/repo/pull/1 was closed without a merge",
                self.latest()["id"]))
        self.assertIn("(Retry)", self.refused_hint(self.items[1]))
        self.answer(asked)
        build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([self.queued_builds(item) for item in self.items], [1, 1])

    def test_a_retry_stopped_between_its_writes_leaves_the_bundle_as_it_was(self):
        """The lead's requeue, the entry's hand-back and the member's send-back are one transaction: a stop before
        the last leaves none of them, and the next press does all three."""
        self.answer(self.asked_lead_failed())
        with patch_family(build, "_send_back", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([self.queued_builds(item) for item in self.items], [0, 0])
        self.assertEqual(self.statuses(), ["blocked", "in_progress"])
        self.assertNotIn("handed_back", self.stored("e1"))
        build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([self.queued_builds(item) for item in self.items], [1, 1])

    def test_fix_keeps_a_member_parked_by_hand_that_waits_on_its_lead(self):
        """Review of build/sd-3003, the sd:11402 class: Fix's check read the pause of the members it sends back
        only, so a member that waits on its lead (`behind`) left the bundle, cancelled, under a park by hand
        the Fix cannot lift. It refuses, names the park, and the member keeps its place."""
        run = self.lane_failed_bundle(1, 0)
        workflow.edit_item(self.db, self.items[1], {"parked": True}, who="operator", park_reason="hold")
        with self.assertRaisesRegex(build.BuildRefused, f"item {self.items[1]} is parked: Parked by operator: hold"):
            build.lane_fix_check(self.db, run["id"])
        with self.assertRaisesRegex(build.BuildRefused, "Parked by operator: hold"):
            build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual((self.cancelled_builds(self.items[1]), self.queued_builds(self.items[0])), (0, 0))
        self.assertNotIn("handed_back", self.stored("e1"))

    def test_a_conflict_rebuild_keeps_a_member_parked_by_hand_that_waits_on_its_lead(self):
        """The same class at the conflict rebuild: no rebuild, a note on the lead, the member in its bundle."""
        self.enqueued(2)
        with self.db:
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                            (json.dumps({"blocked_by": [self.items[0]]}), self.items[1]))
        workflow.edit_item(self.db, self.items[1], {"parked": True}, who="operator", park_reason="hold")
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": self.CONFLICT}
        self.tick()
        self.assertEqual((self.cancelled_builds(self.items[1]), self.queued_builds(self.items[0])), (0, 0))
        notes = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (self.items[0],))]
        self.assertTrue(any("no rebuild" in body and "Parked by operator: hold" in body for body in notes), notes)

    def test_a_build_of_the_lead_and_its_member_frees_the_member_in_either_order(self):
        """Review of build/sd-1306: selecting B then A freed B, then refused A as it waits on B, and rolled
        both back. The lead's run freed once stays lane_failed for Fix, whatever the order."""
        for order in ([0, 1], [1, 0]):
            with self.subTest(order=order):
                if order[0]:
                    self.setUp()
                self.lead_waits_on_its_member(order)

    def test_a_freed_member_that_waited_builds_once_its_own_dependency_is_done(self):
        """Review of build/sd-1306: A waits on B, B on C outside the bundle. A Build of A freed B without
        queueing it; once C was done, a Build of B went to A's Fix again and refused, as A waits on B."""
        self.lane_failed_bundle(0, 1)
        third = create_item(self.db, kind="task", title="Outside", repo=str(self.repo), status="ready")
        with self.db:
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                            (json.dumps({"blocked_by": [third]}), self.items[1]))
        build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual(self.queued_builds(self.items[1]), 0, "B waits on C")
        with self.db:
            self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (third,))
        build.queue_again(self.db, [self.items[1]], who="operator")
        self.assertEqual(self.queued_builds(self.items[1]), 1, "B builds on its own")

    def test_a_build_of_a_waiting_chain_frees_it_and_queues_only_its_runnable_member(self):
        """Review of build/sd-1306: lead A waits on B and B on C, all members of a lane-failed bundle.
        Selecting A, B, C freed B and C and queued C; the loop read B as left alone and queued it too, which
        refused, as B waits on C, and rolled the split back. B is freed once and waits, in any order."""
        import itertools

        for number, order in enumerate(itertools.permutations(range(3))):
            with self.subTest(order=order):
                if number:
                    self.setUp()
                run = self.enqueued(3)
                self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
                self.tick()
                with self.db:
                    for waiter, on in ((0, 1), (1, 2)):
                        self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                                        (json.dumps({"blocked_by": [self.items[on]]}), self.items[waiter]))
                build.queue_again(self.db, [self.items[one] for one in order], who="operator")
                self.assertEqual([self.queued_builds(item) for item in self.items], [0, 0, 1], "only C builds")
                self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")

    def test_a_build_of_a_split_bundle_settles_every_selected_member(self):
        """Review of build/sd-1306: lead A waits on member B, and C waits on nothing. Selecting A, B, C freed B,
        then read C as the bundle's Fix, which refused, as A still waits on B, and rolled the split back. The
        split settles every selected member: B builds alone, A and C stay for Fix, in any order."""
        import itertools

        for number, order in enumerate(itertools.permutations(range(3))):
            with self.subTest(order=order):
                if number:
                    self.setUp()
                run = self.enqueued(3)
                self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
                self.tick()
                with self.db:
                    self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                                    (json.dumps({"blocked_by": [self.items[1]]}), self.items[0]))
                build.queue_again(self.db, [self.items[one] for one in order], who="operator")
                self.assertEqual([self.queued_builds(item) for item in self.items], [0, 1, 0], "only B builds")
                self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")

    def test_a_build_of_the_lead_and_an_unrelated_member_frees_the_one_it_waits_on(self):
        """Class pass over the selection of `queue_again`: A and C selected, A waits on B. The press of C alone
        refuses, but with A in the selection the split frees B, whichever comes first."""
        for order in ((0, 2), (2, 0)):
            with self.subTest(order=order):
                self.setUp()
                self.enqueued(3)
                self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
                self.tick()
                with self.db:
                    self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                                    (json.dumps({"blocked_by": [self.items[1]]}), self.items[0]))
                build.queue_again(self.db, [self.items[one] for one in order], who="operator")
                self.assertEqual([self.queued_builds(item) for item in self.items], [0, 1, 0], "only B builds")

    def newer_build_of_member(self):
        """Lead A and member B; the bundle fails in the lane; B builds fresh and its new build claims it, so
        B's item is in_progress under the newer build. Then B waits on A."""
        run = self.enqueued(2)
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        with self.db:  # the operator moved B back to ready, then built it on its own
            self.db.execute("UPDATE item SET status = 'ready' WHERE id = ?", (self.items[1],))
        newer = build.queue(self.db, [self.items[1]], who="operator")[0]["id"]
        with self.db:
            self.db.execute("UPDATE build SET status = 'running' WHERE id = ?", (newer,))
            self.db.execute("UPDATE item SET status = 'in_progress', fields = ? WHERE id = ?",
                            (json.dumps({"blocked_by": [self.items[0]]}), self.items[1]))
        return run, newer

    def assert_newer_build_owns_member(self, newer):
        state = item_state(self.db, self.items[1])["item"]
        self.assertEqual(state["status"], "in_progress",
                         "the newer build owns B's status")
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE id = ?", (newer,)).fetchone()[0],
                         "running")

    def test_a_fix_leaves_a_member_a_newer_build_owns(self):
        """Review of build/sd-1306: Fix of the old bundle read B by its in_progress status alone, then `_leave`
        moved B to ready and parked it while the newer build ran it. Fix sends back only the members it owns."""
        run, newer = self.newer_build_of_member()
        build.queue_again(self.db, [self.items[0]], who="operator")
        self.assert_newer_build_owns_member(newer)
        self.assertEqual(self.queued_builds(self.items[0]), 1, "Fix sends the lead back")

    def test_a_conflict_rebuild_leaves_a_member_a_newer_build_owns(self):
        """Class pass: the conflict rebuild reads the same members (`_sendable`)."""
        run, newer = self.newer_build_of_member()
        with self.db:
            build._rebuild(self.db, build.run(self.db, run["id"]), "conflict", build.clock(), "origin/main", "e1")
        self.assert_newer_build_owns_member(newer)

    def test_a_build_frees_no_member_a_newer_build_owns(self):
        """Class pass: the Build path frees the members the lead waits on (`_free`); one a newer build owns is
        not its to free, so A waits for that build and the refusal says so."""
        run, newer = self.newer_build_of_member()
        with self.db:
            self.db.execute("UPDATE item SET fields = '{}' WHERE id = ?", (self.items[1],))
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                            (json.dumps({"blocked_by": [self.items[1]]}), self.items[0]))
        with self.assertRaisesRegex(build.BuildRefused, f"item {self.items[0]} waits on sd:{self.items[1]}"):
            build.queue_again(self.db, [self.items[0]], who="operator")
        self.assert_newer_build_owns_member(newer)

    def test_a_build_frees_no_member_while_the_lane_entry_is_back_in_the_lane(self):
        """Review of build/sd-1306: lead A waits on member B of a lane-failed bundle, and the operator sent the
        lane entry back to the lane. Build A freed and queued B while the bundle's PR ran in the lane. It
        refuses, as Fix does, and writes nothing."""
        for status in ("pending", "running"):
            with self.subTest(status=status):
                self.setUp()
                run = self.lane_failed_bundle(0, 1)
                self.store({"id": "e1", "status": status}, run["branch"])
                with self.assertRaisesRegex(build.BuildRefused, f"the lane holds branch .* again \\({status}\\)"):
                    build.queue_again(self.db, [self.items[0]], who="operator")
                self.assertEqual([self.queued_builds(item) for item in self.items], [0, 0])
                self.assertEqual(self.statuses(), ["in_progress", "in_progress"])

    def test_a_build_frees_no_member_while_a_tripped_entry_holds_the_branch(self):
        """Lead review round 8 of pack sd:13602: the branch's newest entry tripped. The refusal read it as an end
        Fix does not take ("takes a failed one"), so it named no way out; the trip holds the branch, as a pending
        entry does, and the refusal names the release and the cancel."""
        run = self.lane_failed_bundle(0, 1)
        self.store({"id": "e1", "status": "tripped", "breaker": {"round": 6, "held": "held at round 6"}},
                   run["branch"])
        with self.assertRaisesRegex(build.BuildRefused, "the lane holds branch .* again \\(tripped\\).*"
                                                        "sd-ship lane release.*sd-ship lane cancel"):
            build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual([self.queued_builds(item) for item in self.items], [0, 0])

    def build_rows(self):
        return self.db.execute("SELECT id, status, result FROM build ORDER BY id").fetchall()

    def test_a_finding_refuses_to_free_a_member_that_waits_outside_the_bundle(self):
        """Lead triage of build/sd-1306: the lead waits on its member, which waits on an open item outside the
        bundle. A Fix with a finding freed the member, queued nothing and reported success: the finding was lost.
        It refuses before it frees, and writes nothing."""
        outside = create_item(self.db, kind="task", title="Outside", repo=str(self.repo), status="ready")
        self.lane_failed_bundle(0, 1)
        with self.db:
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                            (json.dumps({"blocked_by": [outside]}), self.items[1]))
        before = [tuple(row) for row in self.build_rows()]
        with self.assertRaisesRegex(build.BuildRefused, "finding"):
            build.queue_again(self.db, [self.items[0]], who="operator", finding="fix the gate")
        self.assertEqual([tuple(row) for row in self.build_rows()], before)

    def test_a_build_of_another_member_names_the_press_that_frees_the_waited_on_one(self):
        """Lead triage of build/sd-1306: the lead waits on one member and a third member is pressed. The press
        freed the needed member, then refused with a hint to Fix once it is done, which no press could reach.
        It refuses first, writes nothing, and names the lead and the member it waits on."""
        run = self.enqueued(3)
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        with self.db:
            self.db.execute("UPDATE item SET fields = ? WHERE id = ?",
                            (json.dumps({"blocked_by": [self.items[1]]}), self.items[0]))
        before = [tuple(row) for row in self.build_rows()]
        with self.assertRaises(build.BuildRefused) as refused:
            build.queue_again(self.db, [self.items[2]], who="operator")
        self.assertIn(f"sd:{self.items[0]}", str(refused.exception))
        self.assertIn(f"sd:{self.items[1]}", str(refused.exception))
        self.assertNotIn("Fix sends the bundle back", str(refused.exception))
        self.assertEqual([tuple(row) for row in self.build_rows()], before)
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")

    def test_fix_of_a_lane_failed_lead_leaves_out_the_member_that_waits_on_it(self):
        """Review of build/sd-1306: the member waits on the lead, so Fix refused the whole bundle. The member
        leaves the Fix, parked, and the lead goes back to its builder."""
        run = self.lane_failed_bundle(1, 0)
        self.assertEqual([member["item"] for member in build.lane_fix_check(self.db, run["id"])[0]],
                         [self.items[0]])
        build.queue_again(self.db, [self.items[0]], who="operator")
        self.assertEqual(self.queued_builds(self.items[0]), 1)
        self.assertEqual(self.statuses(), ["ready", "ready"])
        self.assertEqual(item_state(self.db, self.items[1])["item"]["status"], "parked", "the member waits, parked")

    CONFLICT = ("merging origin/main into build/sd-1 conflicts; the branch is unchanged; "
                "sd-ship lane retry --item 1 queues it again")

    def test_a_catch_up_conflict_goes_back_to_its_builder(self):
        """pack sd:6940: a conflict with main alone queues the bundle again under its lead, with a finding."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": self.CONFLICT}
        result = self.tick()
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
        self.assertEqual(self.statuses(), ["in_progress"], "the same tick claims it again")
        again = build.run(self.db, result["claimed"][0])
        self.assertEqual((again["build"], again["branch"]), (run["build"], run["branch"]))
        notes = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", self.items)]
        self.assertTrue(any(body.startswith(build.REBUILD) for body in notes), notes)
        # pack sd:8601: the failed entry is handed back to the builder, as Fix hands it, so `lane retry` refuses it.
        handed = self.stored("e1")
        self.assertEqual((handed["status"], handed["handed_back"]["run"], handed["handed_back"]["by"]),
                         ("cancelled", run["id"], "build"), handed)

    def test_an_unreadable_lane_entry_of_another_repository_holds_no_rebuild(self):
        """pack sd:8615: `_rebuild` read every repository's lane entries and refused on any one not JSON, so one bad
        row in another repository's lane stopped every conflict rebuild. It reads the read entry's repository."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": self.CONFLICT}
        with self.db:
            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES "
                            "('checkpoint', 'lane:v1:example/other:bad', ?, 'not json')", (build.clock(),))
        result = self.tick()
        self.assertEqual(len(result["claimed"]), 1, "the same tick claims it again")
        self.assertEqual(self.stored("e1")["handed_back"]["by"], "build")
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")

    def test_a_conflict_whose_entry_is_not_the_one_read_is_left_to_the_operator(self):
        """pack sd:8601, failure table rows 1 to 3: the rebuild hands back the entry the watch read, or none. A
        newer entry on the branch (a Retry since), a lane store not read, or no entry stored leaves the run
        lane_failed, its bundle unqueued and no entry handed back, with a note that says why."""
        for case in ("newer", "unread", "none"):
            with self.subTest(case=case):
                run = self.enqueued()
                failed = {"id": f"f-{case}", "status": "failed", "reason": self.CONFLICT}
                self.entries[self.items[0]] = failed
                if case == "newer":  # a Retry since: the hub took it after the failed one
                    self.store(failed, run["branch"])
                    self.store({"id": f"g-{case}", "status": "pending"}, run["branch"])
                if case == "unread":  # pack sd:8615: the read entry is stored; its own lane holds the bad row
                    self.store(failed, run["branch"])
                with mock.patch.object(self, "lane", lambda row, items, failed=failed: failed) if case != "newer" else contextlib.nullcontext():
                    if case == "unread":
                        with self.db:
                            self.db.execute("INSERT INTO state(kind, key, timestamp, body) VALUES "
                                            "('checkpoint', 'lane:v1:example/repo:bad', ?, 'not json')", (build.clock(),))
                    self.assertEqual(self.tick()["claimed"], [])
                with self.db:
                    self.db.execute("DELETE FROM state WHERE key = 'lane:v1:example/repo:bad'")
                self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
                self.assertEqual(self.statuses(), ["in_progress"])
                for ident in (f"f-{case}", f"g-{case}"):
                    entry = self.stored(ident)
                    self.assertTrue(entry is None or "handed_back" not in entry, entry)
                notes = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", self.items)]
                self.assertTrue(any(body.startswith(f"Build run {run['id']}: no rebuild") for body in notes), notes)
                if case == "unread":
                    self.assertTrue(any("lane:v1:example/repo:bad was not read" in body for body in notes), notes)
                # pack sd:8636: the refusal is the rebuild's, so it names the rebuild and not Fix.
                said = {"newer": "the rebuild waits until it ends", "unread": "the rebuild waits for a readable lane",
                        "none": "so the rebuild writes nothing"}[case]
                refusals = [body for body in notes if body.startswith(f"Build run {run['id']}: no rebuild")]
                self.assertTrue(all(said in body and "Fix writes" not in body and "Fix waits" not in body
                                    for body in refusals), refusals)

    def test_a_rebuild_stopped_after_the_hand_back_write_leaves_nothing_and_the_next_tick_finishes(self):
        """pack sd:8601, failure table row 4: the hand-back and the send-back share lane_failed's one transaction."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": self.CONFLICT}
        self.store(self.entries[self.items[0]], run["branch"])
        with patch_family(build, "_send_back", side_effect=RuntimeError("stopped between the steps")):
            with self.assertRaises(RuntimeError):
                build.lane_failed(self.db, build.run(self.db, run["id"]), self.CONFLICT, entry="e1")
        row = build.run(self.db, run["id"])
        self.assertEqual((row["step"], row["outcome"], "handed_back" in self.stored("e1")), ("enqueued", None, False))
        self.assertEqual(len(self.tick()["claimed"]), 1)
        self.assertEqual(self.stored("e1")["handed_back"]["by"], "build")

    def test_a_conflict_rebuild_waits_while_a_dependency_is_open(self):
        """Class pass of the Fix finding: the conflict rebuild sends the bundle back as Fix does, so it reads the
        dependencies too, and leaves the run lane_failed with a note that names the wait."""
        run = self.enqueued()
        first = self.reopened_dependency()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": self.CONFLICT}
        self.assertEqual(self.tick()["claimed"], [])
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
        self.assertNotIn("handed_back", self.stored("e1"))
        self.assertEqual(self.statuses(), ["in_progress"])
        notes = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", self.items)]
        self.assertTrue(any(body.startswith(f"Build run {run['id']}: no rebuild") and f"waits on sd:{first}" in body
                            for body in notes), notes)

    def reopened_question(self, run):
        """The run's question on the bundle's lead, ruled then taken back: the claim of a retried bundle reads it
        (`bundle_asked`) and blocks the bundle."""
        asked = add_note(self.db, self.items[0], "question",
                         f"Build run {run['id']}: Which shape?\nOption: A (Recommended)\nOption: B")
        ruling = add_note(self.db, self.items[0], "decision", f"Ruling on note #{asked}: A")
        add_note(self.db, self.items[0], "decision", f"Reversed ruling #{ruling}: question #{asked} asks again.")
        return asked

    def test_a_conflict_rebuild_waits_while_a_bundle_question_is_open(self):
        """sd:14811: the rebuild handed the lane entry back and queued the bundle, and only the claim read the
        question reopened since; it blocked the bundle with its entry already cancelled. It reads it first."""
        run = self.enqueued()
        asked = self.reopened_question(run)
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": self.CONFLICT}
        self.assertEqual(self.tick()["claimed"], [])
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
        self.assertNotIn("handed_back", self.stored("e1"))
        self.assertEqual(self.statuses(), ["in_progress"])
        notes = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", self.items)]
        self.assertTrue(any(body.startswith(f"Build run {run['id']}: no rebuild")
                            and f"waits on question note #{asked}" in body for body in notes), notes)

    def test_fix_on_a_failed_lane_entry_refuses_while_a_bundle_question_is_open(self):
        """sd:14811, Fix's side: it reads the claim's question hold before it hands the entry back."""
        run = self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        asked = self.reopened_question(run)
        with self.assertRaisesRegex(build.BuildRefused, f"item {self.items[0]} waits on question note #{asked}"):
            build.lane_fix_check(self.db, run["id"])
        self.assertEqual(self.stored("e1")["status"], "failed")

    def test_a_member_left_out_of_a_fix_takes_no_question_from_its_run(self):
        """sd:14930: Fix sends back only the members still in_progress; one closed by hand stays a done row in
        the bundle. The Fix's run moved that row's run count, so `rides` read it as a member of the run: its
        question held the closed member, and its ruling rode into the member's next build's brief."""
        from sd_db.build_asked import bundle_asked  # noqa: PLC0415
        run = self.enqueued(2)
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        writes.transition(self.db, self.items[1], "done", who="operator", reason="closed by hand")
        self.assertEqual(build.lane_fix(self.db, run["id"], "", who="operator"), [self.items[0]])
        fixed = build.run(self.db, self.tick()["claimed"][0])
        self.assertEqual((fixed["build"], fixed["run"] > run["run"]), (run["build"], True))
        asked = add_note(self.db, self.items[0], "question",
                         f"Build run {fixed['id']}: Which shape?\nOption: A (Recommended)\nOption: B")
        self.assertIn(f"note #{asked}", bundle_asked(self.db, self.items[0]), "the lead's own run holds it")
        read: dict[str, object] = {"bundle_asked": bundle_asked(self.db, self.items[1])}
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{asked}: A")
        read["carried"] = [note["id"] for note in build.carried_rulings(self.db, self.items[1], 0)]
        self.assertEqual(read, {"bundle_asked": "", "carried": []})
        # Review of build/sd-4582: the member's report stays its own run's, not the Fix's, which is the lead's.
        for ident, said in ((run["id"], "built both"), (fixed["id"], "fixed the lead")):
            add_note(self.db, self.items[0], "comment", f"Build run {ident} report:\n{said}")
        member = build.run(self.db, run["id"])["members"][1]["id"]
        self.assertEqual([operations.build_end(self.db, row)["report"] for row in (run["build"], member)],
                         ["fixed the lead", "built both"])

    def test_a_partial_fix_that_ships_ends_the_rulings_of_the_member_it_left_out(self):
        """Lane review of build/sd-4582: a Fix ships the branch of a done member it left out. Read by the runs that
        built the member alone, that delivery was missed, so the earlier run's ruling rode into its next build."""
        run = self.enqueued(2)
        asked = add_note(self.db, self.items[0], "question",
                         f"Build run {run['id']}: Which shape?\nOption: A (Recommended)\nOption: B")
        add_note(self.db, self.items[0], "decision", f"Ruling on note #{asked}: A")
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        self.assertEqual(len(build.carried_rulings(self.db, self.items[1], 0)), 1, "the failed run shipped nothing")
        writes.transition(self.db, self.items[1], "done", who="operator", reason="closed by hand")
        self.assertEqual(build.lane_fix(self.db, run["id"], "", who="operator"), [self.items[0]])
        fixed = build.run(self.db, self.tick()["claimed"][0])
        build.write(self.db, fixed["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.db, fixed["id"], None))
        build.end(self.db, fixed["id"], "done", "merged by fixture")
        self.assertEqual((build.delivered_since(self.db, self.items[1], run["id"]),
                          build.carried_rulings(self.db, self.items[1], 0)), (True, []))

    def test_a_fresh_rebuild_after_a_partial_fix_starts_at_the_fix_branch(self):
        """Review of build/sd-4582: a Fix left member B out, so its run moved B's count no more; `rides` read
        that count, so B's last build was the run before the Fix, and the Fix's own lane failure then matched no
        whole run (`lane_failed_start`): a fresh rebuild of both started at main, without the failed branch's
        commits. The Fix resumes B's branch, so its run is B's newest work."""
        run = self.enqueued(2)
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": "gate red"}
        self.tick()
        writes.transition(self.db, self.items[1], "done", who="operator", reason="closed by hand")
        self.assertEqual(build.lane_fix(self.db, run["id"], "", who="operator"), [self.items[0]])
        fixed = build.run(self.db, self.tick()["claimed"][0])
        build.write(self.db, fixed["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.db, fixed["id"], None))
        self.entries[self.items[0]] = {"id": "e2", "status": "failed", "reason": "gate red again"}
        self.tick()
        self.assertEqual(build.run(self.db, fixed["id"])["outcome"], "lane_failed")
        last = build._last_builds(self.db, set(), set(self.items))
        self.assertEqual({item: row["id"] for item, row in last.items()},
                         dict.fromkeys(self.items, fixed["id"]))
        for item in self.items:
            writes.transition(self.db, item, "ready", who="operator", reason="moved by hand")
        build.queue(self.db, self.items, who="operator")
        fresh = build.run(self.db, self.tick()["claimed"][0])
        self.assertNotEqual(fresh["build"], run["build"], "a fresh bundle")
        start = build.lane_failed_start(self.db, fresh["build"])
        self.assertEqual((start or {}).get("run"), fixed["id"], "it starts at the Fix's failed branch")

    def test_a_rebuild_names_the_base_that_conflicted(self):
        """pack sd:7008: the finding said origin/main whatever base the lane merged."""
        self.enqueued()
        self.entries[self.items[0]] = {"id": "e1", "status": "failed",
                                       "reason": self.CONFLICT.replace("origin/main", "origin/release")}
        self.tick()
        notes = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", self.items)]
        finding = next(body for body in notes if body.startswith(build.REBUILD))
        self.assertIn("Merge origin/release into build/sd-1", finding)
        self.assertNotIn("origin/main", finding.split("the lane said:")[0])

    def test_a_conflict_waits_until_its_supervisor_is_gone(self):
        """Review: a requeue while the old supervisor still ran let a new builder share its worktree."""
        run = self.enqueued()
        build.register(self.db, run["id"], pid=os.getpid(), pgid=os.getpgrp(),
                       start=build.Probe.started(os.getpid()))
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": self.CONFLICT}
        self.assertEqual(self.tick()["claimed"], [], "a live supervisor holds the worktree")
        self.assertIsNone(build.run(self.db, run["id"])["outcome"])
        gone = build.Probe()
        gone.alive = lambda pid: False  # type: ignore[method-assign]
        gone.group = lambda pgid: False  # type: ignore[method-assign]
        self.assertNotEqual(self.tick(probe=gone)["claimed"], [], "once gone, the bundle goes back to a builder")
        self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")

    def test_a_conflict_without_its_lead_is_left_to_the_operator(self):
        """Review: a rebuild that lost its lead would claim under a child's branch, so none is queued."""
        for case in ("moved", "skipped"):
            with self.subTest(case=case):
                run = self.enqueued(2, skip_lead=case == "skipped")  # a skipped lead ends cancelled
                lead, child = self.items
                if case == "moved":
                    writes.transition(self.db, lead, "planning", who="operator", reason="moved on")
                self.entries = {child: {"id": "e1", "status": "failed", "reason": self.CONFLICT}}
                self.assertEqual(self.tick()["claimed"], [])
                self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")
                self.assertEqual(item_state(self.db, child)["item"]["status"], "in_progress")
                self.assertEqual(self.db.execute("SELECT status FROM build WHERE item = ?",
                                                 (child,)).fetchone()[0], "done")

    def test_a_lane_conflict_queues_one_fix_run_and_a_second_fails_the_entry(self):
        """sd:16343: a prepare that meets a conflict queues one fix run for its build, the conflicting paths in its
        finding. A second conflict after that run ends it lane_failed, its entry failed, for the operator."""
        run = self.enqueued()
        with self.db:  # an earlier build's fix run spends none of this build's
            self.db.execute("INSERT INTO note(item, kind, body, timestamp) VALUES (?, 'comment', ?, "
                            "'2020-01-01T00:00:00+00:00')", (self.items[0], build.REBUILD + "origin/main conflicted"))
        reason = self.CONFLICT.replace("conflicts;", "conflicts in lib/a.py, docs/b.md;")
        self.entries[self.items[0]] = {"id": "e0", "status": "failed", "reason": reason}
        claimed = self.tick()["claimed"]
        self.assertEqual([build.run(self.db, ident)["build"] for ident in claimed], [run["build"]])
        build.write(self.db, claimed[0], step="enqueuing")
        self.assertTrue(build.enqueued(self.db, claimed[0]))
        self.entries[self.items[0]] = {"id": "e1", "status": "failed", "reason": reason}
        self.assertEqual([self.tick()["claimed"], self.tick()["claimed"]], [[], []], "no second fix run")
        self.assertEqual(build.run(self.db, claimed[0])["outcome"], "lane_failed")
        self.assertNotIn("handed_back", self.stored("e1"))
        self.assertEqual(self.statuses(), ["in_progress"])
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE id = ?",
                                         (run["build"],)).fetchone()[0], "done")
        findings = [row["body"] for row in self.db.execute("SELECT body FROM note WHERE item = ?", self.items)
                    if row["body"].startswith(build.REBUILD)]
        self.assertEqual(len(findings), 2, findings)
        self.assertIn("conflicts in lib/a.py, docs/b.md", findings[1])

    def test_a_lane_conflict_of_a_hand_branch_queues_nothing(self):
        """sd:16343: an entry no build enqueued has no builder to go back to, so it stays failed."""
        self.enqueued()
        self.store({"id": "h1", "status": "failed", "reason": self.CONFLICT}, "feature/by-hand")
        self.entries = {}
        self.assertEqual(self.tick()["claimed"], [])
        self.assertNotIn("handed_back", self.stored("h1"))
        self.assertEqual(self.stored("h1")["status"], "failed")

    def test_every_lane_end_short_of_a_merge_ends_the_run(self):
        """Review round 1: the lane's own list of ends short of a merge, and a cancel, each end the run."""
        for status in (*LANE.BLOCKED, "cancelled"):
            with self.subTest(status=status):
                run = self.enqueued()
                self.entries[self.items[0]] = {"id": "e1", "status": status, "reason": "stopped"}
                self.tick()
                self.assertEqual(build.run(self.db, run["id"])["outcome"], "lane_failed")

    def test_an_unread_lane_changes_nothing(self):
        run = self.enqueued()
        self.entries[self.items[0]] = build_run.Unread("hub unavailable")
        self.tick()
        row = build.run(self.db, run["id"])
        self.assertEqual((row["step"], row["outcome"], row["released_at"]), ("enqueued", None, None))


class Sweep(Case):
    """pack sd:6909: a blocked or cancelled build's worktree goes once every item it names is done."""

    def blocked(self):
        self.press()
        self.plan(claude=["deny"])
        ended = self.supervisor().run()
        self.assertEqual(ended["outcome"], "denied")  # pack sd:6723: the first denial requeues once
        self.plan(claude=["deny"])
        self.assertEqual(self.supervisor(ended["retry"]).run()["outcome"], "blocked")
        self.db.execute("UPDATE runner_run SET released_at = ?", (build_run.now(),))
        self.db.commit()
        return Path(self.bundle["work_path"])

    def done(self):
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.items[0],))
        self.db.commit()

    def branches(self):
        return support.git(self.repo, "branch", "--list", self.bundle["branch"])

    def test_a_blocked_build_whose_items_are_done_is_removed(self):
        work = self.blocked()
        self.done()
        head = support.git(self.repo, "rev-parse", self.bundle["branch"])
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(work.exists())
        self.assertEqual(self.branches(), "")
        self.assertEqual(build_run.sweep(self.db), [], "a removed worktree is not swept again")
        # Review round 1: item status is no proof the commits landed, so the head stays reachable.
        kept = f"refs/sd-swept/{self.bundle['branch']}"
        self.assertEqual(support.git(self.repo, "rev-parse", kept), head)
        note = self.db.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC", (self.items[0],)).fetchone()
        self.assertIn(kept, note["body"])

    def test_ignored_build_output_does_not_keep_the_worktree(self):
        """sd:10830: node_modules/ and target/ rebuild, as repo-sync's hygiene reads them, but only beside the
        manifest that rebuilds them (package.json, Cargo.toml): a folder of that name with none is data, as is
        an ignored file of that name. The same `kept_files` decides the sweep, the cleaning step and the
        split check."""
        work = self.blocked()
        self.done()
        exclude = Path(support.git(self.repo, "rev-parse", "--git-common-dir"))
        exclude = (exclude if exclude.is_absolute() else self.repo / exclude) / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("node_modules\ntarget\n.env\n")
        (work / "target").write_text("data")
        self.assertEqual(build_run.sweep(self.db), [], "a file named target is data")
        (work / "target").unlink()
        for folder in ("node_modules/left-pad", "target/debug", "web/node_modules/x"):
            (work / folder).mkdir(parents=True)
            (work / folder / "index.js").write_text("x")
        self.assertEqual(build_run.sweep(self.db), [], "no manifest: nothing rebuilds them")
        every = ["!! node_modules/left-pad/index.js", "!! target/debug/index.js", "!! web/node_modules/x/index.js"]
        self.assertEqual(sorted(build_run.kept_files(["git"], str(work), build_output=True).splitlines()), every)
        for manifest in ("package.json", "Cargo.toml"):
            (work / manifest).write_text("{}")
        self.assertEqual([line for line in build_run.kept_files(["git"], str(work), build_output=True).splitlines()
                          if line.startswith("!!")], ["!! web/node_modules/x/index.js"],
                         "web/ has no package.json of its own")
        (work / "web" / "package.json").write_text("{}")
        support.git(work, "add", "package.json", "Cargo.toml", "web/package.json")
        support.git(work, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "chore: manifests")
        # Review of build/sd-2260, round 2: only the sweep, whose items are all done and whose head is kept,
        # reads build output as rebuildable. The cleaning step and the split check call `kept_files` plain:
        # there an ignored folder is still work a builder would inherit, or a file the run must not lose.
        self.assertEqual(sorted(build_run.kept_files(["git"], str(work)).splitlines()), every)
        self.assertEqual(build_run.kept_files(["git"], str(work), build_output=True), "")
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(work.exists())

    def test_a_head_off_its_branch_is_not_removed(self):
        """A worktree whose HEAD left its branch holds commits the branch's ref would not keep."""
        work = self.blocked()
        self.done()
        support.git(work, "checkout", "-q", "--detach")
        support.git(work, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "fix: stray")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue(work.is_dir())

    def test_a_branch_that_cannot_be_kept_is_not_removed(self):
        work = self.blocked()
        self.done()
        support.git(self.repo, "update-ref", f"refs/sd-swept/{self.bundle['branch']}/x", "HEAD")
        self.assertEqual(build_run.sweep(self.db), [], "a ref in the way: nothing is removed")
        self.assertTrue(work.is_dir())
        self.assertNotEqual(self.branches(), "")

    def test_the_tick_sweeps(self):
        work = self.blocked()
        self.done()
        result = build_run.dispatch(self.db, owner="fixture", spawn=lambda ident: None, lane=lambda row, items: None,
                                    load=1.0, load_cap=40.0, interactive=[], root=self.root / "worktrees")
        self.assertEqual(result["swept"], [str(work)])

    def test_a_run_row_with_no_repository_is_skipped_not_a_crash(self):
        """Health 2026-12-07: old runs whose row names no repository reached the sweep once their items closed,
        and paths.expand(None) raised TypeError on every dispatch tick, so no queued build started. The sweep
        leaves such a tree and sweeps the rest."""
        work = self.blocked()
        self.done()
        self.db.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, created_at, updated_at,"
                        " released_at, retained_path) SELECT 'norepo', build, 'norepo-run', NULL, branch, owner, ?, created_at,"
                        " updated_at, created_at, retained_path FROM runner_run LIMIT 1", (str(self.root / "gone-tree"),))
        self.db.commit()
        self.assertEqual(build_run.sweep(self.db), [str(work)])

    def test_sweep_leaves_another_hosts_worktree(self):
        """Pack sd:7933: a done bundle's worktree another host's run names is on that host's disk."""
        work = self.blocked()
        self.done()
        self.db.execute("UPDATE runner_run SET owner = 'fixture@work'")
        self.db.commit()
        self.assertEqual(build_run.sweep(self.db, hosts={None, "hub"}), [])
        self.assertTrue(work.is_dir())
        self.assertEqual(build_run.sweep(self.db, hosts={"work"}), [str(work)])

    def test_an_open_item_keeps_the_worktree(self):
        work = self.blocked()
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue(work.is_dir())
        self.assertNotEqual(self.branches(), "")

    def test_a_session_that_holds_the_tree_during_the_sweep_keeps_it(self):
        """Review of build/sd-2103: a hold registered after the sweep's first check still keeps the tree."""
        work = self.blocked()
        self.done()
        read = build_run.kept_files

        def arriving(*args, **kwargs):
            sessions.beat(self.db, "session-other", machine=this_host(), cwd=None,
                          found=sessions.worktrees([str(work)]))
            return read(*args, **kwargs)

        with patch_family(build_run, "kept_files", arriving):
            self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue(work.is_dir())

    def test_a_sweep_whose_lock_is_lost_at_the_commit_keeps_the_tree(self):
        """Class pass, build/sd-2103: a lost satellite transaction proves no hold; the tree stays."""
        work = self.blocked()
        self.done()
        with patch_family(build_run, "transaction", lost_lock), self.assertRaises(remote.TransactionLost):
            build_run.sweep(self.db)
        self.assertTrue((work / ".git").is_file())

    def test_a_sweep_keeps_a_tree_an_ignored_file_reaches_after_the_clean_check(self):
        """Class pass: the clean check is read again once the tree is aside, before git deletes it."""
        work = self.blocked()
        self.done()
        exclude(work, "late.cfg\n")
        with patch_family(build_run, "kept_files", arriving_file(work / "late.cfg")):
            self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual((work / "late.cfg").read_text(), "mine\n")

    def test_a_hold_committed_after_the_sweep_moves_the_tree_keeps_it(self):
        """Review of build/sd-2103: a beat found under the tree's first name, committed once it is aside."""
        work = self.blocked()
        self.done()
        with patch_family(build_run, "_read", late_beat(self.db, work)):
            self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue((work / ".git").is_file())

    def test_a_hold_on_the_aside_name_a_crash_left_keeps_the_tree(self):
        """Class pass: a session that found the tree aside holds it by that name once it is put back."""
        work = self.blocked()
        self.done()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "move", str(work), str(aside))
        sessions.beat(self.db, "session-other", machine=this_host(), cwd=None,
                      found=sessions.worktrees([str(aside)]))
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue((work / ".git").is_file())

    def test_a_sweep_puts_back_a_tree_git_never_recorded_aside_and_removes_it(self):
        """Review of build/sd-2103: a move killed after its rename left git's record at the first name."""
        work = self.blocked()
        self.done()
        aside = Path(str(work) + build_run.ASIDE)
        os.rename(work, aside)
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(aside.exists() or work.exists())

    def test_a_sweep_whose_move_dies_after_the_rename_puts_the_tree_back(self):
        """Class pass: the move that fails is the one the sweep ran, so no later pass is needed."""
        work = self.blocked()
        self.done()
        with patch_family(build_run, "_read", killed_move(work)):
            self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue((work / ".git").is_file())
        self.assertTrue(registered(self.repo, work))

    def test_a_sweep_moves_no_tree_into_a_folder_in_the_way(self):
        """Class pass: git moves a tree into an existing folder, under its own name, where none looks."""
        work = self.blocked()
        self.done()
        aside = Path(str(work) + build_run.ASIDE)
        aside.mkdir()
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue((work / ".git").is_file())
        self.assertFalse((aside / work.name).exists())

    def test_a_sweep_repairs_a_tree_put_back_on_disk_but_recorded_aside(self):
        """Review of build/sd-2103: a put-back killed after its rename left git's record at the aside name."""
        work = self.blocked()
        self.done()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "move", str(work), str(aside))
        os.rename(aside, work)
        self.assertFalse(registered(self.repo, work))
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(aside.exists() or work.exists())

    def test_a_sweep_after_a_put_back_killed_at_its_repair_removes_the_tree(self):
        """Class pass: every state a killed put-back leaves is one the next pass recovers from."""
        work = self.blocked()
        self.done()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "move", str(work), str(aside))
        with patch_family(build_run, "_read", refused_once("repair")):
            self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue((work / ".git").is_file())
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(aside.exists() or work.exists())

    def test_a_tree_kept_after_a_put_back_killed_at_its_repair_is_repaired(self):
        """Class pass: the put-back on the way out of a removal that kept the tree is recovered the same."""
        work = self.blocked()
        self.done()
        exclude(work, "late.cfg\n")
        with patch_family(build_run, "kept_files", arriving_file(work / "late.cfg")), \
                patch_family(build_run, "_read", refused_once("repair", (work / "late.cfg").exists)):
            self.assertEqual(build_run.sweep(self.db), [])
        self.assertFalse(registered(self.repo, work), "the state the killed repair left")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue(registered(self.repo, work))
        self.assertEqual((work / "late.cfg").read_text(), "mine\n")

    def test_a_tree_half_removed_aside_is_put_back_and_kept(self):
        """Class pass: a `git worktree remove` killed mid-delete left part of the tree; it is no clean tree."""
        work = self.blocked()
        self.done()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "move", str(work), str(aside))
        tracked = support.git(aside, "ls-files", "--deduplicate").splitlines()[0]
        (aside / tracked).unlink()
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue(registered(self.repo, work))
        self.assertFalse(aside.exists())

    def test_what_a_killed_removal_left_aside_is_not_deleted(self):
        """Class pass: a folder at the aside name that is no worktree is no tree to put back or remove."""
        work = self.blocked()
        self.done()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "remove", str(work))
        aside.mkdir()
        (aside / "left.txt").write_text("mine\n")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual((aside / "left.txt").read_text(), "mine\n")
        self.assertFalse(work.exists())

    def test_a_sweep_puts_back_a_tree_a_crash_left_aside_and_removes_it(self):
        """Class pass: a sweep that died between the move aside and the remove left the tree aside."""
        work = self.blocked()
        self.done()
        aside = Path(str(work) + build_run.ASIDE)
        support.git(self.repo, "worktree", "move", str(work), str(aside))
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(aside.exists() or work.exists())

    def test_a_dirty_or_held_or_open_worktree_is_kept(self):
        work = self.blocked()
        self.done()
        (work / "stray.txt").write_text("x")
        self.assertEqual(build_run.sweep(self.db), [])
        (work / "stray.txt").unlink()
        sessions.beat(self.db, "session-other", machine=this_host(), cwd=None,
                      found=sessions.worktrees([str(work)]))
        self.assertEqual(build_run.sweep(self.db), [])
        self.db.execute("DELETE FROM state WHERE kind = 'heartbeat'")
        self.db.execute("UPDATE runner_run SET released_at = NULL")
        self.db.commit()
        self.assertEqual(build_run.sweep(self.db), [], "an unreleased run still owns it")
        self.assertTrue(work.is_dir())

    def test_an_ignored_file_keeps_the_worktree(self):
        """Lane review: `git worktree remove` deletes ignored files, and plain `status --porcelain` omits them."""
        work = self.blocked()
        self.done()
        exclude(work, ".env\n")
        (work / ".env").write_text("TOKEN=change-me\n")
        self.assertEqual(support.git(work, "status", "--porcelain"), "", "the plain read sees a clean tree")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual((work / ".env").read_text(), "TOKEN=change-me\n")
        self.assertNotEqual(self.branches(), "")

    def test_no_place_in_a_cargo_target_makes_a_file_disposable(self):
        """Review of build/sd-1867, the class pass. The class: where an ignored file sits (a folder's name,
        a cache tag, a manifest beside it, cargo's lock) stood in for proof that the file itself can be
        rebuilt. Cargo records no list of its files, so each place cargo writes can hold the only copy of
        a local one. Every ignored file of a complete cargo target keeps the tree, row by row."""
        work = self.blocked()
        self.done()
        cargo(work, "", "crates/one")
        exclude(work, "target/\n")
        rows = {
            "CACHEDIR.TAG": CACHE_TAG,                              # the tag and the manifest
            ".rustc_info.json": "{}\n",                             # a cargo file name at the top
            ".env": "TOKEN=change-me\n",                            # a local file at the top
            "debug/.cargo-lock": "",                                # the lock itself
            "debug/captured-input.bin": "x",                        # a captured input in a locked profile
            "debug/deps/captured-input.bin": "x",                   # below a locked profile
            "debug/build/example-0a1b/out/captured-input.bin": "x",  # a build script's output folder
            "debug/incremental/captured-input.bin": "x",
            "example-triple/release/.cargo-lock": "",               # a target triple's profile
            "example-triple/release/captured-input.bin": "x",
        }
        for target in ("target", "crates/one/target"):
            for path, text in rows.items():
                (work / target / path).parent.mkdir(parents=True, exist_ok=True)
                (work / target / path).write_text(text)
        self.assertEqual(build_run.kept_files(("git",), str(work)).splitlines(),
                         sorted(f"!! {target}/{path}" for target in ("crates/one/target", "target")
                                for path in rows))
        # sd:10830, operator ruling 2026-11-27: the sweep alone, once every item is done and the head is
        # kept at refs/sd-swept, reads a target/ beside its Cargo.toml as rebuildable and removes the tree.
        self.assertEqual(build_run.kept_files(("git",), str(work), build_output=True), "")
        self.assertEqual(build_run.sweep(self.db), [str(work)])

    def test_a_folder_only_named_like_build_output_keeps_the_tree(self):
        """Review of build/sd-1867, the class: a folder's name alone made its ignored files disposable, so local
        files under any `target/`, `node_modules/` or `.venv/` went with the tree. No name decides."""
        work = self.blocked()
        self.done()
        exclude(work, "target/\nnode_modules/\n.venv/\n*.local\n")
        (work / "docs" / "target").mkdir(parents=True)
        (work / "docs" / "target" / "notes.local").write_text("mine\n")
        (work / "node_modules").mkdir()
        (work / "node_modules" / "patch.js").write_text("mine\n")
        (work / ".venv").mkdir()
        (work / ".venv" / "secrets.cfg").write_text("mine\n")
        self.assertEqual(build_run.kept_files(("git",), str(work)),
                         "!! .venv/secrets.cfg\n!! docs/target/notes.local\n!! node_modules/patch.js")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual((work / "docs" / "target" / "notes.local").read_text(), "mine\n")

    def test_the_sweep_keeps_ignored_config_beside_a_real_cache(self):
        """Lead ruling on build/sd-1867: a cache tag makes no folder build output, so a hand-edited config in
        one keeps the tree; a real cache (`__pycache__`) beside it changes nothing."""
        work = self.blocked()
        self.done()
        cargo(work)
        exclude(work, "target/\nconfig/\nout/\n__pycache__/\n")
        for folder in ("target", "config", "out"):
            (work / folder).mkdir()
            (work / folder / "CACHEDIR.TAG").write_text(CACHE_TAG)
        (work / "target" / ".rustc_info.json").write_bytes(b"x")
        (work / "__pycache__").mkdir()
        (work / "__pycache__" / "x.pyc").write_bytes(b"x")
        (work / "config" / "local.toml").write_text("mine\n")
        self.assertEqual(build_run.kept_files(("git",), str(work)).splitlines(), [
            "!! config/CACHEDIR.TAG", "!! config/local.toml", "!! out/CACHEDIR.TAG",
            "!! target/.rustc_info.json", "!! target/CACHEDIR.TAG"])
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual((work / "config" / "local.toml").read_text(), "mine\n")

    def test_a_tree_with_only_caches_is_swept(self):
        """pack sd:6979: a disposable cache is no reason to keep a tree; another ignored file still is."""
        work = self.blocked()
        self.done()
        exclude(work, "__pycache__/\n.ruff_cache/\n.env\n")
        (work / "lib" / "__pycache__").mkdir(parents=True)
        (work / "lib" / "__pycache__" / "x.pyc").write_bytes(b"x")
        (work / ".ruff_cache").mkdir()
        (work / ".ruff_cache" / "CACHEDIR.TAG").write_text("x")
        (work / ".env").write_text("TOKEN=change-me\n")
        self.assertEqual(build_run.sweep(self.db), [], "the .env keeps it")
        (work / ".env").unlink()
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(work.exists())

    def generated(self, *patterns):
        repos.set_declaration(self.db, self.repo, "generated", {"paths": list(patterns)})

    def test_a_declared_generated_path_goes_and_the_clean_tree_with_it(self):
        """sd:10752: the sweep deletes the paths the repo declares its tools write, then removes the tree."""
        work = self.blocked()
        self.done()
        exclude(work, ".ci/\n.venv-check/\n*.csproj\nreports/\n")
        (work / ".ci" / "bin").mkdir(parents=True)
        (work / ".ci" / "bin" / "launchctl").write_text("stub\n")
        (work / ".venv-check").mkdir()
        (work / ".venv-check" / ".gitignore").write_text("*\n")
        (work / "Assembly-CSharp-Editor.csproj").write_text("<x/>\n")
        (work / "reports").mkdir()
        (work / "reports" / "junit.xml").write_text("<x/>\n")
        self.assertEqual(build_run.sweep(self.db), [], "nothing declared: each keeps the tree")
        self.generated(".ci/bin/launchctl", ".venv-check/", "*.csproj", "reports/junit.xml")
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(work.exists())

    def test_a_nested_repository_under_a_declared_folder_goes_with_the_tree(self):
        """sd:15821: git lists a nested repository whole, so a gate's own clone under a declared folder kept the
        tree. A pattern that names files never takes a folder, whatever its last name matches."""
        work = self.blocked()
        self.done()
        exclude(work, ".ci/\nout/\n")
        for nested in (".ci/pack", "out"):
            support.git(self.repo, "init", "-q", str(work / nested))
        self.generated(".ci/", "out/*", "ou*")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual(build_run.kept_files(("git",), str(work), generated=(".ci/", "out/*", "ou*")), "!! out/")
        shutil.rmtree(work / "out")
        self.assertEqual(build_run.sweep(self.db), [str(work)])
        self.assertFalse(work.exists())

    def test_an_undeclared_ignored_file_keeps_the_tree_and_every_declared_path(self):
        """sd:10752: one ignored file the repo does not declare keeps the tree whole; nothing is deleted."""
        work = self.blocked()
        self.done()
        self.generated("reports/junit.xml", "*.csproj")
        exclude(work, "reports/\n*.csproj\n.env\n")
        (work / "reports").mkdir()
        (work / "reports" / "junit.xml").write_text("<x/>\n")
        (work / "reports" / "notes.xml").write_text("mine\n")
        (work / "sub").mkdir()
        (work / "sub" / "Hand.csproj").write_text("mine\n")
        self.assertEqual(build_run.sweep(self.db), [], "a glob matches the root alone, a path exactly")
        self.assertTrue((work / "reports" / "junit.xml").exists(), "nothing goes while the tree stays")
        (work / "reports" / "notes.xml").unlink()
        (work / "sub" / "Hand.csproj").unlink()
        (work / ".env").write_text("TOKEN=change-me\n")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual((work / ".env").read_text(), "TOKEN=change-me\n")
        self.assertTrue((work / "reports" / "junit.xml").exists())

    def stub(self, work):
        """A declared, ignored gate stub in `work`: the one file that would go with the tree."""
        exclude(work, ".ci/\n")
        (work / ".ci" / "bin").mkdir(parents=True)
        (work / ".ci" / "bin" / "launchctl").write_text("stub\n")
        self.generated(".ci/bin/launchctl")
        return work / ".ci" / "bin" / "launchctl"

    def test_a_tree_git_refuses_to_remove_keeps_its_declared_files(self):
        """sd:10752 class pass: a declared file goes only with its tree; a locked worktree loses nothing."""
        work = self.blocked()
        self.done()
        stub = self.stub(work)
        support.git(self.repo, "worktree", "lock", str(work))
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual(stub.read_text(), "stub\n")
        support.git(self.repo, "worktree", "unlock", str(work))
        self.assertEqual(build_run.sweep(self.db), [str(work)])

    def test_a_tree_off_its_branch_keeps_its_declared_files(self):
        """sd:10752 class pass: a detached HEAD off its branch keeps the tree, so no declared file goes."""
        work = self.blocked()
        self.done()
        stub = self.stub(work)
        support.git(work, "-c", "user.name=operator", "-c", "user.email=operator@example.test", "commit",
                    "--allow-empty", "-m", "ahead")
        support.git(work, "checkout", "--detach", "HEAD~1")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertEqual(stub.read_text(), "stub\n")

    def test_reading_what_keeps_a_tree_deletes_nothing(self):
        """sd:10752 class pass: `kept_files` only reads; git's own remove is the one delete."""
        work = self.blocked()
        stub = self.stub(work)
        (work / ".ci" / "bin" / "mine").write_text("x\n")
        self.assertEqual(build_run.kept_files(("git",), str(work), generated=(".ci/bin/launchctl",)),
                         "!! .ci/bin/mine")
        (work / ".ci" / "bin" / "mine").unlink()
        self.assertEqual(build_run.kept_files(("git",), str(work), generated=(".ci/bin/launchctl",)), "")
        self.assertEqual(stub.read_text(), "stub\n")

    def test_a_name_ending_in_a_unicode_line_end_still_keeps_the_tree(self):
        """sd:10752 ruling: git ends a status line at "\\n" alone; `splitlines` also cut at U+2028 and
        the like, so an undeclared name read as a declared one and its tree went."""
        work = self.blocked()
        self.stub(work)
        for end in (" ", " ", "\x85"):
            with self.subTest(end=repr(end)):
                odd = work / ".ci" / "bin" / f"launchctl{end}"
                odd.write_text("x\n")
                self.assertEqual(build_run.kept_files(("git",), str(work), generated=(".ci/bin/launchctl",)),
                                 f"!! .ci/bin/launchctl{end}")
                odd.unlink()

    def test_a_declared_path_behind_a_symlink_is_not_followed(self):
        """sd:10752: a declared path whose folder links outside the tree deletes nothing there."""
        work = self.blocked()
        self.done()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "junit.xml").write_text("keep\n")
        (work / "reports").symlink_to(outside, target_is_directory=True)
        exclude(work, "reports\n")
        self.generated("reports/junit.xml", "reports")
        build_run.sweep(self.db)
        self.assertEqual((outside / "junit.xml").read_text(), "keep\n")

    def test_a_generated_declaration_out_of_shape_is_refused(self):
        value: Any
        for value in ({"paths": ["/etc/passwd"]}, {"paths": ["../x"]}, {"paths": ["a/../b"]}, {"paths": [".git/x"]},
                      {"paths": ["a\nb"]}, {"paths": [""]}, {"paths": []}, {"paths": "x"}, {"paths": [1]},
                      {"paths": ["a\\b"]}, {"other": 1}, {"paths": ["x" * 300]}):
            with self.subTest(value=value), self.assertRaises(repos.RepoRefusal):
                repos.set_declaration(self.db, self.repo, "generated", value)

    def test_an_ignored_file_named_like_a_cache_still_keeps_the_tree(self):
        """Lane review of pack sd:6979: only a folder of that name is disposable, not a file."""
        work = self.blocked()
        exclude(work, ".pytest_cache\n")
        (work / ".pytest_cache").write_text("notes\n")
        self.assertEqual(build_run.kept_files(("git",), str(work)), "!! .pytest_cache")

    def test_a_kept_non_ascii_path_reads_as_its_name(self):
        """Lane review of 0e395efb, class pass: git quotes a non-ASCII path unless told not to; the kept
        line names the file, and a cache folder beside it is still disposable."""
        work = self.blocked()
        exclude(work, "__pycache__/\n")
        (work / "café" / "__pycache__").mkdir(parents=True)
        (work / "café" / "__pycache__" / "x.pyc").write_bytes(b"x")
        (work / "café" / "notes.txt").write_text("x\n")
        self.assertEqual(build_run.kept_files(("git",), str(work)), "?? café/notes.txt")

    def test_an_untracked_file_hidden_by_config_keeps_the_worktree(self):
        work = self.blocked()
        self.done()
        support.git(self.repo, "config", "status.showUntrackedFiles", "no")
        (work / "notes.txt").write_text("x")
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue((work / "notes.txt").exists())

    def test_a_locked_worktree_is_kept(self):
        work = self.blocked()
        self.done()
        support.git(self.repo, "worktree", "lock", str(work))
        self.assertEqual(build_run.sweep(self.db), [])
        self.assertTrue(work.is_dir())


class Archive(Case):
    """pack sd:8246: a run writes its logs to a local folder; the tick moves an ended run's files to the bulk root."""

    def test_the_default_local_root_is_the_state_folder(self):
        self.assertEqual(build_run.local_root({"HOME": "/home/operator"}),
                         Path("/home/operator/.local/state/sd/builds"))
        self.assertEqual(build_run.local_root({"XDG_STATE_HOME": "/state"}), Path("/state/sd/builds"))

    def test_an_ended_runs_quiet_files_move_and_the_row_names_the_new_log(self):
        self.press()
        ident, lead = self.bundle["id"], self.bundle["build"]
        local = self.root / "local"
        folder = build_run.log_dir(local, str(self.repo))
        folder.mkdir(parents=True)
        names = [f"{ident}.jsonl", f"{ident}.supervisor.log", f"sd-{lead}.title", f"sd-{lead}.body.md"]
        for name in [*names, "stray.log"]:
            (folder / name).write_text("x")
            os.utime(folder / name, (0, 0))
        self.db.execute("UPDATE runner_run SET log_path = ? WHERE id = ?", (str(folder / names[0]), ident))
        self.db.commit()
        self.assertEqual(build_run.archive(self.db, local, self.logs), [], "an open run's files stay")
        self.db.execute("UPDATE runner_run SET outcome = 'blocked' WHERE id = ?", (ident,))
        self.db.commit()
        # Review round 2: a blocked run holds its lease, and maybe live groups, until the reap releases it.
        self.assertEqual(build_run.archive(self.db, local, self.logs), [], "an unreleased run's files stay")
        self.db.execute("UPDATE runner_run SET released_at = ? WHERE id = ?", (build_run.now(), ident))
        self.db.commit()
        (folder / names[1]).touch()  # written just now: the supervisor may still be printing
        target = build_run.log_dir(self.logs, str(self.repo))
        moved = build_run.archive(self.db, local, self.logs)
        self.assertEqual(sorted(moved), sorted(str(target / name) for name in names if name != names[1]))
        self.assertEqual(sorted(path.name for path in folder.iterdir()), sorted([names[1], "stray.log"]))
        log = self.db.execute("SELECT log_path FROM runner_run WHERE id = ?", (ident,)).fetchone()[0]
        self.assertEqual(log, str(target / names[0]))

    def test_a_failed_row_update_keeps_the_local_log_for_the_next_tick(self):
        """Review round 1: the move deleted the local file before `log_path` changed, so a failed write left
        the row naming a file no later tick could find."""
        self.press()
        ident, local = self.bundle["id"], self.root / "local"
        folder = build_run.log_dir(local, str(self.repo))
        folder.mkdir(parents=True)
        log = folder / f"{ident}.jsonl"
        log.write_text("x")
        os.utime(log, (0, 0))
        self.db.execute("UPDATE runner_run SET outcome = 'done', released_at = ?, log_path = ? WHERE id = ?",
                        (build_run.now(), str(log), ident))
        self.db.commit()
        with patch_family(build_run, "transaction", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                build_run.archive(self.db, local, self.logs)
        self.assertTrue(log.exists(), "the local log stays until the row names the moved one")
        target = build_run.log_dir(self.logs, str(self.repo)) / log.name
        self.assertEqual(build_run.archive(self.db, local, self.logs), [str(target)])
        self.assertFalse(log.exists())
        self.assertEqual(self.db.execute("SELECT log_path FROM runner_run WHERE id = ?", (ident,)).fetchone()[0],
                         str(target))

    def test_a_resumed_supervisor_keeps_the_log_root_it_started_with(self):
        """Review round 2: a supervisor that execs in place keeps its child, which writes to the first image's
        files; the new image must read the same ones, and one from before pack sd:8246 used the bulk root."""
        self.press()
        ident, local = self.bundle["id"], self.root / "local"
        self.assertEqual(self.supervisor().state()["root"], str(self.logs))
        with patch_family(build_run, "local_root", return_value=local):
            self.assertEqual(build_run.resume_root(ident, self.logs), local, "a fresh start logs locally")
            for handed, root in ((resume_state(ident), self.logs), ({**resume_state(ident), "root": "/kept"},
                                                                     Path("/kept"))):
                with mock.patch.dict(os.environ, {build_run.RESUME_ENV: json.dumps(handed)}):
                    self.assertEqual(build_run.resume_root(ident, self.logs), root)
                    supervisor = self.supervisor(log_root=build_run.resume_root(ident, self.logs))
                self.assertEqual(supervisor.log, build_run.log_dir(root, str(self.repo)) / f"{ident}.jsonl")

    def ended(self, name: str) -> tuple[Path, Path]:
        """An ended, released run with one quiet local file `name`; (that file, where the archive puts it)."""
        self.press()
        local = self.root / "local"
        folder = build_run.log_dir(local, str(self.repo))
        folder.mkdir(parents=True)
        path = folder / name.format(run=self.bundle["id"], build=self.bundle["build"])
        path.write_text("x")
        os.utime(path, (0, 0))
        self.db.execute("UPDATE runner_run SET outcome = 'blocked', released_at = ?, log_path = ?, detail = ? "
                        "WHERE id = ?", (build_run.now(), str(path), f"refused; log {path}", self.bundle["id"]))
        self.db.commit()
        return path, build_run.log_dir(self.logs, str(self.repo)) / path.name

    def test_a_runs_review_waits_for_every_run_of_its_build(self):
        """Class pass on build/sd-1726 (pack sd:10236): a resumed run reads the review and prior of the run it
        resumed, which the archive moved once that run alone was released. They wait as the build's files
        do: through the limit, through the resume, until its last run is released; the run's other files do not."""
        path, target = self.ended("{run}.review.out")
        prior, errors = path.with_name(path.name.replace("review", "prior")), path.with_name(path.name[:-3] + "err.out")
        for each in (prior, errors):
            each.write_text("x")
            os.utime(each, (0, 0))
        local = self.root / "local"
        self.db.execute("UPDATE runner_run SET outcome = ? WHERE id = ?", (build.RATE_LIMITED, self.bundle["id"]))
        self.db.commit()
        self.assertEqual(build_run.archive(self.db, local, self.logs), [str(target.with_name(errors.name))])
        resumed = "e" * 32
        self.db.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, "
                        "start_step, step, model, created_at, updated_at) SELECT ?, build, run + 1, repo, branch, "
                        "owner, work_path, retained_path, 'fixing', 'fixing', model, created_at, updated_at "
                        "FROM runner_run WHERE id = ?", (resumed, self.bundle["id"]))
        self.db.commit()
        self.assertEqual(build_run.archive(self.db, local, self.logs), [], "moved while the resumed run lives")
        self.assertTrue(path.exists() and prior.exists())
        self.db.execute("UPDATE runner_run SET outcome = 'done', released_at = ? WHERE id = ?",
                        (build_run.now(), resumed))
        self.db.commit()
        self.assertEqual(build_run.archive(self.db, local, self.logs),
                         [str(target.with_name(prior.name)), str(target)])
        self.assertFalse(path.exists() or prior.exists())

    def test_a_rate_limited_bundles_files_wait_for_its_resume(self):
        """Review of build/sd-1557: a usage limit releases the run and queues the bundle again; the archive
        moved its blockers file, so the resumed fix found none and reviewed again, charging another round."""
        path, target = self.ended("sd-{build}.blockers.json")
        paths = [path, *(path.with_name(f"sd-{self.bundle['build']}.{name}") for name in ("body.md", "title"))]
        for each in paths[1:]:
            each.write_text("x")
            os.utime(each, (0, 0))
        self.db.execute("UPDATE runner_run SET outcome = ? WHERE id = ?", (build.RATE_LIMITED, self.bundle["id"]))
        self.db.commit()
        self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [])
        self.assertTrue(all(each.exists() for each in paths), "the resume reads the local files")
        self.db.execute("UPDATE runner_run SET outcome = 'done' WHERE id = ?", (self.bundle["id"],))
        self.db.commit()
        self.assertEqual(sorted(build_run.archive(self.db, self.root / "local", self.logs)),
                         sorted(str(target.with_name(each.name)) for each in paths))

    def test_a_failed_lane_entrys_title_and_body_wait_while_its_item_is_open(self):
        """sd:12643: the lane skipped a build's entry, the tick ended its run `lane_failed`, and the archive took
        its title and body; `lane enqueue --build` then found none and the lead wrote the body by hand."""
        path, target = self.ended("sd-{build}.title")
        body = path.with_name(f"sd-{self.bundle['build']}.body.md")
        body.write_text("x")
        os.utime(body, (0, 0))
        self.db.execute("UPDATE runner_run SET outcome = 'lane_failed' WHERE id = ?", (self.bundle["id"],))
        self.db.commit()
        self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [])
        self.assertTrue(path.exists() and body.exists(), "`lane enqueue --build` reads the local files")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = (SELECT item FROM build WHERE id = ?)",
                        (self.bundle["build"],))
        self.db.commit()
        self.assertEqual(sorted(build_run.archive(self.db, self.root / "local", self.logs)),
                         sorted(str(target.with_name(each.name)) for each in (path, body)))

    def test_notes_and_end_messages_name_the_archived_log(self):
        """sd:8275: the move rewrote only `log_path`; a note or end message still named the local file it removed."""
        path, target = self.ended("{run}.jsonl")
        item = self.items[0]
        add_note(self.db, item, "action", f"Build blocked: refused; log {path}. Look at the log.")
        self.db.execute("UPDATE build SET result = ? WHERE id = ?", (f"refused; log {path}",
                                                                           self.bundle["build"]))
        self.db.commit()
        self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [str(target)])
        bodies = [row[0] for row in self.db.execute("SELECT body FROM note WHERE item = ?", (item,))]
        self.assertNotIn(str(path), "\n".join(bodies))
        self.assertIn(f"Build blocked: refused; log {target}. Look at the log.", bodies)
        for sql in ("SELECT detail FROM runner_run WHERE id = ?", "SELECT result FROM build WHERE id = ?"):
            key = self.bundle["id"] if "runner_run" in sql else self.bundle["build"]
            self.assertEqual(self.db.execute(sql, (key,)).fetchone()[0], f"refused; log {target}")

    def test_a_hung_bulk_root_does_not_stall_the_tick(self):
        """sd:8275: the copy ran on the tick's thread, so a hung network mount held dispatch past its timer."""
        path, target = self.ended("{run}.jsonl")
        release = threading.Event()
        self.addCleanup(release.set)

        def hung(*_args, **_kwargs):
            release.wait(30)
            raise OSError("the mount came back too late")

        with mock.patch.object(build_run.shutil, "copy2", side_effect=hung):
            started = time.monotonic()
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs, deadline=0.3), [])
            self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(path.exists(), "a copy that did not finish leaves the local file")
        self.assertEqual(self.db.execute("SELECT log_path FROM runner_run WHERE id = ?",
                                         (self.bundle["id"],)).fetchone()[0], str(path))
        release.set()
        self.join_archive_workers()
        self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [str(target)])

    @staticmethod
    def join_archive_workers():
        for worker in threading.enumerate():
            if worker.name == "sd-build-archive":
                worker.join(5)

    def test_a_tick_starts_no_copy_while_an_earlier_one_runs(self):
        """sd:8275 lane round 1: a copy past the deadline kept running, and the next tick started a second
        copy of the same file to the same destination: two writers, each opening it with truncation."""
        path, target = self.ended("{run}.jsonl")
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def hung(source, destination, *_args, **_kwargs):
            calls.append(destination)
            release.wait(30)
            raise OSError("the mount came back too late")

        with mock.patch.object(build_run.shutil, "copy2", side_effect=hung):
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs, deadline=0.3), [])
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs, deadline=0.3), [])
            self.assertEqual(len(calls), 1, "a tick that finds a copy in flight starts no other")
            release.set()
            self.join_archive_workers()
        self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [str(target)])
        self.assertEqual(target.read_text(), "x")
        self.assertFalse(path.exists())

    def test_a_copy_past_the_deadline_lands_while_the_tick_waits(self):
        """sd:8339: the tick exited at the 20 s deadline and killed its copier, so a longer copy never landed.
        `archive_wait` gives it the rest of the tick; the next tick collects the copy."""
        path, target = self.ended("{run}.jsonl")
        real = shutil.copy2

        def slow(source, destination, *args, **kwargs):
            time.sleep(0.6)
            return real(source, destination, *args, **kwargs)

        with mock.patch.object(build_run.shutil, "copy2", side_effect=slow):
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs, deadline=0.1), [])
            build_run.archive_wait(5)
        self.assertEqual(target.read_text(), "x")
        with mock.patch.object(build_run.shutil, "copy2", side_effect=OSError("no copy expected")):
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [str(target)])
        self.assertFalse(path.exists())

    def test_a_file_a_killed_copier_left_goes_after_the_others(self):
        """sd:8339: a file whose copy outlasts every tick restarted first each time and held the files after it."""
        path, target = self.ended("{run}.jsonl")
        later = path.with_name(f"{self.bundle['id']}.supervisor.log")
        later.write_text("y")
        os.utime(later, (0, 0))
        target.parent.mkdir(parents=True)
        target.with_name(f".{target.name}.1.part").write_text("half")
        release = threading.Event()
        self.addCleanup(release.set)
        real = shutil.copy2

        def stuck(source, destination, *args, **kwargs):
            if Path(source) == path:
                release.wait(30)
                raise OSError("still too slow")
            return real(source, destination, *args, **kwargs)

        with mock.patch.object(build_run.shutil, "copy2", side_effect=stuck):
            moved = build_run.archive(self.db, self.root / "local", self.logs, deadline=0.5)
            release.set()
            self.join_archive_workers()
        self.assertEqual(moved, [str(target.with_name(later.name))])

    def test_a_retrys_new_body_survives_the_archive(self):
        """sd:8826: the body moved once every run of its build ended; a retry that started and wrote a
        new body while the copy ran lost it to the unlink after the copy."""
        path, target = self.ended("sd-{build}.body.md")
        real = shutil.copy2

        def retried(source, destination, *args, **kwargs):
            real(source, destination, *args, **kwargs)
            with contextlib.closing(connect(self.database)) as other, other:
                other.execute("INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, "
                              "retained_path, created_at, updated_at) SELECT 'retry', build, run + 1, "
                              "repo, branch, owner, work_path, retained_path, created_at, updated_at "
                              "FROM runner_run WHERE id = ?", (self.bundle["id"],))
            path.write_text("## Summary\n\nthe retry's body\n")

        with mock.patch.object(build_run.shutil, "copy2", side_effect=retried):
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [])
        self.assertEqual(path.read_text(), "## Summary\n\nthe retry's body\n")

    def test_a_source_rewritten_mid_copy_leaves_no_torn_copy(self):
        """sd:8989: the copy of a source rewritten mid-copy stayed in place, and its size and mtime could match
        the new source, so the next tick's `_same_copy` took the torn copy as finished and removed the source."""
        path, target = self.ended("sd-{build}.body.md")

        def torn(source, destination, *args, **kwargs):
            Path(source).write_text("new")
            Path(destination).write_text("old")  # the old bytes, as long as the new source
            shutil.copystat(source, destination)

        with mock.patch.object(build_run.shutil, "copy2", side_effect=torn):
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [])
        self.assertFalse(target.exists(), "a copy whose source moved is removed")
        os.utime(path, (0, 0))
        self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [str(target)])
        self.assertEqual(target.read_text(), "new")

    @staticmethod
    def landed_copy_stat(target: Path, landed):
        """Patch `Path.stat` so a stat of `target` once its copy landed calls `landed()` instead."""
        real = Path.stat

        def stat(self_, *args, **kwargs):
            if self_ == target and os.path.exists(target):
                return landed()
            return real(self_, *args, **kwargs)

        return mock.patch.object(Path, "stat", stat)

    def test_a_bulk_io_error_after_the_copy_keeps_the_local_file(self):
        """sd:8826 lane round 1: the tick checked the copy with `target.stat()` outside the worker, so an
        I/O error from the bulk root escaped and aborted the tick."""
        path, target = self.ended("sd-{build}.body.md")

        def failed():
            raise OSError(5, "Input/output error")

        with self.landed_copy_stat(target, failed):
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [])
        self.assertTrue(path.exists(), "an unread copy leaves the local file")
        self.assertEqual(self.db.execute("SELECT log_path FROM runner_run WHERE id = ?",
                                         (self.bundle["id"],)).fetchone()[0], str(path))

    def test_a_bulk_stall_after_the_copy_keeps_the_tick_in_its_deadline(self):
        """sd:8826 lane round 1: the tick's `target.stat()` after the copy hung on a stalled bulk root, past
        the worker's deadline."""
        path, target = self.ended("sd-{build}.body.md")
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled():
            release.wait(30)
            raise OSError(5, "Input/output error")

        result: list = []

        def run_tick():
            with contextlib.closing(connect(self.database)) as connection:  # a connection is one thread's
                result.append(build_run.archive(connection, self.root / "local", self.logs, deadline=0.3))

        with self.landed_copy_stat(target, stalled):
            tick = threading.Thread(target=run_tick, daemon=True)
            tick.start()
            tick.join(5)
            alive = tick.is_alive()
            release.set()
            tick.join(5)
            self.join_archive_workers()
        self.assertFalse(alive, "the tick returns within the worker's deadline")
        self.assertEqual(result, [[]])
        self.assertTrue(path.exists(), "a copy the worker could not check leaves the local file")

    def test_a_failed_copy_never_truncates_the_archived_log(self):
        """sd:8275 lane round 1: a copy opened the archive itself with truncation, so a late or failed copy
        could empty the one complete log after the rows named it and the local file went."""
        path, target = self.ended("{run}.jsonl")
        target.parent.mkdir(parents=True)
        target.write_text("the complete log")

        def broken(source, destination, *_args, **_kwargs):
            Path(destination).write_text("")  # opened with truncation, then the mount fails
            raise OSError("the mount went away")

        with mock.patch.object(build_run.shutil, "copy2", side_effect=broken):
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [])
        self.assertEqual(target.read_text(), "the complete log")
        self.assertTrue(path.exists())
        self.assertEqual(sorted(entry.name for entry in target.parent.iterdir()), [target.name],
                         "a failed copy leaves no partial file beside the archive")

    def test_a_killed_copiers_partial_file_goes(self):
        """sd:8275 lane round 1: a tick that exits at its deadline kills its copier mid-copy; its part file
        must not pile up beside the archive."""
        path, target = self.ended("{run}.jsonl")
        target.parent.mkdir(parents=True)
        stale = target.with_name(f".{target.name}.1.part")
        stale.write_text("half")
        self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [str(target)])
        self.assertEqual(sorted(entry.name for entry in target.parent.iterdir()), [target.name])

    def test_a_copy_an_earlier_tick_finished_is_collected_not_copied_again(self):
        """sd:8275 lane round 1: a copy done after its tick ended was copied again by every later tick; a slow
        mount then never caught up, and each copy reopened the archive."""
        path, target = self.ended("{run}.jsonl")
        target.parent.mkdir(parents=True)
        shutil.copy2(path, target)
        with mock.patch.object(build_run.shutil, "copy2", side_effect=OSError("no copy expected")):
            self.assertEqual(build_run.archive(self.db, self.root / "local", self.logs), [str(target)])
        self.assertFalse(path.exists())
        self.assertEqual(self.db.execute("SELECT log_path FROM runner_run WHERE id = ?",
                                         (self.bundle["id"],)).fetchone()[0], str(target))

    def test_an_unwritable_bulk_root_leaves_the_files_for_the_next_tick(self):
        self.press()
        local = self.root / "local"
        folder = build_run.log_dir(local, str(self.repo))
        folder.mkdir(parents=True)
        log = folder / f"{self.bundle['id']}.jsonl"
        log.write_text("x")
        os.utime(log, (0, 0))
        self.db.execute("UPDATE runner_run SET outcome = 'done', released_at = ?", (build_run.now(),))
        self.db.commit()
        self.logs.write_text("a file, not a folder")
        self.assertEqual(build_run.archive(self.db, local, self.logs), [])
        self.assertTrue(log.exists())


class Drafts(Case):
    """The draft supervisor and the tick's draft claim (pack sd:6361), with the fake `claude`."""

    def queue(self):
        self.items = [create_item(self.db, kind="task", title="Draft me", body={"text": "The capture's one line."},
                                  repo=str(self.repo), status="planning")]
        self.build = draft.queue_if_eligible(self.db, self.items[0], who="dashboard")
        assert self.build is not None

    def claimed(self):
        self.queue()
        run = draft.claim(self.db, owner="fixture", available=build.room(self.db, load=1.0, load_cap=40.0,
                                                                         interactive=[]))
        assert run is not None
        return run

    def drafter(self, ident, **options):
        options = {"beat_seconds": 0.2, "timeout": 30, "grace": 0.5, **options}
        return build_run.DraftSupervisor(self.db, ident, tools=self.tools, log_root=self.logs, environ=self.env,
                                         **options)

    def notes(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM note WHERE item = ? ORDER BY id", self.items)]

    def build_status(self):
        return self.db.execute("SELECT status FROM build WHERE id = ?", (self.build,)).fetchone()[0]

    def test_a_draft_run_writes_its_spec_and_questions(self):
        run = self.claimed()
        self.plan(claude=["draft"])
        ended = self.drafter(run["id"]).run()
        self.assertEqual(ended, {"run": run["id"], "outcome": "done", "questions": 1})
        notes = [note for note in self.notes() if note["session"] == f"draft:{run['id']}"]
        self.assertEqual([note["kind"] for note in notes], ["comment", "question"])
        self.assertTrue(notes[0]["body"].startswith("Draft spec:"))
        self.assertEqual(notes[1]["body"], "Which?\nOption: A (Recommended)\nOption: B")
        self.assertEqual((self.build_status(), self.statuses()), ("done", ["planning"]))
        row = build.run(self.db, run["id"])
        self.assertEqual((row["outcome"], row["step"], row["session_id"]), ("done", "drafting", "session-fixture"))
        cost = self.db.execute("SELECT * FROM cost WHERE pass = ?", (run["id"],)).fetchone()
        self.assertEqual((cost["usd"], cost["build"]), (0.31, self.build))
        prompt = self.calls("claude")[0]["argv"][1]
        self.assertIn(f"sd:{self.items[0]}", prompt)
        self.assertIn("The capture's one line.", prompt)

    def test_a_draft_run_survives_an_unreadable_registry(self):
        """Class pass: the draft walk shares `cost`, so it ends done with an unattributed row too."""
        (self.database.parent / "providers.yaml").write_bytes(b"\xff\xfe")
        run = self.claimed()
        self.plan(claude=["draft"])
        self.assertEqual(self.drafter(run["id"]).run(), {"run": run["id"], "outcome": "done", "questions": 1})
        cost = self.db.execute("SELECT provider, bill, usd FROM cost WHERE pass = ?", (run["id"],)).fetchone()
        self.assertEqual(tuple(cost), (None, None, 0.31))

    def test_a_draft_run_denies_write_tools(self):
        """Failure table, Drafting: the run holds the read tools only, and a denial writes nothing."""
        run = self.claimed()
        self.plan(claude=["draft-deny"])
        before = self.notes()
        ended = self.drafter(run["id"]).run()
        call = self.calls("claude")[0]
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--tools"):argv.index("--tools") + 4], ["--tools", "Read", "Grep", "Glob"])
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("auto", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual((argv[argv.index("--max-turns") + 1], argv[argv.index("--model") + 1]), ("60", "opus"))
        self.assertEqual(Path(call["cwd"]).resolve(), self.repo.resolve(), "it reads the repository's checkout")
        self.assertEqual(ended["outcome"], "blocked")
        self.assertIn("permission denied: Write", build.run(self.db, run["id"])["detail"])
        self.assertEqual((self.notes(), self.build_status(), self.statuses()), (before, "blocked", ["planning"]))

    def test_a_denied_read_keeps_the_drafts_reply(self):
        """sd:12173: the child holds read tools only, so a refused read voids nothing; the spec is written."""
        run = self.claimed()
        self.plan(claude=["draft-read-deny"])
        self.assertEqual(self.drafter(run["id"]).run(), {"run": run["id"], "outcome": "done", "questions": 1})
        self.assertEqual(self.build_status(), "done")

    def test_a_denied_read_in_a_failed_run_writes_nothing(self):
        """Lead review of sd:12173: the denial is forgiven only in a run that ended in success."""
        run = self.claimed()
        self.plan(claude=["draft-read-deny-error"])
        before = self.notes()
        self.assertEqual(self.drafter(run["id"]).run()["outcome"], "blocked")
        self.assertEqual((self.notes(), self.build_status()), (before, "blocked"))

    def test_an_unparsed_reply_writes_no_note(self):
        """Failure table, Write: a reply with no `## Spec` is no draft; the run ends blocked with its log."""
        run = self.claimed()
        self.plan(claude=["draft-bad"])
        before = self.notes()
        ended = self.drafter(run["id"]).run()
        self.assertEqual(ended["outcome"], "blocked")
        row = build.run(self.db, run["id"])
        self.assertIn(str(build_run.log_dir(self.logs, run["repo"]) / f"{run['id']}.jsonl"), row["detail"])
        self.assertEqual((self.notes(), self.build_status(), self.statuses()), (before, "blocked", ["planning"]))
        self.assertIsNone(row["released_at"], "held until the reap reads the supervisor gone")
        self.assertEqual(draft.reap(self.db, probe=GoneProbe(alive=False, group=False)), [])
        self.assertIsNotNone(build.run(self.db, run["id"])["released_at"])

    def test_a_usage_limit_requeues_the_draft_and_holds_this_host(self):
        """sd:9938: a draft's 429 ended it blocked (sd:9907 left `drafting` out). It queues again, with no
        block or followup, and this host drafts nothing until the limit's `resetsAt`."""
        run = self.claimed()
        self.plan(claude=["rate_limited"])
        ended = self.drafter(run["id"]).run()
        self.assertEqual((ended["outcome"], ended["retry"]), ("rate_limited", None))
        self.assertEqual((self.build_status(), self.statuses()), ("queued", ["planning"]))
        self.assertNotIn("action", [note["kind"] for note in self.notes()])
        self.assertIsNotNone(build.run(self.db, run["id"])["released_at"])
        reset = datetime.fromtimestamp(int((self.plans / "reset.txt").read_text()), UTC)
        until = reset.isoformat(timespec="seconds")
        self.assertEqual(writes.read_settings(self.db, ["build.rate_hold.hub"]), {"build.rate_hold.hub": until})
        room = build.room(self.db, load=1.0, load_cap=40.0, interactive=[])
        self.assertIsNone(draft.claim(self.db, owner="fixture", available=room), "no draft before the reset")
        later = (reset + timedelta(seconds=1)).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            room = build.room(self.db, load=1.0, load_cap=40.0, interactive=[])
        again = draft.claim(self.db, owner="fixture", available=room)
        assert again is not None
        self.assertEqual((again["build"], again["run"]), (self.build, 2), "the same draft, again")

    def test_a_hung_draft_is_killed_and_retried_once(self):
        """Failure table, Drafting: the bound kills the group; a fresh run retries once, then a followup blocks it."""
        run = self.claimed()
        self.plan(claude=["hang", "hang"])
        ended = self.drafter(run["id"], timeout=1.5).run()
        self.assertEqual(ended["outcome"], "timed_out")
        self.assertTrue(group_gone(build.run(self.db, run["id"])["builder_pgid"]))
        retry = build.run(self.db, ended["retry"])
        self.assertEqual((retry["step"], retry["run"], retry["session_id"]), ("claimed", 2, None))
        again = self.drafter(retry["id"], timeout=1.5).run()
        self.assertEqual((again["outcome"], again["retry"]), ("timed_out", None))
        self.assertEqual((self.build_status(), self.statuses()), ("blocked", ["planning"]))
        followups = [note["body"] for note in self.notes() if note["kind"] == "action"]
        self.assertEqual(len(followups), 1)
        self.assertIn("Draft blocked:", followups[0])
        self.assertEqual(draft.open_runs(self.db), [])

    def test_a_draft_run_keeps_its_child_through_a_hub_fault(self):
        """pack sd:8182: the draft supervisor shares the child and the beat, so it shares the fault."""
        run = self.claimed()
        self.plan(claude=["draft"])
        fired: list[str] = []
        real = build.beat

        def beat(connection, ident):
            if not fired:
                fired.append(ident)
                raise remote.HubUnreachable("hub.example.test", 8769, "timed out")
            return real(connection, ident)

        with patch_family(build, "beat", beat):
            ended = self.drafter(run["id"], beat_seconds=0.01).run()
        self.assertEqual(ended["outcome"], "done")

    def test_a_tick_claims_and_spawns_one_draft(self):
        self.queue()
        spawned: list[str] = []
        tick: dict[str, Any] = {"owner": "fixture", "spawn": spawned.append, "lane": lambda *_: None, "root": self.root / "worktrees",
                "load": 1.0, "load_cap": 40.0, "interactive": []}
        result = build_run.dispatch(self.db, **tick)
        self.assertEqual((result["claimed"], len(result["drafted"]), spawned), ([], 1, result["drafted"]))
        self.assertEqual(build_run.dispatch(self.db, **tick)["drafted"], [], "one draft at a time")
        self.assertEqual(build_run.dispatch(self.db, **{**tick, "load": None})["drafted"], [])

    def design(self):
        """A ready design item (`fields.work_kind = design`), pressed as Build is (sd:10096)."""
        item = create_item(self.db, kind="task", title="Design me", body={"text": "The design's one line."},
                           repo=str(self.repo), status="ready", fields={"work_kind": "design"})
        [queued] = build.queue(self.db, [item], who="operator")
        return item, queued

    def designed(self, mode):
        """The design item after its design run, the fake `claude` replying in `mode`."""
        item, _ = self.design()
        run = draft.claim(self.db, owner="fixture", available=build.room(self.db, load=1.0, load_cap=40.0,
                                                                         interactive=[]))
        assert run is not None
        self.items = [item]
        self.plan(claude=[mode])
        self.assertEqual(self.drafter(run["id"]).run()["outcome"], "done")
        self.assertIn("design page", self.calls("claude")[0]["argv"][1])
        return item

    def rides(self, item):
        return self.db.execute("SELECT id FROM build WHERE item = ? AND scope = ? AND status = 'queued'",
                               (item, build.SCOPE)).fetchall()

    def test_a_design_item_and_a_code_bundle_in_one_repo_both_claim_in_one_tick(self):
        """sd:10096: a design build took the repository's one bundle slot (`REPO_CAP`), so a code bundle
        waited behind it. A design item now runs a design run, no branch and the machine cap only, which
        claims in the same tick as the code bundle of its repository."""
        design, queued = self.design()
        self.assertEqual(queued["scope"], build.DRAFT)
        code = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready")
        build.queue(self.db, [code], who="operator")
        spawned: list[str] = []
        tick: dict[str, Any] = {"owner": "fixture", "spawn": spawned.append, "lane": lambda *_: None,
                                "root": self.root / "worktrees", "load": 1.0, "load_cap": 40.0, "interactive": []}
        result = build_run.dispatch(self.db, **tick)
        self.assertEqual((len(result["claimed"]), len(result["drafted"])), (1, 1))
        self.assertEqual([one["item"] for one in build.run(self.db, result["claimed"][0])["members"]], [code])
        self.assertEqual(build.run(self.db, result["drafted"][0])["branch"], f"draft/sd-{design}")
        self.assertEqual(item_state(self.db, design)["item"]["status"], "ready")

    def test_a_written_design_rides_the_next_code_bundle_and_never_leads_one(self):
        """sd:10096: a design with no question queues as a bundle row that takes no slot and joins the
        repository's next code bundle, whose brief commits it; alone it claims nothing."""
        design = self.designed("draft-plain")
        [note] = [note for note in self.notes() if note["kind"] == "comment" and (note["session"] or "").startswith("draft:")]
        self.assertTrue(note["body"].startswith("Design:\n\nProblem: x"), note["body"])
        self.assertEqual(len(self.rides(design)), 1)
        self.assertIsNone(build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                      root=self.root / "worktrees"))
        with patch_family(build, "bundle_max", return_value=1):
            bundle = self.press()
        members = [one["item"] for one in build.run(self.db, bundle["id"])["members"]]
        self.assertEqual(members, [self.items[0], design])
        brief = build_run.BRIEF.format(**self.supervisor(bundle["id"]).brief())
        self.assertIn("docs/work/<date>-<slug>/design.md", brief)
        self.assertIn(f"- sd:{design}:\n\nProblem: x", brief)

    def test_a_code_item_that_waits_on_its_design_builds_with_its_ride(self):
        """Review of sd:10096: a code item whose `blocked_by` names its design waited on the open design,
        and the written design's ride waited on a code bundle to join: neither ever built. A design whose
        ride is queued rides in the code item's bundle, so the press, pickup and the claim let it build."""
        design = self.designed("draft-plain")
        self.assertEqual(len(self.rides(design)), 1)
        code = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready",
                           fields={"blocked_by": [design]})
        build.queue(self.db, [code], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.assertEqual([one["item"] for one in build.run(self.db, bundle["id"])["members"]], [code, design])

    def test_a_code_item_pressed_with_its_written_design_builds_with_it(self):
        """Review of sd:10096: one press of a code item and the written design it waits on refused the code
        item, as the design's ride was not queued yet. Both queue, and one bundle takes both."""
        design = self.designed("draft-plain")
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE item = ? AND status = 'queued'", (design,))
        code = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready",
                           fields={"blocked_by": [design]})
        build.queue(self.db, [code, design], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.assertEqual([one["item"] for one in build.run(self.db, bundle["id"])["members"]], [code, design])

    def test_a_full_bundle_still_takes_the_design_its_code_waits_on(self):
        """Review of sd:10096: the bundle cap cut the queue at the first item past it, so a design queued
        after that cut left the bundle, though it takes no slot, and its code item built without it."""
        design = self.designed("draft-plain")
        self.db.execute("UPDATE build SET status = 'cancelled' WHERE item = ? AND status = 'queued'", (design,))
        code = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready",
                           fields={"blocked_by": [design]})
        other = create_item(self.db, kind="task", title="Build me too", repo=str(self.repo), status="ready")
        build.queue(self.db, [code, other, design], who="operator")
        with patch_family(build, "bundle_max", return_value=1):
            bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                 root=self.root / "worktrees")
        assert bundle is not None
        self.assertEqual([one["item"] for one in build.run(self.db, bundle["id"])["members"]], [code, design])

    def bound(self):
        """A claimed bundle of a code item and the written design it waits on: (code, design)."""
        design = self.designed("draft-plain")
        code = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready",
                           fields={"blocked_by": [design]})
        build.queue(self.db, [code], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.bundle, self.items = bundle, [code, design]
        return code, design

    def park_bundle(self):
        build.end(self.db, self.bundle["id"], "blocked", "3 review rounds left blockers: a.py:2 pin check")
        # The block holds the run until a reap reads its supervisor gone: release it as that reap does.
        self.db.execute("UPDATE runner_run SET released_at = created_at WHERE id = ?", (self.bundle["id"],))
        self.db.execute("UPDATE runner_lease SET released_at = (SELECT created_at FROM runner_run WHERE id = ?) "
                        "WHERE run = ?", (self.bundle["id"], self.bundle["id"]))

    def reclaimed(self):
        again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                            root=self.root / "worktrees")
        assert again is not None
        return [one["item"] for one in build.run(self.db, again["id"])["members"]]

    def test_a_retry_keeps_a_code_item_with_the_design_it_waits_on(self):
        """Class pass of sd:10096: Retry read the design as a member its lead waits on, so the design left
        to build alone, which a design never does, and the lead stayed ended. A design aboard the bundle
        is no dependency of it: Retry queues both, and the claim takes the bundle whole."""
        code, design = self.bound()
        self.park_bundle()
        queued = build.retry(self.db, self.bundle["build"], who="operator")["queued"]
        self.assertEqual([row["item"] for row in queued], [code, design])
        self.assertEqual(self.reclaimed(), [code, design])

    def test_build_by_item_retries_a_code_item_with_the_design_it_waits_on(self):
        """Class pass of sd:10096: `sd builds build` of the code item reads the same bundle Retry."""
        code, design = self.bound()
        self.park_bundle()
        queued = build.queue_again(self.db, [code], who="operator")
        self.assertEqual([row["item"] for row in queued], [code, design])
        self.assertEqual(self.reclaimed(), [code, design])

    def test_a_code_item_is_not_delivered_without_the_design_it_waits_on(self):
        """Class pass of sd:10096: the operator replaces the design's ruling while the bundle builds, so
        delivery leaves the design out. The code item that waits on it shipped alone. The run now blocks."""
        design = self.designed("draft")
        [asked] = [note for note in self.notes() if note["kind"] == "question"]
        add_note(self.db, design, "decision", f"Ruling on note #{asked['id']}: A")
        resolve_note(self.db, asked["id"])
        build.queue(self.db, [design], who="operator")
        code = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready",
                           fields={"blocked_by": [design]})
        build.queue(self.db, [code], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.bundle, self.items = bundle, [code, design]
        self.write_pr()
        (self.plans / "rule.json").write_text(json.dumps({"item": design, "body": f"Ruling on note #{asked['id']}: B"}))
        self.plan(claude=["rule"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])
        self.assertIn(f"sd:{code} waits on design sd:{design}, which this delivery leaves out",
                      build.run(self.db, bundle["id"])["detail"])

    def test_a_code_item_is_not_delivered_when_its_design_has_no_commit(self):
        """Class pass of sd:10096: the builder cites the code item and skips the design it waits on."""
        code, design = self.bound()
        self.write_pr()
        self.plan(claude=["skip-design"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])
        self.assertIn(f"sd:{code} waits on design sd:{design}, which this delivery leaves out",
                      build.run(self.db, self.bundle["id"])["detail"])

    def test_a_design_is_not_delivered_without_code(self):
        """Class pass of sd:10096: the builder commits the design alone, its code lead skipped. The lane
        refuses a branch of design records (`design_only_delivery`), and no reader of a delivery expects one
        with no code item: the run holds it, and Retry builds the code on the same branch."""
        code, design = self.bound()
        self.write_pr()
        self.plan(claude=["only-design"], sd_review=["clean"])
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])
        self.assertIn(f"the branch delivers only design sd:{design}", build.run(self.db, self.bundle["id"])["detail"])
        self.park_bundle()
        queued = build.retry(self.db, self.bundle["build"], who="operator")["queued"]
        self.assertEqual([row["item"] for row in queued], [code, design])

    def test_a_blocked_design_builds_again_after_its_code_bundle_ships(self):
        """Pack sd:10294: a design the builder skipped with an open question ended blocked, and its code
        bundle shipped. Retry refused, as the lead is done, and Build pressed it fresh, which refused a
        blocked item. Once ruled, Build queues its ride again."""
        design = self.designed("draft-plain")
        code = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready")
        build.queue(self.db, [code], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.assertEqual([one["item"] for one in build.run(self.db, bundle["id"])["members"]], [code, design])
        asked = add_note(self.db, design, "question", "Which shape?\nOption: A (Recommended)\nOption: B")
        self.assertTrue(build.enqueued(self.db, bundle["id"], [code]))
        self.assertEqual(item_state(self.db, design)["item"]["status"], "blocked")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (code,))  # the lane merged it
        with self.assertRaisesRegex(build.BuildRefused, f"question note #{asked}"):
            build.queue_again(self.db, [design], who="operator")
        self.assertEqual(item_state(self.db, design)["item"]["status"], "blocked", "the refusal writes nothing")
        add_note(self.db, design, "decision", f"Ruling on note #{asked}: A")
        resolve_note(self.db, asked)
        [ride] = build.queue_again(self.db, [design], who="operator")
        self.assertEqual((ride["item"], ride["status"], ride["scope"]), (design, "queued", build.SCOPE))
        self.assertEqual(item_state(self.db, design)["item"]["status"], "ready")

    def test_a_blocked_task_builds_again_only_once_its_question_is_answered(self):
        """Review of build/sd-1867: Build lifted a task its run blocked on a builder question to ready once
        its bundle shipped, and the press checks no question on a task, so it built before the answer."""
        first, second = (create_item(self.db, kind="task", title=f"Build me {n}", repo=str(self.repo),
                                     status="ready") for n in (1, 2))
        build.queue(self.db, [first, second], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        asked = add_note(self.db, second, "question", "Which shape?\nOption: A (Recommended)\nOption: B")
        self.assertTrue(build.enqueued(self.db, bundle["id"], [first]))
        self.assertEqual(item_state(self.db, second)["item"]["status"], "blocked")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (first,))  # the lane merged it
        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
            build.queue_again(self.db, [second], who="operator")
        self.assertEqual(item_state(self.db, second)["item"]["status"], "blocked", "the refusal writes nothing")
        add_note(self.db, second, "decision", f"Ruling on note #{asked}: A")
        [again] = build.queue_again(self.db, [second], who="operator")
        self.assertEqual((again["item"], again["status"]), (second, "queued"))

    def test_the_dashboard_press_builds_an_answered_item_its_bundle_left_blocked(self):
        """Review of build/sd-1867: only `queue_again` lifted a build's own block. The dashboard's dialog
        check (`_item`) and its press (`queue`) refused the item as blocked, answered or not."""
        first, second = (create_item(self.db, kind="task", title=f"Build me {n}", repo=str(self.repo),
                                     status="ready") for n in (1, 2))
        build.queue(self.db, [first, second], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        asked = add_note(self.db, second, "question", "Which shape?\nOption: A (Recommended)\nOption: B")
        self.assertTrue(build.enqueued(self.db, bundle["id"], [first]))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (first,))  # the lane merged it
        for check in (lambda: build._item(self.db, second), lambda: build.queue(self.db, [second], who="dashboard")):
            with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
                check()
        self.assertEqual(item_state(self.db, second)["item"]["status"], "blocked", "the refusal writes nothing")
        add_note(self.db, second, "decision", f"Ruling on note #{asked}: A")
        build._item(self.db, second)
        [again] = build.queue(self.db, [second], who="dashboard")
        self.assertEqual((again["item"], again["status"]), (second, "queued"))
        self.assertEqual(item_state(self.db, second)["item"]["status"], "ready")

    def test_the_dashboard_press_leaves_a_retryable_bundles_block(self):
        """Class pass of build/sd-1867: a member whose bundle Retry still takes keeps its block on a
        press: a fresh build would leave the bundle's branch behind."""
        first, second = (create_item(self.db, kind="task", title=f"Build me {n}", repo=str(self.repo),
                                     status="ready") for n in (1, 2))
        build.queue(self.db, [first, second], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        lead = build.run(self.db, bundle["id"])["build"]
        self.db.execute("UPDATE build SET status = 'blocked', result = ? WHERE id = ? OR parent = ?",
                        (f"build run {bundle['id']} ended", lead, lead))
        for item in (first, second):
            writes.transition(self.db, item, "blocked", who="build", reason=f"build run {bundle['id']} ended")
        with self.assertRaisesRegex(build.BuildRefused, "is blocked"):
            build.queue(self.db, [second], who="dashboard")

    def test_build_keeps_an_operator_block_newer_than_its_run(self):
        """Review of build/sd-1867: Build lifted any blocked item whose newest build ended blocked, so an
        operator's later block went too. Only the build's own block, still the item's latest, lifts."""
        first, second = (create_item(self.db, kind="task", title=f"Build me {n}", repo=str(self.repo),
                                     status="ready") for n in (1, 2))
        build.queue(self.db, [first, second], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        asked = add_note(self.db, second, "question", "Which shape?\nOption: A (Recommended)\nOption: B")
        self.assertTrue(build.enqueued(self.db, bundle["id"], [first]))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (first,))  # the lane merged it
        add_note(self.db, second, "decision", f"Ruling on note #{asked}: A")
        writes.transition(self.db, second, "ready", who="operator")
        writes.transition(self.db, second, "blocked", who="operator", reason="hold for the vendor")
        with self.assertRaises(build.BuildRefused):
            build.queue_again(self.db, [second], who="operator")
        self.assertEqual(item_state(self.db, second)["item"]["status"], "blocked", "the operator's block stays")

    def test_a_later_run_of_the_bundle_does_not_hide_the_blocking_question(self):
        """Review of build/sd-1867: Build read questions from the bundle's newest run. A lane Fix claims
        the bundle again after the run that blocked a skipped task, so its question went unread and the
        task built unanswered. Questions are read from the run that blocked the item."""
        first, second = (create_item(self.db, kind="task", title=f"Build me {n}", repo=str(self.repo),
                                     status="ready") for n in (1, 2))
        build.queue(self.db, [first, second], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        asked = add_note(self.db, second, "question", "Which shape?\nOption: A (Recommended)\nOption: B")
        self.assertTrue(build.enqueued(self.db, bundle["id"], [first]))
        self.assertEqual(item_state(self.db, second)["item"]["status"], "blocked")
        lead = build.run(self.db, bundle["id"])["build"]
        fix = build._open_run(self.db, lead, repo=str(self.repo), owner="fixture", step="claimed",
                              model="fixture", work=self.root / "worktrees" / "fix",
                              stamp="2999-01-01T00:00:00Z", builds=[lead])  # the Fix's claim, since ended
        self.db.execute("UPDATE runner_run SET outcome = 'done', released_at = ? WHERE id = ?", (build.clock(), fix))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (build.clock(), fix))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (first,))  # the lane merged it
        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
            build.queue_again(self.db, [second], who="operator")
        self.assertEqual(item_state(self.db, second)["item"]["status"], "blocked", "the refusal writes nothing")

    def test_a_rebuild_claimed_at_the_block_stamp_does_not_hide_the_question(self):
        """Class pass of build/sd-1867: Build found the run that blocked an item by time, so a lane rebuild
        claimed in the block's own second read as that run and hid the question. The block's reason names
        its run, and that run is the one read."""
        first, second = (create_item(self.db, kind="task", title=f"Build me {n}", repo=str(self.repo),
                                     status="ready") for n in (1, 2))
        build.queue(self.db, [first, second], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        self.db.execute("UPDATE runner_run SET created_at = '2000-01-01T00:00:00Z' WHERE id = ?", (bundle["id"],))
        asked = add_note(self.db, second, "question", "Which shape?\nOption: A (Recommended)\nOption: B")
        self.db.execute("UPDATE note SET timestamp = '2000-01-01T00:00:01Z' WHERE id = ?", (asked,))
        self.assertTrue(build.enqueued(self.db, bundle["id"], [first]))
        lead = build.run(self.db, bundle["id"])["build"]
        ended = self.db.execute("SELECT ended FROM build WHERE item = ? AND status = 'blocked'",
                                (second,)).fetchone()[0]
        fix = build._open_run(self.db, lead, repo=str(self.repo), owner="fixture", step="claimed",
                              model="fixture", work=self.root / "worktrees" / "fix", stamp=ended, builds=[lead])
        self.db.execute("UPDATE runner_run SET outcome = 'done', released_at = ? WHERE id = ?", (build.clock(), fix))
        self.db.execute("UPDATE runner_lease SET released_at = ? WHERE run = ?", (build.clock(), fix))
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (first,))  # the lane merged it
        with self.assertRaisesRegex(build.BuildRefused, f"waits on question note #{asked}"):
            build.queue_again(self.db, [second], who="operator")
        self.assertEqual(item_state(self.db, second)["item"]["status"], "blocked", "the refusal writes nothing")

    def test_a_block_that_names_no_run_reads_every_question(self):
        """Class pass of build/sd-1867: a build block whose reason names no run of its bundle has no run to
        read questions from, so no time stands in for one: every pending question holds the Build."""
        self.assertEqual(build._blocking_run(self.db, 1, "refused; not built"), None)
        self.assertEqual(build._blocking_run(self.db, 1, "build run " + "f" * 32 + " ended"), None,
                         "a run id no run of this bundle holds")

    def test_build_reads_every_pending_question_before_a_fresh_build(self):
        """sd:13626, reversing the lane review of build/sd-1867: an unrelated question asked before the press
        still waits on the operator, so its builder would only skip the item; the press refuses until it is
        resolved, and the rebuild after the run's own question waits for that ruling."""
        first, second = (create_item(self.db, kind="task", title=f"Build me {n}", repo=str(self.repo),
                                     status="ready") for n in (1, 2))
        older = add_note(self.db, second, "question", "Unrelated?\nOption: A (Recommended)\nOption: B")
        self.db.execute("UPDATE note SET timestamp = ? WHERE id = ?", ("2000-01-01T00:00:00Z", older))
        with self.assertRaisesRegex(build.BuildRefused, f"item {second} waits on question note #{older}"):
            build.queue(self.db, [first, second], who="operator")
        resolve_note(self.db, older)
        build.queue(self.db, [first, second], who="operator")
        bundle = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                             root=self.root / "worktrees")
        assert bundle is not None
        asked = add_note(self.db, second, "question", "Which shape?\nOption: A (Recommended)\nOption: B")
        self.assertTrue(build.enqueued(self.db, bundle["id"], [first]))
        self.assertEqual(item_state(self.db, second)["item"]["status"], "blocked")
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (first,))  # the lane merged it
        add_note(self.db, second, "decision", f"Ruling on note #{asked}: A")
        [again] = build.queue_again(self.db, [second], who="operator")
        self.assertEqual((again["item"], again["status"]), (second, "queued"))

    def test_a_code_item_still_waits_on_a_design_with_no_ride(self):
        """The ride exemption reads a queued ride only: a design not yet written still holds its code item."""
        design, _ = self.design()
        code = create_item(self.db, kind="task", title="Build me", repo=str(self.repo), status="ready",
                           fields={"blocked_by": [design]})
        with self.assertRaisesRegex(build.BuildRefused, f"waits on sd:{design}"):
            build.queue(self.db, [code], who="operator")

    def test_a_design_question_holds_its_ride_until_ruled_and_again_once_withdrawn(self):
        """sd:10096 failure table: a design with an open question queues no ride; a ruling lets Build
        queue it; a withdrawn ruling reopens the question, and the claim leaves the ride out."""
        design = self.designed("draft")
        self.assertEqual(self.rides(design), [])
        [asked] = [note for note in self.notes() if note["kind"] == "question"]
        with self.assertRaisesRegex(build.BuildRefused, f"waits on design question note #{asked['id']}"):
            build.queue(self.db, [design], who="operator")
        ruling = add_note(self.db, design, "decision", f"Ruling on note #{asked['id']}: A")
        [ride] = build.queue(self.db, [design], who="operator")
        self.assertEqual(ride["scope"], build.SCOPE)
        add_note(self.db, design, "decision", f"Withdrawn: ruling #{ruling} on note #{asked['id']}")
        bundle = self.press()
        self.assertEqual([one["item"] for one in build.run(self.db, bundle["id"])["members"]], self.items)
        self.assertEqual(len(self.rides(design)), 1)

    def test_a_queued_ride_holds_no_auto_pickup(self):
        """Review of sd:10096: auto-pickup queues nothing while a build waits for the claim; a ride row
        waits for a code bundle, so it held every pickup of the host."""
        design = self.designed("draft-plain")
        self.assertEqual(len(self.rides(design)), 1)
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        code = create_item(self.db, kind="task", title="Pick me", repo=str(self.repo), status="ready")
        self.assertEqual(build.pickup(self.db, build.room(self.db, load=1.0, load_cap=40.0, interactive=[])),
                         [code])

    def test_the_brief_leaves_out_a_withdrawn_ruling(self):
        """Review of sd:10096: a withdrawn ruling is no instruction for the committed design."""
        design = self.designed("draft")
        [asked] = [note for note in self.notes() if note["kind"] == "question"]
        first = add_note(self.db, design, "decision", f"Ruling on note #{asked['id']}: A")
        add_note(self.db, design, "decision", f"Withdrawn: ruling #{first} on note #{asked['id']}")
        add_note(self.db, design, "decision", f"Ruling on note #{asked['id']}: B")
        build.queue(self.db, [design], who="operator")
        bundle = self.press()
        brief = build_run.BRIEF.format(**self.supervisor(bundle["id"]).brief())
        self.assertIn(f"Ruling on note #{asked['id']}: B", brief)
        self.assertNotIn(f"Ruling on note #{asked['id']}: A", brief)

    def test_a_design_run_queues_no_ride_the_press_would_refuse(self):
        """Class pass of sd:10096: the ride a design run queues is a press, so it passes the press's checks:
        a dependency named while the run wrote holds it, with a note, and Build queues it later."""
        item, _ = self.design()
        run = draft.claim(self.db, owner="fixture", available=build.room(self.db, load=1.0, load_cap=40.0,
                                                                         interactive=[]))
        assert run is not None
        # Named after the claim: one named before it now holds the claim itself (lane review of sd:11231).
        other = create_item(self.db, kind="task", title="First", repo=str(self.repo), status="ready")
        self.db.execute("UPDATE item SET fields = json_set(fields, '$.blocked_by', json_array(?)) WHERE id = ?",
                        (other, item))
        self.items = [item]
        self.plan(claude=["draft-plain"])
        self.assertEqual(self.drafter(run["id"]).run()["outcome"], "done")
        self.assertEqual(self.rides(item), [])
        self.assertIn(f"Design written; no build queued: item {item} ", self.notes()[-1]["body"])

    def test_a_design_moved_to_another_repo_during_its_run_writes_nothing(self):
        """Review of sd:10096: the run read the old repository, so its design fits that one. Written and
        queued under the item's new repository, that repository's next bundle committed it. The run
        blocks and writes no design and no ride."""
        item, _ = self.design()
        run = draft.claim(self.db, owner="fixture", available=build.room(self.db, load=1.0, load_cap=40.0,
                                                                         interactive=[]))
        assert run is not None
        self.items = [item]
        self.plan(claude=["draft-plain"])
        moved = str(self.repo) + "-moved"
        upsert_repo(self.db, moved, remote="https://github.com/fixture/moved.git", managed=1)
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (moved, item))
        ended = self.drafter(run["id"]).run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertIn("moved to", build.run(self.db, run["id"])["detail"])
        self.assertEqual(self.rides(item), [])
        self.assertFalse([note for note in self.notes() if note["body"].startswith(draft.DESIGN)])

    def test_a_design_written_for_another_repo_rides_nothing_after_a_move(self):
        """Review of sd:10096: a design written in its old repository read as the item's design after the
        item moved, so it rode the new repository's bundle and closed with the old one's design. A design
        fits the repository its run read: after a move the item has none and runs again."""
        design = self.designed("draft-plain")
        self.assertIsNotNone(draft.design(self.db, design))
        moved = str(self.repo) + "-moved"
        upsert_repo(self.db, moved, remote="https://github.com/fixture/moved.git", managed=1)
        self.db.execute("UPDATE item SET repo = ? WHERE id = ?", (moved, design))
        self.assertIsNone(draft.design(self.db, design))
        self.assertEqual(build_run.Supervisor.designs(mock.Mock(db=self.db), [design]), "")
        [ride] = self.rides(design)
        build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                    root=self.root / "worktrees")
        row = self.db.execute("SELECT status, result FROM build WHERE id = ?", (ride["id"],)).fetchone()
        self.assertEqual(row["status"], "blocked", "the ride of a design written elsewhere joins no bundle")
        self.assertIn("no design written for", row["result"])

    def test_a_design_whose_ruling_is_replaced_after_the_claim_is_not_delivered(self):
        """Review of sd:10096: the operator replaces the ruling while the bundle builds. A ruling still
        stands, so the question waits on nothing, but the brief carried the old one: the enqueue leaves the
        design out, and the brief of a later run carries the new ruling."""
        design = self.designed("draft")
        [asked] = [note for note in self.notes() if note["kind"] == "question"]
        add_note(self.db, design, "decision", f"Ruling on note #{asked['id']}: A")
        resolve_note(self.db, asked["id"])
        build.queue(self.db, [design], who="operator")
        self.press()
        self.items = [self.items[0], design]
        self.write_pr()
        (self.plans / "rule.json").write_text(json.dumps({"item": design, "body": f"Ruling on note #{asked['id']}: B"}))
        self.plan(claude=["rule"], sd_review=["clean"])
        self.assert_stale_design_held(design)

    def test_two_designs_in_one_file_do_not_reach_review(self):
        """Review of sd:10096: two designs with one title closed from one design.md that kept only one.
        Each design item the branch closes needs a design.md of its own, whose front matter names it."""
        first = self.designed("draft-plain")
        second = self.designed("draft-plain")
        self.press()
        self.assertEqual([one["item"] for one in build.run(self.db, self.bundle["id"])["members"]],
                         [self.items[0], first, second])
        self.items = [self.items[0], first, second]
        self.write_pr()
        self.plan(claude=["one-design"], sd_review=["clean"])
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.calls("sd-review"), [], "no review ran")
        self.assertIn(f"design.md of its own: sd:{second} has none", build.run(self.db, self.bundle["id"])["detail"])

    def test_a_fenced_example_owns_no_design(self):
        """Review of sd:10096: a design.md that names its item only in a fenced Markdown example, with no
        front matter, passed the ownership check, so the item closed with no design of its own."""
        design = self.designed("draft-plain")
        self.press()
        self.items = [self.items[0], design]
        self.write_pr()
        self.plan(claude=["fenced-design"], sd_review=["clean"])
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.calls("sd-review"), [], "no review ran")
        self.assertIn(f"design.md of its own: sd:{design} has none", build.run(self.db, self.bundle["id"])["detail"])

    def test_an_example_after_empty_front_matter_owns_no_design(self):
        """Class pass of sd:10096: empty front matter, then a fenced `item:` example, then a horizontal
        rule: the owner read ran on to the rule and took the example. The front matter ends at its first
        closing `---` line."""
        design = self.designed("draft-plain")
        self.press()
        self.items = [self.items[0], design]
        self.write_pr()
        self.plan(claude=["empty-front-design"], sd_review=["clean"])
        with patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual(self.calls("sd-review"), [], "no review ran")
        self.assertIn(f"design.md of its own: sd:{design} has none", build.run(self.db, self.bundle["id"])["detail"])

    def test_a_ruling_in_the_claims_second_is_no_replacement(self):
        """Review of sd:10096: delivery read a ruling written at or after the claim's second as one the brief
        did not carry. The brief records the rulings it carries, so the design delivers."""
        design = self.designed("draft")
        [asked] = [note for note in self.notes() if note["kind"] == "question"]
        ruling = add_note(self.db, design, "decision", f"Ruling on note #{asked['id']}: A")
        resolve_note(self.db, asked["id"])
        build.queue(self.db, [design], who="operator")
        self.press()
        claimed = self.db.execute("SELECT created_at FROM runner_run WHERE id = ?", (self.bundle["id"],)).fetchone()[0]
        self.db.execute("UPDATE note SET timestamp = ? WHERE id = ?", (claimed, ruling))
        self.items = [self.items[0], design]
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        self.assertEqual(self.supervisor().run()["step"], "enqueued")
        enqueue = next(call["argv"] for call in self.calls("sd-ship") if "enqueue" in call["argv"])
        self.assertEqual([enqueue[n + 1] for n, arg in enumerate(enqueue) if arg == "--item"],
                         [str(item) for item in self.items])

    def test_a_design_whose_ruling_is_reversed_after_the_claim_is_not_delivered(self):
        """Class pass of sd:10096: Decide reverses the ruling while the bundle builds. The design's commit
        cites its item, but the item waits on its question again: the enqueue leaves it out, as it leaves
        out a member its builder skipped with a question, and the brief of a later run drops the ruling."""
        design = self.designed("draft")
        [asked] = [note for note in self.notes() if note["kind"] == "question"]
        ruling = add_note(self.db, design, "decision", f"Ruling on note #{asked['id']}: A")
        resolve_note(self.db, asked["id"])
        build.queue(self.db, [design], who="operator")
        bundle = self.press()
        self.assertEqual([one["item"] for one in build.run(self.db, bundle["id"])["members"]],
                         [self.items[0], design])
        self.assertIn(f"Ruling on note #{asked['id']}: A", self.supervisor().brief()["findings"])
        self.items = [self.items[0], design]
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        add_note(self.db, design, "decision", f"Reversed ruling #{ruling}: question #{asked['id']} asks again.")
        writes.reopen_note(self.db, asked["id"])
        self.assertNotIn("Ruling on note", self.supervisor().brief()["findings"])
        self.assert_stale_design_held(design)

    def test_a_done_design_whose_ruling_turned_still_holds_the_code(self):
        """Review of sd:10096: done says nothing of this branch's design.md, written under the old ruling.
        Left out of the delivery, it still landed with the code: the run blocks and enqueues nothing."""
        design = self.designed("draft")
        [asked] = [note for note in self.notes() if note["kind"] == "question"]
        ruling = add_note(self.db, design, "decision", f"Ruling on note #{asked['id']}: A")
        resolve_note(self.db, asked["id"])
        build.queue(self.db, [design], who="operator")
        self.press()
        self.items = [self.items[0], design]
        self.write_pr()
        self.plan(claude=["pass"], sd_review=["clean"])
        add_note(self.db, design, "decision", f"Reversed ruling #{ruling}: question #{asked['id']} asks again.")
        writes.reopen_note(self.db, asked["id"])
        self.db.execute("UPDATE item SET status = 'done' WHERE id = ?", (design,))
        self.assert_stale_design_held(design)

    def assert_stale_design_held(self, design: int):
        """Review of sd:10096: the branch holds the design.md written under the old ruling. Left out of the
        delivery, it landed all the same with the code: the run blocks and enqueues nothing."""
        ended = self.supervisor().run()
        self.assertEqual(ended.get("outcome"), "blocked", ended)
        self.assertEqual([call for call in self.calls("sd-ship") if "enqueue" in call["argv"]], [])
        self.assertIn(f"design sd:{design}", build.run(self.db, self.bundle["id"])["detail"])

    def test_every_hub_read_before_the_draft_run_loop_is_retried_with_the_child_kept(self):
        """Round 2: `DraftSupervisor` has its own constructor and its own reads."""
        self.assert_start_recovers(self.claimed()["id"])

    def test_supervise_routes_a_draft_run_to_the_draft_supervisor(self):
        run = self.claimed()
        seen = []

        class Fake:
            def __init__(self, connection, ident, **options):
                seen.append((type(self).__name__, ident, sorted(options)))

            def run(self):
                return {"run": seen[-1][1]}

        args = mock.Mock(run=run["id"])
        with mock.patch("sys.path", [str(BIN), str(BIN.parent / "lib" / "sd_pack"), *sys.path]), \
                mock.patch.object(ADAPTER, "log_root", return_value=self.logs), \
                mock.patch("sd_db.connect", return_value=connect(self.database)), \
                patch_family(build_run, "DraftSupervisor", Fake), \
                mock.patch("builtins.print"):
            ADAPTER.supervise_build(args)
        self.assertEqual(seen, [("Fake", run["id"], ["connect", "log_root", "tools"])])


class Spawn(unittest.TestCase):
    def test_a_supervisor_survives_the_job_group(self):
        """Risk, launchd: a spawn leaves the job's process group, so killing that group spares it."""
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "supervisor.log"
            job = subprocess.Popen(
                [sys.executable, "-c", textwrap.dedent(f'''
                    import sys, time
                    sys.path[:0] = {sys.path!r}
                    from pathlib import Path
                    from sd_db import build_run
                    print(build_run.spawn([sys.executable, "-c", "import time; time.sleep(30)"],
                                          log=Path({str(log)!r})), flush=True)
                    time.sleep(30)
                ''')], stdout=subprocess.PIPE, text=True, start_new_session=True)
            assert job.stdout is not None
            try:
                pid = int(job.stdout.readline())
            finally:
                os.killpg(job.pid, signal.SIGKILL)
                job.wait()
                job.stdout.close()
            try:
                time.sleep(0.2)
                os.kill(pid, 0)
                self.assertNotEqual(os.getpgid(pid), job.pid)
            finally:
                os.killpg(pid, signal.SIGKILL)


class Hosts(Case):
    """Pack sd:7933: the hub's tick and a satellite's each act on their own lanes' runs only."""

    def setUp(self):
        super().setUp()
        self.spawned: list[str] = []
        self.entries: dict[int, Any] = {}
        self.satellite = self.root / "satellite"
        upsert_repo(self.db, str(self.satellite), remote="https://github.com/fixture/sat.git", managed=1)
        self.db.execute("UPDATE repo SET lane_host = 'work' WHERE path = ?", (str(self.satellite),))
        record_state(self.db, "heartbeat", key="build-dispatch@work", body={})
        self.db.commit()
        self.asked: list[int] = []

    def test_build_refuses_a_design_on_a_satellite_lane(self):
        """Review of sd:10096: design runs start on the hub only, so a satellite design queued a run
        that never starts; Build and auto-pickup now refuse it."""
        item = create_item(self.db, kind="task", title="Design", repo=str(self.satellite), status="ready",
                           fields={"work_kind": "design"})
        with self.assertRaisesRegex(build.BuildRefused, "lane runs on work"):
            build.queue(self.db, [item], who="operator")
        self.assertNotIn(item, [row["id"] for row in build.eligible(self.db)])

    def lane(self, row, items):
        self.asked += items
        return next((self.entries[item] for item in items if item in self.entries), None)

    def tick(self, **inputs):
        return build_run.dispatch(self.db, owner="fixture", spawn=self.spawned.append, lane=self.lane,
                                  root=self.root / "worktrees",
                                  **{"load": 1.0, "load_cap": 40.0, "interactive": [], **inputs})

    def on(self, host):
        """Run the next tick as the hub (`hub`) or as the satellite `work`: this_host, hub.json and served_by stubbed.

        `hub.read` too: `build.hub_host` reads the file, and the satellite's must not be whatever this HOME holds
        (pack sd:7955)."""
        stack = contextlib.ExitStack()
        stack.enter_context(patch_family(build, "this_host", return_value=host))
        stack.enter_context(mock.patch("sd_db.hub.configured", return_value=host != "hub"))
        satellite = hub.Hub(host="hub.example.test", port=7000, config=self.root / "hub.json")
        stack.enter_context(mock.patch("sd_db.hub.read", return_value=None if host == "hub" else satellite))
        stack.enter_context(patch_family(build, "served_by",
                                              return_value=None if host == "hub" else "hub.example.test:7000"))
        return stack

    def both(self):
        hub = create_item(self.db, kind="task", title="Hub", repo=str(self.repo), status="ready")
        sat = create_item(self.db, kind="task", title="Satellite", repo=str(self.satellite), status="ready")
        build.queue(self.db, [hub, sat], who="operator")
        return hub, sat

    def test_each_tick_spawns_only_its_own_runs(self):
        self.both()
        with self.on("hub"):
            hub = self.tick()
        self.assertEqual((len(hub["claimed"]), hub["spawned"]), (1, hub["claimed"]))
        self.assertEqual(build.run(self.db, hub["claimed"][0])["repo"], str(self.repo))
        self.spawned.clear()
        with self.on("work"):
            work = self.tick()
        self.assertEqual((len(work["claimed"]), work["spawned"]), (1, work["claimed"]), "the hub's run is not spawned")
        self.assertEqual(build.run(self.db, work["claimed"][0])["owner"], "fixture@work")
        with self.on("hub"):
            self.assertEqual(self.tick()["spawned"], hub["claimed"], "nor the satellite's on the hub")

    def test_the_hub_builds_a_satellite_lane_while_its_host_is_over_the_load_cap(self):
        """sd:8991: a satellite over its load cap claimed nothing, and the hub left its rows queued; with
        `sd.overload_fallback` set to 1 the hub builds them itself, and the repository's one slot holds the
        satellite's claim off meanwhile. Unset, the hub leaves them queued for the satellite (sd:10823)."""
        (self.satellite / ".git").mkdir(parents=True)  # the hub builds only a repository checked out here
        _, sat = self.both()
        with self.on("work"):
            self.assertEqual(self.tick(load=30.0, load_cap=24.0)["claimed"], [])
        with self.on("hub"):
            with patch_family(build, "overload_fallback", return_value=False):
                hub = self.tick()
                taken = [build.run(self.db, ident) for ident in hub["claimed"]]
                self.assertEqual([(row["repo"], row["owner"]) for row in taken], [(str(self.repo), "fixture")])
                self.assertEqual(self.tick()["claimed"], [], "unset: the satellite's row waits for the satellite")
            self.assertEqual(self.db.execute("SELECT status FROM build WHERE item = ?", (sat,)).fetchone()[0],
                             "queued")
            fallback = patch_family(build, "overload_fallback", return_value=True)
            fallback.start()
            self.addCleanup(fallback.stop)
            taken = [build.run(self.db, ident) for ident in self.tick()["claimed"]]
            self.assertEqual([(row["repo"], row["owner"]) for row in taken], [(str(self.satellite), "fixture")])
        later = create_item(self.db, kind="task", title="Later", repo=str(self.satellite), status="ready")
        build.queue(self.db, [later], who="operator")
        with self.on("work"):
            self.assertEqual(self.tick()["claimed"], [], "the hub's bundle holds the repository's slot")

    def test_a_tick_that_cannot_claim_says_why_in_its_beat(self):
        """Review round 4: a satellite whose tick claims nothing beats with the reason, and the hub refuses its
        presses with it, rather than read the beat as a dispatcher that would claim. An unread input lasts one
        tick, so its press queues (sd:8055)."""
        def beat():
            row = self.db.execute("SELECT body FROM state WHERE kind = 'heartbeat' AND key = 'build-dispatch@work' "
                                  "ORDER BY id DESC LIMIT 1").fetchone()
            return json.loads(row["body"]).get("why")
        unset = "sd.bulk_storage_root is unset, so a build run has no log folder"
        for inputs, why in (({"why": unset}, unset), ({"load": None}, build.UNREAD[0]),
                            ({"interactive": None}, build.UNREAD[1]), ({}, "")):
            with self.subTest(inputs=inputs):
                sat = create_item(self.db, kind="task", title="Satellite", repo=str(self.satellite), status="ready")
                with self.on("work"):
                    self.assertEqual(self.tick(**inputs)["why"], why)
                self.assertEqual(beat(), why)
                with self.on("hub"):
                    if why and why not in build.UNREAD:
                        with self.assertRaisesRegex(build.BuildRefused, f"build-dispatch@work claims nothing: {why}"):
                            build.queue(self.db, [sat], who="operator")
                    else:
                        self.assertEqual(len(build.queue(self.db, [sat], who="operator")), 1)
        record_state(self.db, "restore", body={})
        with self.on("work"):
            self.assertEqual(self.tick()["why"], build.RESTORING)
        self.assertEqual(beat(), build.RESTORING)

    def hold(self, host, seconds=3600):
        """`host`'s usage-limit hold, `seconds` from now, as a rate-limited run of its own records it."""
        until = (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        writes.set_setting(self.db, f"build.rate_hold.{host}", until)
        return until

    def after(self, until):
        """The build clock one second past `until`."""
        later = (datetime.fromisoformat(until) + timedelta(seconds=1)).isoformat(timespec="seconds")
        return patch_family(build, "clock", return_value=later)

    def test_a_held_host_claims_nothing_until_its_reset_and_others_claim(self):
        """Pack sd:9907: the hub's usage-limit hold stops its claims, pickup and drafts and names the reset; the
        satellite claims meanwhile, and the hub claims again once the reset passed."""
        until = self.hold("hub")
        hub_item, _ = self.both()
        with self.on("hub"):
            held = self.tick()
            self.assertEqual(held["claimed"], [])
            self.assertIn(f"hold until {until}", held["why"])
            self.assertIn(f"hold until {until}", build.room(self.db, load=1.0, load_cap=40.0, interactive=[])["why"])
        with self.on("work"):
            work = self.tick()
        self.assertEqual([build.run(self.db, ident)["repo"] for ident in work["claimed"]], [str(self.satellite)])
        with self.on("hub"), self.after(until):
            hub = self.tick()
        self.assertEqual([build.run(self.db, ident)["members"][0]["item"] for ident in hub["claimed"]], [hub_item])

    def test_a_held_satellite_is_not_stuck_and_its_press_queues(self):
        """Pack sd:9907: a held satellite beats its hold for days; the hub must not read that as a stuck
        dispatcher and block its rows (sd:8081), nor refuse its press, and the Builds panel names the reset."""
        until = self.hold("work")
        _, sat = self.both()
        with self.on("work"):
            for _ in range(build.STUCK_TICKS + 1):
                self.assertIn(f"hold until {until}", self.tick()["why"])
        with self.on("hub"):
            self.assertEqual(len(self.tick()["claimed"]), 1, "the hub claims its own")
            self.assertIn(f"hold until {until}", build.unclaimed(self.db)[str(self.queued(sat))])
            later = create_item(self.db, kind="task", title="Later", repo=str(self.satellite), status="ready")
            self.assertEqual(len(build.queue(self.db, [later], who="operator")), 1, "the press queues")
        self.assertEqual(self.db.execute("SELECT status FROM build WHERE item = ?", (sat,)).fetchone()[0],
                         "queued")
        with self.on("work"), self.after(until):
            taken = self.tick()["claimed"]
        self.assertEqual([build.run(self.db, ident)["members"][0]["item"] for ident in taken], [sat])

    def queued(self, item):
        return self.db.execute("SELECT id FROM build WHERE item = ? AND status = 'queued'", (item,)).fetchone()[0]

    def test_each_tick_watches_only_its_own_runs(self):
        sat = create_item(self.db, kind="task", title="Satellite", repo=str(self.satellite), status="ready")
        build.queue(self.db, [sat], who="operator")
        with self.on("work"):
            run = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert run is not None
        build.write(self.db, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.db, run["id"]))
        self.entries[sat] = {"id": "e1", "status": "merged"}
        with self.on("hub"):
            self.assertEqual(self.tick()["moved"], [])
        self.assertEqual((self.asked, build.run(self.db, run["id"])["step"]), ([], "enqueued"))
        with self.on("work"):
            self.assertEqual(self.tick()["moved"], [{"run": run["id"], "step": "cleaning"}])

    def test_a_satellite_pick_that_merges_cleans_and_leaves_pickup_on(self):
        """Review of sd:8393: `checking` runs the hub's refresh and dashboard health; on a satellite they fail
        and would turn auto-pickup off for every host. A satellite's merged pick goes to `cleaning`."""
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        sat = create_item(self.db, kind="task", title="Satellite", repo=str(self.satellite), status="ready")
        with self.on("work"):
            result = self.tick()
        self.assertEqual(result["picked"], [sat])
        run = build.run(self.db, result["claimed"][0])
        build.write(self.db, run["id"], step="enqueuing")
        self.assertTrue(build.enqueued(self.db, run["id"]))
        self.entries[sat] = {"id": "e1", "status": "merged"}
        with self.on("work"):
            self.assertEqual(self.tick()["moved"], [{"run": run["id"], "step": "cleaning"}])
        self.assertTrue(build.pickup_state(self.db)["on"])

    def test_a_satellite_tick_picks_its_own_lanes_and_drafts_nothing(self):
        """Sd:8393: a satellite's tick picks and claims its own lane's ready item; drafts stay the hub's."""
        build.set_pickup(self.db, True, who="operator", reason="fixture")
        ready = create_item(self.db, kind="task", title="Ready", repo=str(self.repo), status="ready")
        mine = create_item(self.db, kind="task", title="Mine", repo=str(self.satellite), status="ready")
        planned = create_item(self.db, kind="task", title="Draft", repo=str(self.repo), status="planning")
        self.assertIsNotNone(draft.queue_if_eligible(self.db, planned, who="dashboard"))
        with self.on("work"):
            result = self.tick()
        self.assertEqual((result["picked"], result["drafted"], len(result["claimed"])), ([mine], [], 1))
        self.assertEqual(item_state(self.db, ready)["item"]["status"], "ready")
        self.assertIsNone(draft.queue_if_eligible(
            self.db, create_item(self.db, kind="task", title="Sat", repo=str(self.satellite), status="planning"),
            who="dashboard"), "a satellite lane takes no draft")

    def test_a_satellite_tick_beats_its_own_key(self):
        with self.on("work"):
            self.tick()
        keys = [row[0] for row in self.db.execute("SELECT key FROM state WHERE kind = 'heartbeat'")]
        self.assertEqual(set(keys), {f"{build_run.HEARTBEAT}@work"}, "the hub's beat is the hub's job's alone")

    def test_the_hub_over_the_wire_still_pushes(self):
        """Review round 1: a served connection on a machine with no hub.json is the hub's, and the hub pushes."""
        hub, _ = self.both()
        with self.on("hub"):
            run = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert run is not None
        build.end(self.db, run["id"], "blocked", "the review left blockers")
        notify = self.root / "notify"
        notify.write_text("#!/bin/sh\nexit 0\n")
        notify.chmod(0o755)
        environ = {**os.environ, "SD_NOTIFY": str(notify)}
        with mock.patch.object(database, "served_by", return_value="127.0.0.1:7000"), \
                patch_family(build, "served_by", return_value="127.0.0.1:7000"), \
                mock.patch("sd_db.hub.configured", return_value=False):
            self.assertEqual(ADAPTER.push_failures(self.db, environ), [f"build:{run['id']}"])

    def test_a_satellite_pushes_nothing(self):
        """The hub pushes every host's failures once; a satellite's tick would send each a second time."""
        hub, _ = self.both()
        with self.on("hub"):
            run = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                              root=self.root / "worktrees")
        assert run is not None
        build.end(self.db, run["id"], "blocked", "the review left blockers")
        notify = self.root / "notify"
        notify.write_text("#!/bin/sh\nexit 0\n")
        notify.chmod(0o755)
        environ = {**os.environ, "SD_NOTIFY": str(notify)}
        with self.on("work"):
            self.assertEqual(ADAPTER.push_failures(self.db, environ), [])
        self.assertEqual(ADAPTER.push_failures(self.db, environ), [f"build:{run['id']}"])


#: A process replaced in place: the first image runs this script, is refused at a beat, and execs itself; the
#: second image holds the same pid and the same child (pack sd:8182). `--help` is the exec's preflight.
EXEC_DRIVER = textwrap.dedent('''
    import json, os, sys
    from pathlib import Path
    from unittest import mock
    if "--help" in sys.argv:
        sys.exit(0)
    from sd_db import build, build_run, remote
    from sd_db.database import connect
    from sd_db.testing.family import patch_family
    plan = json.loads(Path(sys.argv[1]).read_text())
    with open(plan["pids"], "a") as out:
        out.write(f"{os.getpid()}\\n")
    db = connect(plan["database"])
    first = os.environ.get("SD_BUILD_RESUME") is None
    patches = [patch_family(build, "this_host", return_value="hub"),
               mock.patch("sd_db.hub.configured", return_value=False)]
    if first:
        def refused(connection, ident):
            raise remote.BuildMismatch("build", "old", "new", hub_build="new")
        patches += [patch_family(build, "beat", refused), mock.patch.object(remote, "disk_holds", return_value=True)]
    for patch in patches:
        patch.start()
    tools = build_run.Tools(**plan["tools"])
    ended = build_run.Supervisor(db, plan["run"], tools=tools, log_root=Path(plan["logs"]), environ=plan["env"],
                                 cited=lambda *_, refs=False: set() if refs else set(plan["items"]), beat_seconds=0.2, timeout=60, grace=0.5).run()
    Path(plan["result"]).write_text(json.dumps(ended))
''')


class Replaced(BaseException):
    """What the fake `exec_in_place` raises in place of replacing the test's process."""

    def __init__(self, state):
        super().__init__(state)
        self.state = state


def replaced(state):
    raise Replaced(state)


class HubFaults(Case):
    """Pack sd:8182: a hub refresh drops the session, then refuses the build this process loaded.

    Each `HUB` raised from the beat, a step's write or the last write used to end the supervisor beside
    its live child. The mismatch cannot clear in this process, so it ends in `exec_in_place`.
    """

    MISMATCH = remote.BuildMismatch("build", "old-digest", "hub-digest", hub_build="hub-digest")
    UNREACHABLE = remote.HubUnreachable("hub.example.test", 8769, "timed out")

    def setUp(self):
        super().setUp()
        self.press()
        self.write_pr()

    def row(self):
        return build.run(self.db, self.bundle["id"])

    def faults_once(self, name, fault, fields=None, after=0, where=None):
        """`build.<name>` raising `fault` once, on the call after `after` that writes one of `fields`, when named."""
        real, fired, passed = getattr(build, name), [], []

        def faulty(*args, **kwargs):
            if not fired and (fields is None or set(fields) & set(kwargs)) and (where is None or where(kwargs)):
                if len(passed) == after:
                    fired.append(name)
                    raise fault
                passed.append(1)
            return real(*args, **kwargs)

        return patch_family(build, name, faulty), fired

    def test_a_hub_gone_at_a_beat_keeps_the_child_and_beats_again(self):
        """The 3fb55b02 death: `hub ... is unreachable: timed out` at a beat ended the supervisor."""
        build.write(self.db, self.bundle["id"], step="reviewing")
        self.plan(claude=["slow"])
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        real, calls = build.beat, []

        def beat(connection, ident):
            calls.append(ident)
            if len(calls) == 1:
                raise self.UNREACHABLE
            return real(connection, ident)

        before = self.row()["heartbeat_at"]
        with patch_family(build, "beat", beat):
            code = supervisor.child([*self.tools.claude, "-p", "x"], cwd=self.root, name="gone")
        self.assertEqual(code, 0)
        self.assertGreater(len(calls), 1, "the next beat came")
        row = self.row()
        self.assertEqual((row["step"], row["outcome"]), ("reviewing", None))
        self.assertGreaterEqual(row["heartbeat_at"], before or "")

    def test_a_mismatch_at_a_beat_hands_the_child_to_the_followed_build(self):
        """The b671669f death: the hub refuses this build for life, so the process replaces itself."""
        self.plan(claude=["slow"], sd_review=["clean"])
        held = [False, True]

        def beat(connection, ident):
            raise self.MISMATCH

        state = None
        with (patch_family(build, "beat", beat),
              mock.patch.object(remote, "disk_holds", side_effect=lambda _: held.pop(0) if held else True, create=True),
              patch_family(build_run, "exec_in_place", replaced, create=True)):
            try:
                self.supervisor().run()
            except Replaced as image:
                state = image.state
                kept = image  # its traceback holds the old image's Popen, as a real exec keeps the child
        self.assertIsNotNone(state, "the process replaced itself once the disk held the hub's build")
        self.assertIsNone(state["child"]["exit"], "the child still ran at the exec")
        self.assertEqual(state["run"], self.bundle["id"])
        self.assertEqual(self.row()["builder_pgid"], state["child"]["pid"])
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}):
            ended = self.supervisor().run()
        del kept
        self.assertEqual(ended["step"], "enqueued")
        self.assertEqual(len(self.calls("claude")), 1, "the live child was kept, not run again")
        row = self.row()
        self.assertIsNotNone(row["final"], "its result was judged from its own log lines")
        self.assertTrue(group_gone(state["child"]["pid"]))
        self.assertIsNone(row["outcome"])

    def test_a_real_exec_keeps_the_pid_and_the_child(self):
        """Exec, not its fake: the same pid and its child live on, and the second image finishes the run."""
        self.plan(claude=["slow"], sd_review=["clean"])
        (self.root / "driver.py").write_text(EXEC_DRIVER, encoding="utf-8")
        plan = {"database": str(self.database), "run": self.bundle["id"], "logs": str(self.logs),
                "tools": dataclasses.asdict(self.tools), "items": self.items, "env": self.env,
                "pids": str(self.root / "pids"), "result": str(self.root / "result.json")}
        (self.root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(BIN.parent / "lib"), str(BIN)])}
        done = subprocess.run([sys.executable, str(self.root / "driver.py"), str(self.root / "plan.json")],
                              capture_output=True, text=True, timeout=120, env=env, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        pids = (self.root / "pids").read_text().split()
        self.assertEqual(len(pids), 2, "the driver ran twice under one pid")
        self.assertEqual(pids[0], pids[1])
        self.assertEqual(json.loads((self.root / "result.json").read_text())["step"], "enqueued")
        self.assertEqual(len(self.calls("claude")), 1)
        self.assertEqual(self.row()["supervisor_pid"], int(pids[0]))

    def test_a_mismatch_that_never_clears_ends_the_group_and_the_run_cleanly(self):
        """No follow comes: the budget ends the child, nothing hangs, and the reap owns the row."""
        self.plan(claude=["hang"])

        def beat(connection, ident):
            raise self.MISMATCH

        supervisor = self.supervisor(timeout=1.0)
        supervisor.settle_seconds = 0.3
        with (patch_family(build, "beat", beat),
              mock.patch.object(remote, "disk_holds", return_value=False, create=True),
              patch_family(build, "end", side_effect=self.MISMATCH),
              patch_family(build_run, "exec_in_place", replaced, create=True)):
            ended = supervisor.run()
        self.assertIsNone(ended["outcome"])
        self.assertIn("build mismatch", ended["why"])
        self.assertTrue(group_gone(self.row()["builder_pgid"]), "no child outlives the supervisor")
        self.assertIsNone(self.row()["outcome"], "nothing was written: the row is the reap's")

    def test_a_result_written_in_the_window_is_not_lost(self):
        """b671669f's result: the child ended, then its first write met the fault; no second child runs."""
        self.plan(claude=["pass"], sd_review=["clean"])
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("final",))
        with patch:
            ended = self.supervisor().run()
        self.assertEqual((fired, ended["step"]), (["write"], "enqueued"))
        self.assertEqual(len(self.calls("claude")), 1, "the result was not paid for twice")
        self.assertIsNotNone(self.row()["final"])

    def test_a_hub_fault_in_a_resumed_fix_resumes_the_fix(self):
        """Review of build/sd-1557: a fault before a resumed fix's child started walked again with its blockers
        already read, so the walk took the review for the fix: the fix never ran and a round was spent."""
        self.plan(claude=["pass", "rate_limited"], sd_review=["blocking"])
        self.assertEqual(self.supervisor().run()["outcome"], "rate_limited")
        reset = int((self.plans / "reset.txt").read_text())
        later = datetime.fromtimestamp(reset + 1, UTC).isoformat(timespec="seconds")
        with patch_family(build, "clock", return_value=later):
            again = build.claim(self.db, owner="fixture", load=1.0, load_cap=40.0, interactive=[],
                                root=self.root / "worktrees")
        assert again is not None
        self.plan(claude=["fix1", "fix2"], sd_review=["clean", "clean"])
        before = len(self.calls("claude"))
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("step",),
                                        where=lambda kwargs: kwargs.get("step") == "fixing")
        with patch:
            ended = self.supervisor(again["id"]).run()
        self.assertEqual((fired, ended.get("step")), (["write"], "enqueued"))
        fixes = [call["argv"] for call in self.calls("claude")][before:]
        self.assertEqual(len(fixes), 1, "the resumed fix did not run once")
        self.assertIn("- work.txt:1 a blocker", fixes[0][fixes[0].index("-p") + 1])
        self.assertEqual(len(self.calls("sd-review")), 2, "a review ran in place of the fix")

    def test_a_mismatch_after_the_child_replays_its_result_in_the_new_image(self):
        self.plan(claude=["pass"], sd_review=["clean"])
        patch, fired = self.faults_once("write", self.MISMATCH, fields=("final",))
        state = None
        with (patch, mock.patch.object(remote, "disk_holds", return_value=True, create=True),
              patch_family(build_run, "exec_in_place", replaced, create=True)):
            try:
                self.supervisor().run()
            except Replaced as image:
                state = image.state
        self.assertEqual(fired, ["write"])
        self.assertEqual(state["child"]["exit"], 0)
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}):
            self.assertEqual(self.supervisor().run()["step"], "enqueued")
        self.assertEqual(len(self.calls("claude")), 1)

    def test_a_group_write_in_the_window_runs_the_child_after_it(self):
        """A failed group write closes the gate: the child exits unrun, and the walk starts it again."""
        self.plan(claude=["pass"], sd_review=["clean"])
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("builder_pgid",))
        with patch:
            ended = self.supervisor().run()
        self.assertEqual((fired, ended["step"]), (["write"], "enqueued"))
        self.assertEqual(len(self.calls("claude")), 1, "the gated child never ran")

    def test_a_step_write_in_the_window_is_written_after_it(self):
        self.plan(claude=["pass"], sd_review=["clean"])
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("step",))
        with patch:
            ended = self.supervisor().run()
        self.assertEqual((fired, ended["step"]), (["write"], "enqueued"))

    def test_the_last_write_in_the_window_is_written_after_it(self):
        """The run blocked while the hub restarted: its end lands once the hub answers."""
        self.plan(claude=["silent"])
        patch, fired = self.faults_once("end", self.UNREACHABLE)
        with patch:
            ended = self.supervisor().run()
        self.assertEqual((fired, ended["outcome"]), (["end"], "blocked"))
        self.assertEqual(self.row()["outcome"], "blocked")

    def test_a_replayed_opus_refusal_does_not_run_opus_again(self):
        """Sd:14590: a hub fault after the opus call walks the fix again; the fable call answers from the held
        opus record, and a limit there releases rather than running opus a second time."""
        self.plan(claude=["pass", "fix1", "rate_limited", "rate_limited"], sd_review=["blocking", "blocking"])
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("final",), after=3)
        with patch, mock.patch("time.sleep"):
            ended = self.supervisor().run()
        self.assertEqual((fired, ended["outcome"]), (["write"], "rate_limited"))
        self.assertEqual(len(self.calls("claude")), 4, "the replay ran a child again")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE '%allowance is used up%'", (self.items[0],)).fetchone()[0], 1)

    def refused_then_replayed(self, claude, sd_review, after):
        """A run whose fable fix is refused, the hub gone at that refusal's `final` write (the `after`th): the
        walk again reaches the fix through `walk`, which rebuilds a plain brief for a child it replays."""
        self.plan(claude=claude, sd_review=sd_review)
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("final",), after=after)
        with patch, mock.patch("time.sleep"):
            ended = self.supervisor().run()
        self.assertEqual(fired, ["write"])
        calls = [call["argv"] for call in self.calls("claude")]
        self.assertEqual(len(calls), len(claude), "the replay ran a child again")
        self.assertEqual([argv[argv.index("--model") + 1] for argv in calls[-2:]], [build_run.STRONGEST, "opus"])
        return ended, [argv[argv.index("-p") + 1] for argv in calls[-2:]]

    def test_a_fallback_after_a_replayed_refusal_gets_the_refused_brief(self):
        """Review of sd:14590, round 2: the fallback sent the brief the replay rebuilt, not the one the refused
        call was given; here both are the plain fix before the ruling round (sd:14520)."""
        R = build_run.REVIEW_ROUNDS
        _, (refused, fallback) = self.refused_then_replayed(
            ["pass", *(f"fix{n}" for n in range(1, R)), "rate_limited", "fixz"], ["blocking"] * R + ["clean"], R)
        self.assertIn("the instance reported", refused)
        self.assertEqual(fallback, refused, "the fallback's brief is not the refused call's")

    def test_a_fallback_after_a_replayed_refusal_drops_the_refused_rulings(self):
        """Review of sd:14590, round 2: the replay rebuilt a plain fix, so the reset before the fallback read
        no ruling round and kept the rulings the refused fable call wrote: they were applied as opus's."""
        R = build_run.REVIEW_ROUNDS
        (self.plans / "rulings.txt").write_text(json.dumps([
            {"blocker": 1, "ruling": "fix", "reason": "a failing input"},
            {"blocker": 2, "ruling": "reject", "reason": "no failing input"}]))
        ended, (refused, fallback) = self.refused_then_replayed(
            ["pass", *(f"fix{n}" for n in range(1, R + 1)), "rule_limited", "fixz"],
            [*["blocking"] * R, "blocking2", "clean"], R + 1)
        self.assertIn("rule each numbered blocker", refused)
        self.assertEqual(fallback, refused, "the fallback's brief is not the refused call's")
        applied = self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body GLOB "
                                  "'Build run * ruling [0-9]* at *'", (self.items[0],)).fetchone()[0]
        self.assertEqual(applied, 0, "rulings the refused call left were applied")
        self.assertIn("wrote no rulings file", ended["blocked"])

    def test_a_cost_and_a_report_are_not_written_twice_on_a_replay(self):
        self.plan(claude=["pass"], sd_review=["clean"])
        real, faults = add_note, []

        def note(connection, item, kind, body, *args, **kwargs):
            if "report:" in body and not faults:
                faults.append(body)  # the cost of this child was written before the note
                raise self.UNREACHABLE
            return real(connection, item, kind, body, *args, **kwargs)

        with patch_family(build_run, "add_note", note):
            self.assertEqual(self.supervisor().run()["step"], "enqueued")
        reports = self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE '%report:%'",
                                  (self.items[0],)).fetchone()[0]
        self.assertEqual(reports, 1)
        costs = self.db.execute("SELECT COUNT(*) FROM cost WHERE pass = ?", (self.bundle["id"],)).fetchone()[0]
        self.assertEqual(costs, 1)

    def run_with_lost_answer(self, target, answers, *, committed):
        """The first `build_run.<target>` loses its answer, after its commit when `committed`; what `outcome` said."""
        self.plan(claude=["pass"], sd_review=["clean"])
        real, faults, asked = getattr(build_run, target), [], []
        lost = remote.UnknownOutcome("r" * 26, "the answer to COMMIT was lost")

        def write(*args, **kwargs):
            if faults:
                return real(*args, **kwargs)
            faults.append(target)
            if committed:
                real(*args, **kwargs)
            raise lost

        def outcome(rid):
            asked.append(rid)
            return answers.pop(0)

        supervisor = self.supervisor()
        supervisor.db.outcome = outcome
        with patch_family(build_run, target, write), mock.patch("time.sleep"):
            self.assertEqual(supervisor.run()["step"], "enqueued")
        return asked

    def costs(self):
        return self.db.execute("SELECT COUNT(*) FROM cost WHERE pass = ?", (self.bundle["id"],)).fetchone()[0]

    def test_a_committed_cost_whose_answer_was_lost_is_not_written_again(self):
        """`UnknownOutcome`: the transaction may have committed; the hub says, then the walk goes on."""
        self.assertEqual(self.run_with_lost_answer("record_cost", ["recorded"], committed=True), ["r" * 26])
        self.assertEqual(self.costs(), 1)

    def test_an_absent_cost_whose_answer_was_lost_is_written_on_the_replay(self):
        self.run_with_lost_answer("record_cost", ["absent"], committed=False)
        self.assertEqual(self.costs(), 1)

    def test_a_write_still_in_flight_is_asked_again(self):
        """A live session still owns it: no replay yet, whichever way it ends."""
        asked = self.run_with_lost_answer("record_cost", ["in_flight", "recorded"], committed=True)
        self.assertEqual(len(asked), 2)
        self.assertEqual(self.costs(), 1)

    def test_a_committed_report_whose_answer_was_lost_is_not_written_again(self):
        self.run_with_lost_answer("add_note", ["recorded"], committed=True)
        reports = self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE '%report:%'",
                                  (self.items[0],)).fetchone()[0]
        self.assertEqual(reports, 1)

    def test_a_lost_answer_is_handed_over_to_the_next_image(self):
        """The rid travels with the marks, so the new image asks the hub and does not write again."""
        supervisor = self.supervisor()
        supervisor.last = {"name": "claude", "argv": [], "pid": 1, "exit": 0, "session": False, "offset": 0}
        lost = remote.UnknownOutcome("r" * 26, "lost")
        with self.assertRaises(remote.UnknownOutcome):
            supervisor.once("cost", mock.Mock(side_effect=lost))
        write = mock.Mock()
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(supervisor.state())}):
            image = self.supervisor()
        image.db.outcome = mock.Mock(return_value="recorded")
        image.once("cost", write)
        write.assert_not_called()
        self.assertIn("cost", image.marks)

    def test_a_note_whose_answer_was_lost_is_not_written_again(self):
        """Each note the walk reaches again: `own_checks`' here, the rest go through the same call."""
        real, faults = add_note, []

        def note(*args, **kwargs):
            real(*args, **kwargs)
            if not faults:
                faults.append(1)
                raise remote.UnknownOutcome("r" * 26, "lost")

        self.db.execute("UPDATE repo SET managed = 0")  # an unmanaged repository's entrypoints; a managed one has a gate
        supervisor = self.supervisor(checks=lambda _: [])
        supervisor.db.outcome = mock.Mock(return_value="recorded")
        with patch_family(build_run, "add_note", note):
            with self.assertRaises(remote.UnknownOutcome):
                supervisor.own_checks("a" * 40)
            supervisor.own_checks("a" * 40)
        said = self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE '%no check entrypoint%'",
                               (self.items[0],)).fetchone()[0]
        self.assertEqual(said, 1)

    def test_a_note_after_the_step_moved_is_not_written_again(self):
        """`enqueued` landed before its note: the replay reads the step and stops, so no second note."""
        real, faults = add_note, []

        def note(connection, item, kind, body, *args, **kwargs):
            real(connection, item, kind, body, *args, **kwargs)
            if "in the lane" in body and not faults:
                faults.append(body)
                raise remote.UnknownOutcome("r" * 26, "lost")

        self.plan(claude=["pass"], sd_review=["clean"])
        with patch_family(build_run, "add_note", note):
            ended = self.supervisor().run()
        self.assertEqual((len(faults), ended["step"]), (1, "enqueued"))
        said = self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE '%in the lane%'",
                               (self.items[0],)).fetchone()[0]
        self.assertEqual(said, 1)

    def test_a_lost_answer_on_the_last_precheck_fix_note_still_runs_that_fix(self):
        """Review of sd:12987: the note of the last allowed enqueue-check fix committed, its answer lost; the
        replay counts that note, and must not read it as a fix already spent and end the run."""
        real, faults = add_note, list[str]()

        def note(connection, item, kind, body, *args, **kwargs):
            real(connection, item, kind, body, *args, **kwargs)
            if body.startswith(build_run.PRECHECK_FIX) and " 2 of 2 " in body and not faults:
                faults.append(body)
                raise remote.UnknownOutcome("r" * 26, "lost")

        self.plan(claude=["pass", "fix", "fix"], sd_review=["clean"])
        supervisor = self.supervisor(checked=lambda *a: [] if len(self.calls("claude")) >= 3
                                     else ["the title is long"])
        supervisor.db.outcome = mock.Mock(return_value="recorded")
        with patch_family(build_run, "add_note", note), patch_family(build_run, "REVIEW_ROUNDS", 1):
            ended = supervisor.run()
        self.assertEqual((len(faults), ended.get("step")), (1, "enqueued"), ended)
        self.assertEqual(self.precheck_fixes(), 2)

    def test_a_replayed_review_counts_one_round_and_keeps_its_blockers(self):
        """A fault after the round's write re-walked the held review: one review counted as two."""
        self.plan(claude=["pass", "pass"], sd_review=["blocking", "clean"])
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("step",),
                                        where=lambda fields: fields.get("step") == "fixing")
        with patch:
            ended = self.supervisor().run()
        self.assertEqual((fired, ended["step"]), (["write"], "enqueued"))
        self.assertEqual(self.row()["review_round"], 1)
        self.assertEqual(len(self.calls("sd-review")), 2, "the held review answered; only the fix's review ran")
        fix = self.calls("claude")[1]["argv"]
        self.assertIn("a blocker", fix[fix.index("-p") + 1])

    def precheck_fixes(self):
        return self.db.execute("SELECT COUNT(*) FROM note WHERE body LIKE ?",
                               (build_run.PRECHECK_FIX + "%",)).fetchone()[0]

    def test_a_fix_whose_start_faulted_is_not_answered_by_the_builder(self):
        """The prechecked path: a fault on the fix's group write left the builder as `last`, and it stood in."""
        self.plan(claude=["pass", "pass"], sd_review=["clean"])
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("builder_pgid",), after=3)  # fetch, add, builder
        with patch:
            ended = self.supervisor(checked=lambda *_: [] if len(self.calls("claude")) >= 2 else ["not ready"]).run()
        self.assertEqual((fired, ended.get("step")), (["write"], "enqueued"), ended)
        self.assertEqual(len(self.calls("claude")), 2, "the fix ran")
        # sd:12987: an enqueue check's fix counts no review round; its notes count it.
        self.assertEqual((self.row()["review_round"] or 0, self.precheck_fixes()), (0, 1), "the builder did not answer for the fix")

    def test_a_second_fix_whose_start_faulted_is_not_answered_by_the_first(self):
        """Two fixes in a row at the same step: the first must not stand in for the second."""
        self.plan(claude=["pass", "pass", "pass"], sd_review=["clean"])
        patch, fired = self.faults_once("write", self.UNREACHABLE, fields=("builder_pgid",), after=4)  # fetch, add, builder, fix
        with patch:
            ended = self.supervisor(checked=lambda *_: [] if len(self.calls("claude")) >= 3 else ["not ready"]).run()
        self.assertEqual((fired, ended.get("step")), (["write"], "enqueued"), ended)
        self.assertEqual(len(self.calls("claude")), 3, "both fixes ran")
        # sd:12987: an enqueue check's fix counts no review round; its notes count it.
        self.assertEqual((self.row()["review_round"] or 0, self.precheck_fixes()), (0, 2), "the first fix did not answer for the second")

    def test_a_replay_skips_earlier_children_and_runs_the_next(self):
        """A held second check: the first is not run again, the second answers from its record, then a child runs."""
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        build.write(self.db, self.bundle["id"], step="reviewing")
        first, second, third = [[sys.executable, "-c", f"print({n})"] for n in (1, 2, 3)]
        supervisor.held = {"name": "checks", "argv": second, "exit": 7}
        self.assertEqual(supervisor.child(first, cwd=self.root, name="checks"), 0)
        self.assertEqual(supervisor.child(second, cwd=self.root, name="checks"), 7)
        self.assertIsNone(supervisor.held)
        self.assertEqual(supervisor.child(third, cwd=self.root, name="checks"), 0)
        self.assertEqual(self.row()["builder_pgid"], supervisor.last["pid"], "the third child ran")

    def test_a_replay_that_leaves_the_held_childs_path_starts_its_child(self):
        """The walk took another way: nothing is skipped as passed, the child runs."""
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        build.write(self.db, self.bundle["id"], step="reviewing")
        supervisor.held = {"name": "review", "argv": ["old"], "exit": 0}
        self.assertEqual(supervisor.child([sys.executable, "-c", "print(1)"], cwd=self.root, name="push"), 0)
        self.assertIsNone(supervisor.held)
        self.assertEqual(self.row()["builder_pgid"], supervisor.last["pid"], "the child ran")

    def test_a_replay_keeps_the_output_of_a_child_that_ran(self):
        supervisor = self.supervisor()
        output = self.root / "review.out"
        output.write_text("answer")
        supervisor.held = {"name": "review", "argv": ["x"], "exit": 0}
        supervisor.empty(output, "review")
        self.assertEqual(output.read_text(), "answer", "a replay keeps the answer it needs")
        supervisor.held = None
        supervisor.empty(output, "review")
        self.assertEqual(output.read_text(), "", "a fresh child starts with an empty file")

    def test_a_held_child_keeps_only_the_output_of_a_child_that_will_replay(self):
        """sd:8194: a new review after a held builder appended to the old JSON, and a second review ran."""
        supervisor = self.supervisor()
        output = self.root / "review.out"
        for held, name, kept in (({"name": "claude", "argv": [], "exit": 0, "as": "building"}, "review", False),
                                 ({"name": "review", "argv": ["x"], "exit": 0}, "push", False),
                                 # sd:13230: the review step lints the body before its review.
                                 ({"name": "review", "argv": ["x"], "exit": 0}, "lint", True),
                                 ({"name": "checks", "argv": ["x"], "exit": 0}, "review", True),
                                 ({"name": "enqueue", "argv": ["x"], "exit": 0}, "lint", True)):
            with self.subTest(held=held["name"], name=name):
                output.write_text("old answer")
                supervisor.held = held
                supervisor.empty(output, name)
                self.assertEqual(output.read_text(), "old answer" if kept else "")

    def test_a_held_claude_of_another_role_gives_no_offset(self):
        """sd:8194: a new fix was judged from the held builder's lines, so its cost and report repeated."""
        self.plan(claude=["pass"], sd_review=["clean"])
        logs = build_run.log_dir(self.logs, self.bundle["repo"])
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"{self.bundle['id']}.jsonl").write_text("12345678")
        supervisor = self.supervisor()
        supervisor.held = {"name": "claude", "argv": [], "exit": 0, "offset": 5, "as": "building"}
        self.assertEqual(supervisor.start_offset("fix:0"), 8)
        self.assertEqual(supervisor.start_offset("building"), 5)

    def test_a_held_claude_reads_its_own_log_lines(self):
        self.plan(claude=["pass"], sd_review=["clean"])
        logs = build_run.log_dir(self.logs, self.bundle["repo"])
        logs.mkdir(parents=True, exist_ok=True)
        supervisor = self.supervisor()
        supervisor.held = {"name": "claude", "argv": [], "exit": 0, "offset": 5}
        self.assertEqual(supervisor.start_offset(None), 5)
        supervisor.held = None
        (logs / f"{self.bundle['id']}.jsonl").write_text("12345678")
        self.assertEqual(supervisor.start_offset(None), 8)

    def test_a_walk_after_a_fault_starts_at_the_row_step_not_the_read_one(self):
        """A walk again in this process: the row moved past what `__init__` read."""
        self.plan(claude=["pass"], sd_review=["clean"])
        supervisor = self.supervisor()
        build.write(self.db, self.bundle["id"], step="enqueued")
        self.assertEqual(supervisor.walk(), {"run": self.bundle["id"], "outcome": None, "step": "enqueued"})

    def test_a_fix_interrupted_at_its_builder_resumes_at_the_fix(self):
        """The `fixing` step normally resumes at its review; a held builder is the fix's own continuation."""
        self.plan(claude=["pass"], sd_review=["clean"])
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        self.assertEqual(supervisor.worktree(), "building")  # a run at `fixing` has its worktree
        build.write(self.db, self.bundle["id"], step="fixing", session_id="session-fixture")
        supervisor.held = {"name": "claude", "argv": [], "exit": 0, "offset": 0, "session": False,
                           "descendants": False, "pid": 1, "as": "fix:0"}
        with mock.patch.object(supervisor, "fix", return_value={"run": "r"}) as fix:
            self.assertEqual(supervisor.walk(), {"run": "r"})
        fix.assert_called_once_with()

    def test_state_for_another_run_or_process_is_ignored(self):
        """Evidence: a handed-over state is this run's in this process, or nothing."""
        build.register(self.db, self.bundle["id"], pid=4242, pgid=4242, start="x")
        for state in ({"run": "other", "pid": os.getpid()}, {"run": self.bundle["id"], "pid": 4242}):
            with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}):
                ended = self.supervisor().run()
            self.assertIn("another supervisor", ended["why"])

    def test_no_child_inherits_the_handed_over_state(self):
        state = {"run": self.bundle["id"], "pid": os.getpid(), "child": None, "groups": None, "reviewed": None,
                 "ending": None, "marks": []}
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}):
            supervisor = self.supervisor(environ=None)
            self.assertIsNone(os.environ.get("SD_BUILD_RESUME"))
        self.assertIsNone(supervisor.env.get("SD_BUILD_RESUME"))

    def test_every_hub_fault_at_a_beat_keeps_the_child(self):
        """Each way the hub can refuse, the real types: `Fenced` and `HubConfigError` used to end the supervisor."""
        rid = "r" * 26
        faults = (self.UNREACHABLE, self.MISMATCH, remote.HubRestartNeeded("a", "b"), remote.UnknownOutcome(rid, "lost"),
                  remote.TransactionLost(rid), build_run.SchemaTooNew(9, 8), hub.Fenced("not the hub"),
                  hub.HubConfigError("no token"), remote.HubOnly("migrate", "hub.example.test:8769"),
                  hub.HubConflict(Path("/x/hub.json"), Path("/x/db"), "hub.example.test"))
        supervisor = self.supervisor()
        supervisor.logs.mkdir(parents=True, exist_ok=True)
        build.write(self.db, self.bundle["id"], step="reviewing")
        short = [sys.executable, "-c", "import time; time.sleep(0.5)"]
        for fault in faults:
            with self.subTest(kind=type(fault).__name__), \
                    patch_family(build, "beat", side_effect=fault), \
                    mock.patch.object(remote, "disk_holds", return_value=False, create=True):
                self.assertEqual(supervisor.child(short, cwd=self.root, name=type(fault).__name__), 0)

    def test_a_refusal_that_never_clears_stops_at_the_bounds(self):
        """A permanent refusal: the budget ends the child, `settle_seconds` ends the supervisor, the row is the reap's."""
        self.plan(claude=["hang"])
        refused = hub.Fenced("not the hub")

        supervisor = self.supervisor(timeout=1.0)
        supervisor.settle_seconds = 0.3
        with patch_family(build, "beat", side_effect=refused), patch_family(build, "end", side_effect=refused):
            ended = supervisor.run()
        self.assertIsNone(ended["outcome"])
        self.assertIn("no answer from the hub", ended["why"])
        self.assertTrue(group_gone(self.row()["builder_pgid"]))
        self.assertIsNone(self.row()["outcome"])

    def test_a_reaped_run_ends_the_kept_child_at_the_first_beat(self):
        """The new image finds the run moved: nothing else writes, and the kept child goes with it."""
        kept = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(end, kept)
        build.write(self.db, self.bundle["id"], step="building", builder_pgid=kept.pid, builder_start="x",
                    session_id="session-fixture")
        build.register(self.db, self.bundle["id"], pid=os.getpid(), pgid=os.getpgrp(), start="x")
        build.end(self.db, self.bundle["id"], "interrupted", "reaped while the image changed")
        state = {"run": self.bundle["id"], "pid": os.getpid(), "reviewed": None, "ending": None, "marks": [],
                 "groups": None, "child": {"name": "claude", "argv": [], "pid": kept.pid, "exit": None,
                                           "session": False, "offset": 0, "left": 30.0}}
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}):
            ended = self.supervisor().run()
        self.assertIn("ended or moved", ended["why"])
        self.assertTrue(group_gone(kept.pid))

    def test_the_budget_survives_the_exec(self):
        """The new image keeps what was left of the child's budget, so a refresh cannot extend it."""
        kept = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(end, kept)
        build.write(self.db, self.bundle["id"], step="building", builder_pgid=kept.pid, builder_start="x",
                    session_id="session-fixture", log_path="x")
        build.register(self.db, self.bundle["id"], pid=os.getpid(), pgid=os.getpgrp(), start="x")
        state = {"run": self.bundle["id"], "pid": os.getpid(), "reviewed": None, "ending": None, "marks": [],
                 "groups": None, "child": {"name": "claude", "argv": [], "pid": kept.pid, "exit": None,
                                           "session": False, "offset": 0, "left": 0.3}}
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}):
            ended = self.supervisor(timeout=500).run()
        self.assertEqual(ended["outcome"], "timed_out")
        self.assertTrue(group_gone(kept.pid))

    def test_an_unwarranted_disk_build_is_no_match(self):
        """A failed read or an older hub's mismatch is unknown: no exec."""
        current = remote.tree_digest(Path(remote.__file__).resolve().parent)
        self.assertTrue(remote.disk_holds(remote.BuildMismatch("build", "x", current, hub_build=current)))
        self.assertTrue(remote.disk_holds(remote.BuildMismatch("build", "x", current)))
        self.assertFalse(remote.disk_holds(remote.BuildMismatch("schema", 1, 2)))
        self.assertFalse(remote.disk_holds(remote.BuildMismatch("build", "x", "another")))
        with mock.patch.object(remote, "_hash_files", side_effect=OSError("moving")):
            self.assertFalse(remote.disk_holds(remote.BuildMismatch("build", "x", current, hub_build=current)))

    def test_the_exec_stays_put_when_the_new_image_does_not_load(self):
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1)), \
                mock.patch("os.execve") as execve:
            build_run.exec_in_place({"run": "r"})
        execve.assert_not_called()

    def test_a_connect_after_the_exec_waits_for_the_hub(self):
        state = {"run": "r", "pid": os.getpid(), "child": {"pid": 999999, "exit": None}}
        tries = []

        def connect_once():
            tries.append(1)
            if len(tries) == 1:
                raise OSError("no hub")
            return "session"

        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}), \
                mock.patch("time.sleep"):
            self.assertEqual(build_run.start_again("r", connect_once), "session")
        self.assertEqual(len(tries), 2)

    def test_every_hub_read_before_the_run_loop_is_retried_with_the_child_kept(self):
        """Round 2: only the connect was covered; a fault in a later read exited beside the live child."""
        self.assert_start_recovers(self.bundle["id"])

    def supervise_faulting(self, opened, *, state=None, **patches):
        state = resume_state(self.bundle["id"]) if state is None else state
        raw = state if isinstance(state, str) else json.dumps(state)
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": raw}), mock.patch("sd_db.connect", opened), \
                mock.patch("time.sleep"), mock.patch("sys.path", [str(BIN), str(BIN.parent / "lib" / "sd_pack"), *sys.path]), \
                mock.patch.object(ADAPTER, "log_root", return_value=self.logs), \
                patch_family(build, "kill_group") as kill, mock.patch("builtins.print"), moving_clock():
            with mock.patch.multiple(remote, **patches) if patches else contextlib.nullcontext():
                try:
                    ADAPTER.supervise_build(mock.Mock(run=self.bundle["id"]))
                except ADAPTER.WorkRefusal as refusal:
                    return refusal, kill
        return None, kill

    def test_a_start_that_never_succeeds_ends_the_kept_child(self):
        """Past the bound the child goes too: none outlives its supervisor, and the row stays the reap's."""
        closed, seen = [], []

        def opened(write=False):
            real = connect(self.database)
            refusing = Refuses(real, 1, self.UNREACHABLE, [])
            refusing.close = lambda: (closed.append(1), real.close())
            seen.append(refusing)
            return refusing

        refusal, kill = self.supervise_faulting(opened)
        self.assertIsNotNone(refusal, "the failure stands")
        kill.assert_called_once_with(424242)
        self.assertEqual(len(closed), len(seen), "each failed start closed its connection")

    def test_a_mismatch_in_the_start_follows_the_build(self):
        """The hub refuses this image for life: a retry cannot pass, at the connect or at a read after it."""
        def at_connect(write=False):
            raise self.MISMATCH

        def at_a_read(write=False):
            return Refuses(connect(self.database), 1, self.MISMATCH, [])

        for name, opened in (("connect", at_connect), ("read", at_a_read)):
            with self.subTest(name), patch_family(build_run, "exec_in_place", replaced, create=True):
                with self.assertRaises(Replaced) as image:
                    self.supervise_faulting(opened, disk_holds=lambda _: True)
                self.assertEqual(image.exception.state["child"]["pid"], 424242)
                self.assertEqual(image.exception.state["run"], self.bundle["id"])

    def test_a_wait_in_the_start_spends_the_childs_budget(self):
        """A hub outage at the start must not give the child its budget again."""
        lefts = []

        def opened(write=False):
            lefts.append(json.loads(os.environ["SD_BUILD_RESUME"])["child"]["left"])
            if len(lefts) == 1:
                raise self.UNREACHABLE
            return connect(self.database)

        with mock.patch.object(build_run.Supervisor, "run", return_value={"run": "r"}):
            self.supervise_faulting(opened)
        self.assertLess(lefts[1], lefts[0])

    def test_a_state_of_another_process_or_run_is_no_held_child(self):
        """Only this process's state for this run names a child to wait for or end; anything else is one try."""
        other = resume_state(self.bundle["id"])
        other["pid"] = os.getpid() + 1
        for state in (other, resume_state("another-run"), "{not json"):
            with self.subTest(state=str(state)[:24]):
                opened = mock.Mock(side_effect=self.UNREACHABLE)
                refusal, kill = self.supervise_faulting(opened, state=state)
                self.assertIsNotNone(refusal)
                self.assertEqual(opened.call_count, 1)
                kill.assert_not_called()

    def test_the_connects_follow_keeps_the_handed_over_state(self):
        """`bin/sd`'s hook follows at a connect's mismatch, then execs: the pid and this state go with it."""
        reruns = []
        with mock.patch.object(follow, "script", return_value=Path("/x/repo-sync.sh")), \
                mock.patch.object(follow, "_run_follow", return_value=(0, "", False)), \
                mock.patch.object(follow, "stdin_consumed", return_value=""), \
                mock.patch.object(remote, "sessions_opened", return_value=0):
            follow.attempt(self.MISMATCH, [], environ={"SD_BUILD_RESUME": "state"}, argv=["sd"], out=io.StringIO(),
                           rerun=lambda _, env: reruns.append(env))
        self.assertEqual(reruns[0]["SD_BUILD_RESUME"], "state")

    def test_a_resumed_supervisor_registers_nothing(self):
        """The one hub call `run()` makes outside its loop is the registration, which a resumed run skips."""
        state = resume_state(self.bundle["id"])
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}), \
                patch_family(build, "register") as register, \
                mock.patch.object(build_run.Supervisor, "ended", return_value={"run": self.bundle["id"]}):
            self.supervisor().run()
        register.assert_not_called()

    def test_a_fault_at_the_first_beat_of_a_kept_child_keeps_it(self):
        """The first hub call inside `run()`'s loop for an adopted child: the child stays until its budget."""
        kept = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(end, kept)
        build.write(self.db, self.bundle["id"], step="building", builder_pgid=kept.pid, builder_start="x",
                    session_id="session-fixture", log_path="x")
        build.register(self.db, self.bundle["id"], pid=os.getpid(), pgid=os.getpgrp(), start="x")
        state = resume_state(self.bundle["id"], kept.pid)
        state["child"]["left"] = 1.0
        patch, fired = self.faults_once("beat", self.UNREACHABLE)
        with patch, mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}):
            ended = self.supervisor(timeout=500).run()
        self.assertEqual(fired, ["beat"])
        self.assertEqual(ended["outcome"], "timed_out")
        self.assertTrue(group_gone(kept.pid))

    def test_a_connect_that_never_returns_ends_the_kept_child(self):
        state = {"run": "r", "pid": os.getpid(), "child": {"pid": 424242, "exit": None}}
        with mock.patch.dict(os.environ, {"SD_BUILD_RESUME": json.dumps(state)}), \
                mock.patch("time.sleep"), patch_family(build, "kill_group") as kill:
            with self.assertRaises(OSError):
                build_run.start_again("r", mock.Mock(side_effect=OSError("no hub")), bound=0)
        kill.assert_called_once_with(424242)

    def test_a_connect_with_no_handed_over_state_is_one_try(self):
        connect = mock.Mock(side_effect=OSError("no hub"))
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("SD_BUILD_RESUME", None)
            with self.assertRaises(OSError):
                build_run.start_again("r", connect)
        connect.assert_called_once_with()


class Budget(unittest.TestCase):
    def test_a_build_child_gets_two_hours(self):
        """25 of 263 runs died at 3600 s, 13 building and 12 reviewing (sd:8204)."""
        self.assertEqual(build_run.TIMEOUT_SECONDS, 7200)

    def test_a_supervisor_reads_its_runs_claimed_budget(self):
        """sd:9109 review: the child timeout read the machine's cap; it is now the budget the claim fixed."""
        with patch_family(build_run.build, "bundle_max", return_value=1), \
                patch_family(build_run.build, "run", return_value={"repo": "~/repos/a", "work_path": "/w",
                                                                       "build": 1, "budget_minutes": 200}), \
                patch_family(build_run, "_lead_item", return_value=(1, [])), \
                mock.patch.object(build_run.Supervisor, "take_resume"):
            supervisor = build_run.Supervisor(mock.Mock(), "r", tools=mock.Mock(), log_root=Path("/l"),
                                              cited=lambda *_: None)
        self.assertEqual(supervisor.timeout, 12000)


class ChildEnvironment(unittest.TestCase):
    """Only a repository's own checks get GITHUB_TOKEN from the operator's PAT (sd:8506, sd:8515)."""

    def test_the_supervisor_env_holds_no_github_token_from_the_pat(self) -> None:
        """sd:8515: gh and its credential helper would act as the PAT, not the gh login."""
        env = build_run._environ({"GITHUB_PERSONAL_ACCESS_TOKEN": "example-pat"}, "run")
        self.assertIsNone(env.get("GITHUB_TOKEN"))

    def test_a_check_gets_github_token_from_the_pat(self) -> None:
        env = build_run._checks_environ({"GITHUB_PERSONAL_ACCESS_TOKEN": "example-pat"})
        self.assertEqual(env.get("GITHUB_TOKEN"), "example-pat")

    def test_a_set_github_token_wins(self) -> None:
        env = build_run._checks_environ({"GITHUB_PERSONAL_ACCESS_TOKEN": "example-pat",
                                         "GITHUB_TOKEN": "example-own"})
        self.assertEqual(env["GITHUB_TOKEN"], "example-own")



class Heartbeat(Case):
    """pack sd:13599: the supervisor's heartbeat thread, its exit and signal lines, and what a timeout records."""

    def setUp(self):
        super().setUp()
        self.press()
        self.ident = self.bundle["id"]
        self.old = "2000-01-01T00:00:00+00:00"
        self.assertTrue(build.write(self.db, self.ident, heartbeat_at=self.old))

    def sleeper(self) -> subprocess.Popen:
        process = subprocess.Popen(["sleep", "30"], start_new_session=True)
        def ended() -> None:
            process.kill()
            process.wait()
        self.addCleanup(ended)
        return process

    def heart(self, **options) -> build_run_heart.Heart:
        options = {"beat_seconds": 0.1, "probe": build.Probe, **options}
        return build_run_heart.Heart(lambda: connect(self.database), self.ident, **options)

    def beat_at(self) -> str:
        return build.run(self.db, self.ident)["heartbeat_at"]

    def test_a_live_group_is_beaten_and_nothing_else(self):
        """Failure table, Heart: a live child beats; none, a gone group, a deadline passed or a fault do not."""
        heart = self.heart()
        self.assertEqual(heart.pulse(), "idle")
        child = self.sleeper()
        heart.watch(child.pid, time.monotonic() + 30)
        self.assertEqual(heart.pulse(), "beat")
        self.assertNotEqual(self.beat_at(), self.old)
        self.assertTrue(build.write(self.db, self.ident, heartbeat_at=self.old))
        heart.watch(child.pid, time.monotonic() - 1)
        with mock.patch("builtins.print"):
            self.assertEqual(heart.pulse(), "late")
        child.kill()
        child.wait()
        heart.watch(child.pid, time.monotonic() + 30)
        with mock.patch("builtins.print"):
            self.assertEqual(heart.pulse(), "gone")
        self.assertEqual(self.beat_at(), self.old, "no beat for a child that ran late or whose group is gone")
        heart.connection.close()

    def test_a_failed_beat_is_no_verdict_and_no_raise(self):
        """Failure table, Heart: a connect or beat that fails is `unknown`; the thread lives to try again."""
        child = self.sleeper()
        for fault in (OSError("no route"), sqlite3.OperationalError("database is locked"), HubFaults.UNREACHABLE):
            with self.subTest(fault=type(fault).__name__):
                def refused(fault=fault):
                    raise fault
                heart = build_run_heart.Heart(refused, self.ident, beat_seconds=0.1, probe=build.Probe)
                heart.watch(child.pid, time.monotonic() + 30)
                with mock.patch("builtins.print"):
                    self.assertEqual(heart.pulse(), "unknown")
        self.assertEqual(self.beat_at(), self.old)

    def test_an_ended_run_is_not_beaten(self):
        """Failure table, Heart: a run that ended reads `ended`; its row keeps the end."""
        child = self.sleeper()
        build.end(self.db, self.ident, "cancelled", "cancelled")
        heart = self.heart()
        heart.watch(child.pid, time.monotonic() + 30)
        self.assertEqual(heart.pulse(), "ended")
        heart.connection.close()

    def test_the_thread_beats_while_the_main_thread_is_held(self):
        """Failure table, Waiting: the main thread held in its own beat for 1.5 s; the thread beats a live child
        from its own connection, and is gone once the run ends."""
        self.plan(claude=["hang"])
        beats: list[bool] = []
        real = build.beat

        def recorded(connection, ident):
            beats.append(threading.current_thread() is not threading.main_thread())
            return real(connection, ident)

        supervisor = self.supervisor(connect=lambda: connect(self.database))
        building, held = supervisor.building, list[bool]()

        def hung() -> str | dict:
            supervisor.timeout = 3
            return building()

        main_beat = supervisor.beat

        def stalled(process):
            if not held:
                held.append(True)
                time.sleep(1.5)
            return main_beat(process)

        supervisor.building, supervisor.beat = hung, stalled
        with mock.patch.object(build_run_heart.build, "beat", recorded), \
                mock.patch("sys.stderr", io.StringIO()):
            ended = supervisor.run()
        self.assertEqual(ended["outcome"], "timed_out")
        self.assertGreaterEqual(beats.count(True), 3, beats)
        self.assertIsNone(supervisor.heart)
        self.assertFalse([thread for thread in threading.enumerate() if thread.name.startswith("sd-heart-")])

    def test_a_timeout_records_the_last_tool_call_and_the_tree(self):
        """Ruling #125401: a timed-out builder's detail names its last tool call, unanswered, and the processes
        its groups held before the kill; stderr names the run's exit and the signal handlers are put back."""
        self.plan(claude=["hang_tool"])
        supervisor = self.supervisor()
        building = supervisor.building

        def hung() -> str | dict:
            supervisor.timeout = 2
            return building()

        supervisor.building = hung
        before = signal.getsignal(signal.SIGTERM)
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            ended = supervisor.run()
        self.assertEqual(ended["outcome"], "timed_out")
        detail = build.run(self.db, self.ident)["detail"]
        self.assertRegex(detail, r"^a child ran past \d+ s; its group was ended")  # telemetry's pattern
        self.assertIn("Last tool call: Bash, input keys: command (no result yet)", detail)
        tree = detail.split("Its processes then", 1)[1]
        self.assertRegex(tree, r"(?m) sleep$")
        self.assertNotIn("sleep 97", tree, "no argument reaches the row")
        self.assertNotIn("headless", detail, "a claude child's prompt never reaches the row")
        self.assertIn(f"build run {self.ident} supervisor pid {os.getpid()}", stderr.getvalue())
        self.assertIn('exits: {"run"', stderr.getvalue())
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_the_supervise_verb_gives_the_thread_its_own_connection(self):
        """`sd builds dispatch --supervise` hands the supervisor a `connect` that opens a second write connection:
        the thread may not share the main thread's sqlite3 one."""
        seen, opened = [], []

        def reached(supervisor):
            seen.append(supervisor.connect)
            return {"run": self.ident}

        def connecting(write=False):
            opened.append(write)
            return connect(self.database)

        with mock.patch("sd_db.connect", connecting), \
                mock.patch("sys.path", [str(BIN), str(BIN.parent / "lib" / "sd_pack"), *sys.path]), \
                mock.patch.object(ADAPTER, "log_root", return_value=self.logs), \
                mock.patch.object(build_run.Supervisor, "run", reached), mock.patch("builtins.print"):
            ADAPTER.supervise_build(mock.Mock(run=self.ident))
            self.assertEqual(len(seen), 1)
            own = seen[0]()
        self.addCleanup(own.close)
        self.assertEqual(opened, [True, True])
        self.assertEqual(build.run(own, self.ident)["id"], self.ident)

    def test_last_tool_call_reads_what_the_log_holds(self):
        """`last_tool_call`: none, an answered one, and an unread log, which is not "no call"."""
        log = self.root / "stream.jsonl"
        log.write_text('{"type": "system"}\nnot json\n')
        self.assertIsNone(build_run_heart.last_tool_call(log))
        log.write_text(json.dumps({"message": {"content": [{"type": "tool_use", "id": "a", "name": "Grep",
                                                            "input": {"pattern": "x" * 900}}]}}) + "\n" +
                       json.dumps({"message": {"content": [{"type": "tool_result", "tool_use_id": "a"}]}}) + "\n")
        self.assertEqual(build_run_heart.last_tool_call(log), "Grep, input keys: pattern (its result came)")
        self.assertEqual(build_run_heart.last_tool_call(self.root / "missing"), "stream log unread: FileNotFoundError")

    def test_a_tool_call_names_no_input_value(self):
        """Class pass, sensitive values: a tool input's values (a command, a file's text, a token) never reach the
        run's detail; its keys and the tool's name do, one line each, capped."""
        log = self.root / "stream.jsonl"
        secret = "ghp_" + "s" * 36
        calls: list[dict[str, Any]] = [{"type": "tool_use", "id": "a", "name": "Bash\nInjected", "input": {
            "command": f"curl -H 'Authorization: {secret}' https://example.test", "description": secret}},
            {"type": "tool_use", "id": "b", "name": "W" * 300, "input": {"k" * 300: 1, **{f"k{n}": n for n in range(40)}}},
            {"type": "tool_use", "id": "c", "name": "Edit", "input": ["not", "a", "dict", secret]}]
        for call in calls:
            with self.subTest(call=call["id"]):
                log.write_text(json.dumps({"message": {"content": [call]}}) + "\n")
                said = build_run_heart.last_tool_call(log) or ""
                self.assertNotIn(secret, said)
                self.assertNotIn("\n", said)
                self.assertLessEqual(len(said), build_run_heart.CALL_MAX + 40, said)
        self.assertEqual(said, "Edit, input keys: none (no result yet)")

    def test_the_process_tree_names_programs_not_arguments(self):
        """Class pass, sensitive values: `process_tree` reads each process's program, never its argv."""
        secret = "token=" + "s" * 30
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", secret],
                                 start_new_session=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        time.sleep(0.3)
        tree = build_run_heart.process_tree([child.pid])
        self.assertIn(str(child.pid), tree)
        self.assertNotIn(secret, tree)
        self.assertNotIn("time.sleep", tree)

    def test_a_requested_cancel_is_not_beaten(self):
        """Class pass, the thread bypassing the main thread's checks: a cancel requested at a cancellable step
        gets no beat from the thread, so a stalled supervisor's cancelled run goes stale; at a step a cancel
        does not stop, the thread beats as the main thread would."""
        child = self.sleeper()
        for step, verdict in (("building", "cancelled"), ("enqueued", "beat")):
            with self.subTest(step=step):
                self.db.execute("UPDATE runner_run SET cancel_requested = 'operator', step = ?, heartbeat_at = ? "
                                "WHERE id = ?", (step, self.old, self.ident))
                self.db.commit()
                heart = self.heart()
                heart.watch(child.pid, time.monotonic() + 30)
                with mock.patch("builtins.print"):
                    self.assertEqual(heart.pulse(), verdict)
                self.assertEqual(self.beat_at() == self.old, verdict == "cancelled")
                heart.connection.close()

    def test_a_diagnostic_that_raises_still_ends_the_group(self):
        """Class pass, a diagnostic raising into the kill path: whatever `process_tree` or `last_tool_call` raises,
        the timed-out child's group is still ended and the run still reads timed_out, naming the fault."""
        for target in ("process_tree", "last_tool_call"):
            with self.subTest(target=target):
                self.setUp()
                self.plan(claude=["hang_tool"])
                supervisor = self.supervisor()
                building = supervisor.building

                def hung(supervisor=supervisor, building=building) -> str | dict:
                    supervisor.timeout = 2
                    return building()

                supervisor.building = hung
                with mock.patch.object(build_run, target, side_effect=RecursionError("deep")), \
                        mock.patch("sys.stderr", io.StringIO()):
                    ended = supervisor.run()
                self.assertEqual(ended["outcome"], "timed_out", ended)
                self.assertIn("Its diagnostics unread: RecursionError", build.run(self.db, self.ident)["detail"])
                self.assertFalse(build.Probe.group(supervisor.last["pid"]))

    def test_the_diagnostic_readers_survive_odd_input(self):
        """Class pass: the readers themselves return a line, never raise, on a negative offset, an unhashable id,
        a nesting past the recursion limit, or a `ps` whose output does not decode."""
        log = self.root / "stream.jsonl"
        log.write_text(json.dumps({"message": {"content": [{"type": "tool_use", "id": ["x"], "name": "Read",
                                                            "input": {}}]}}) + "\n" + "[" * 100000 + "\n")
        self.assertEqual(build_run_heart.last_tool_call(log, -5), "Read, input keys: none (no result yet)")
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=b"1 1 1 00:01 \xff\xfe/bin/x\n", stderr=b"")):
            self.assertIn("x", build_run_heart.process_tree([1]))

    def test_a_result_that_does_not_serialise_still_exits(self):
        """Class pass: the exit line of `run()` never raises over a result it cannot write as JSON."""
        supervisor = self.supervisor()
        with mock.patch.object(supervisor, "registered", return_value={"run": self.ident, "odd": {1, 2}}), \
                mock.patch("sys.stderr", io.StringIO()) as stderr:
            self.assertEqual(supervisor.run()["odd"], {1, 2})
        self.assertIn("exits:", stderr.getvalue())

    def test_a_signal_names_the_supervisor_then_acts(self):
        """Failure table, Exit: SIGTERM prints the run and its threads' stacks, then ends the process as it would
        have; `undo` puts the handlers back."""
        script = ("import os, signal, sys, time\n"
                  "from sd_db import build_run_heart\n"
                  "build_run_heart.diagnose_signals(lambda: 'build run R supervisor')\n"
                  "os.kill(os.getpid(), signal.SIGTERM)\n"
                  "time.sleep(5)\n"
                  "print('survived')\n")
        lib = str(Path(__file__).resolve().parents[2] / "lib")
        done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30,
                              env={**os.environ, "PYTHONPATH": lib}, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, -signal.SIGTERM, done.stderr)
        self.assertIn("sd: build run R supervisor got SIGTERM from outside", done.stderr)
        self.assertIn("most recent call first", done.stderr)
        self.assertNotIn("survived", done.stdout)
        before = [signal.getsignal(signum) for signum in build_run_heart.SIGNALS]
        with mock.patch("sys.stderr", io.StringIO()):
            undo = build_run_heart.diagnose_signals(lambda: "x")
        self.assertNotEqual([signal.getsignal(signum) for signum in build_run_heart.SIGNALS], before)
        undo()
        self.assertEqual([signal.getsignal(signum) for signum in build_run_heart.SIGNALS], before)


def boundary_cite(db, repo):
    """Open items `prefix` and `cited`, `cited` // 10 == `prefix`, and a FILE reason citing `cited` that
    REASON_MAX cuts to a cite of `prefix` (review of build 4456)."""
    from sd_db.writes import create_item

    prefix = create_item(db, kind="task", title="an unrelated open item", repo=str(repo))
    cited = prefix
    while cited < prefix * 10:
        cited = create_item(db, kind="task", title="the lead's own filing", repo=str(repo))
    assert cited // 10 == prefix, (cited, prefix)
    tail = f" filed as sd:{prefix}"
    reason = "x" * (build_run.REASON_MAX - len(tail)) + f" filed as sd:{cited}"
    assert " ".join(reason.split())[:build_run.REASON_MAX].endswith(tail)
    return cited, prefix, reason


def follow_ups(db):
    return [title for (title,) in db.execute("SELECT title FROM item WHERE title LIKE 'Review follow-up from build %'")]


def ruled_on(db, item):
    """The ruling-round comments on `item`: the ones a FILE ruling leaves on the item it cites."""
    return [body for (body,) in db.execute("SELECT body FROM note WHERE item = ? AND body LIKE '%ruling round ruled%'",
                                           (item,))]


if __name__ == "__main__":
    unittest.main()
