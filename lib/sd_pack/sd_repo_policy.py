"""A repository's policy: how agents act in it (sd:6715, docs/work/2026-10-29-repo-policy/design.md).

The `policy` declaration on the repo row (sd:5109) says whose rules a repository follows:

    sd db repo declare PATH policy "$(cat <config>/policy/<org>.json)"

No declaration reads as `mode: managed` with today's defaults (`DEFAULTS`), so a repository without one changes
nothing. An org or external repository never takes `auto` for `commit`, `push`, `pr`, `merge` or `issues` (note #34749):
`problems` refuses it, so no reader has to. `commit_convention` is checked by `check_message` where sd moves a commit
out: `sd-ship lane enqueue` checks each branch commit and the title before the push, and `sd-ship merge` rewrites
an alias in the squash subject; never by a hook installed into the repository: an org repository owns its hooks.

The `review` declaration stays the `sd-review` routing; `policy.review` is people and bots, not lenses.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from typing import Any, TypeGuard

MODES = ("managed", "org", "external")
ACTS = ("commit", "push", "pr")
ACT_VALUES = ("ask", "auto")
#: `merge`: whether the runner merges without asking, the row setting `sd db repo runner-merge` writes (pack sd:7366);
#: a fourth act, `ask` when absent in every mode.
MERGE = "merge"
MERGE_METHODS = ("rebase", "squash", "merge")
ISSUES = ("off", "read", "ask", "file")
#: `issues_scope`: which intake issues the repository lists (pack sd:7672); `all` when absent. It governs no write.
ISSUES_SCOPES = ("all", "mine")
REVIEW_FIELDS = {"human": None, "reviewers": None, "bot_order": None, "request_when": ("after-green", "on-open"),
                 "bots": ("ignore", "triage", "blocking-only"), "copilot": ("never", "on-request"),
                 "after_approval": ("add-commits-only", "rebase-ok")}
CONVENTION_FIELDS = ("types", "aliases", "body", "footer", "title_max", "line_max", "release_types", "trailers",
                     "attribution")
#: `trailers` (sd:11308): each a `<Key>: <value>` line the trailer block holds; a placeholder stands for its pattern.
PLACEHOLDERS = {"{jira}": r"[A-Z][A-Z0-9_]*-[0-9]+", "{author}": r"[^<>\n]*\S <[^<>@\s]+@[^<>\s]+>"}
TRAILER = re.compile(r"^(?P<key>[A-Za-z][A-Za-z0-9-]*): (?P<value>\S.*)$")
#: `attribution: none` refuses these lines outside a fence; absent or `allowed` checks nothing.
#: "Generated with" counts only as a label: a linked tool name, or after a symbol such as an emoji;
#: prose that starts with the words passes (lane review); a `Generated-with:` trailer counts too (sd:11809).
ATTRIBUTION = re.compile(r"(?i)^(\W*co-authored-by:|\W*generated-with\s*:|\s*generated[ -]with\s*\["
                         r"|\s*[^\w\s]+\s*generated[ -]with\b)")
#: `ci`: the provider `sd-ship merge` waits on, its base URL and the job path; `{pr}` in the job is the PR number.
#: `github` (absent too) and `local` are the row setting `sd db repo ci` writes (pack sd:7366); `jenkins` needs both.
CI_FIELDS = ("provider", "url", "job")
CI_PROVIDERS = ("github", "local", "jenkins")
#: `test`: run `setup` before the checks and `teardown` after them; each name in `env` must be set.
TEST_FIELDS = ("setup", "env", "teardown")
#: `release`: the chain after a merge (sd:6881, sd:7014, `sd_release`); the deploy three are declared together.
RELEASE_FIELDS = ("deploy_repo", "file", "key", "verify")
RELEASE_DEPLOY = ("deploy_repo", "file", "key")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
#: `runtime_data`: globs of the files code reads as data, by no name, whatever their kind (sd:10906): a build's
#: ruling round that changes one applies no reject or file ruling (`build_run.unwalked`).
RUNTIME_DATA = "runtime_data"
#: `contribution` (sd:12016): `issue_first` refuses prepare until the item cites a GitHub issue of the repository;
#: `cla` holds the merge until a CLA check passed on the head; `pr_template` names the template whose headings
#: the pull-request body keeps. `via: fork` is declared but not yet acted on: prepare refuses it.
CONTRIBUTION_FIELDS = ("via", "issue_first", "cla", "pr_template")
CONTRIBUTION_VIA = ("branch", "fork")
#: The exact check and status names of the common CLA bots, case-folded (sd:12016): no substring match.
#: A DCO check is no CLA: it certifies each commit's origin, not a signed agreement (sd:12016 review).
CLA_CHECKS = ("license/cla", "cla/google", "easycla", "cla-assistant", "cla")
#: `base`: the branch the lane opens and merges pull requests against, when not GitHub's default (sd:12894).
BASE = "base"
#: Slice 2's keys (design § Slices): accepted as objects now, so a preset written for both slices declares once.
LATER = ("ci", "release", "test", "links")

#: What a repository without a policy reads as: the operator's own rules.
DEFAULTS: dict[str, Any] = {"mode": "managed", "commit": "auto", "push": "auto", "pr": "auto", MERGE: "ask",
                            "merge_method": "squash", "issues": "off", "review": {"human": 0},
                            "commit_convention": {"title_max": 63, "line_max": 72, "body": "optional"}}

#: A Conventional Commit subject: `type(scope)!: text`.
SUBJECT = re.compile(r"^(?P<type>[a-z]+)(?P<rest>(?:\([^)]*\))?!?: \S.*)$")


def _choice(value: dict, key: str, choices: tuple, where: str) -> list[str]:
    if key in value and value[key] not in choices:
        return [f"{where}: {key} is one of {', '.join(choices)}, not {value[key]!r}"]
    return []


def _words(value: Any) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(word, str) and word.strip() for word in value)


def _count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 1000


def _review_problems(review: Any, where: str) -> list[str]:
    if not isinstance(review, dict):
        return [f"{where} is a JSON object"]
    extra = sorted(set(review) - set(REVIEW_FIELDS))
    problems = [f"{where}: unknown key(s) {', '.join(extra)}"] if extra else []
    if "human" in review and not (_count(review["human"]) and review["human"] <= 10):
        problems.append(f"{where}: human is the number of approvals required, 0 to 10")
    if "reviewers" in review and not _words(review["reviewers"]):
        problems.append(f"{where}: reviewers is a list of names")
    order = review.get("bot_order")
    if "bot_order" in review and not (_words(order) and len({bot.lower() for bot in order}) == len(order)):
        problems.append(f"{where}: bot_order is a list of distinct bot logins, in the order they review")
    for key, choices in REVIEW_FIELDS.items():
        if choices:
            problems += _choice(review, key, choices, where)
    return problems


def _convention_problems(convention: Any, where: str) -> list[str]:
    if not isinstance(convention, dict):
        return [f"{where} is a JSON object"]
    extra = sorted(set(convention) - set(CONVENTION_FIELDS))
    problems = [f"{where}: unknown key(s) {', '.join(extra)}"] if extra else []
    for key in ("types", "release_types"):
        if key in convention and not _words(convention[key]):
            problems.append(f"{where}: {key} is a list of commit types")
    aliases = convention.get("aliases", {})
    if not (isinstance(aliases, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in aliases.items())):
        problems.append(f"{where}: aliases maps a type to the type it is rewritten to")
    elif "types" in convention and _words(convention["types"]):
        problems += [f"{where}: alias {key} -> {to} names no declared type" for key, to in sorted(aliases.items())
                     if to not in convention["types"]]
    return (problems + _choice(convention, "body", ("required", "optional"), where)
            + _choice(convention, "attribution", ("none", "allowed"), where) + _trailer_problems(convention, where)
            + _shape_problems(convention, where))


def _trailer_problems(convention: dict, where: str) -> list[str]:
    if "trailers" not in convention:
        return []
    if not _words(convention["trailers"]):
        return [f"{where}: trailers is a list of <Key>: <value> templates"]
    found = []
    for template in convention["trailers"]:
        line = TRAILER.match(template)
        if line is None:
            found.append(f"{where}: trailer {template!r} is not <Key>: <value>")
            continue
        found += [f"{where}: trailer {template!r} names {name}; the placeholders are {', '.join(PLACEHOLDERS)}"
                  for name in re.findall(r"\{[^}]*\}", line["value"]) if name not in PLACEHOLDERS]
    return found


def _trailer_pattern(template: str, values: dict | None = None) -> str:
    """The line `template` matches: its text as written, each placeholder its pattern, or one of `values`' for it.

    `values` (sd:11436): `jira`, the item's keys (`LOG-12`) or its repository's project (`LOG`, any number); `author`,
    each `Name <email>` a sign-off may name. A placeholder with no value keeps its shape alone.
    """
    def pattern(part: str) -> str:
        known = (values or {}).get(part.strip("{}")) if part in PLACEHOLDERS else None
        if not known:
            return PLACEHOLDERS.get(part) or re.escape(part)
        if part == "{jira}":
            return "(?:" + "|".join(re.escape(key) + ("" if "-" in key else "-[0-9]+") for key in known) + ")"
        return "(?:" + "|".join(re.escape(value) for value in known) + ")"
    parts = re.split(r"(\{[a-z]+\})", template)
    return "^" + "".join(pattern(part) for part in parts) + "$"


def trailer_placeholders(connection: Any, items: list[int] | tuple[int, ...], authors: list[str]) -> dict[str, list[str]]:
    """The `values` a required trailer is checked against (sd:11436): the items' Jira keys, each `jira:KEY` ref,
    else their repositories' Jira projects; and `authors`, the git identities that may sign off.

    No key and no project leaves `{jira}` to its shape: nothing names the ticket to compare with.
    """
    keys: list[str] = []
    projects: list[str] = []
    marks = ",".join("?" * len(items))
    if items:
        for row in connection.execute(
                f"SELECT item.external_id AS ref, repo.jira_project AS project FROM item "
                f"LEFT JOIN repo ON repo.path = item.repo WHERE item.id IN ({marks}) ORDER BY item.id",  # nosec B608 - only ? placeholders are interpolated
                tuple(items)):
            found = re.fullmatch(r"jira:([A-Z][A-Z0-9_]*-[1-9][0-9]*)", row["ref"] or "")
            if found:
                keys.append(found[1])
            elif row["project"] and re.fullmatch(r"[A-Z][A-Z0-9_]*", row["project"]):
                projects.append(row["project"])
    return {"jira": list(dict.fromkeys(keys or projects)), "author": [a for a in dict.fromkeys(authors) if a.strip()]}


def _shape_problems(convention: dict, where: str) -> list[str]:
    """The footer pattern and the two lengths."""
    problems = []
    if "footer" in convention:
        if not isinstance(convention["footer"], str):
            problems.append(f"{where}: footer is a regular expression")
        else:
            try:
                re.compile(convention["footer"])
            except re.error as error:
                problems.append(f"{where}: footer is not a regular expression: {error}")
    for key in ("title_max", "line_max"):
        if key in convention and not (_count(convention[key]) and convention[key] >= 20):
            problems.append(f"{where}: {key} is a length of at least 20")
    return problems


def _contribution_problems(value: Any, where: str) -> list[str]:
    if not isinstance(value, dict):
        return [f"{where} is a JSON object"]
    extra = sorted(set(value) - set(CONTRIBUTION_FIELDS))
    found = [f"{where}: unknown key(s) {', '.join(extra)}"] if extra else []
    found += _choice(value, "via", CONTRIBUTION_VIA, where)
    found += [f"{where}: {key} is true or false" for key in ("issue_first", "cla")
              if key in value and type(value[key]) is not bool]
    template = value.get("pr_template")
    if "pr_template" in value and not (
            isinstance(template, str) and re.fullmatch(r"[^\x00-\x1f]+", template) and not template.startswith("/")
            and ".." not in template.split("/")):
        found.append(f"{where}: pr_template is a path inside the checkout, such as .github/pull_request_template.md")
    return found


def _ci_problems(ci: Any, where: str) -> list[str]:
    if not isinstance(ci, dict):
        return [f"{where} is a JSON object"]
    extra = sorted(set(ci) - set(CI_FIELDS))
    found = [f"{where}: unknown key(s) {', '.join(extra)}"] if extra else []
    found += _choice(ci, "provider", CI_PROVIDERS, where)
    if ci.get("provider") == "jenkins":
        found += [f"{where}: {key} is a non-empty string" for key in ("url", "job")
                  if not (isinstance(ci.get(key), str) and ci[key].strip())]
        if isinstance(ci.get("url"), str) and not ci["url"].startswith(("http://", "https://")):
            found.append(f"{where}: url is an http or https address")
    return found


def _test_problems(test: Any, where: str) -> list[str]:
    """`test`: the recipe `sd-check` runs around the checks (sd:6882)."""
    if not isinstance(test, dict):
        return [f"{where} is a JSON object"]
    extra = sorted(set(test) - set(TEST_FIELDS))
    found = [f"{where}: unknown key(s) {', '.join(extra)}"] if extra else []
    found += [f"{where}: {key} is a shell command" for key in ("setup", "teardown")
              if key in test and not (isinstance(test[key], str) and test[key].strip())]
    if "env" in test and not (isinstance(test["env"], list)
                              and all(isinstance(name, str) and ENV_NAME.match(name) for name in test["env"])):
        found.append(f"{where}: env is a list of environment variable names")
    return found


def _release_problems(release: Any, where: str) -> list[str]:
    """`release`: the chain `sd_release` runs after a merge (sd:6881)."""
    if not isinstance(release, dict):
        return [f"{where} is a JSON object"]
    extra = sorted(set(release) - set(RELEASE_FIELDS))
    found = [f"{where}: unknown key(s) {', '.join(extra)}"] if extra else []
    found += [f"{where}: {key} is a non-empty string" for key in RELEASE_FIELDS
              if key in release and not (isinstance(release[key], str) and release[key].strip())]
    if any(key in release for key in RELEASE_DEPLOY) and not all(key in release for key in RELEASE_DEPLOY):
        found.append(f"{where}: deploy_repo, file and key are declared together")
    return found


def recipe_values(policy: dict | None, env: Any, block: dict[str, str]) -> dict[str, str]:
    """The `test` recipe's `env` names `env` leaves unset or empty, valued from the local `block` (sd:11125).

    A lane host or builder takes a machine-local value, such as a term list
    path, from `CLAUDE.local.md`: no launchd job or dispatcher exports it.
    Only names the recipe lists, matched exactly; a set variable wins.
    `sd-check` runs with these and its receipt binding binds them, so a
    reader whose shell lacks them reads the same binding as the writer.
    """
    names = ((policy or {}).get("test") or {}).get("env")
    return {name: block[name] for name in names if isinstance(name, str) and not env.get(name)
            and block.get(name)} if isinstance(names, list) else {}


def recipe_digest(policy: dict | None, env: Any) -> str:
    """The `test` recipe of `policy` and which of its `env` names `env` sets, as one digest (sd:6882).

    Its setup, teardown and env names change what `sd-check` runs, so a check receipt binds them.
    """
    recipe = (policy or {}).get("test") or {}
    names = recipe.get("env")
    held = {"recipe": recipe, "set": sorted(name for name in names if env.get(name)) if isinstance(names, list) else []}
    return hashlib.sha256(json.dumps(held, sort_keys=True).encode()).hexdigest()


def problems(value: Any) -> list[str]:
    """Why `value` is not a `policy` declaration; empty when it is one."""
    where = "the policy declaration"
    if not isinstance(value, dict):
        return [f"{where} is a JSON object, not {type(value).__name__}"]
    known = {"mode", *ACTS, MERGE, "merge_method", "issues", "issues_scope", "review", "commit_convention",
             RUNTIME_DATA, "contribution", BASE, *LATER}
    extra = sorted(set(value) - known)
    found = [f"{where}: unknown key(s) {', '.join(extra)}"] if extra else []
    found += _choice(value, "mode", MODES, where)
    for act in (*ACTS, MERGE):
        found += _choice(value, act, ACT_VALUES, where)
    found += _choice(value, "merge_method", MERGE_METHODS, where)
    if value.get("issues") == "auto":
        found.append(f"{where}: issues takes off, read, ask or file; auto is no value (note #34749, pack sd:15778)")
    else:
        found += _choice(value, "issues", ISSUES, where)
    found += _choice(value, "issues_scope", ISSUES_SCOPES, where)
    mode = value.get("mode", "managed")
    found += [f"{where}: {act} is ask in a {mode} repository; auto is for managed ones only (note #34749)"
              for act in (*ACTS, MERGE) if mode != "managed" and value.get(act) == "auto"]
    for name, check in (("review", _review_problems), ("commit_convention", _convention_problems),
                        ("contribution", _contribution_problems), ("ci", _ci_problems),
                        ("test", _test_problems), ("release", _release_problems)):
        if name in value:
            found += check(value[name], f"{where}: {name}")
    if BASE in value:
        import sd_lib  # noqa: PLC0415 -- as in git_trailers; the readers' own check (sd:12894)
        try:
            if sd_lib.base_of({BASE: value[BASE]}) is None:
                found.append(f"{where}: {BASE} is a branch name such as nightly, not {value[BASE]!r}")
        except sd_lib.ConfigError as error:
            found.append(f"{where}: {error}")
    if RUNTIME_DATA in value and not _words(value[RUNTIME_DATA]):
        found.append(f"{where}: {RUNTIME_DATA} is a list of path globs")
    if "links" in value and not _words(value["links"]):
        found.append(f"{where}: links is a list of registered paths")
    return found


def owner_key(owner: str) -> str | None:
    """The setting row of `owner`'s preset (sd:11308): `policy.owner.<owner>`, lower-cased, `-` read as `_`.

    A login holds no `_`, so two owners never share a row. None for a login a setting key cannot spell.
    """
    # ponytail: a login that starts with a digit takes no preset; key it by a prefix if one needs it.
    key = "policy.owner." + owner.lower().replace("-", "_")
    return key if re.fullmatch(r"policy\.owner\.[a-z][a-z0-9_]*", key) else None


#: What an owner preset may hold (sd:11308 review, sd:12018): only keys every reader takes through
#: `sd_lib.repo_declaration` or the library's `repos.policy`. `ci`, `merge`, `mode` and `review` stay out: the
#: row's own text gives `repo.ci`, `runner_merge` (`policy_merge`) and the baseline's `policy_human`, and merge
#: permission is one setting per repository; a preset of them would split enqueue from the gate.
PRESET_KEYS = ("commit_convention", "issues", "issues_scope", "merge_method", "runtime_data", "test")


def preset_problems(key: str, preset: Any) -> list[str]:
    """What an owner preset row refuses on its own (sd:11412): an object of `PRESET_KEYS` that `problems` accepts."""
    if not isinstance(preset, dict) or not preset:
        return [f"{key} is a JSON object with at least one key"]
    found = [f"{key} holds {name}; a preset holds only {', '.join(PRESET_KEYS)} (sd:11412)"
             for name in sorted(set(preset) - set(PRESET_KEYS))]
    return found or problems(preset)


def with_preset(preset: dict | None, value: dict | None) -> dict | None:
    """`value` over its owner's `preset`, key by key; an object merges one level, so a row's
    `commit_convention.types` keeps the preset's `body`. None when neither holds a key."""
    if not preset:
        return value
    held = dict(preset)
    for key, mine in (value or {}).items():
        theirs = held.get(key)
        held[key] = {**theirs, **mine} if isinstance(theirs, dict) and isinstance(mine, dict) else mine
    return held


def effective(value: dict | None) -> dict[str, Any]:
    """The policy a reader acts on: `value` over `DEFAULTS`; a non-managed repository asks for what it leaves out."""
    value = value or {}
    mode = value.get("mode", "managed")
    held = {**DEFAULTS, **({act: "ask" for act in ACTS} if mode != "managed" else {}), **value}
    held["review"] = {**DEFAULTS["review"], **value.get("review", {})}
    held["commit_convention"] = {**DEFAULTS["commit_convention"], **value.get("commit_convention", {})}
    return held


def summary(value: dict | None) -> str:
    """The session-start line: what an agent may do here, before it acts. Empty for no declaration.

    `merge` and a `github` or `local` provider are row settings (pack sd:7366), not rules an agent acts on, so a
    policy of those alone prints nothing, as it did while they were columns.
    """
    value = {key: held for key, held in (value or {}).items() if key != MERGE}
    if isinstance(value.get("ci"), dict) and value["ci"].get("provider") in ("github", "local"):
        value.pop("ci")
    if not value:
        return ""
    held = effective(value)
    human = held["review"].get("human") or 0
    parts = [f"mode={held['mode']}", *(f"{act}={held[act]}" for act in ACTS), f"merge={held['merge_method']}",
             f"issues={held['issues']}", f"review=human({human})" if human else "review=none"]
    if isinstance(value.get("ci"), dict) and value["ci"].get("provider"):
        parts.append(f"ci={value['ci']['provider']}")
    if "commit_convention" in value:
        convention = held["commit_convention"]
        if convention.get("types"):
            parts.append(f"types={'|'.join(convention['types'])}")
        if convention.get("aliases"):
            parts.append("aliases=" + ",".join(f"{key}->{to}" for key, to in sorted(convention["aliases"].items())))
        parts.append(f"body={convention['body']}")
        if convention.get("footer"):
            parts.append(f"footer={convention['footer']}")
        parts += [f"title<={convention['title_max']}", f"lines<={convention['line_max']}"]
    if value.get("links"):  # the repositories work here may also change (sd:6883)
        parts.append("links=" + "|".join(value["links"]))
    return "Repository policy (sd db repo declare . policy): " + ", ".join(parts)


#: The logins GitHub posts a Copilot review under, folded: one reviewer to a `bot_order` (sd:13575).
COPILOT_LOGINS = frozenset({"copilot-pull-request-reviewer[bot]", "copilot-pull-request-reviewer", "copilot"})

#: The review states that settle a reviewer's say; a COMMENTED review leaves an earlier one standing.
DECISIVE = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")


def approvals(reviews: list, head: str, bot_order: list[str] | None = None) -> list[str]:
    """The human logins whose latest decisive review approves `head`, sorted (design § Risks).

    An approval binds to the commit it was given on (`commit_id`), so a push past it, or a dismissal, no longer
    counts. A bot is not a human reviewer. `reviews` is GitHub's list, oldest first. Under a `bot_order`, an
    approval counts only when submitted after the last bot's turn, and none counts while a bot waits (sd:12420).
    """
    waiting, last = _bot_turns(bot_order or [], reviews, head)
    if waiting:
        return []
    latest: dict[str, tuple[dict, int]] = {}
    for index, review in enumerate(reviews):
        user = review.get("user") if isinstance(review, dict) else None
        if not isinstance(user, dict):
            continue
        login = user.get("login")
        if (isinstance(login, str) and login and user.get("type") != "Bot" and not login.endswith("[bot]")
                and review.get("state") in DECISIVE):
            latest[login] = (review, index)
    return sorted(login for login, (review, index) in latest.items()
                  if review["state"] == "APPROVED" and review.get("commit_id") == head
                  and (last is None or ((turn := _turn(review, index)) is not None and turn > last)))


