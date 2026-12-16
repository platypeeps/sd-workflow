"""Home (sd:2117): the design's Home Assistant tiles, from the setting row or the config folder (sd:3987), with live
state (sd:3427). Edit tiles posts /api/home/tiles; a tile's Act section posts /api/home/service (sd:4966).
The Map view (pack sd:8053) reads /api/home/map and its aerial; its Add, move, edit and care post /api/home/asset,
/api/home/asset/delete and /api/home/care. The Koi view (pack sd:8054) reads /api/home/koi, its fish and pond the
same assets; /api/home/koi/water logs Home Assistant's water changes on the pond
and /api/home/koi/test a water test. An asset's Drive folder (pack sd:8112, hoa_attach.HOME) lists at
/api/home/attachments, its pictures at /api/home/attachments/picture; Upload and Reference post /api/home/attach."""

from __future__ import annotations

from ...command_journal import Command, _key
from ...hoa_attach import HOME_SETTINGS, SUFFIXES, UPLOAD_BYTES
from . import Api, Page, Setting, Upload, place_views


def _read(read):
    from ... import home_screen

    return home_screen.document(read.connection, now=read.now)


def _save(payload, principal):
    from ... import home_screen

    return home_screen.save(payload)


def _service(payload, principal):
    from ... import home_screen

    return home_screen.service(payload, principal)


def _map(read):
    from ... import home_map

    return home_map.document(read.connection, now=read.now)


def _aerial(read):
    from ... import home_map

    return home_map.aerial_route(read.connection)


def _asset(payload, principal):
    from ... import home_map

    return home_map.save(payload)


def _asset_delete(payload, principal):
    from ... import home_map

    return home_map.delete(payload)


def _care(payload, principal):
    from ... import home_map

    return home_map.care(payload, principal)


def _attachments(read):
    from ... import hoa_attach

    return hoa_attach.listing(read.connection, read.parameters, hoa_attach.HOME)


def _picture(read):
    from ... import hoa_attach

    return hoa_attach.picture(read.connection, read.parameters, hoa_attach.HOME)


def _attach(payload, principal):
    from ... import hoa_attach

    return hoa_attach.request(dict(payload), hoa_attach.HOME)


def _koi(read):
    from ... import home_koi

    return home_koi.document(read.connection, now=read.now)


def _koi_water(payload, principal):
    from sd_db.writes import now

    from ... import home_koi

    return home_koi.log_water(payload, now=now())


def _koi_test(payload, principal):
    from sd_db.writes import now

    from ... import home_koi

    return home_koi.log_test(payload, now=now())


def _address(text):
    from ... import home_map

    return home_map.parse(text)[1]


def _extent(text):
    from ... import home_map

    return home_map.parse_extent(text)[1]


def _water(text):
    from ... import home_koi

    return home_koi.parse(text)[1]


PAGE = Page(
    section="Home",
    routes=("/home",),
    html="home.html",
    item="sd:2117",
    api=(Api("/api/home", _read), Api("/api/home/tiles", write=_save), Api("/api/home/service", write=_service),
         # The property map (pack sd:8053, home_map).
         Api("/api/home/map", _map), Api("/api/home/map/aerial", _aerial), Api("/api/home/asset", write=_asset),
         Api("/api/home/asset/delete", write=_asset_delete), Api("/api/home/care", write=_care),
         # An asset's Drive folder (pack sd:8112, hoa_attach.HOME).
         Api("/api/home/attachments", _attachments, query=True),
         Api("/api/home/attachments/picture", _picture, query=True), Api("/api/home/attach", write=_attach),
         # The koi pond (pack sd:8054, home_koi).
         Api("/api/home/koi", _koi), Api("/api/home/koi/water", write=_koi_water),
         Api("/api/home/koi/test", write=_koi_test),
         *place_views("home")),
    commands=(Command(r"/api/home/attach", "Attach", _key("asset", "name")),),
    uploads=(Upload("/api/home/attach/file", SUFFIXES, UPLOAD_BYTES),),
    settings=(Setting("dashboard.home_map", "The street address Home's Map centres on: one line. The county's address "
                      "locator places it; dashboard.home_map_extent sets the area around it.", lines=True, problems=_address),
              Setting("dashboard.koi_water", "The Home Assistant scripts that change the koi pond's water: one "
                      "<entity_id>|<percent> line each, the percent of the pond one run replaces.", lines=True, problems=_water),
              # The Map view's Area control writes the same row (sd:8110).
              Setting("dashboard.home_map_extent", "The area Home's Map covers around the address (pack sd:8110): "
                      "west,east,south,north in feet, each 50 to 2000. Unset is 200,800,200,200. The Map view's Area "
                      "control edits it too.", problems=_extent),
              *(Setting(key, text, pattern) for key, (text, pattern) in HOME_SETTINGS.items())),
)
