"""Keep-head landing: a rebase-only base whose head branch bans force pushes (sd:13039).

Part of `sd_ship_cli` (pack sd:11310). `Ship` inherits `KeepHeadSteps`; its methods read the ship's
state and its other steps through `self`. It imports `sd_ship_cli_base`, never `sd_ship_cli`.

On such a base `rebase_branch` cannot run: it rewrites the tip and force-pushes it, which the head
branch's `non_fast_forward` rule refuses, and any push after approval dismisses the approval. Prepare
therefore keeps the pushed head as it is (`docs/work/2026-12-13-org-repo-landing/design.md`):

1. no merge commit in `origin/<base>..head` (`rebase_merge_commit`);
2. every commit, the tip too, names an item and meets the convention (`refuse_landing_commit`);
3. only the tip carries a closing trailer: exactly one `Delivers:` per item the claim closes, no
   `Closes:`, and `Reviewed-base: <origin/base> ~N` (`keep_head_trailers`);
4. strict required checks refuse a head behind the base (`strict_checks_keep_head`);
5. the branch replays onto `origin/<base>` commit by commit in a disposable worktree, as GitHub's
   rebase merge does (`rebase_conflict`); the replayed tip goes to no ref;
6. the gate runs on the replayed tree, saved on the receipt as `keep_head`;
7. the push goes forward only, never forced (`head_moved`).

Merge refuses a base that moved past the tip's `Reviewed-base:` (`keep_head_base_moved`), gates the
replay again (a matching gate receipt answers) and posts `sd/local-gate` on `head`.
"""

from __future__ import annotations

import pathlib
import shutil
import sys
from typing import TYPE_CHECKING, Any

import sd_lib
import sd_protection
import sd_ship_squash
from sd_ship_cli_base import CLOSING_TRAILERS, ShipState, dated
from sd_ship_remote import Refusal, completed_process, git, slug
from sd_ship_review import gate_code, is_ancestor

#: The replay worktree's folder name under the clone's git directory: one per clone, so a prepare
#: that a crash stopped mid-replay leaves it where the next prepare finds and removes it.
REPLAY_FOLDER = "sd-keep-head-replay"

#: The tip's lines `ship_trailers` writes and the validator demands, as `compose_tip` writes them: `Item:` too,
#: which `sd work deliver --associated` reads on an associate-only tip.
LANDED_TRAILERS = (sd_lib.ITEM_TRAILER, sd_lib.DELIVERS_TRAILER, sd_lib.REVIEWED_BASE_TRAILER)


def landed_trailer_lines(message: str) -> list[str]:
    """The lines of `message`'s trailer block as `close_task` and `sd_lib._closes` read them: a trailer
    starts its line, so an indented continuation, which git folds into the trailer above, names none."""
    return [line.rstrip() for line in sd_lib.trailer_block(message).splitlines() if line.strip()]


def closing_lines(message: str) -> list[str]:
    """The `Delivers:` and `Closes:` lines of `message`'s trailer block."""
    return [line for line in landed_trailer_lines(message) if line.startswith(CLOSING_TRAILERS)]


def reviewed_base_value(onto: str, landed: int) -> str:
    """`Reviewed-base:`'s value for `landed` commits on `onto`: `~N` left out at one, as `compose_tip` writes."""
    return f"{onto} ~{landed}" if landed > 1 else onto