class ConventionRefused(ValueError):
    """A commit message the repository's convention refuses; nothing was committed."""


def _turn(review: dict, index: int) -> tuple[datetime.datetime, int] | None:
    """When GitHub stamped `review` submitted, as an aware instant, with its list position to break a tie of the
    same second; None when it carries no such time, so it takes no turn (sd:12420)."""
    stamp = review.get("submitted_at")
    try:
        when = datetime.datetime.fromisoformat(stamp) if isinstance(stamp, str) and stamp == stamp.strip() else None
    except ValueError:
        return None
    return (when, index) if when is not None and when.tzinfo is not None else None


def _bot_turns(order: list[str], reviews: list, head: str) -> tuple[str | None, tuple | None]:
    """The first bot of `order` that has not reviewed `head` in its turn, and the last bot's turn (sd:12420).

    A bot's turn is its earliest submitted review of `head` after the turn of the bot before it, so each
    reviews after the one it follows. Logins compare case-folded and whole: GitHub logins are case-insensitive.
    A PENDING review is an unsubmitted draft, so it is no review (sd:12016 review).
    """
    last = None
    for bot in order:
        turns = [turn for turn in _bot_reviews(bot, reviews, head) if last is None or turn > last]
        if not turns:
            return bot, last
        last = min(turns)
    return None, last


