"""Map pictures for NWS alert link cards.

Draws a 1200x630 image (the size link cards use): the counties of the states
involved as a dark backdrop, the alert's area shaded in the alert's colour,
your own county outlined in white with a dot, and the alert name and time in a
band along the bottom.

County and zone outlines come from api.weather.gov and are cached on disk in
``<data dir>/nws_zones/`` (they almost never change), so each outline is
downloaded once. Map pictures go to ``<data dir>/nws_maps/`` and are deleted
after a week.

Pillow is optional: without it, cards are posted without a picture.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger(__name__)

BASE = "https://api.weather.gov"
WIDTH, HEIGHT = 1200, 630
SCALE = 2                      # draw at 2x and shrink, for smooth edges
BAND = 150                     # height of the text band at the bottom
ZONE_MAX_AGE = 180 * 86400     # re-download an outline after ~6 months
LIST_MAX_AGE = 30 * 86400
MAP_MAX_AGE = 7 * 86400

FONT_FILE = Path(__file__).resolve().parent.parent / "assets" / "fonts" / "BarlowSemiCondensed-Bold.ttf"

# alert colours, as on the signage pages
COLORS = {
    "warning": (227, 18, 47), "watch": (255, 159, 26), "advisory": (245, 196, 0),
    "statement": (53, 132, 234), "emergency": (209, 0, 138),
}
DARK_TEXT = {"watch", "advisory"}

try:
    from PIL import Image, ImageDraw, ImageFont
    HAVE_PIL = True
except Exception:  # pragma: no cover - depends on the install
    HAVE_PIL = False


def level_of(event: str) -> str:
    e = (event or "").lower()
    for word in ("emergency", "warning", "watch", "advisory"):
        if word in e:
            return word
    return "statement"


# ------------------------------------------------------------- geometry
def rings(geometry: dict | None) -> list[list[tuple[float, float]]]:
    """Outer rings of a GeoJSON (Multi)Polygon / GeometryCollection, as (lon, lat) lists."""
    if not geometry:
        return []
    t = geometry.get("type")
    if t == "GeometryCollection":
        return [r for g in geometry.get("geometries") or [] for r in rings(g)]
    coords = geometry.get("coordinates") or []
    if t == "Polygon":
        coords = [coords]
    elif t != "MultiPolygon":
        return []
    return [[(float(x), float(y)) for x, y, *_ in poly[0]] for poly in coords if poly and poly[0]]


def bbox(rs: list[list[tuple[float, float]]]):
    xs = [x for r in rs for x, _ in r]
    ys = [y for r in rs for _, y in r]
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


class Projection:
    """Simple equirectangular projection fitted to a box on the image."""

    def __init__(self, box, width, height, pad=0.1):
        minx, miny, maxx, maxy = box
        midlat = math.radians((miny + maxy) / 2)
        self.k = math.cos(midlat) or 1.0
        w, h = (maxx - minx) * self.k, (maxy - miny)
        w, h = max(w, 0.05), max(h, 0.05)
        w, h = w * (1 + 2 * pad), h * (1 + 2 * pad)
        self.s = min(width / w, height / h)
        cx, cy = (minx + maxx) / 2 * self.k, (miny + maxy) / 2
        self.ox, self.oy = width / 2 - cx * self.s, height / 2 + cy * self.s

    def __call__(self, lon, lat):
        return (lon * self.k * self.s + self.ox, self.oy - lat * self.s)


# ------------------------------------------------------------- rendering
def _font(size: int):
    try:
        return ImageFont.truetype(str(FONT_FILE), size)
    except Exception:
        try:
            return ImageFont.load_default(size)
        except TypeError:  # very old Pillow
            return ImageFont.load_default()


def _fit_font(draw, text, max_width, size, min_size):
    while size > min_size:
        f = _font(size)
        if draw.textlength(text, font=f) <= max_width:
            return f
        size -= 4
    return _font(min_size)


def render(*, event: str, title: str, when: str, sender: str,
           affected: list[tuple[str, dict]], polygon: dict | None = None,
           backdrop: list[dict] | None = None, mine: set[str] | None = None,
           place: tuple[float, float] | None = None, place_name: str = "") -> bytes:
    """Draw the card and return JPEG bytes.

    affected  -- (zone code, geometry) for each zone or county the alert covers
    polygon   -- the alert's own polygon (storm-based warnings), if it has one
    backdrop  -- geometries of surrounding counties, drawn dark
    mine      -- your own zone/county codes, outlined in white
    place     -- (lat, lon) for the location dot
    """
    if not HAVE_PIL:
        raise RuntimeError("Pillow is not installed")
    mine = mine or set()
    lv = level_of(event)
    color = COLORS[lv]
    W, H, S = WIDTH * SCALE, HEIGHT * SCALE, SCALE

    focus = [r for _, g in affected for r in rings(g)] + rings(polygon)
    mine_rings = [r for c, g in affected if c in mine for r in rings(g)]
    if place:
        focus.append([(place[1], place[0])])
    box = bbox(focus) or bbox([r for g in backdrop or [] for r in rings(g)])
    if not box:
        raise ValueError("nothing to draw")
    # a small storm polygon gets some surroundings, so the counties around it show
    minx, miny, maxx, maxy = box
    if (maxx - minx) < 1.2 and (maxy - miny) < 0.8:
        cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
        box = (cx - 0.6, cy - 0.4, cx + 0.6, cy + 0.4)
    proj = Projection(box, W, H - BAND * S, pad=0.08)

    img = Image.new("RGB", (W, H), (10, 17, 32))
    d = ImageDraw.Draw(img, "RGBA")

    def poly(r):
        return [proj(x, y) for x, y in r]

    for g in backdrop or []:
        for r in rings(g):
            d.polygon(poly(r), fill=(28, 38, 56), outline=(58, 72, 96), width=S)
    # a storm-based warning covers only its polygon: the counties it touches are shown faintly
    fill = color + (55 if polygon else 150,)
    edge = tuple(min(255, c + 40) for c in color) + (140 if polygon else 255,)
    for code, g in affected:
        for r in rings(g):
            d.polygon(poly(r), fill=fill, outline=edge, width=S)
    for r in rings(polygon):
        d.polygon(poly(r), fill=color + (190,))
        d.line(poly(r) + [poly(r)[0]], fill=edge, width=4 * S, joint="curve")
    for r in mine_rings:
        d.line(poly(r) + [poly(r)[0]], fill=(255, 255, 255, 255), width=4 * S, joint="curve")
    if place:
        x, y = proj(place[1], place[0])
        rad = 11 * S
        d.ellipse((x - rad - 4 * S, y - rad - 4 * S, x + rad + 4 * S, y + rad + 4 * S), fill=(10, 17, 32, 255))
        d.ellipse((x - rad, y - rad, x + rad, y + rad), fill=(255, 255, 255, 255))
        if place_name:
            f = _font(30 * S)
            tx, ty = x + rad + 10 * S, y - 20 * S
            tw = d.textlength(place_name, font=f)
            d.rounded_rectangle((tx - 8 * S, ty - 4 * S, tx + tw + 8 * S, ty + 40 * S), 8 * S, fill=(255, 255, 255, 235))
            d.text((tx, ty), place_name, font=f, fill=(10, 17, 32))

    # event name tag, top left (not needed when the title already is the event name)
    tag = event.upper() if title.strip().lower() != event.strip().lower() else ""
    if tag:
        f = _font(30 * S)
        tw = d.textlength(tag, font=f)
        d.rounded_rectangle((24 * S, 22 * S, 24 * S + tw + 32 * S, 22 * S + 52 * S), 14 * S, fill=color + (255,))
        d.text((40 * S, 30 * S), tag, font=f, fill=(28, 17, 0) if lv in DARK_TEXT else (255, 255, 255))

    # text band
    top = H - BAND * S
    d.rectangle((0, top, W, H), fill=(6, 11, 22, 235))
    d.rectangle((0, top, 12 * S, H), fill=color + (255,))
    f1 = _fit_font(d, title, W - 80 * S, 60 * S, 34 * S)
    d.text((40 * S, top + 18 * S), title, font=f1, fill=(255, 255, 255))
    line2 = "  ·  ".join(x for x in (when, sender) if x)
    f2 = _fit_font(d, line2, W - 80 * S, 34 * S, 22 * S)
    d.text((40 * S, top + 92 * S), line2, font=f2, fill=(200, 212, 230))

    out = img.resize((WIDTH, HEIGHT), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=86, optimize=True)
    return buf.getvalue()


# ------------------------------------------------------------- data
class ZoneStore:
    """Outlines of NWS counties/zones, downloaded once and kept on disk."""

    def __init__(self, data_dir: Path, http):
        self.dir = Path(data_dir) / "nws_zones"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.http = http

    def _path(self, key: str) -> Path:
        return self.dir / (re.sub(r"[^A-Za-z0-9_-]", "_", key) + ".json")

    def _cached(self, key: str, max_age: float):
        p = self._path(key)
        if p.exists() and time.time() - p.stat().st_mtime < max_age:
            try:
                return json.loads(p.read_text())
            except Exception:
                return None
        return None

    def _save(self, key: str, value) -> None:
        try:
            self._path(key).write_text(json.dumps(value))
        except Exception as e:
            log.warning("Could not cache %s: %s", key, e)

    def geometry(self, url_or_code: str) -> dict | None:
        """Geometry for a zone URL (from an alert's affectedZones) or a code like INC145."""
        if url_or_code.startswith("http"):
            url = url_or_code.replace("http://", "https://")
            code = url.rstrip("/").rsplit("/", 1)[-1]
            kind = url.rstrip("/").rsplit("/", 2)[-2]
        else:
            code = url_or_code
            kind = "county" if code[2] == "C" else "forecast"
            url = f"{BASE}/zones/{kind}/{code}"
        key = f"{kind}-{code}"
        hit = self._cached(key, ZONE_MAX_AGE)
        if hit is not None:
            return hit.get("geometry")
        try:
            r = self.http.get(url, timeout=12)
            r.raise_for_status()
            geom = r.json().get("geometry")
        except Exception as e:
            log.warning("NWS outline for %s failed: %s", code, e)
            stale = self._path(key)
            if stale.exists():
                try:
                    return json.loads(stale.read_text()).get("geometry")
                except Exception:
                    pass
            return None
        self._save(key, {"geometry": geom})
        return geom

    def many(self, keys: list[str]) -> dict[str, dict]:
        with ThreadPoolExecutor(max_workers=4) as ex:
            geoms = list(ex.map(self.geometry, keys))
        return {k: g for k, g in zip(keys, geoms) if g}

    def state_counties(self, state: str) -> list[str]:
        key = f"list-county-{state}"
        hit = self._cached(key, LIST_MAX_AGE)
        if hit is not None:
            return hit
        try:
            r = self.http.get(f"{BASE}/zones", params={"type": "county", "area": state}, timeout=15)
            r.raise_for_status()
            codes = sorted({(f.get("properties") or {}).get("id", "") for f in r.json().get("features", [])} - {""})
        except Exception as e:
            log.warning("NWS county list for %s failed: %s", state, e)
            return []
        self._save(key, codes)
        return codes


def map_path(data_dir: Path, alert_id: str) -> Path:
    d = Path(data_dir) / "nws_maps"
    d.mkdir(parents=True, exist_ok=True)
    return d / (hashlib.sha1(alert_id.encode()).hexdigest()[:16] + ".jpg")


def clean_old_maps(data_dir: Path) -> None:
    d = Path(data_dir) / "nws_maps"
    if not d.exists():
        return
    cutoff = time.time() - MAP_MAX_AGE
    for p in d.glob("*.jpg"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass
