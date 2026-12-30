"""File Jira issue's two calls (sd:5103): `file_jira` creates the issue, `find_jira` looks for one a filing may have left.

`sd_dashboard.issue_filing` drafts, sanitizes, confirms and links; it loads this module when a Jira run files or is checked.
Both calls go through `sd_db.shadow_jira`'s transport and settings (`JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`)."""

from __future__ import annotations

import datetime
import json
import re

from sd_dashboard.issue_filing import TOKEN_LINE, NotFiled, Unknown


def _adf(body: str) -> dict:
    """The body as an Atlassian document: one paragraph per blank-line block, its lines as hard breaks."""
    content = []
    for block in re.split(r"\n\s*\n", body):
        lines = [line for line in block.splitlines()]
        parts = []
        for index, line in enumerate(lines):
            if index:
                parts.append({"type": "hardBreak"})
            if line:
                parts.append({"type": "text", "text": line})
        if any(part["type"] == "text" for part in parts):
            content.append({"type": "paragraph", "content": parts})
    return {"type": "doc", "version": 1, "content": content}


def file_jira(target: dict, title: str, body: str, transport=None, environ=None) -> tuple[str, str]:
    """`(url, ref)` for one `POST /rest/api/3/issue`, as a Task; `NotFiled` or `Unknown` otherwise."""
    from sd_db import shadow_jira

    config = shadow_jira.settings(environ)
    missing = shadow_jira.missing(config)
    if missing:
        raise NotFiled(f"Jira is not configured: {', '.join(missing)} not set"
                       f"{' (' + config['refused'] + ')' if config['refused'] else ''}; set them in "
                       f"<config>/project-dashboard/.env and restart the dashboard")
    fields = {"project": {"key": target["project"]}, "summary": title, "issuetype": {"name": "Task"},
              "description": _adf(body)}
    payload, error = shadow_jira._request(config["base"] + "/rest/api/3/issue", config, {"fields": fields}, transport)
    if error:
        # Only a refusal proves nothing was filed: the credentials, a redirect that was not followed, a 4xx but 408. A
        # 5xx, a 408 or a connection that broke after the request left may have filed.
        status = re.match(r"Jira returned ([0-9]{3})\b", error)
        if error.startswith(("Jira rejected", "Jira redirected")) or (
                status and 400 <= int(status[1]) < 500 and status[1] != "408"):
            raise NotFiled(error)
        raise Unknown(error)
    key = (payload or {}).get("key") or ""
    if not re.fullmatch(re.escape(target["project"]) + r"-[1-9][0-9]*", key):
        raise Unknown("Jira answered without the new issue's key")
    return f"{config['base']}/browse/{key}", f"jira:{key}"


def find_jira(target: dict, token: str, since: datetime.datetime, transport=None,
              environ=None) -> tuple[str, str] | None:
    """`(url, ref)` of the issue in the project, created since `since`, whose description carries this run's `token`,
    or None; `Unknown` when the check fails. JQL selects by project and age; the token is compared here, since `text ~`
    is a word search, and only the token identifies the filing."""
    from sd_db import shadow_jira

    config = shadow_jira.settings(environ)
    if shadow_jira.missing(config):
        raise Unknown(f"the check could not run: {', '.join(shadow_jira.missing(config))} not set")
    minutes = max(1, int((datetime.datetime.now(datetime.timezone.utc) - since).total_seconds() // 60) + 1)
    # The project key passed the column's CHECK (an upper-case letter, then letters, digits or `_`), so it needs no
    # escaping inside the quotes.
    jql = f'project = "{target["project"]}" AND created >= -{minutes}m ORDER BY created DESC'
    payload, error = shadow_jira._request(config["base"] + "/rest/api/3/search/jql", config,
                                          {"jql": jql, "maxResults": 50, "fields": ["description"]}, transport)
    if error or not isinstance(payload, dict) or not isinstance(payload.get("issues"), list):
        raise Unknown(f"the check failed: {error or 'Jira answered without an issue list'}")
    # An issue or its fields not an object is an answer of another shape, not "not filed" (sd:6061).
    if any(not isinstance(issue, dict) or not isinstance(issue.get("fields") or {}, dict)
           for issue in payload["issues"]):
        raise Unknown("the check failed: Jira listed an issue that is not an object")
    line = TOKEN_LINE["jira"].format(token=token)
    for issue in payload["issues"]:
        key = str(issue.get("key", ""))
        # The description is an Atlassian document; the token line is one text node in it.
        description = json.dumps((issue.get("fields") or {}).get("description"))
        if line in description and re.fullmatch(re.escape(target["project"]) + r"-[1-9][0-9]*", key):
            return f"{config['base']}/browse/{key}", f"jira:{key}"
    return None