def _bot_reviews(bot: str, reviews: list, head: str) -> list[tuple]:
    """The turns of `bot`'s submitted, timed reviews of `head`, whole login case-folded; Copilot under any of
    its logins (sd:13575)."""
    logins = COPILOT_LOGINS if bot.lower() in COPILOT_LOGINS else {bot.lower()}
    return [turn for index, review in enumerate(reviews)
            if isinstance(review, dict) and isinstance(review.get("user"), dict)
            and isinstance(review["user"].get("login"), str)
            and review["user"]["login"].lower() in logins and review.get("commit_id") == head
            and review.get("state") != "PENDING" and (turn := _turn(review, index)) is not None]


def reviewed_out_of_turn(bot: str, reviews: list, head: str) -> bool:
    """Whether `bot`, which `pending_bot` names, did review `head`, only before the bot it follows (sd:12420
    review): its turn needs a new review, which a retry alone never asks for."""
    return bool(_bot_reviews(bot, reviews, head))


def pending_bot(order: list[str], reviews: list, head: str) -> str | None:
    """The first bot of `order` with no submitted review of `head` in its turn, after the bot before it; None
    once each has one (sd:12016, sd:12420)."""
    return _bot_turns(order, reviews, head)[0]


def cla_passed(runs: list, statuses: list, head: str) -> bool:
    """Whether a CLA check (`CLA_CHECKS`, by exact name) passed on `head` (sd:12016): a completed successful
    check run, or a context whose newest status is `success`. No record is not a pass."""
    if any(isinstance(run, dict) and str(run.get("name", "")).lower() in CLA_CHECKS and run.get("head_sha") == head
           and run.get("status") == "completed" and run.get("conclusion") == "success" for run in runs):
        return True
    newest: dict[str, dict] = {}
    for entry in statuses:  # newest first, as GitHub lists them
        if isinstance(entry, dict) and str(entry.get("context", "")).lower() in CLA_CHECKS:
            newest.setdefault(str(entry["context"]).lower(), entry)
    return any(entry.get("state") == "success" and entry.get("sha", head) == head for entry in newest.values())


