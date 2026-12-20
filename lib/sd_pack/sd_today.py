"""`sd today`'s parser, and `sd today snooze` (sd:14782): Today's snooze from a terminal, where `POST /api/snooze`
wants a browser session."""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import re
import sys
from typing import Any

import sd_handoff_rows
import sd_work

#: `sd today snooze --until`'s duration from now; a time or `forever` goes to `writes.snooze` as given.
SNOOZE_FOR = re.compile(r"([1-9][0-9]{0,5})([mhdw])")


def snooze_row(args: argparse.Namespace) -> int:
    """`sd today snooze ROW` (sd:14782): Today's snooze without a browser session; hub only.

    `POST /api/snooze` wants the row's `seen`, which the page reads; this reads Today the way the page does
    (`now_screen.document`) and takes the `seen` of the row with that exact id, so the snooze binds to what Today
    shows. `--clear` shows a snoozed row again, and refuses one that is not snoozed: a typo would clear nothing.
    """
    import importlib

    sd_db, _ = sd_work._library()
    from sd_db.database import refuse_hub_only
    from sd_db.remote import HubOnly

    dashboard = str(pathlib.Path(__file__).resolve().parents[2] / "dashboard")
    sys.path.insert(0, dashboard)
    try:
        # By name, as `sd_operations` loads the dashboard: it is not on bin/'s lint path.
        snooze = importlib.import_module("sd_dashboard.snooze")
        until = None if args.clear else args.until
        duration = SNOOZE_FOR.fullmatch(until or "")
        if duration:
            unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[duration[2]]
            until = (datetime.datetime.now(datetime.UTC)
                     + datetime.timedelta(**{unit: int(duration[1])})).isoformat(timespec="seconds")
        reader = sd_handoff_rows.connect(sd_db, write=False)
        try:
            refuse_hub_only(reader, "sd today snooze")
            now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            seen = None
            if args.clear:
                if snooze.key("today", args.row) not in sd_db.writes.snoozed(reader, now=now):
                    raise sd_work.WorkRefusal(f"{args.row} is not snoozed on Today")
            else:
                today = importlib.import_module("sd_dashboard.now_screen").document(reader, now=now)
                seen = snooze.seen_in(today, args.row)
        finally:
            reader.close()
        write = snooze.request({"page": "today", "row": args.row, "until": until, "seen": seen})
        writer = sd_handoff_rows.connect(sd_db, write=True)
        try:
            result = write(writer)
        finally:
            writer.close()
    except (HubOnly, ValueError, sd_db.SdDbError) as error:
        raise sd_work.WorkRefusal(str(error)) from error
    finally:
        sys.path.remove(dashboard)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"{result['key']} shows again" if result["until"] is None
              else f"{result['key']} snoozed until {result['until']}")
    return 0


def register_today(groups: Any, read: Any) -> None:
    """`sd today`, the read `read` (`sd_work.run_today`), and its one verb, `snooze`."""
    today = groups.add_parser(
        "today", help="attention, decisions, actions, due and active work")
    sd_work._output(today, "today")
    scope = today.add_mutually_exclusive_group()
    scope.add_argument("--only", action="append", metavar="NAME",
                       help="keep only this repository's rows, by short name (system), or fleet for items in "
                            "none; repeat for more; every section and count follows")
    scope.add_argument("--here", action="store_true",
                       help="keep only this checkout's registered repository and its companions "
                            "(sd.status_companions, or a research repo's watchlist), with their open issues")
    today.add_argument("--all", action="store_true",
                       help="print every row of every section, not five and `… N more` (text view only)")
    today.set_defaults(handler=read)
    snoozer = today.add_subparsers(dest="today_verb").add_parser(
        "snooze", help="hide a Today row until a time, as the page's Snooze does, or --clear to show it again; "
                       "hub only")
    snoozer.add_argument("row", help="the row's exact id: item:<id>, flaky:<repo>:<head>, job:<name>:<n> ...; a miss "
                                     "names the rows of its kind")
    when = snoozer.add_mutually_exclusive_group(required=True)
    when.add_argument("--until", metavar="WHEN",
                      help="a duration from now (90m, 6h, 2d, 1w), an ISO time with its zone, or forever; "
                           "at most 31 days")
    when.add_argument("--clear", action="store_true", help="show the snoozed row again")
    snoozer.add_argument("--json", action="store_true", help='machine-readable: {"key", "until"}')
    snoozer.set_defaults(handler=snooze_row)
