"""Offline tests for the alert map pictures on NWS link cards."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from fastdissem.plugins import PUBLISHERS, Context, load_plugins
from fastdissem.sources import nws_map
from fastdissem.sources.nws import NWSSource, headline_title
from fastdissem.storage import Storage

load_plugins()
pytestmark = pytest.mark.skipif(not nws_map.HAVE_PIL, reason="Pillow not installed")
NOW = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)


def square(lon, lat, size=0.3):
    return {"type": "Polygon", "coordinates": [[[lon, lat], [lon + size, lat], [lon + size, lat + size],
                                                [lon, lat + size], [lon, lat]]]}


ZONES = {"INZ056": square(-85.9, 39.4), "INZ055": square(-86.2, 39.4), "INZ048": square(-85.9, 39.7)}
COUNTIES = {"INC145": square(-85.9, 39.4), "INC081": square(-86.2, 39.4), "INC059": square(-85.9, 39.7),
            "INC031": square(-85.6, 39.4)}


class Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code, self.ok = body, status, status < 400

    def json(self):
        return self.body

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(self.status_code)


class FakeHTTP:
    headers = {}

    def __init__(self):
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        if url.endswith("/zones"):
            return Resp({"features": [{"properties": {"id": k}} for k in COUNTIES]})
        code = url.rstrip("/").rsplit("/", 1)[-1]
        geom = ZONES.get(code) or COUNTIES.get(code)
        return Resp({"geometry": geom}) if geom else Resp({}, 404)


def statement():
    zones = list(ZONES)
    return {"type": "Feature", "geometry": None, "properties": {
        "id": "urn:oid:test-sps", "status": "Actual", "messageType": "Alert",
        "event": "Special Weather Statement", "severity": "Moderate",
        "areaDesc": "Shelby; Johnson; Hancock", "geocode": {"UGC": zones},
        "affectedZones": [f"https://api.weather.gov/zones/forecast/{z}" for z in zones],
        "sent": "2026-12-23T16:04:00-05:00", "onset": "2026-12-23T16:04:00-05:00",
        "expires": "2026-12-24T22:00:00-05:00", "senderName": "NWS Indianapolis IN",
        "parameters": {"NWSheadline": ["THREAT FOR SNOW SQUALLS THURSDAY"]}}}


def source(tmp_path, **settings):
    s = NWSSource.defaults()
    s.update({"enabled": True, "areas": [{"code": "INC145", "label": "", "enabled": True}],
              "zone_info": {"INC145": {"name": "Shelby", "state": "IN", "zone": "INZ056", "county": "INC145",
                                       "lat": 39.55, "lon": -85.75}}}, **settings)
    src = NWSSource(s, Context(timezone="America/Indiana/Indianapolis", storage=Storage(tmp_path / "db.sqlite")))
    src.http = FakeHTTP()
    return src


def test_headline_title():
    assert headline_title("...THREAT FOR SNOW SQUALLS THURSDAY...") == "Threat for Snow Squalls Thursday"
    assert headline_title("WIND ADVISORY UNTIL 7 PM EST") == "Wind Advisory until 7 PM EST"
    assert headline_title("Already mixed case") == "Already mixed case"


def test_map_attached_to_new_alert_and_cached(tmp_path):
    src = source(tmp_path)
    feat = statement()
    item = src.make_item(feat["properties"], NOW)
    src.attach_map(feat, item)
    assert item.card.thumb_url.startswith("file://")
    assert item.compact is None or item.compact.card.thumb_url == item.card.thumb_url
    path = nws_map.map_path(tmp_path, item.key)
    data = path.read_bytes()
    assert data[:2] == b"\xff\xd8" and len(data) < 976_000      # a JPEG under Bluesky's limit
    from PIL import Image
    assert Image.open(path).size == (1200, 630)
    calls = src.http.calls
    src.attach_map(feat, src.make_item(feat["properties"], NOW))  # same alert again: nothing downloaded
    assert src.http.calls == calls
    assert (tmp_path / "nws_zones").is_dir()                     # outlines cached on disk


def test_no_map_for_seen_alerts_or_when_off(tmp_path):
    src = source(tmp_path, map_card=False)
    feat = statement()
    item = src.make_item(feat["properties"], NOW)
    src.attach_map(feat, item)
    assert item.card.thumb_url is None
    src2 = source(tmp_path)
    item2 = src2.make_item(feat["properties"], NOW)
    src2.ctx.storage.add_item(item2, "sent")
    src2.attach_map(feat, item2)
    assert item2.card.thumb_url is None and src2.http.calls == 0


def test_storm_polygon_render():
    data = nws_map.render(event="Severe Thunderstorm Warning", title="Severe Thunderstorm Warning",
                          when="Until 9:15 PM EST", sender="NWS Indianapolis IN",
                          affected=[("INC145", COUNTIES["INC145"])], polygon=square(-85.8, 39.45, 0.1),
                          backdrop=list(COUNTIES.values()), mine={"INC145"}, place=(39.55, -85.75),
                          place_name="Shelby")
    assert data[:2] == b"\xff\xd8"


def test_bluesky_uploads_local_picture(tmp_path):
    pic = tmp_path / "map.jpg"
    pic.write_bytes(b"\xff\xd8 fake jpeg")
    pub = PUBLISHERS["bluesky"](PUBLISHERS["bluesky"].defaults(), Context())
    sent = {}

    def fake_call(method, nsid, **kw):
        sent.update(kw)
        return {"blob": {"ref": "x"}}

    pub.call = fake_call
    assert pub.upload_thumb(pic.as_uri()) == {"ref": "x"}
    assert sent["data"] == b"\xff\xd8 fake jpeg" and sent["headers"]["Content-Type"] == "image/jpeg"