def _body_problems(lines: list[str], convention: dict, values: dict | None = None, *,
                   quote: bool = True) -> list[str]:
    """Each body line over `line_max` outside a fence or a bare URL, the footer and the required body."""
    broke, fenced = [], False
    for number, line in enumerate(lines[1:], 2):
        fenced ^= line.startswith("```")
        if not fenced and len(line) > convention["line_max"] and not re.fullmatch(r"\S+://\S+", line.strip()):
            broke.append(f"line {number} is {len(line)} characters, over {convention['line_max']}")
    paragraphs = _paragraphs("\n".join(lines[1:]))
    footer = convention.get("footer") or ""
    last = _unfenced(paragraphs)[-1] if paragraphs else []
    # Two questions, two answers (sd:11308 review): the footer is required by its own pattern alone; a template
    # only in the block git reads. The footer's line is no body; git's block is none only where a template is
    # required, so a `Reason: ...` body under `body: required` alone still counts (sd:11308 lead review).
    if footer and not any(line is not None and re.search(footer, line) for line in last):
        broke.append(f"no footer line matches {footer}")
    trailers = git_trailers(lines)
    broke += _trailer_and_attribution_problems(lines, trailers, convention, values, quote=quote)
    block = (bool(trailers) and bool(convention.get("trailers"))) or any(
        line is not None and footer and re.search(footer, line) for line in last)
    if convention["body"] == "required" and not (paragraphs[:-1] if block else paragraphs):
        broke.append("the convention requires a body")
    return broke


