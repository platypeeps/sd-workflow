"""The routes the dashboard server dispatches itself, one table per screen (sd:13600).

A page's own reads and writes are its registry entry's (`v2.pages`); the routes here are shared by several pages, or
need the server's own state (its backends, its badges, its session check). `ROUTES` holds them by screen, `route_for`
finds the one that answers a request, and `server.py` calls it from `action_route` and `Dashboard._get`.
`test_server_routes` lists each route and its table. Each handler is the branch the server's if-chain held, unchanged.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from sd_db import workflow
from sd_db.errors import SdDbError

from .feedback import BODY_BYTES
from .server import (
    BROKEN_REF,
    DOCTOR_REF,
    FLAKY_REF,
    GITHUB_REF,
    MAX_BODY,
    SESSION_ENDED,
    NotFound,
    _acknowledge_report,
    _base_kind,
    _edit_base_row,
    _queued_piece,
    _refuse_unseen,
    _reopen_report,
    _reused,
    _shown_followups,
    capture_drafted,
    capture_followup,
    capture_ref,
)

__all__ = ["NO_ROUTE", "ROUTES", "Post", "Route", "route_for"]


def _post_adversarial(post, match, values):
    from . import adversarial

    # sd:5064: a codex review of a task, a brief, a repository or a change, started in the background.
    return adversarial.request(values)


def _post_chat(post, match, values):
    from . import chat

    # sd:5294: the right pane's question, answered by one bounded, read-only claude -p; it writes nothing.
    return chat.request(values)


def _post_research_intake(post, match, values):
    from . import source_intake

    # sd:5112: pasted URLs and staged files become ledger rows on a fresh branch, landed through the lane.
    return source_intake.request(values, post.principal)


def _post_issue_run(post, match, values):
    from . import issue_filing

    # sd:5103: Confirm files the previewed issue once and links it back; Check looks again for the issue of a run
    # whose outcome is not known, and never files; Discard ends a run.
    if match[2] == "confirm":
        return issue_filing.confirm_request(match[1], values)
    if match[2] == "check":
        return issue_filing.check_request(match[1], values)
    return issue_filing.discard_request(match[1], values)


def _post_now_fix(post, match, values):
    from . import fix_session

    # sd:5652: Fix on a Today Now row no other command addresses, read again through the server's fleet seam.
    return fix_session.row_request(values, fleet=post.fleet_backend, jobs=post.operations_backend)


def _post_run_action(post, match, values):
    from . import run_actions

    # sd:5886: a button that gave a line to copy runs it: the page names an action and ids, the registry the argv.
    return run_actions.request(values, jobs=post.operations_backend)


def _post_snooze(post, match, values):
    from . import snooze

    # Today and Health both post it (sd:1896), so it is not one page's `Api` write.
    return snooze.request(values)


def _post_feedback(post, match, values):
    from . import feedback

    # sd:15969: the shell's Feedback button, on every page.
    return feedback.request(values)


def _post_contribution_acknowledge(post, match, values):
    from sd_db import contributions

    if (set(values) != {"key", "revision", "event_ids"}
            or not isinstance(values["key"], str) or not isinstance(values["revision"], str)
            or not isinstance(values["event_ids"], list) or not values["event_ids"]
            or any(not isinstance(event, str) for event in values["event_ids"])):
        raise ValueError("Provide the contribution key, current revision and exact event IDs.")
    return lambda connection: contributions.acknowledge(connection, values["key"], values["event_ids"],
        expected_revision=values["revision"], who="dashboard")


def _post_palette_prepare(post, match, values):
    from sd_db import runner_exec

    if set(values) - {"item", "command", "values", "revision", "catalog", "screen", "target"} or not {"item", "command", "values", "revision", "catalog", "screen"} <= set(values):
        raise ValueError("Choose a registered command, item and current revisions.")
    if type(values["item"]) is not int or not 1 <= values["item"] <= 9223372036854775807 or not isinstance(values["command"], str) or not isinstance(values["screen"], str):
        raise ValueError("Choose a valid item and registered command.")
    return lambda connection: runner_exec.prepare(connection, values["item"], values["command"], values["values"],
        expected_revision=values["revision"], expected_catalog=values["catalog"], screen=values["screen"],
        target=values.get("target"), who="dashboard")


def _post_palette_run(post, match, values):
    from sd_db import runner_exec

    if values or int(match[1]) > 9223372036854775807:
        raise ValueError("Execute the recorded command without additional arguments.")
    operation = runner_exec.execute_immediate if match[2] == "execute" else runner_exec.reconcile
    return lambda connection: operation(connection, int(match[1]))


def _post_providers_configure(post, match, values):
    from sd_db import provider_controls

    if set(values) != {"revision", "enabled", "orders"}:
        raise ValueError("Provide the complete provider configuration and current revision.")
    return lambda connection: provider_controls.configure(connection, enabled=values["enabled"],
        orders=values["orders"], expected_revision=values["revision"], who="dashboard")


def _post_bill_cap(post, match, values):
    from sd_db import provider_controls

    from .metrics_screen import BILL_NAME

    if not re.fullmatch(BILL_NAME, match[1]):
        raise NotFound(post.path)

    # Slice 12b (sd:234). The number is `set_cap`'s to judge: it refuses a
    # stale revision (`StaleItem`, 409 below), an unknown bill and a cap on a
    # bill a `start` entry is billed to (`WorkflowError`, `RegistryError`)
    # and a number the ledger would not hold (`LedgerRefused`), the last
    # three `SdDbError`s the `do_POST` mapping already answers with 400
    # and the library's own sentence. `null` clears the cap.
    if set(values) != {"revision", "cap_usd_month"}:
        raise ValueError("Provide the new monthly cap, or null to clear it, and the current revision.")
    return lambda connection: provider_controls.set_cap(connection, match[1], values["cap_usd_month"],
        expected_revision=values["revision"], who="dashboard")


def _post_skill(post, match, values):
    from sd_db import skills_catalog

    if set(values) - {"revision", "path_name"} or "revision" not in values:
        raise ValueError("Provide the current skill revision and optional workflow path.")
    return lambda connection: skills_catalog.request(connection, match[1], match[2],
        expected_revision=values["revision"], path_name=values.get("path_name"), who="dashboard")


def _post_skill_review(post, match, values):
    from sd_db import skills_catalog

    if set(values) != {"revision", "notes"}:
        raise ValueError("Select proposals and provide the current review revision.")
    return lambda connection: skills_catalog.apply_proposals(connection, int(match[1]), values["notes"], expected_revision=values["revision"], who="dashboard")


def _post_service(post, match, values):
    from sd_db import services

    label, action = match.groups()
    if (set(values) != {"revision"} or not isinstance(values["revision"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", values["revision"])):
        raise ValueError("The current service revision is required.")
    mutation = {"start": services.start_service, "stop": services.stop_service,
                "restart": services.restart_service}[action]
    return lambda connection: mutation(connection, label, backend=post.services_backend,
        expected_revision=values["revision"], who="dashboard")


def _post_repos_refresh(post, match, values):
    # sd:5614: Repos' Refresh writes nothing; any answered post invalidates the fleet snapshot (sd:4955), so the
    # page's next read waits for a git reading begun after it.
    if values:
        raise ValueError("Refresh repos takes no values.")
    return lambda connection: {"refreshed": True}


def _post_satellites_refresh(post, match, values):
    from .management_screen import refresh_satellites

    # sd:5108: one request row every satellite answers on its next follow run; the post carries nothing.
    if values:
        raise ValueError("Refresh satellites takes no values.")
    return lambda connection: refresh_satellites(connection)


def _post_upload_regenerate(post, match, values):
    from . import upload_link

    # sd:5405: sign a new upload link with local-shared-upload's signer and keep it as one setting row.
    if values:
        raise ValueError("Regenerate takes no values.")
    return lambda connection: upload_link.regenerate(connection)


def _post_repo_setting(post, match, values):
    from .management_screen import set_repo

    if match[1] == "channels":
        # sd:3465: the value is an object of channels or null, no setting; `channels.validate` judges the object,
        # and `before` is the canonical text the page showed, `none` for no setting.
        if (set(values) != {"path", "value", "before"} or not isinstance(values["path"], str)
                or not isinstance(values["value"], (dict, type(None)))
                or not isinstance(values["before"], str) or not values["before"]):
            raise ValueError("Provide the repository path, the new channels object or null, and the value the page showed.")
        return lambda connection: set_repo(connection, "channels", values["path"], values["value"], values["before"])

    # The sd db repo verbs Management runs (sd:2118); `before` is what the page showed, refused when stale.
    # A lane host is `hub` or a typed host name (sd:3075): `repos.set_lane_host` refuses a bad one by its rule.
    def word(value) -> bool:
        if match[1] in ("lane-host", "jira-project"):
            # A Jira key or `off` (sd:5103): `repos.set_jira_project` refuses a bad key by its rule.
            return isinstance(value, str) and value != ""
        words = {"runner-merge": ("manual", "auto"), "github-issues": ("off", "read", "ask", "file"),
                 "issues-scope": ("all", "mine")}
        return value in words.get(match[1], ("yes", "no"))

    if (set(values) != {"path", "value", "before"} or not isinstance(values["path"], str)
            or not word(values["value"]) or not word(values["before"]) or values["value"] == values["before"]):
        raise ValueError(f"Provide the repository path, the new {match[1]} value and the value the page showed.")
    return lambda connection: set_repo(connection, match[1], values["path"], values["value"], values["before"])


def _post_operation(post, match, values):
    from sd_db import operations

    entity, identifier, action = match.groups()
    if set(values) != {"revision"} or not isinstance(values["revision"], str):
        raise ValueError("The current operation revision is required.")
    options = {"expected_revision": values["revision"], "who": "dashboard"}
    if entity == "builds":
        if action != "cancel" or not re.fullmatch(r"[1-9][0-9]*", identifier):
            raise NotFound(post.path)
        return lambda connection: operations.cancel_build(connection, int(identifier), **options)
    mutation = operations.retry_job if action == "retry" else operations.cancel_job
    return lambda connection: mutation(connection, identifier, backend=post.operations_backend, **options)


def _post_report(post, match, values):
    if match[2] == "acknowledge":
        if set(values) != {"revision"}:
            raise ValueError("Provide the current report revision.")
        return lambda connection: _acknowledge_report(connection, int(match[1]), expected_revision=values["revision"])
    # The Reports page's Undo (sd:2395): it posts the revision its acknowledge answered, so a report changed since is stale.
    if set(values) != {"revision"}:
        raise ValueError("Provide the revision the acknowledgement answered.")
    return lambda connection: _reopen_report(connection, int(match[1]), expected_revision=values["revision"])


def _placed(area, capture):
    """`capture` with the new item's own area set in the same transaction, as `sd task add --area` sets it: a capture
    typed with no repo on an area's page is that area's, not Personal's. An area `edit_item` refuses files nothing."""
    if area is None:
        return capture

    def placed(connection):
        with workflow.transaction(connection):
            return workflow.edit_item(connection, capture(connection)["item"]["id"], {"area": area}, who="dashboard")
    return placed