class KeepHeadSteps(ShipState):
    """`Ship`'s keep-head steps: the mode, prepare's checks, the replay, the forward push and merge's checks."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The ship's state and its other steps, which `Ship` holds."""

    # -- the mode -----------------------------------------------------------

    def keep_head_mode(self, base: str) -> bool:
        """Whether prepare keeps the pushed head: a declared or detected rebase method, force pushes banned.

        The base's rules decide nothing here: GitHub's settings alone can allow only rebase, and the head
        branch's rules are read before any rewrite. A head-branch rules read that does not answer counts as
        banned: keep-head pushes nothing it could lose, so the doubt costs no work.
        """
        if self.merge_method() != "rebase":
            return False
        try:
            own = self.api.rulesets_observed(self.branch)
        except Refusal as refused:
            own = {"error": str(refused)}
        if own.get("error"):
            print(f"sd-ship: {self.branch}'s rules were not read ({own['error']}); keep-head treats force "
                  "pushes as banned and pushes only forward", file=sys.stderr)
            return True
        return any(rule.get("type") == "non_fast_forward"
                   for rule in sd_protection.active_rules(own["rules"], own["rulesets"]))

    # -- prepare ------------------------------------------------------------

    def keep_head_prepare(self, base: str, head: str) -> dict:
        """Steps 1 to 5 at `head` onto the fetched `origin/<base>`; the replay the gate runs on. Writes no ref."""
        onto = git(self.root, "rev-parse", f"refs/remotes/origin/{base}")
        commits = git(self.root, "rev-list", "--reverse", f"{onto}..{head}").split()
        if not commits:
            raise Refusal(f"{self.branch} lands no commit on {base}", code="empty_branch", boundary="input",
                          state="operator_decision", next_action="Commit the change, then run prepare again.")
        merges = git(self.root, "rev-list", "--merges", f"{onto}..{head}").split()
        if merges:
            raise Refusal(f"{self.branch} holds {len(merges)} merge commit{'s' if len(merges) != 1 else ''} "
                          f"({', '.join(commit[:12] for commit in merges[:3])}), which GitHub's rebase merge "
                          f"drops with any edit of its own; {base} lands only rebases here and {self.branch} "
                          "takes no force push, so nothing was pushed",
                          code="rebase_merge_commit", boundary="input", state="operator_decision",
                          next_action="Make a fresh branch from origin/<base> holding the branch's own commits, "
                                      "no merge commit, then prepare it under a new branch name.")
        # An itemless record's tip needs no item, as `rebase_branch` checks the commits below it alone, but
        # still meets the convention; no commit of it, the tip included, may close one (`keep_head_trailers`).
        itemless = bool(getattr(self.args, "no_item", False))
        for commit in commits:
            self.refuse_landing_commit(commit, needs_item=not (itemless and commit == commits[-1]))
        self.keep_head_trailers(base, onto, commits, claims=not itemless)
        self.refuse_strict_behind(base, head)
        replayed, tree = self.replay_onto(onto, commits)
        return {"head": head, "onto": onto, "replay": replayed, "replay_tree": tree, "landed": len(commits)}

    def keeps_head(self, head: str) -> bool:
        """Whether merge lands `head` as prepare kept it: a rebase policy and a `keep_head` receipt at `head`."""
        return self.merge_method() == "rebase" and self.keep_head_receipt(head) is not None

    def replay_gated(self, head: str, replay: str) -> dict | None:
        """The passing check this prepare already ran on `replay`, else None.

        Each shape a gate of `head` is saved in: the review's check (`head` is the replay, `--gate-at`), a
        rerun's or flake's (`gated`), the tier's `review_skipped`, the `adjudicated_gate` and the carry's."""
        def keyed(key: str, field: str) -> dict:
            value = self.state.get(key)
            return value if isinstance(value, dict) and value.get(field) == head else {}
        passes = self.state.get("passes") or []
        checks = [((passes[-1].get("report") or {}).get("check") if passes else None),
                  keyed("review_skipped", "head").get("check"), keyed("adjudicated_gate", "head"),
                  keyed("review_carry_forward", "to").get("check")]
        return next((check for check in checks if isinstance(check, dict) and check.get("status") == "pass"
                     and replay in (check.get("head"), check.get("gated"))), None)

    def keep_head_prepare_gate(self, kept: dict) -> None:
        """Step 6: the gate on the replayed tree, once; its answer goes on the receipt, a pass only when it passed.

        The review's gate or the tier's already checked the replay (`gate_target`); only a prepare whose
        review ran no gate there runs it here."""
        check = self.replay_gated(kept["head"], kept["replay"]) or self.own_gate(kept["head"])
        if check.get("skipped"):
            self.refuse_unreplayed(kept)
        passed = check.get("status") == "pass" or bool(check.get("skipped"))
        if passed:
            # Written only now: a prepare that fails before here leaves the published head's receipt.
            self.save(rebase_tip=None, landed_commits=kept["landed"],
                      keep_head={**{key: kept[key] for key in ("head", "onto", "replay", "replay_tree", "landed")},
                                 "gate": "pass"})
            self.kept_pending = None
        else:
            raise Refusal(f"the gate failed on the replay of {self.branch} onto {kept['onto'][:12]} "
                          f"({kept['replay_tree'][:12]}): {check.get('summary') or check.get('detail') or 'fail'}",
                          code=gate_code(check), boundary="ci", state="retryable_failure",
                          next_action="Fix the failing check in a new commit, then prepare again.")

    def refuse_unreplayed(self, kept: dict) -> None:
        """A remote CI's skipped gate never vouches for a replay: it builds the pushed head alone. Refuse a
        head that lacks the base, so the head it built is the tree that lands; merge holds that base
        (`keep_head_base`)."""
        if is_ancestor(self.root, kept["onto"], kept["head"]):
            return
        raise Refusal(f"{self.branch} lacks origin/<base> {kept['onto'][:12]}, and this repository's CI is "
                      "remote: it builds only the pushed head, never the replay that would land",
                      code="keep_head_base_moved", boundary="ci", state="operator_decision",
                      next_action=self.fresh_branch_action())

    def remote_tip(self) -> str:
        """The remote branch's tip, fetched when this clone lacks it; "" when the branch is not published.

        A tip that is still unknown after the fetch refuses: what it holds decides where trailers may go
        and whether a push is forward, and a guess would answer either wrongly.
        """
        name, ref = self.head_target(), f"refs/heads/{self.branch}"
        listed = git(self.root, "ls-remote", name, ref).split()
        remote = listed[0] if listed else ""
        def known() -> bool:
            return sd_lib.git_output(["cat-file", "-e", f"{remote}^{{commit}}"], self.root) is not None
        if remote and not known():
            sd_lib.git_output(["fetch", "--no-tags", "-q", name, ref], self.root)
            if not known():
                raise Refusal(f"origin/{self.branch} is at {remote[:12]}, which this clone could not fetch; "
                              "what it holds is unknown, so nothing was pushed", code="head_moved",
                              boundary="runtime", state="retryable_failure",
                              next_action=f"Fetch {self.branch} from the remote, then prepare again.")
        return remote

    def published_commits(self) -> set[str]:
        """The commits the remote branch holds; empty when it is not published."""
        remote = self.remote_tip()
        return set(git(self.root, "rev-list", remote).split()) if remote else set()

    def keep_head_trailers(self, base: str, onto: str, commits: list[str], claims: bool = True) -> None:
        """Refuse a range whose landed trailers would not say exactly what this claim delivers, and where.

        Keep-head cannot rewrite a commit, so every trailer in the range lands as permanent delivery
        evidence (`sd_lib._closed_by`). Only the tip closes; it delivers each claimed item and no
        other, by `Delivers:` alone, and names the base its review covered with `~N`.
        """
        published = self.published_commits()
        self.refuse_empty_commits(commits, published)
        for commit in commits[:-1] if claims else commits:
            closing = closing_lines(git(self.root, "show", "-s", "--format=%B", commit))
            if not closing:
                continue
            fresh = commit in published
            where = "below the tip" if claims else "in an itemless record, which closes nothing"
            tip_closes = "; only the tip's `Delivers:` closes" if claims else ""
            raise Refusal(f"commit {commit[:12]} carries {', '.join(closing)} {where}; on {base} a "
                          "rebase lands it as written and keep-head cannot rewrite it, so it would close "
                          "an item no landing commit holds",
                          code="keep_head_trailers", boundary="input", state="operator_decision",
                          next_action=(self.fresh_branch_action() if fresh else
                                       f"Reword {commit[:12]} so it cites its item with `Refs:`, then prepare "
                                       f"again{tip_closes}."),
                          details={"commit": commit, "published": fresh})
        if not claims:
            return  # an itemless record: every commit was checked above, and its tip claims nothing
        tip = commits[-1]
        message = git(self.root, "show", "-s", "--format=%B", tip)
        expected, problems = self.landing_trailers(onto, len(commits)), []
        lines = landed_trailer_lines(message)
        closes = [line for line in lines if line.startswith(sd_lib.CLOSES_TRAILER)]
        if closes:
            problems.append(f"it carries {', '.join(closes)}, which a git reader takes as delivery")
        have = sorted(line for line in lines if line.startswith(LANDED_TRAILERS))
        if have != sorted(expected):
            problems.append(f"its trailers read {have or 'nothing'} where this claim needs {sorted(expected)}")
        if not problems:
            return
        # The tip itself carries the lines: a commit added for them alone would be empty, which GitHub's rebase
        # merge drops. A published tip is final (fresh branch); one the remote does not hold can be reworded.
        needed = expected
        if tip in published:
            action = self.fresh_branch_action()
        else:
            action = f"Reword the tip so its trailer block reads, one line each: {'; '.join(needed)}, then prepare again."
        raise Refusal(f"the tip {tip[:12]} is not a landing commit for this claim: {'; '.join(problems)}",
                      code="keep_head_trailers", boundary="input", state="operator_decision",
                      next_action=action, details={"commit": tip, "needed": needed})

    def refuse_empty_commits(self, commits: list[str], published: set[str]) -> None:
        """Refuse a commit that was empty to begin with, its tree its first parent's: GitHub's rebase merge drops
        it ("Rebase and merge your commits"), so its trailers would never land and `~N` would count one too
        many. The replay then holds what GitHub lands."""
        for commit in commits:
            if git(self.root, "rev-parse", f"{commit}^{{tree}}") != git(self.root, "rev-parse", f"{commit}~1^{{tree}}"):
                continue
            fresh = commit in published
            raise Refusal(f"commit {commit[:12]} changes no file, and GitHub's rebase merge drops a commit that "
                          "was empty to begin with: its trailers would never land",
                          code="keep_head_trailers", boundary="input", state="operator_decision",
                          next_action=(self.fresh_branch_action() if fresh else
                                       f"Drop {commit[:12]} (`git rebase --onto {commit[:12]}~1 {commit[:12]}`), "
                                       "put any trailer lines it held on the tip, then prepare again."),
                          details={"commit": commit, "published": fresh})

    def landing_trailers(self, onto: str, landed: int) -> list[str]:
        """The tip's lines for this claim, as `ship_trailers` writes them: `Item:`, each `Delivers:`, then
        `Reviewed-base:`."""
        written = self.ship_trailers(reviewed_base_value(onto, landed))
        return [line for line in written.splitlines() if line.startswith(LANDED_TRAILERS)]

    def fresh_branch_action(self) -> str:
        """The recovery once a published commit carries a closing trailer: a fresh branch and pull request."""
        return (f"Make a fresh branch from origin/<base>: copy every commit of {self.branch} that changes a "
                "file, with each `Closes:` or `Delivers:` turned into `Refs:`, then reword the last copy, which "
                "is not yet published, so its trailer block carries the lines prepare names for the current "
                "base; publish it under a new branch name, "
                f"{self.moved_branch_step()}and prepare that; close the old pull request unmerged.")

    def moved_branch_step(self) -> str:
        """The row's branch follows the fresh branch, or prepare refuses `item_branch_mismatch`."""
        item = getattr(self.args, "item", None)
        return f"run `sd task edit {item} --branch <new branch>`, " if item and not self.args.no_item else ""

    def refuse_strict_behind(self, base: str, head: str) -> None:
        """Refuse a head behind `origin/<base>` when the base requires strict, up-to-date checks.

        Keep-head cannot catch up without a new head nobody reviewed or approved. A classic read that
        does not answer is named and left to merge's own BEHIND check (`refuse_behind`).
        """
        if self.current_with(base, head):
            return
        strict, unread = False, ""
        try:
            read = self.api.rulesets_observed(base)
        except Refusal as refused:
            read = {"error": str(refused)}
        if read.get("error"):
            unread = str(read["error"])
        else:
            strict = any(isinstance(rule.get("parameters"), dict)
                         and rule["parameters"].get("strict_required_status_checks_policy") is True
                         for rule in sd_protection.active_rules(read["rules"], read["rulesets"])
                         if rule.get("type") == "required_status_checks")
        if not strict:
            status, value = self.api.protection_observed(base)
            if status == 200 and isinstance(value, dict):
                checks = value.get("required_status_checks")
                strict = isinstance(checks, dict) and checks.get("strict") is True
            elif not unread:
                unread = f"classic protection answered HTTP {status}"
        if strict:
            raise Refusal(f"{base} requires strict, up-to-date checks and {self.branch} is behind "
                          f"origin/{base}; keep-head cannot catch up without a new head, so nothing was pushed",
                          code="strict_checks_keep_head", boundary="policy", state="operator_decision",
                          next_action=self.fresh_branch_action().replace("current base", f"current {base}"))
        if unread:
            print(f"sd-ship: whether {base} requires strict checks was not read ({unread}); merge's BEHIND "
                  "check decides", file=sys.stderr)

    # -- the replay ---------------------------------------------------------

    def replay_folder(self) -> pathlib.Path:
        """Where the replay worktree goes: the clone's git directory, one name, found again after a crash."""
        common = pathlib.Path(git(self.root, "rev-parse", "--git-common-dir"))
        return (common if common.is_absolute() else self.root / common).resolve() / REPLAY_FOLDER

    def remove_replay(self, folder: pathlib.Path) -> None:
        """Remove the replay worktree at `folder`, one a crash left there too; a missing one is fine."""
        sd_lib.git_output(["worktree", "remove", "--force", str(folder)], self.root)
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
        sd_lib.git_output(["worktree", "prune"], self.root)

    def replay_onto(self, onto: str, commits: list[str]) -> tuple[str, str]:
        """Cherry-pick `commits` onto `onto` one by one, as GitHub's rebase merge replays them; the tip and its tree.

        No commit is empty to begin with (`refuse_empty_commits`); `--allow-empty --keep-redundant-commits`
        keep one whose change the base already holds, so the replay holds the N commits `~N` counts. A clean endpoint merge does not prove a clean
        replay (a value set A to B to C on the branch, C on the base), so each commit is applied.
        """
        folder = self.replay_folder()
        self.remove_replay(folder)
        git(self.root, "worktree", "add", "--detach", "--quiet", str(folder), onto)
        try:
            for commit in commits:
                # Dated by its inputs, as `rebase_branch` is: prepare and merge replay to the same commit,
                # so the gate receipt the replay left answers at merge.
                done = completed_process(folder, [*dated(self.root, commits[-1], onto),
                                                  "git", "-c", "core.fsmonitor=false", "-c", "user.name=sd-ship",
                                                  "-c", "user.email=sd-ship@example.test", "cherry-pick",
                                                  "--allow-empty", "--keep-redundant-commits", commit],
                                         answers=frozenset(range(256)))
                if done.returncode != 0:
                    subject = git(self.root, "show", "-s", "--format=%s", commit)
                    raise Refusal(f"replaying {self.branch} onto {onto[:12]} conflicts at {commit[:12]} "
                                  f"({subject!r}), so GitHub's rebase merge cannot land it; nothing was pushed",
                                  code="rebase_conflict", boundary="ci", state="operator_decision",
                                  next_action="Make a fresh branch from the current base with the conflict "
                                              "resolved in its own commits, then prepare it.",
                                  details={"commit": commit})
            tip = git(folder, "rev-parse", "HEAD")
            landed = len(git(folder, "rev-list", f"{onto}..{tip}").split())
            if landed != len(commits):
                raise Refusal(f"replaying {self.branch} landed {landed} commits where it holds {len(commits)}",
                              code="rebase_conflict", boundary="ci", state="operator_decision",
                              next_action="Look at the branch's commits, then prepare again.")
            return tip, git(folder, "rev-parse", f"{tip}^{{tree}}")
        finally:
            sd_lib.git_output(["cherry-pick", "--abort"], folder)
            self.remove_replay(folder)

    # -- the push -----------------------------------------------------------

    def keep_head_push(self, head: str) -> bool:
        """Whether `head` needs a push, forward only; refuse a remote branch that is not an ancestor of `head`."""
        remote = self.remote_tip()
        if not remote:
            return True
        if remote == head:
            return False
        if is_ancestor(self.root, remote, head):
            onto = git(self.root, "merge-base", remote, head)
            carried = [commit for commit in git(self.root, "rev-list", f"{onto}..{remote}").split()
                       if closing_lines(git(self.root, "show", "-s", "--format=%B", commit))]
            if not carried:
                return True
        raise Refusal(f"origin/{self.branch} is at {remote[:12]}, which {head[:12]} does not extend; keep-head "
                      "pushes only forward, never by force", code="head_moved", boundary="input",
                      state="operator_decision",
                      next_action=f"Fetch {self.branch}, bring its commits in or start a fresh branch, then "
                                  "prepare again.")

    # -- merge --------------------------------------------------------------

    def keep_head_receipt(self, head: str) -> dict | None:
        """The receipt's `keep_head` when prepare kept this `head`, else None."""
        held = self.state.get("keep_head")
        return held if isinstance(held, dict) and held.get("head") == head else None

    def keep_head_hold(self, base: str, head: str, method: str) -> None:
        """Merge's base check when prepare kept this head under a rebase policy (`keep_head_base`)."""
        if method == "rebase" and self.keep_head_receipt(head) is not None:
            self.keep_head_base(base, head)

    def keep_head_base(self, base: str, head: str) -> str:
        """The tip's `Reviewed-base:` sha; refuse when the fetched `origin/<base>` is anywhere else."""
        git(self.root, "fetch", "--no-tags", "origin", f"refs/heads/{base}:refs/remotes/origin/{base}")
        current = git(self.root, "rev-parse", f"refs/remotes/origin/{base}")
        named = ""
        for line in landed_trailer_lines(git(self.root, "show", "-s", "--format=%B", head)):
            if line.startswith(sd_lib.REVIEWED_BASE_TRAILER):
                named = line[len(sd_lib.REVIEWED_BASE_TRAILER):].strip().partition(" ~")[0]
        delivers = bool(named or (self.state.get("closing") or {}).get("items") or self.state.get("deliver"))
        # The base prepare replayed and gated, which a claim that delivers nothing names in no trailer.
        gated = (self.keep_head_receipt(head) or {}).get("onto")
        if current != gated or (delivers and named != current):
            raise Refusal(f"origin/{base} is at {current[:12]}, past the base {named[:12] or 'nothing'} the "
                          f"landing commit {head[:12]} names; its gate and review covered that base, and "
                          "keep-head cannot rewrite the trailer", code="keep_head_base_moved", boundary="ci",
                          state="operator_decision", next_action=self.fresh_branch_action())
        return current

    def keep_head_landing(self, head: str) -> tuple[str, dict]:
        """The landing message, the tip's own: a rebase lands it as written, and carries no owed `Closes:`."""
        message = git(self.root, "show", "-s", "--format=%B", head)
        carried, left = sd_ship_squash.owed_closes(
            self.connection, self.repository, message,
            lambda item: slug(self.store.identity(self.connection, item)["repo"]["remote"] or ""))
        held = self.keep_head_receipt(head) or {}
        if held.get("landed"):
            self.save(landed_commits=int(held["landed"]))
        return message, {"carried_closes": [], "closes_left": [debt["item"] for debt in [*carried, *left]]}

    def keep_head_gate(self, base: str, head: str) -> dict:
        """Replay `head` onto the tip's base again and gate that tree; post `sd/local-gate` on `head`.

        A gate receipt keyed by the replayed tree answers instead of a second run. A replay whose tree
        differs from the one prepare gated is gated afresh; the receipt names both.
        """
        import sd_local_gate  # noqa: PLC0415 -- the gate module imports sd_ship_review, as this one does

        onto = self.keep_head_base(base, head)
        commits = git(self.root, "rev-list", "--reverse", f"{onto}..{head}").split()
        replayed, tree = self.replay_onto(onto, commits)
        held = self.keep_head_receipt(head) or {}
        if held.get("replay_tree") != tree:
            print(f"sd-ship: the replay of {head[:12]} onto {onto[:12]} differs from the one prepare gated; "
                  "gating it again", file=sys.stderr)
        self.save(keep_head={**held, "head": head, "onto": onto, "replay": replayed, "replay_tree": tree,
                             "landed": len(commits)})
        return sd_local_gate.replayed_gate(self.api, self.root, head, replayed, base=base, database=self.database)
