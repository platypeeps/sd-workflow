"""`sd skill review NAME --eval FILE`: does a pack skill beat the bare model (sd:15100)?

FILE holds the model and at least five distinct prompts, each with checks a
script can decide: patterns the answer must hold and must not. Each prompt is
answered once with the skill's text in the system prompt and once without. No
model judges, so a score costs nothing: the answers are kept beside FILE, keyed
by model, prompt and skill text, and only a missing one is asked for, when
`--max-runs` allows it.

It scores the skill's text, not whether a session would pick the skill.
`claude` tells the model whose account it runs on, so an answer can hold your
name: read the record before you commit it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import re
import tempfile
from collections.abc import Callable
from typing import Any

import sd_fleet
import sd_lib

MIN_PROMPTS = 5
#: One-sided sign test over the prompts; five wins of five is the least that passes (1/32).
ALPHA = 0.05
RUN_SECONDS = 300
CHECKS = ("must", "must_not")
Runner = Callable[[str, str, str], dict[str, Any]]


class EvalError(Exception):
    """An eval that cannot be scored; the message names why."""


def folded_prompt(prompt: str) -> str:
    return " ".join(prompt.split()).casefold()


def eval_json(path: pathlib.Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise EvalError(f"{path} does not read: {error}") from None


def eval_prompt(number: int, row: Any, named: re.Pattern[str], skill: str) -> dict[str, Any]:
    """One prompt with its patterns compiled, or a refusal; `named` finds the skill's name in it."""
    if not isinstance(row, dict) or not isinstance(row.get("prompt"), str) or not row["prompt"].strip():
        raise EvalError(f"prompt {number} has no `prompt` text")
    if named.search(row["prompt"]):
        raise EvalError(f"prompt {number} names {skill}: the bare model would be told what to imitate")
    checks: dict[str, list[re.Pattern[str]]] = {}
    for kind in CHECKS:
        patterns = row.get(kind, [])
        if not isinstance(patterns, list) or not all(isinstance(each, str) and each for each in patterns):
            raise EvalError(f"prompt {number}'s `{kind}` is not a list of patterns")
        try:
            checks[kind] = [re.compile(each, re.IGNORECASE | re.MULTILINE) for each in patterns]
        except (re.error, OverflowError) as error:
            raise EvalError(f"prompt {number}'s `{kind}` holds a pattern that does not compile: {error}") from None
    if not any(checks.values()):
        raise EvalError(f"prompt {number} has no check, so it can only tie")
    return {"prompt": row["prompt"], **checks}


def load_eval(path: pathlib.Path, skill: str) -> dict[str, Any]:
    """The eval in `path`, its patterns compiled, or a refusal."""
    found = eval_json(path)
    rows = found.get("prompts") if isinstance(found, dict) else None
    if not isinstance(rows, list) or not isinstance(found.get("model"), str) or not found["model"].strip():
        raise EvalError(f"{path} needs `model`, a name, and `prompts`, a list")
    # A letter or digit on either side makes it another word; a markdown `_` does not.
    named = re.compile(r"(?<![^\W_])" + r"[-_\s]*".join(map(re.escape, skill.split("-"))) + r"(?![^\W_])", re.IGNORECASE)
    prompts = [eval_prompt(number, row, named, skill) for number, row in enumerate(rows, 1)]
    distinct = len({folded_prompt(row["prompt"]) for row in prompts})
    if distinct < MIN_PROMPTS or distinct != len(prompts):
        raise EvalError(f"{path} holds {distinct} distinct prompts of {len(prompts)}; a score needs at least "
                        f"{MIN_PROMPTS}, each asked once: a repeat measures the model's spread, not the skill")
    return {"model": found["model"].strip(), "prompts": prompts}


def whole_skill(root: pathlib.Path, skill: str) -> str:
    """The skill's SKILL.md, then every other Markdown file it ships: a run has no tool to read them with."""
    folder = next((path.parent for parent in ("skills", "contrib") for path in sorted((root / parent).glob("*/SKILL.md"))
                   if path.parent.name == skill), None)
    if folder is None:
        raise EvalError(f"the pack has no skill {skill!r}")
    main = folder / "SKILL.md"
    files = [main, *(path for path in sorted(folder.rglob("*.md")) if path != main)]
    home = root.resolve() / folder.relative_to(root)
    for path in files:
        if not path.resolve().is_relative_to(home):
            raise EvalError(f"{path} is a link out of the skill; its text would go to the model")
    return "\n\n".join(f"# {path.relative_to(folder)}\n\n{path.read_text(encoding='utf-8')}" for path in files)


def eval_key(model: str, prompt: str, text: str) -> str:
    return hashlib.sha256(json.dumps([model, prompt, text]).encode()).hexdigest()


def checks_passed(row: dict[str, Any], answer: str) -> int:
    return (sum(bool(each.search(answer)) for each in row["must"])
            + sum(not each.search(answer) for each in row["must_not"]))