def _post_items(post, match, values):
    if "fix" in values:
        from sd_db.writes import now as clock

        from . import builds

        # pack sd:8113: Today's Fix and Fix all on flaky heads; the server writes each brief from its own lane read.
        rows = values["fix"]
        if (set(values) != {"fix"} or not isinstance(rows, list) or not rows or len(rows) > 50
                or not all(isinstance(row, str) and FLAKY_REF.fullmatch(row) for row in rows) or len(set(rows)) != len(rows)):
            raise ValueError("Fix takes up to 50 distinct flaky row ids, each flaky:<repo>:<head>.")
        return lambda connection: builds.fix_flaky(connection, rows, now=clock(), capture=lambda c, **kw: capture_ref(
            c, who="dashboard", **kw))
    if set(values) - {"title", "body", "priority", "due", "repo", "kind", "followup_of", "ref", "build", "area"}:
        raise ValueError("Unknown task field.")
    if values.pop("build", False) is not False:
        from . import builds

        # pack sd:8113: a broken row's Fix files (or answers the open item) under its ref, then queues the build.
        ref = values.pop("ref", None)
        if set(values) - {"title", "body", "repo"} or not isinstance(ref, str) or not BROKEN_REF.fullmatch(ref):
            raise ValueError("Build on capture takes a title, body, repo and a broken:<row id> ref.")
        return lambda connection: builds.file_and_build(
            connection, lambda: capture_ref(connection, ref=ref, who="dashboard", **values))
    if "title" not in values:
        raise ValueError("A title is required.")
    kind = values.pop("kind", "task")
    parent = values.pop("followup_of", None)
    ref = values.pop("ref", None)
    area = values.pop("area", None)
    if area is not None and ref is not None:
        raise ValueError("An area goes with a capture that names no ref.")
    reused = _reused(ref)
    if ref is not None and (kind != "task" or not isinstance(ref, str)
                            or not (GITHUB_REF.fullmatch(ref) or reused)):
        raise ValueError("A ref files a task, and names a GitHub issue as github:<owner>/<repo>#<number>,"
                         " a repository's alerts as dependabot:<owner>/<repo>, or a doctor row as doctor:<hash>.")
    if kind == "task":
        if parent is not None:
            raise ValueError("Only a followup item names the item it follows up.")
        if reused:
            # Fix starts the session on it at once, so no draft is queued. A doctor finding is the system repo's.
            if DOCTOR_REF.fullmatch(ref):
                from sd_db.config import system_checkout

                values["repo"] = str(system_checkout())
            return lambda connection: capture_ref(connection, ref=ref, who="dashboard", **values)
        if ref is not None:
            return lambda connection: capture_drafted(
                connection, lambda: capture_ref(connection, ref=ref, who="dashboard", **values), who="dashboard")
        return _placed(area, lambda connection: capture_drafted(
            connection, lambda: workflow.capture_task(connection, who="dashboard", **values), who="dashboard"))
    if kind != "followup":
        raise ValueError("Capture files a task or a followup item.")
    if parent is not None and (type(parent) is not int or not 1 <= parent <= 9223372036854775807):
        raise ValueError("Choose a valid item for the followup to follow up.")
    return _placed(area, lambda connection: capture_followup(connection, followup_of=parent, who="dashboard", **values))


