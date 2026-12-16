"""HOA (sd:2116): the water system's map, Mission export trends, open followups and alarm events, from the checkout
the repo table holds as `hoa`. The page has no classic screen to keep: v1 had no HOA view. Acknowledge posts
/api/hoa/alarm (sd:4967), the view state Designs' Hide writes; Acknowledge all posts /api/hoa/alarms (sd:5621), the same
write for many keys. Run sweep posts /api/hoa/sweep (sd:5095), which starts the
checkout's tools/sweep.py in the background; GET /api/hoa/sweep/status reads its last run. Download posts
/api/hoa/download (sd:5626), which opens the source's portal in a Claude Chrome session, waits for the operator's login,
then runs the checkout's download; /api/hoa's `downloads` part reads each source's last run. While a job, the sweep
or a download runs, the page polls GET /api/hoa/status (sd:10610), not the whole document. An asset's attachments
(sd:6690) are its Drive folder's listing, GET /api/hoa/attachments; its pictures come through
/api/hoa/attachments/picture; Upload and Reference post /api/hoa/attach (`hoa_attach`). The
Votes view's Add and Edit post /api/hoa/vote (`places.write_vote`, pack sd:8058). The Phone line view (sd:9763) reads
/api/hoa/phone and /api/hoa/phone/calls; Edit posts /api/hoa/phone/roster, and Redeploy posts /api/hoa/phone/plan, then
/api/hoa/phone/redeploy on the operator's confirm (`hoa_phone`)."""

from __future__ import annotations

from ...command_journal import UNKNOWN, Command, Settle, _key, _moment, _tail
from ...hoa_attach import SUFFIXES, UPLOAD_BYTES
from . import Api, Page, Setting, Upload, place_views


def _read(read):
    from ... import hoa_screen

    return hoa_screen.document(read.connection, now=read.now, jobs=read.jobs)


def _status(read):
    from ... import hoa_screen

    return hoa_screen.status(read.connection, now=read.now, jobs=read.jobs)


def _sweep(read):
    from ... import hoa_screen, sweep

    return sweep.status(hoa_screen.checkout(read.connection)[1])


def _run_sweep(payload, principal):
    from ... import sweep

    return sweep.request(dict(payload))


def _download(payload, principal):
    from ... import hoa_download

    return hoa_download.request(dict(payload))


def _attachments(read):
    from ... import hoa_attach

    return hoa_attach.listing(read.connection, read.parameters)


def _picture(read):
    from ... import hoa_attach

    return hoa_attach.picture(read.connection, read.parameters)


def _attach(payload, principal):
    from ... import hoa_attach

    return hoa_attach.request(dict(payload))


def _vote(payload, principal):
    from ... import places

    return places.write_vote(payload)


def _phone(read):
    from ... import hoa_phone

    return hoa_phone.document(read.connection)


def _calls(read):
    from ... import hoa_phone

    return hoa_phone.calls(read)


def _roster(payload, principal):
    from ... import hoa_phone

    return hoa_phone.write_roster(dict(payload))


def _plan(payload, principal):
    from ... import hoa_phone

    return hoa_phone.plan(dict(payload))


def _redeploy(payload, principal):
    from ... import hoa_phone

    return hoa_phone.redeploy(dict(payload))


def _ack(payload, principal):
    from ... import hoa_screen

    return hoa_screen.acknowledge(payload)


def _ack_many(payload, principal):
    from ... import hoa_screen

    return hoa_screen.acknowledge_many(payload)


def _download_end(handle):
    """A portal download (sd:5626): its record's end once its lock is free; a record of another start is unknown."""
    from ... import hoa_download

    out = hoa_download.status(handle["source"])
    if out["error"]:
        raise OSError(out["error"])
    if out["running"]:
        return None
    if _moment(out["started"]) != _moment(handle["started"]):
        return UNKNOWN, f"the {handle['source']} download's last record is not the run started at {handle['started']}\n" + _tail(out["log"])
    reason = f": {out['reason']}" if out["reason"] else ""
    code = {"done": 0, "unavailable": 3}.get(out["state"], 1)
    return code, f"{handle['source']} download {out['state']}{reason}\n" + _tail(out["log"])


DOWNLOAD = Settle(lambda answer, record: {"started": answer["started"], "source": record.get("target")}
                  if isinstance(answer.get("started"), str) and record.get("target") else None, _download_end)


def _thresholds(text):
    from ... import hoa_screen

    return hoa_screen.parse_thresholds(text)


PAGE = Page(
    section="HOA",
    routes=("/hoa",),
    html="hoa.html",
    item="sd:2116",
    # HOA's Tasks view is /api/hoa's items (hoa.js draws it), so it has no read of its own.
    api=(Api("/api/hoa", _read), Api("/api/hoa/status", _status), Api("/api/hoa/alarm", write=_ack), Api("/api/hoa/alarms", write=_ack_many),
         Api("/api/hoa/sweep", write=_run_sweep),
         Api("/api/hoa/sweep/status", _sweep), Api("/api/hoa/download", write=_download),
         Api("/api/hoa/attachments", _attachments, query=True), Api("/api/hoa/attachments/picture", _picture, query=True),
         Api("/api/hoa/attach", write=_attach), Api("/api/hoa/vote", write=_vote),
         Api("/api/hoa/phone", _phone), Api("/api/hoa/phone/calls", _calls), Api("/api/hoa/phone/roster", write=_roster),
         Api("/api/hoa/phone/plan", write=_plan), Api("/api/hoa/phone/redeploy", write=_redeploy),
         *place_views("hoa", ("briefs", "reports", "votes"))),
    count="/api/hoa",
    commands=(Command(r"/api/hoa/sweep", "Run sweep", lambda match, payload: "hoa", run="sweep"),
              Command(r"/api/hoa/download", "Download", _key("source"), run=DOWNLOAD),
              Command(r"/api/hoa/phone/plan", "Plan phone line redeploy"),
              Command(r"/api/hoa/phone/redeploy", "Redeploy phone line"),
              Command(r"/api/hoa/attach", "Attach", _key("asset", "name"))),
    uploads=(Upload("/api/hoa/attach/file", SUFFIXES, UPLOAD_BYTES),),
    settings=(Setting("dashboard.hoa_thresholds", "The problem lines on HOA's trend charts. One "
                      "<series>|below|<number> or <series>|above|<number> line each; series is tank, runtime "
                      "or aquifer.", lines=True, problems=_thresholds),),
)
