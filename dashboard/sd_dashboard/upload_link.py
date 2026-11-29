"""Shared upload (sd:5405): the shared bucket's console link, the current upload link and Regenerate, on Management.

local-shared-upload (sd:5346) owns the bucket and the signer; this module loads its `shared_upload.py` by path
(`_tool`) and signs nothing itself.

- **Config.** `<config>/shared-upload/.env`, read with `system_tools_config` as `st_source_env` reads it: an exported
  value wins, an empty one too; a `change-me` value is unset, as Home reads ha-mcp's. With the bucket, region or
  profile unset the section says "not set up" and names the file; a file that does not read is the source's reason.
- **The link.** One presigned POST under `PREFIX`, for `LIFETIME` (168 h, the Signature Version 4 limit), each file up
  to `SHARED_UPLOAD_MAX_MB` (500). It is the workflow database setting row `KEY`: Regenerate writes a new row and the
  latest is the current link. A link already handed out keeps working until its expiry; nothing here revokes one.
- **Its keys.** Each link is signed for a random folder of its own ahead of `PREFIX`, `<16 hex>/inbox/`
  (`FOLDER`), so no link's form takes a key another link wrote: S3 takes a key only when it starts with the
  policy's prefix, and a link signed for all of `PREFIX` before the folders never reaches one (lane review at
  a9f4b4338; the tool's own links do the same, sd:11052). The curl line draws a second random folder for each upload (`_curl`), so a rerun
  never replaces an earlier upload of the same file name. S3 has no write-once POST: a holder who edits the
  command's key can still replace a file uploaded with that same link, and the help says so.
- **Its subject.** The row names the bucket, region and prefix it was signed for; a row signed for another one, or
  for a prefix that is not one link's folder (all of `PREFIX`, or a folder under it), is not the current link (`other`), and a row that does not read is unknown (`unread`), never "none signed".
- **The secret.** A link grants uploads. It goes into the setting row and the page's document only: no error, toast or
  log line holds it, and `regenerate` answers the expiry, not the link.
"""

from __future__ import annotations

import datetime
import functools
import importlib.util
import json
import re
import secrets
import sqlite3
from urllib.parse import quote

from . import fix_session

__all__ = ["KEY", "LIFETIME", "PREFIX", "document", "regenerate"]

KEY = "dashboard.shared_upload_link"
PREFIX = "inbox/"
LIFETIME = "168h"
TOOL = "shared-upload"
NEEDED = ("SHARED_UPLOAD_BUCKET", "SHARED_UPLOAD_REGION", "SHARED_UPLOAD_PROFILE")