def _post_item(post, match, values):
    if int(match.group(2)) > 9223372036854775807:  # past SQLite's 64-bit ids: no row, not a 500
        raise NotFound(post.path)
    entity, number, suffix = match.groups()
    revision = values.pop("revision", None)
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision):
        raise ValueError("The current item revision is required. Reload the item.")
    options = {"who": "dashboard", "expected_revision": revision}
    number = int(number)
    if entity == "items" and suffix is None:
        # A bundle row's Hotfix names the bundle's items; `edit_item` takes them on a hotfix mark alone.
        bundle = {"bundle": values.pop("bundle")} if "bundle" in values else {}
        return lambda connection: (_edit_base_row(connection, number, revision, values)
                                   if _base_kind(connection, number) and not bundle else
                                   workflow.edit_item(connection, number, values, **options, **bundle))
    if entity == "items" and suffix == "/status":
        if set(values) - {"status", "reason", "resolve_actions", "restore"} or "status" not in values:
            raise ValueError("A status and optional reason are required.")
        named = _shown_followups(values)

        def move(connection):
            # One route writes a status (criterion 7.17). Done, resolve all names the followups its confirm
            # showed; one transaction holds the check for an unseen one and the close.
            with workflow.transaction(connection) if named is not None else contextlib.nullcontext():
                if named is not None:
                    _refuse_unseen(connection, number, revision, named)
                return workflow.change_status(connection, number, values["status"],
                                              reason=values.get("reason") or None, followups=named,
                                              restore=values.get("restore"), **options)
        return move
    if entity == "items" and suffix == "/notes":
        if set(values) - {"body", "kind"} or "body" not in values:
            raise ValueError("A note body and optional kind are required.")
        return lambda connection: workflow.add_item_note(connection, number, **values, **options)
    if entity == "notes" and suffix == "/resolve" and not values:
        return lambda connection: workflow.resolve_item_note(connection, number, **options)
    if entity == "notes" and suffix == "/answer" and not values:
        from sd_db import contributions

        return lambda connection: contributions.answer_item_note(connection, number, **options)
    if entity == "items" and suffix in ("/park", "/revive"):
        from sd_db import writing

        if values:
            raise ValueError("Parking accepts only the current item revision.")
        def park(connection):
            return _queued_piece(connection, number, writing.park_piece(connection, number,
                parked=suffix == "/park", actor="human", **options))
        return park
    if entity == "items" and suffix == "/stage":
        from sd_db import writing

        if set(values) - {"stage", "reason", "correct"} or "stage" not in values:
            raise ValueError("Provide a stage, optional correction and reason.")
        if "correct" in values and type(values["correct"]) is not bool:
            raise ValueError("Correction must be true or false.")

        def stage(connection):
            # A vault base row moves through its kind's graph (sd:3977); `published` there is a stage, not a publication.
            if _base_kind(connection, number):
                if set(values) != {"stage"}:
                    raise ValueError("A base row's stage move takes the stage only.")
                return _edit_base_row(connection, number, revision, values)
            # A Studio project's item (sd:6921) moves along its kind's strip; a writing piece never does, whatever names it.
            row = workflow.item_state(connection, number)["item"]
            if not (row["kind"] == "idea" and row["piece"] is not None):
                from . import studio

                project = studio.naming(connection, number)
                if project is not None:
                    if set(values) != {"stage"} or not isinstance(values["stage"], str):
                        raise ValueError("A Studio stage move takes the stage only.")
                    return studio.move_stage(connection, number, project, values["stage"], who="dashboard",
                                             expected_revision=revision)
            if values["stage"] == "published":
                raise ValueError("Publication uses the reviewed publishing workflow.")
            return _queued_piece(connection, number, writing.change_stage(connection, number, values["stage"],
                actor="human", reason=values.get("reason") or None,
                correct=values.get("correct", False), **options))
        return stage
    if entity == "items" and suffix == "/cancel":
        from sd_db import progress

        if set(values) == {"reason"}:
            return lambda connection: progress.cancel_work(connection, number, reason=values["reason"], **options)
        raise ValueError("Provide the cancellation reason.")
    if entity == "items" and suffix == "/fix":
        from . import fix_session

        # Fix (sd:3456): Tasks, Reports and Today post it, so it is no one page's `Api` write.
        return fix_session.request(number, values, revision)
    if entity == "items" and suffix == "/draft-email":
        from . import tasks_screen

        # Draft email (sd:3463), the mail plugin's: claude writes it, workspace-mcp saves a Gmail draft; nothing sends it.
        return tasks_screen.mail_module("sd_mail_email_draft").request(number, values, revision)
    if entity == "items" and suffix == "/file-issue":
        from . import issue_filing

        # File issue (sd:5103): a tool-less claude drafts a sanitized issue in the background; nothing files until Confirm.
        return issue_filing.request(number, values, revision)
    if entity == "items" and suffix == "/experiment":
        # sd:4639: the values `sd task edit <n> --experiment` takes, to the same `projection.designate` (pack sd:3982).
        specs = values.get("experiment")
        if set(values) != {"experiment"} or not isinstance(specs, list) or not 1 <= len(specs) <= 2 \
                or not all(isinstance(spec, str) for spec in specs):
            raise ValueError("Provide the experiment values: yes, of:M or off, and row:ID or new.")
        try:
            import sd_db.projection as projection
        except ImportError:
            raise ValueError("This sd_db has no projection; update the command pack.") from None
        return lambda connection: projection.designate(connection, number, specs, **options)
    if entity == "items" and suffix == "/cancel-task":
        from sd_db import progress

        # `sd task cancel` (sd:3012, the Tasks page's Close): task_guard admits a task or followup, never work or a recurrence.
        if set(values) != {"reason"}:
            raise ValueError("Provide the reason nobody will do the task.")
        return lambda connection: progress.cancel_work(connection, number, reason=values["reason"], guard=progress.task_guard, **options)
    raise NotFound(post.path)