def _paragraphs(text: str) -> list[str]:
    """The paragraphs of `text` as git splits them: a blank or whitespace-only line ends one."""
    import sd_lib  # noqa: PLC0415 -- as in git_trailers

    return [part.strip("\n") for part in sd_lib.PARAGRAPH.split(text.strip("\n")) if part.strip()]


def git_trailers(lines: list[str]) -> list[str]:
    """The lines of the trailer block git reads in the message `lines`, subject first; `[]` when it has none.

    `sd_lib.trailer_block`, the one reader of git's rule, over what follows the subject paragraph, which is never
    a block: a `Ref: LOG-1` in a paragraph of prose is prose to `git interpret-trailers --parse` (sd:11308 lead
    review), so it meets no required template.
    """
    import sd_lib  # noqa: PLC0415 -- sd_lib loads this module; every caller holds it already

    parts = sd_lib.PARAGRAPH.split("\n".join(lines), maxsplit=1)
    block = sd_lib.trailer_block(parts[1]).splitlines() if len(parts) > 1 and parts[1].strip() else []
    return [line for line, _ in unfold(block)]


def unfold(lines: list) -> list[tuple]:
    """Each logical line of `lines` and the indexes it spans, a folded trailer value joined as git joins it.

    A line that starts with blank space continues a `Key: value` line before it, one space for the fold
    (sd:11810); under prose, or under None (a fenced line), it is a line of its own.
    """
    import sd_lib  # noqa: PLC0415 -- as in git_trailers

    out: list[tuple] = []
    for index, line in enumerate(lines):
        last = out[-1][0] if out else None
        if line is not None and last is not None and sd_lib._CONTINUATION.match(line) \
                and sd_lib._TRAILER_LINE.match(last):
            out[-1] = (last.rstrip() + " " + line.strip(), [*out[-1][1], index])
        else:
            out.append((line, [index]))
    return out


def _trailer_and_attribution_problems(lines: list[str], trailers: list[str], convention: dict,
                                      values: dict | None = None, *, quote: bool = True) -> list[str]:
    """Each `trailers` template the trailer block lacks, `values` filled in unless `quote` is False, and each
    attribution line `attribution: none` refuses."""
    def wanted(template: str) -> str:
        named = [f"{name}: {', '.join((values or {})[name])}"
                 for name in re.findall(r"\{([a-z]+)\}", template) if quote and (values or {}).get(name)]
        return template + (f" ({'; '.join(named)})" if named else "")
    broke = [f"no trailer matches {wanted(template)} in the trailer block" for template in convention.get("trailers") or []
             if not any(re.match(_trailer_pattern(template, values), line) for line in trailers)]
    if convention.get("attribution") == "none":
        broke += [f"line {number} is an attribution line, and the convention's attribution is none"
                  for number, line in _outside_fences(lines) if ATTRIBUTION.match(line)]
    return broke


def _outside_fences(lines: list[str]) -> list[tuple[int, str]]:
    """Each body line, numbered from 2, that is neither in nor on a code fence."""
    fenced, out = False, []
    for number, line in enumerate(lines[1:], 2):
        marker = line.startswith("```")
        if not (fenced or marker):
            out.append((number, line))
        fenced ^= marker
    return out


def _unfenced(paragraphs: list[str]) -> list[list[str | None]]:
    """Each paragraph's lines, None for a line in or on a code fence, so a fenced example is never a footer."""
    fenced, out = False, []
    for part in paragraphs:
        row = []
        for line in part.split("\n"):
            marker = line.startswith("```")
            row.append(None if fenced or marker else line)
            fenced ^= marker
        out.append(row)
    return out


#: A line git could read as a trailer: a token, a colon, a value.
TRAILER_LINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*: \S")


def is_trailer(line: str, convention: dict) -> bool:
    """Whether `line` is one the convention wants in the trailer block: its `footer`, or a `trailers` template.

    For placing a line (`footer_last`, a release bump's copy) and for telling the block from the body; never proof
    that one requirement is met: `_body_problems` checks the footer and each template by its own pattern.
    """
    footer = convention.get("footer")
    # A footer pattern may be unanchored: only a `Token: value` line is one, so a quoted, indented or inline example
    # stays prose (sd:11383 lead review).
    return bool(footer and TRAILER_LINE.match(line) and re.search(footer, line)) or any(
        re.match(_trailer_pattern(template), line) for template in convention.get("trailers") or [])