@functools.cache
def _tool():
    """`local-shared-upload/shared_upload.py`, loaded by path as the satellites' module is (`management_screen`)."""
    spec = importlib.util.spec_from_file_location("sd_dashboard_shared_upload",
                                                  fix_session.CHECKOUT / "local-shared-upload" / "shared_upload.py")
    if spec is None or spec.loader is None:
        raise ValueError("local-shared-upload/shared_upload.py could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _config():
    from sd_db import config as system_tools_config
    return system_tools_config


def settings(environ=None) -> dict:
    """The tool's values and the file they come from; `missing` names the needed ones unset.

    Raises `OSError` or `UnicodeDecodeError` for a file that does not read: unknown, not "not set up".
    """
    stc = _config()
    saved = stc.read_env(TOOL, environ)
    value = {name: stc.setting(name, saved, environ) or "" for name in NEEDED + ("SHARED_UPLOAD_MAX_MB",)}
    value = {name: "" if "change-me" in found else found for name, found in value.items()}
    missing = [name for name in NEEDED if not value[name]]
    path = stc.config_dir(TOOL, environ) / ".env"
    remedy = (f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set. Export "
              f"{'it' if len(missing) == 1 else 'them'}, or copy local-shared-upload/.env.example to {path} and fill it in."
              if missing else "")
    return {"config": str(path), "missing": missing, "remedy": remedy,
            "bucket": value["SHARED_UPLOAD_BUCKET"], "region": value["SHARED_UPLOAD_REGION"],
            "profile": value["SHARED_UPLOAD_PROFILE"], "max_mb": value["SHARED_UPLOAD_MAX_MB"] or "500"}


def console(bucket: str, region: str) -> str:
    """The bucket's page in the S3 console."""
    return f"https://s3.console.aws.amazon.com/s3/buckets/{quote(bucket, safe='')}?region={quote(region, safe='')}&tab=objects"


#: Shown after a link's folder: the folder each upload's curl line draws, so no upload replaces another.
UPLOAD_ID = "<upload id>/<file name>"
#: One link's folder: the only prefix a stored row is offered with. It goes into the curl line's double quotes.
FOLDER = re.compile(r"[0-9a-f]{16}/" + re.escape(PREFIX))


def _curl(tool, url: str, fields: dict, prefix: str) -> str:
    """The tool's curl line with a key of its own per upload: `<prefix><16 random hex>/${filename}`, drawn by the
    uploader's shell each run, as the policy's `starts-with $key <prefix>` allows (review of build/sd-2328). The
    stored `key` field, `<prefix>${filename}`, sent one key per file name, so a second upload replaced the first.
    `prefix` is one link's folder (`FOLDER`), which holds no character the double quotes read."""
    if not FOLDER.fullmatch(prefix):
        raise ValueError("the link's prefix is not one link's folder")
    line = tool.curl_line(url, {name: value for name, value in fields.items() if name != "key"})
    key = (f'--form-string "key={prefix}$(od -An -N8 -tx1 /dev/urandom | tr -d \' \\n\')/\\${{filename}}"')
    # sd:11083: the path is read from the line's input, never pasted into it, so no shell parses it; curl gets it
    # in its own double quotes (`ASK`).
    place = " -F file=@/path/to/file "
    if line.count(place) != 1:
        raise ValueError("the tool's curl line has no one /path/to/file")
    line = line.replace(place, ' -F "file=@\\"$g\\"" ', 1)
    return f"({ASK}{line.replace('curl', f'curl {key}', 1)})"


#: The start of the curl line (sd:11083). A path pasted into a command is shell source: bare, a space split it;
#: inside quotes of ours a dragged path kept its escapes; through `set --` a raw `(` was a syntax error. So the line
#: asks for the path and reads it (`read -r`): `f` is the path as typed when that file exists, whatever characters
#: it holds. Only otherwise is it read as a form a terminal or a shell writes: dragged in (backslash-escaped, the
#: terminal's one added space dropped, a leading unquoted `~/` read as $HOME as a shell reads it), in single quotes
#: (`'\''` an apostrophe) or in double quotes. A path that is
#: then no file ends the line before curl. `g` is `f` for curl's `-F "file=@\"...\""`, which reads `;` and `,` in a
#: bare path as its own syntax. All of it in a subshell: `exit` and the variables stay out of the uploader's shell.
ASK = (r"""printf 'File to upload: ' >&2; IFS= read -r f; [ -f "$f" ] || { """
       r"""case $f in *'\ ') ;; *' ') f=${f% };; esac; """
       r"""case $f in \'*\') f=$(printf '%s\n' "$f" | sed "s/^'//; s/'\$//; s/'\\\\''/'/g");; """
       r"""\"*\") f=$(printf '%s\n' "$f" | sed 's/^"//; s/"$//; s/\\\(["$`\\]\)/\1/g');; """
       r"""'~'/*) f=$HOME/$(printf '%s\n' "${f#??}" | sed 's/\\\(.\)/\1/g');; """
       r"""*) f=$(printf '%s\n' "$f" | sed 's/\\\(.\)/\1/g');; esac; }; """
       r"""[ -f "$f" ] || { printf '%s: no such file; nothing uploaded\n' "$f" >&2; exit 1; }; """
       r"""g=$(printf '%s\n' "$f" | sed 's/[\\"]/\\&/g'); """)


def _moment(text) -> datetime.datetime:
    moment = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("a time without a zone")
    return moment


def _stops(expiry: str, temporary) -> tuple[str | None, str]:
    """`(when, problem)`: the moment a link stops, the earlier of its own `expiry` and its temporary keys' expiry
    (review of build/sd-2328). Temporary keys whose expiry is unknown or does not read give no moment: unknown,
    so the link is not offered as current."""
    if temporary is None:
        return expiry, ""
    try:
        return min((expiry, str(temporary)), key=_moment), ""
    except (ValueError, TypeError):
        return None, f"it was signed with temporary keys whose expiry is {temporary!r}; Regenerate signs a new one"


def _stored(connection) -> tuple[dict | None, str]:
    """`(body, problem)`: the latest row's body, None when none was ever signed; a problem means the row is unknown."""
    from sd_db import writes
    from sd_db.errors import SdDbError

    try:
        held = writes.read_settings(connection, [KEY])
    except (SdDbError, sqlite3.Error) as error:
        return None, f"the {KEY} row was not read: {error.__class__.__name__}"
    if held.get(KEY) is None:
        return None, ""
    try:
        body = json.loads(held[KEY])
        if not (isinstance(body, dict) and all(isinstance(body.get(name), str) for name in
                                                ("bucket", "region", "prefix", "url", "expiry", "signed"))
                and isinstance(body.get("fields"), dict)
                and all(isinstance(k, str) and isinstance(v, str) for k, v in body["fields"].items())):
            raise ValueError
        _moment(body["expiry"])
    except (ValueError, TypeError):
        return None, f"the {KEY} row does not read; Regenerate replaces it"
    return body, ""


def document(connection, *, now: str, environ=None) -> dict:
    """The section's reading: the config file, the console link and the current link with its state.

    `link_state` is `current`, `expired`, `none` (never signed), `other` (signed for another bucket, region or
    prefix) or `unread` (with `link_reason`). `link` is set for `current` and `expired`, with its ready curl line.
    """
    found = settings(environ)
    out = {"config": found["config"], "set_up": not found["missing"], "remedy": found["remedy"], "prefix": PREFIX,
           "lifetime": LIFETIME, "link": None, "link_state": "none", "link_reason": ""}
    if found["missing"]:
        return out
    tool = _tool()
    bucket, region = found["bucket"], found["region"]
    out.update(bucket=bucket, region=region, console=console(bucket, region),
               public=tool.public_url(bucket, region, "") + "<link id>/" + PREFIX + UPLOAD_ID)
    body, problem = _stored(connection)
    if problem:
        out.update(link_state="unread", link_reason=problem)
    elif body is None:
        pass
    elif (body["bucket"], body["region"]) != (bucket, region):
        out.update(link_state="other", link_reason=f"the stored link was signed for {body['bucket']} in {body['region']} "
                   f"under {PREFIX}, not this bucket; Regenerate signs one for it")
    elif not FOLDER.fullmatch(body["prefix"]):
        out.update(link_state="other", link_reason=f"the stored link was not signed for a folder of its own ahead "
                   f"of {PREFIX}, so it is not shown; Regenerate signs one that is")
    else:
        stops, unknown = _stops(body["expiry"], body.get("temporary"))
        expired = stops is None or _moment(stops) <= _moment(now)
        out.update(link_state="expired" if expired else "current", link_reason=unknown)
        out["link"] = {"url": body["url"], "fields": body["fields"], "expiry": stops or body["expiry"], "signed": body["signed"],
                       "temporary": body.get("temporary"), "curl": _curl(tool, body["url"], body["fields"], body["prefix"]),
                       "public": tool.public_url(body["bucket"], body["region"], body["prefix"]) + UPLOAD_ID}
    return out


def regenerate(connection, *, environ=None, now: datetime.datetime | None = None, credentials=None):
    """Sign a new link with the tool's signer and store it as the `KEY` row; `(status, answer)`.

    A config that is not set up or a bad size cap is a `ValueError` (400). Keys the profile cannot give are a 502
    naming why, and nothing is written; so are temporary keys whose expiry is unknown or not after `now`, which
    sign a link `document` never offers (sd:11054). The answer holds the expiry, never the link. `credentials` is the seam a test
    fills; the tool's `credentials` runs `aws configure export-credentials` (30 s).
    """
    found = settings(environ)
    if found["missing"]:
        raise ValueError(f"Shared upload is not set up: {found['remedy']}")
    tool = _tool()
    try:
        max_bytes = tool.megabytes(found["max_mb"]) * 1024 * 1024
    except ValueError as error:
        raise ValueError(f"SHARED_UPLOAD_MAX_MB in {found['config']}: {error}") from None
    try:
        keys = (credentials or tool.credentials)(found["profile"])
    except RuntimeError as error:
        return 502, {"error": f"No link was signed: {error}"}
    moment = now or datetime.datetime.now(datetime.timezone.utc)
    # This link's own, ahead of PREFIX: its policy takes no key outside it, and no older link's reaches it.
    folder = secrets.token_hex(8) + "/" + PREFIX
    url, fields, expiry = tool.presigned_post(found["bucket"], found["region"], folder, keys, tool.seconds(LIFETIME),
                                              max_bytes, moment)
    temporary = (keys.get("Expiration") or "unknown") if keys.get("SessionToken") else None
    stops, unknown = _stops(expiry, temporary)
    if stops is None or _moment(stops) <= moment:
        # sd:11054: `document` would not offer this link as current; keep the row it would replace.
        why = unknown or f"its temporary keys expired at {temporary}"
        return 502, {"error": f"No link was signed: {why.replace('; Regenerate signs a new one', '')}. "
                              "Renew the profile's keys, then Regenerate."}
    body = {"bucket": found["bucket"], "region": found["region"], "prefix": folder, "url": url, "fields": fields,
            "expiry": expiry, "signed": moment.isoformat(timespec="seconds"), "temporary": temporary}
    from sd_db import writes

    # Unsorted: the fields keep the order the form sends them in, `key` first, as the tool prints them.
    writes.set_setting(connection, KEY, json.dumps(body))
    return 200, {"prefix": PREFIX, "expiry": stops, "temporary": temporary}