def _get_adversarial(handler, context, match, split, parameters, connection):
    from . import adversarial

    # sd:5064: one review run's state, from its state file; no database read.
    if split.query:
        return handler._json(404, {"error": NO_ROUTE})
    if not handler._session(context):
        return handler._json(403, {"error": f"Reload the page to read a review run: {SESSION_ENDED}"})
    return handler._json(*adversarial.status(match[1]))


def _get_issue_run(handler, context, match, split, parameters, connection):
    from . import issue_filing

    # sd:5103: one issue run's draft and state, from its state file; a read that never files.
    if split.query:
        return handler._json(404, {"error": NO_ROUTE})
    if not handler._session(context):
        return handler._json(403, {"error": f"Reload the page to read an issue run: {SESSION_ENDED}"})
    return handler._json(*issue_filing.status(match[1]))


def _get_contributions(handler, context, match, split, parameters, connection):
    from sd_db import contributions

    if not handler._session(context):
        return handler._json(403, {"error": f"Reload the page to read contribution details: {SESSION_ENDED}"})
    if split.query:
        return handler._json(400, {"error": "Contribution projection does not accept query parameters."})
    return handler._json(200, {"contributions": contributions.projection(connection)})


def _get_palette(handler, context, match, split, parameters, connection):
    from sd_db import runner_exec

    if not handler._session(context):
        return handler._json(403, {"error": f"Reload the page to read command details: {SESSION_ENDED}"})
    try:
        if set(parameters) - {"screen", "item"} or any(len(values) != 1 for values in parameters.values()):
            raise ValueError("Choose one screen and item.")
        item = parameters.get("item", [None])[0]
        if item is not None and (not re.fullmatch(r"[1-9][0-9]{0,18}", item) or int(item) > 9223372036854775807):
            raise ValueError("Invalid item.")
        return handler._json(200, runner_exec.inventory(connection, screen=parameters.get("screen", ["item"])[0], item=int(item) if item else None))
    except (ValueError, SdDbError) as error:
        return handler._json(400, {"error": str(error)})