def score_pairs(prompts: list[dict[str, Any]], pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """`pairs` holds each prompt's answers, with the skill and without. A tie is no win, so it counts against."""
    rows = []
    for row, (skilled, bare) in zip(prompts, pairs, strict=True):
        got = checks_passed(row, skilled), checks_passed(row, bare)
        rows.append({"skill": got[0], "bare": got[1], "checks": len(row["must"]) + len(row["must_not"]),
                     "result": "better" if got[0] > got[1] else "tie" if got[0] == got[1] else "worse"})
    wins, count = sum(row["result"] == "better" for row in rows), len(rows)
    chance = sum(math.comb(count, k) for k in range(wins, count + 1)) / 2 ** count
    return {"rows": rows, "wins": wins, "p": chance, "beats_bare": chance <= ALPHA}


def ask_model(model: str, prompt: str, text: str) -> dict[str, Any]:
    """One `claude -p` with no tools, no settings and no memory files, in an empty folder: the answer and its use."""
    argv = ["claude", "-p", prompt, "--model", model, "--tools", "", "--setting-sources", "", "--strict-mcp-config",
            "--disable-slash-commands", "--no-session-persistence", "--permission-mode", "dontAsk",
            "--output-format", "json"]
    if text:
        argv += ["--append-system-prompt", text]
    with tempfile.TemporaryDirectory(prefix="sd-skill-eval-") as empty:
        try:
            done = sd_lib.run_group(argv, cwd=pathlib.Path(empty), env=dict(os.environ), timeout=RUN_SECONDS)
        except (sd_lib.GroupTimeout, OSError) as error:
            raise EvalError(f"the model run did not finish: {error}") from None
    try:
        reply = json.loads(done.stdout)
        answer, usage = reply["result"], reply["usage"]
        tokens = {name: usage[name] for name in ("input_tokens", "cache_creation_input_tokens",
                                                 "cache_read_input_tokens", "output_tokens")}
        good = not reply.get("is_error") and done.returncode == 0 and isinstance(answer, str) and answer.strip() \
            and all(type(count) is int for count in tokens.values())
    except (ValueError, KeyError, TypeError):
        good = False
    if not good:
        raise EvalError(f"the model run exited {done.returncode} with no answer: {(done.stderr or done.stdout)[-300:]!r}")
    return {"answer": answer, "tokens": tokens}


def eval_skill(path: pathlib.Path, skill: str, root: pathlib.Path, max_runs: int = 0, runner: Runner = ask_model) -> dict[str, Any]:
    """Score `skill` on the eval in `path`; at most `max_runs` missing answers are asked for, each kept at once."""
    text, found = whole_skill(root, skill), load_eval(path, skill)
    kept = path.with_suffix(".answers.json")
    answers = eval_json(kept) if kept.exists() else {}
    if not isinstance(answers, dict) or not all(
            isinstance(each, dict) and isinstance(each.get("answer"), str) and isinstance(each.get("tokens"), dict)
            and all(type(count) is int for count in each["tokens"].values()) for each in answers.values()):
        raise EvalError(f"{kept} holds something other than recorded answers; move it away to ask again")
    asked = [(row["prompt"], arm, eval_key(found["model"], row["prompt"], arm))
             for row in found["prompts"] for arm in (text, "")]
    missing = [each for each in asked if not answers.get(each[2], {"answer": ""})["answer"].strip()]
    if len(missing) > max_runs:
        raise EvalError(f"{len(missing)} of {len(asked)} answers are not recorded, and each is one paid model run; "
                        f"--max-runs {len(missing)} asks for them")
    for prompt, arm, name in missing:
        answers[name] = runner(found["model"], prompt, arm)
        # Kept after each run: one that stops halfway pays for none twice.
        sd_fleet.replace_whole(kept, json.dumps(answers, indent=1, sort_keys=True) + "\n", through=False)
    used = [answers[name] for _, _, name in asked]
    pairs = [(used[at]["answer"], used[at + 1]["answer"]) for at in range(0, len(used), 2)]
    return {"skill": skill, "model": found["model"], "runs": len(missing), **score_pairs(found["prompts"], pairs),
            "tokens": {arm: token_sums([each["tokens"] for each in used[at::2]]) for at, arm in enumerate(("skill", "bare"))}}


def token_sums(rows: list[dict[str, int]]) -> dict[str, int]:
    return {name: sum(row.get(name, 0) for row in rows) for name in sorted({name for row in rows for name in row})}


def eval_report(report: dict[str, Any]) -> str:
    count = len(report["rows"])
    out = [f"{report['skill']} against bare {report['model']}: better on {report['wins']} of {count} prompts, "
           f"p={report['p']:.3f}: {'beats the bare model' if report['beats_bare'] else 'not shown to beat the bare model'}"]
    out += [f"  {number}. {row['result']}: skill {row['skill']}, bare {row['bare']} of {row['checks']} checks"
            for number, row in enumerate(report["rows"], 1)]
    out += [f"tokens, {arm}: " + ", ".join(f"{name.removesuffix('_tokens')} {value}" for name, value in used.items())
            for arm, used in report["tokens"].items()]
    return "\n".join([*out, f"model runs now: {report['runs']}"])


def run_eval(args: argparse.Namespace, root: pathlib.Path) -> int:
    report = eval_skill(pathlib.Path(args.eval), args.name, root, args.max_runs)
    print(json.dumps(report) if args.json else eval_report(report))
    return 0