def trailer_lines(lines: list, convention: dict, *, strip: bool = False) -> list[tuple[str, list[int]]]:
    """Each `is_trailer` line of `lines` outside git's trailer block, and the indexes it spans (sd:11810).

    A line that is a trailer alone is one, the indented line under it read on its own: prose there is no
    fold, and joining it cut a whole `Ref:` line (lead review). A line that is none alone is one when its
    fold, joined as git joins it, is. `strip` reads each line without its outer blank space; None is skipped.
    """
    def hit(line: str) -> bool:
        return is_trailer(line.strip() if strip else line, convention)

    out = []
    for text, spans in unfold(lines):
        if text is None:
            continue
        if len(spans) > 1 and not hit(lines[spans[0]]) and hit(text):
            out.append((text.strip() if strip else text, spans))
            continue
        out += [(lines[index].strip() if strip else lines[index], [index]) for index in spans if hit(lines[index])]
    return out


def footer_last(body: str, convention: dict) -> str:
    """`body` with each `is_trailer` line moved into its trailer block, the last paragraph git reads as one.

    `sd-ship merge` appends its own trailer paragraph after the author's body, which would leave an author's
    `Ref: LOG-1` one paragraph short of the footer (sd:6715). A last paragraph git reads as prose, such as
    `Why.` over `Ref: LOG-1`, is split: its trailer lines become a block of their own (sd:11308 lead review).
    A paragraph left empty is dropped.
    """
    import sd_lib  # noqa: PLC0415 -- as in git_trailers

    paragraphs = _paragraphs(body)
    if not (convention.get("footer") or convention.get("trailers")) or not paragraphs:
        return body
    last = paragraphs[-1]
    whole = sd_lib.trailer_block(last) or all(is_trailer(line, convention) for line in last.split("\n"))
    block = [paragraphs.pop()] if whole else []
    moved, kept = [], []
    for part, outside in zip(paragraphs, _unfenced(paragraphs), strict=True):
        lines = part.split("\n")
        hits = [False] * len(lines)
        for _, spans in trailer_lines(outside, convention):
            for index in spans:
                hits[index] = True
        moved += [line for line, hit in zip(lines, hits, strict=True) if hit]
        rest = "\n".join(line for line, hit in zip(lines, hits, strict=True) if not hit)
        kept += [rest] if rest.strip() else []
    if not moved:
        return body
    return "\n\n".join([*kept, "\n".join(block + moved)]) + "\n"


def check_message(message: str, convention: dict | None, values: dict | None = None, *, quote: bool = True) -> str:
    """`message` as the commit step commits it, or `ConventionRefused` naming every rule it broke.

    An alias type is rewritten first (`docs:` to `doc:`), then the whole message is checked, so a rewrite that
    still breaks a rule refuses before `git commit` runs and nothing is left to undo (design § Failure table).
    `values` names what a required trailer's placeholders must say (`trailer_placeholders`, sd:11436).
    `quote=False` names no text from the message or `values`, for an answer stored or sent on (sd:13357).
    """
    convention = {**DEFAULTS["commit_convention"], **(convention or {})}
    lines = message.rstrip("\n").split("\n")
    subject = SUBJECT.match(lines[0]) if lines else None
    broke = []
    if subject is None:
        broke.append(f"the subject {lines[0]!r} is not a Conventional Commit, type: text" if quote else
                     "the subject is not a Conventional Commit, type: text")
    else:
        kind = convention.get("aliases", {}).get(subject["type"], subject["type"])
        lines[0] = kind + subject["rest"]
        if convention.get("types") and kind not in convention["types"]:
            broke.append(f"type {kind!r} is not one of {', '.join(convention['types'])}" if quote else
                         f"the type is not one of {', '.join(convention['types'])}")
    if len(lines[0]) > convention["title_max"]:
        broke.append(f"the subject is {len(lines[0])} characters, over {convention['title_max']}")
    broke += _body_problems(lines, convention, values, quote=quote)
    if broke:
        raise ConventionRefused("; ".join(broke))
    return "\n".join(lines) + "\n"


def declare_merge_method(connection: Any, path: str, method: str) -> bool:
    """Declare `method` as the row's policy `merge_method` unless the policy names one; True when written.

    The read and the write share one transaction, so a method another writer declared meanwhile is kept
    (sd:15103): the declaration GitHub's answer filled in never overwrites one the operator wrote.
    """
    import sd_lib  # noqa: PLC0415 - sd_lib imports this module

    sd_lib.import_sd_db()
    from sd_db import repos  # noqa: PLC0415
    from sd_db.database import transaction  # noqa: PLC0415

    with transaction(connection):
        policy = (repos.declarations(connection, path) or {}).get("policy")
        policy = policy if isinstance(policy, dict) else {}
        if policy.get("merge_method"):
            return False
        repos.set_declaration(connection, path, "policy", {**policy, "merge_method": method})
    return True