def _get_execution(handler, context, match, split, parameters, connection):
    from sd_db import runner_exec

    if not handler._session(context):
        return handler._json(403, {"error": f"Reload the page to read command details: {SESSION_ENDED}"})
    try:
        if set(parameters) - {"offset"} or any(len(values) != 1 for values in parameters.values()):
            raise ValueError("Provide one output offset.")
        offset = parameters.get("offset", ["0"])[0]
        if not re.fullmatch(r"[0-9]{1,10}", offset):
            raise ValueError("Invalid output offset.")
        return handler._json(200, runner_exec.read_execution(connection, int(match[1]), offset=int(offset)))
    except (ValueError, SdDbError) as error:
        return handler._json(400, {"error": str(error)})


def _get_now(handler, context, match, split, parameters, connection):
    from . import now_screen, queue_screen

    # The fleet child, the shadow read and the launchd jobs, for
    # a page that was opened first: the document describes this machine.
    if not handler._session(context):
        return handler._json(403, {"error": f"Reload the page to read Now: {SESSION_ENDED}"})
    if split.query:
        return handler._json(400, {"error": "Now does not accept query parameters."})
    # Every page's rail shows what this read carried (sd:3446); a read that raised leaves its badge unknown.
    now, ticket = handler.clock(), handler.badges.ticket()
    try:
        # `aged`: today.js reads once more on a `refreshing` area, so an aged fleet read is no wait (sd:15865).
        document = now_screen.document(connection, now=now, fleet=getattr(handler.fleet_backend, "aged", handler.fleet_backend),
                                       jobs=handler.operations_backend, jev=handler.jev_command,
                                       lanes=handler.machine and (lambda connection, now: queue_screen.shared(
                                           connection, now=now, machine=handler.machine)))
    except BaseException:
        handler.badges.remember(split.path, None, now, ticket)
        raise
    handler.badges.remember(split.path, document, now, ticket)
    return handler._json(200, document)


def _get_usage(handler, context, match, split, parameters, connection):
    from .usage_screen import document

    # The read `sd usage --json` prints, as the same bytes.
    if not handler._session(context):
        return handler._json(403, {"error": f"Reload the page to read Usage: {SESSION_ENDED}"})
    if set(parameters) - {"month"} or any(len(values) != 1 for values in parameters.values()):
        return handler._json(400, {"error": "Usage takes one month, YYYY-MM."})
    try:
        if handler.usage_backend is not None and "month" not in parameters:
            body, observed, stale = handler.usage_backend.read()
            if stale:
                return handler._json(503, {"error": f"Usage was not read again: {stale}; the last read began {observed}."})
        else:
            body = document(connection, now=handler.clock(), month=parameters.get("month", [None])[0])
    except SdDbError as error:
        return handler._json(400, {"error": str(error)})
    return handler._send(200, body.encode("utf-8"), "application/json; charset=utf-8")


def _get_usage_strip(handler, context, match, split, parameters, connection):
    from .usage_screen import strip

    # The shell's Usage dropdown on every page (pack sd:9569; Today's /api/now carried it until then).
    if not handler._session(context):
        return handler._json(403, {"error": f"Reload the page to read Usage: {SESSION_ENDED}"})
    if split.query:
        return handler._json(400, {"error": "The Usage strip does not accept query parameters."})
    try:
        return handler._json(200, strip(connection, now=handler.clock()))
    except Exception as failure:  # noqa: BLE001 - odd heartbeat input says why in the dropdown, as /api/now did
        return handler._json(500, {"error": str(failure) or type(failure).__name__})


def _get_capture_repos(handler, context, match, split, parameters, connection):
    from sd_db import repos

    # The capture box's repo picker (sd:3521): every registered repository's key and folder name.
    if split.query:
        return handler._json(404, {"error": NO_ROUTE})
    return handler._json(200, {"repos": [{"path": row["path"], "name": Path(row["path"]).name}
                                         for row in repos.registered(connection)]})


def _get_capture_context(handler, context, match, split, parameters, connection):
    if split.query or int(match[1]) > 9223372036854775807:
        return handler._json(404, {"error": NO_ROUTE})
    state = workflow.item_state(connection, int(match[1]))
    # Only the selected identity and its revision belong in the
    # picker response. Full note history stays on the item page.
    return handler._json(200, {
        "item": {key: state["item"][key]
                 for key in ("id", "title", "kind", "status", "repo")},
        "revision": state["revision"],
    })


def _get_feedback(handler, context, match, split, parameters, connection):
    from . import feedback

    # The snapshot a feedback item holds, as a page for the item's frame: only the dashboard may frame it.
    if not handler._session(context):
        return handler._page(403, f"Reload the page to see the snapshot: {SESSION_ENDED}")
    item = int(match[1])
    body = feedback.read(connection, item) if not split.query and item <= 9223372036854775807 else None
    if body is None:
        return handler._page(404, "No snapshot at this address.")
    return handler._send(200, body, "text/html; charset=utf-8", policy=feedback.POLICY, overrides={"X-Frame-Options": "SAMEORIGIN"})


#: What a GET under `/api/` that no page and no table names answers, as JSON.
NO_ROUTE = "Nothing at this address."


@dataclass(frozen=True)
class Route:
    """One address the server dispatches itself (sd:13600), in its screen's table in `ROUTES`.

    `pattern` full-matches the path and `example` is a path it matches, which the table test requests. A GET handler
    takes the request handler, its `auth` context, the match, the split URL, the parsed query and the read connection,
    None when `store` is false: such a read runs before a read slot is taken. A POST handler takes `Post`, the match and
    the payload's values, with `action_route`'s contract. `limit` is the most bytes a POST's body may hold.
    """

    method: str
    pattern: str
    example: str
    handler: Callable
    store: bool = True
    limit: int = MAX_BODY


@dataclass(frozen=True)
class Post:
    """What `action_route` hands a table's POST handler."""

    path: str
    principal: str
    operations_backend: Any = None
    services_backend: Any = None
    fleet_backend: Any = None


#: Each screen's routes that the server dispatches itself (sd:13600): a page's own reads and writes are its registry
#: entry's (`v2.pages`); these are shared by several pages or need the server's state. `test_server_routes` lists them.
ROUTES: dict[str, tuple[Route, ...]] = {
    "shell": (
        Route("GET", r"/api/adversarial/([^/]+)", "/api/adversarial/r1", _get_adversarial, store=False),
        Route("GET", "/api/usage", "/api/usage", _get_usage),
        Route("GET", "/api/usage/strip", "/api/usage/strip", _get_usage_strip),
        Route("GET", "/api/capture-repos", "/api/capture-repos", _get_capture_repos),
        Route("GET", r"/api/items/([1-9][0-9]{0,18})/capture-context", "/api/items/1/capture-context",
              _get_capture_context),
        Route("GET", r"/api/feedback/([1-9][0-9]{0,18})", "/api/feedback/1", _get_feedback),
        Route("POST", "/api/feedback", "/api/feedback", _post_feedback, limit=BODY_BYTES),
        Route("POST", "/api/adversarial", "/api/adversarial", _post_adversarial),
        Route("POST", "/api/chat", "/api/chat", _post_chat),
        Route("POST", "/api/actions/run", "/api/actions/run", _post_run_action),
        Route("POST", "/api/snooze", "/api/snooze", _post_snooze),
    ),
    "today": (
        Route("GET", "/api/now", "/api/now", _get_now),
        Route("POST", "/api/now/fix", "/api/now/fix", _post_now_fix),
    ),
    "tasks": (
        Route("GET", r"/api/issue-runs/([^/]+)", "/api/issue-runs/r1", _get_issue_run, store=False),
        Route("GET", "/api/palette", "/api/palette", _get_palette),
        Route("POST", r"/api/issue-runs/([A-Za-z0-9-]{1,80})/(confirm|check|discard)", "/api/issue-runs/r1/confirm",
              _post_issue_run),
        Route("POST", "/api/palette/prepare", "/api/palette/prepare", _post_palette_prepare),
        Route("POST", r"/api/palette/([1-9][0-9]{0,18})/(execute|reconcile)", "/api/palette/1/execute",
              _post_palette_run),
        Route("POST", r"/api/skill-reviews/([1-9][0-9]*)/apply", "/api/skill-reviews/1/apply", _post_skill_review),
    ),
    "activity": (
        Route("GET", r"/api/executions/([1-9][0-9]{0,18})", "/api/executions/1", _get_execution),
        Route("POST", r"/api/(jobs|builds)/([a-z0-9][a-z0-9_-]{0,99})/(retry|cancel)", "/api/jobs/backup/retry",
              _post_operation),
    ),
    "contributions": (
        Route("GET", "/api/contributions", "/api/contributions", _get_contributions),
        Route("POST", "/api/contributions/acknowledge", "/api/contributions/acknowledge",
              _post_contribution_acknowledge),
    ),
    "research": (Route("POST", "/api/research/intake", "/api/research/intake", _post_research_intake),),
    "metrics": (
        Route("POST", "/api/providers/configure", "/api/providers/configure", _post_providers_configure),
        Route("POST", r"/api/bills/([^/]+)/cap", "/api/bills/claude/cap", _post_bill_cap),
    ),
    "intake": (
        Route("POST", r"/api/skills/(sd-[a-z0-9-]+)/(review|promote|demote)", "/api/skills/sd-review/review",
              _post_skill),
    ),
    "reports": (
        Route("POST", r"/api/reports/([1-9][0-9]*)/(acknowledge|reopen)", "/api/reports/1/reopen", _post_report),
    ),
    "health": (
        Route("POST", r"/api/services/([A-Za-z0-9][A-Za-z0-9._-]{0,199})/(start|stop|restart)",
              "/api/services/example.test/restart", _post_service),
    ),
    "management": (
        Route("POST", "/api/repos/refresh", "/api/repos/refresh", _post_repos_refresh),
        Route("POST", "/api/satellites/refresh", "/api/satellites/refresh", _post_satellites_refresh),
        Route("POST", "/api/shared-upload/regenerate", "/api/shared-upload/regenerate", _post_upload_regenerate),
        Route("POST", r"/api/repos/(runner-merge|managed|lane-host|channels|dependabot|github-issues|issues-scope"
                      r"|jira-project)", "/api/repos/lane-host", _post_repo_setting),
    ),
    "items": (
        Route("POST", "/api/items", "/api/items", _post_items),
        Route("POST", r"/api/(items|notes)/([1-9][0-9]{0,18})(/status|/notes|/resolve|/answer|/cancel|/cancel-task"
                      r"|/stage|/park|/revive|/fix|/draft-email|/file-issue|/experiment)?", "/api/notes/1/resolve",
              _post_item),
    ),
}


def route_for(method: str, path: str):
    """The table route that answers `method` at `path`, and its match; `(None, None)` when no table names it."""
    for routes in ROUTES.values():
        for route in routes:
            if route.method == method and (match := re.fullmatch(route.pattern, path)):
                return route, match
    return None, None
