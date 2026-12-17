"""Fixed display standards (viewer/server/standard.py), the tide label
(viewer/server/tide.py) and their API routes. Offline: the tide tests use a
pre-filled cache and never call NOAA."""

import datetime as dt
import json
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from viewer.server import standard as sm
from viewer.server import tide as tm
from viewer.server.dataset import Grid

EPSG = "EPSG:32617"


def _grid(x0, y1, nx, ny, d=20.0):
    return Grid(kind="projected", crs=EPSG, space=EPSG, x0=x0, dx=d, y0=y1, dy=-d, units="m",
                bounds=(x0, y1 - ny * d, x0 + nx * d, y1), has_latlon=False, ny=ny, nx=nx)


def _lonlat(xy):
    import pyproj
    tr = pyproj.Transformer.from_crs(EPSG, "EPSG:4326", always_xy=True)
    return [list(tr.transform(x, y)) for x, y in xy]


def _rect(x0, y0, x1, y1):
    return _lonlat([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)])


def _write_mask(path, ocean_rect, zone_rect):
    fc = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"kind": "ocean"}, "geometry": {"type": "Polygon", "coordinates": [_rect(*ocean_rect)]}},
        {"type": "Feature", "properties": {"kind": "blend", "name": "z", "inlet": "test"},
         "geometry": {"type": "Polygon", "coordinates": [_rect(*zone_rect)]}},
    ]}
    path.write_text(json.dumps(fc), encoding="utf-8")
    return path


# -- mask rasterization ------------------------------------------------------------

def test_rasterize_mask_classes_and_continuous_blend(tmp_path):
    # 100 x 100 px of 20 m; ocean = east half; blend zone 400 m across the boundary
    g = _grid(500000.0, 3000000.0, 100, 100)
    mid = 500000.0 + 50 * 20
    mp = _write_mask(tmp_path / "m.geojson", (mid, 2990000.0, 503000.0, 3001000.0),
                     (mid - 200, 2998600.0, mid + 200, 2999000.0))
    r = sm.rasterize_mask(sm.MaskVector.load(mp), g)
    assert r.cls.shape == r.w.shape == (100, 100)
    assert set(np.unique(r.cls)) == {sm.CLASS_LAGOON, sm.CLASS_OCEAN, sm.CLASS_BLEND}
    assert r.cls[90, 10] == sm.CLASS_LAGOON and r.w[90, 10] == 1.0
    assert r.cls[90, 90] == sm.CLASS_OCEAN and r.w[90, 90] == 0.0
    # zone rows: w falls from ~1 (lagoon side, west) to ~0 (ocean side, east), monotone
    rows = np.unique(np.nonzero(r.cls == sm.CLASS_BLEND)[0])
    assert len(rows) >= 15
    row = rows[len(rows) // 2]
    cols = np.nonzero(r.cls[row] == sm.CLASS_BLEND)[0]
    wz = r.w[row, cols]
    assert np.all(np.diff(wz) < 0)
    assert wz[0] > 0.85 and wz[-1] < 0.15
    # no seam: the step into and out of the zone is no bigger than a step inside it
    step_in = abs(r.w[row, cols[0] - 1] - wz[0])
    step_out = abs(wz[-1] - r.w[row, cols[-1] + 1])
    assert max(step_in, step_out) <= 2 * np.abs(np.diff(wz)).max() + 1e-6


def test_rasterize_mask_needs_a_projected_grid(tmp_path):
    mp = _write_mask(tmp_path / "m.geojson", (500000, 2990000, 503000, 3001000), (500900, 2998600, 501100, 2999000))
    g = Grid(kind="pixel", crs=None, space="pixel", x0=0, dx=1, y0=0, dy=-1, units="px",
             bounds=(0, -10, 10, 0), has_latlon=False, ny=10, nx=10)
    with pytest.raises(ValueError, match="projected grid"):
        sm.rasterize_mask(sm.MaskVector.load(mp), g)


def test_shipped_mask_at_fort_pierce_inlet():
    """The repository mask: IRL west of the inlet is lagoon, the sea east of it is ocean, the throat blends."""
    mp = sm.STANDARDS_DIR / "s2_truecolour_mask.geojson"
    g = _grid(566000.0, 3043000.0, 400, 400)
    r = sm.MaskCache().get(mp, g)
    def at(x, y):
        row, col = g.world_to_rowcol(x, y)
        return r.cls[row, col], r.w[row, col]
    assert at(567000, 3038870) == (sm.CLASS_LAGOON, 1.0)
    assert at(573500, 3038900) == (sm.CLASS_OCEAN, 0.0)
    blend = r.cls == sm.CLASS_BLEND
    assert blend.sum() > 50
    assert 0.0 < r.w[blend].min() < 0.2 and 0.8 < r.w[blend].max() < 1.0


def test_mask_cache_reuses_a_raster_per_grid(tmp_path):
    mp = _write_mask(tmp_path / "m.geojson", (501000, 2990000, 503000, 3001000), (500800, 2998600, 501200, 2999000))
    c = sm.MaskCache(max_items=2)
    g1, g2, g3 = _grid(500000.0, 3000000.0, 50, 50), _grid(500020.0, 3000000.0, 50, 50), _grid(500040.0, 3000000.0, 50, 50)
    a = c.get(mp, g1)
    assert c.get(mp, g1) is a
    c.get(mp, g2); c.get(mp, g3)
    assert c.get(mp, g1) is not a                       # evicted (LRU of 2)


# -- transfer functions ------------------------------------------------------------

def test_solve_log_curve_places_the_anchors():
    k, vmax = sm.solve_log_curve(0.004, 0.012)
    f = lambda v: float(sm.logfloor01(np.array([v]), k, vmax)[0])
    assert f(0.004) == pytest.approx(0.5, abs=1e-6)
    assert f(0.012) == pytest.approx(0.9, abs=1e-6)
    assert f(-0.001) == 0.0 and f(1.0) == 1.0
    # order-free: the darker anchor always goes to mid-scale
    assert sm.solve_log_curve(0.012, 0.004) == pytest.approx((k, vmax))
    with pytest.raises(ValueError):
        sm.solve_log_curve(0.010, 0.011)                # ratio too close to 1 for 0.5 / 0.9
    with pytest.raises(ValueError):
        sm.solve_log_curve(0.0, 0.01)


def test_apply_standard_two_domain_blends_per_pixel():
    std = sm.Standard(name="t", kind="two_domain", label="t", channels=("a", "b", "c"),
                      params={"lagoon": [[0, 0.01]] * 3, "ocean": [[0, 0.02]] * 3}, source={}, mask="m")
    v = np.array([[0.005, 0.005, 0.005, -0.002, np.nan]])
    w = np.array([[1.0, 0.0, 0.5, 1.0, 1.0]])
    out = sm.apply_standard(std, [v, v, v], w)
    assert out.shape == (1, 5, 3)
    assert out[0, 0, 0] == pytest.approx(0.5)          # lagoon range
    assert out[0, 1, 0] == pytest.approx(0.25)         # ocean range
    assert out[0, 2, 0] == pytest.approx(0.375)        # half way
    assert out[0, 3, 0] == 0.0                          # negative Rrs clips to black
    rgba = sm.to_rgba(out)
    assert rgba[0, 4, 3] == 0 and rgba[0, 3, 3] == 255  # NaN transparent, negative black but opaque
    assert tuple(rgba[0, 3, :3]) == (0, 0, 0)
    with pytest.raises(ValueError):
        sm.apply_standard(std, [v, v, v], None)


def test_shipped_standards_validate_and_bad_ones_are_refused(tmp_path):
    shipped = sm.load_standards()
    assert {"s2tc-a", "s2tc-b"} <= set(shipped)
    for s in shipped.values():
        assert s.channels == ("Rrs@665", "Rrs@560", "Rrs@492")
        assert s.source.get("date")
    (tmp_path / "x.standard.json").write_text(json.dumps({"name": "x", "kind": "two_domain", "channels": ["a", "b", "c"],
                                                          "params": {"lagoon": [[0, 1]] * 3, "ocean": [[0, 1]] * 3}}), encoding="utf-8")
    with pytest.raises(ValueError, match="mask"):
        sm.load_standards(tmp_path)
    (tmp_path / "x.standard.json").write_text(json.dumps({"name": "x", "kind": "curve", "channels": ["a", "b", "c"],
                                                          "params": {"floor": [1, 1], "vmax": [1, 1, 1]}}), encoding="utf-8")
    with pytest.raises(ValueError):
        sm.load_standards(tmp_path)


# -- render_rgb with a standard ---------------------------------------------------------

def _png(resp):
    assert resp.status_code == 200, resp.text
    return Image.open(BytesIO(resp.content))


@pytest.fixture
def dsf(client):
    files = client.get("/api/catalog").json()["files"]
    return next(f for f in files if f["name"].endswith("_DSFOPT.nc"))


@pytest.fixture
def extra_standards(client):
    """Two standards for the synthetic file's channels (865/665/560) added for one test."""
    std = client.app.state.standards
    added = {
        "t-a": sm.Standard(name="t-a", kind="two_domain", label="test A", channels=("Rrs@865", "Rrs@665", "Rrs@560"),
                           params={"lagoon": [[0, 0.03]] * 3, "ocean": [[0, 0.05]] * 3}, source={"date": "2026-12-17"},
                           mask="s2_truecolour_mask.geojson"),
        "t-b": sm.Standard(name="t-b", kind="curve", label="test B", channels=("Rrs@865", "Rrs@665", "Rrs@560"),
                           params={"floor": [0.01] * 3, "vmax": [0.05] * 3}, source={"date": "2026-12-17"}),
    }
    std.update(added)
    yield added
    for k in added:
        std.pop(k, None)


def test_api_standards_lists_the_shipped_ones(client):
    d = client.get("/api/standards").json()
    names = {s["name"]: s for s in d["standards"]}
    assert {"s2tc-a", "s2tc-b"} <= set(names)
    assert names["s2tc-a"]["mask_available"] is True and names["s2tc-b"]["mask_available"] is None
    assert d["mask"] == "s2_truecolour_mask.geojson"


def test_render_rgb_with_a_standard(client, dsf, extra_standards):
    p = {"file": dsf["id"], "r": "Rrs_B8A", "g": "Rrs_B04", "b": "Rrs_B03", "bbox": "583860,2998790,585460,3000000", "w": 80, "h": 60}
    for name in ("t-a", "t-b"):
        resp = client.get("/api/render_rgb", params={**p, "standard": name})
        img = np.asarray(_png(resp))
        assert resp.headers["X-Standard"] == name
        assert "X-Range-R" not in resp.headers
        assert img.shape == (60, 80, 4)
        assert (img[..., 3] == 255).any() and (img[..., 3] == 0).any()
    # the numbers are fixed: changing the per-scene parameters changes nothing
    a = client.get("/api/render_rgb", params={**p, "standard": "t-b"}).content
    b = client.get("/api/render_rgb", params={**p, "standard": "t-b", "rmin": 0, "rmax": 1, "gamma": 3, "shared": 1}).content
    assert a == b
    # overlay on the per-scene stretch keeps the stretch headers
    ov = client.get("/api/render_rgb", params={**p, "overlay": 1})
    _png(ov)
    assert "X-Range-R" in ov.headers and "X-Standard" not in ov.headers
    # refusals
    r404 = client.get("/api/render_rgb", params={**p, "standard": "nope"})
    assert r404.status_code == 404 and "unknown display standard" in r404.json()["detail"]
    r400 = client.get("/api/render_rgb", params={**p, "standard": "s2tc-a"})
    assert r400.status_code == 400 and "Rrs@665/Rrs@560/Rrs@492" in r400.json()["detail"]



def test_exposure_scales_every_channel_before_clipping(client, dsf, extra_standards):
    std = sm.Standard(name="t", kind="linear", label="t", channels=("a", "b", "c"),
                      params={"range": [[0, 0.01]] * 3}, source={})
    v = np.array([[0.005, 0.015, 0.03]])
    assert sm.apply_standard(std, [v, v, v], None)[0, :, 0].tolist() == pytest.approx([0.5, 1.0, 1.0])
    assert sm.apply_standard(std, [v, v, v], None, -1)[0, :, 0].tolist() == pytest.approx([0.25, 0.75, 1.0])
    assert sm.apply_standard(std, [v, v, v], None, -2)[0, :, 0].tolist() == pytest.approx([0.125, 0.375, 0.75])
    with pytest.raises(ValueError):
        sm.apply_standard(std, [v, v, v], None, -4)
    p = {"file": dsf["id"], "r": "Rrs_B8A", "g": "Rrs_B04", "b": "Rrs_B03", "bbox": "583860,2998790,585460,3000000",
         "w": 80, "h": 60, "standard": "t-b"}
    a0 = np.asarray(_png(client.get("/api/render_rgb", params=p))).astype(int)
    a1 = np.asarray(_png(client.get("/api/render_rgb", params={**p, "exposure": -1}))).astype(int)
    ok = a0[..., 3] == 255
    assert (a1[..., :3][ok] <= a0[..., :3][ok]).all() and (a1[..., :3][ok] < a0[..., :3][ok]).any()
    assert client.get("/api/render_rgb", params={**p, "exposure": -5}).status_code == 422


def test_flagged_pixels_hatched_on_request(client, dsf):
    rgba = np.zeros((4, 6, 4), dtype=np.uint8)
    rgba[0, 0] = (10, 20, 30, 255)                    # a value pixel is never painted over
    f = np.zeros((4, 6)); f[:, :3] = 1; f[3, 5] = np.nan
    sm.draw_flagged(rgba, f)
    assert tuple(rgba[0, 0]) == (10, 20, 30, 255)
    assert (rgba[1:, :3, 3] == 255).all() and (rgba[:, 3:, 3] == 0).all()
    assert {tuple(c) for c in rgba[1:, :3, :3].reshape(-1, 3)} == {sm.FLAGGED_BASE, sm.FLAGGED_STRIPE}
    p = {"file": dsf["id"], "r": "Rrs_B8A", "g": "Rrs_B04", "b": "Rrs_B03", "bbox": "583860,2998790,585460,3000000",
         "w": 80, "h": 60}
    plain = np.asarray(_png(client.get("/api/render_rgb", params=p)))
    resp = client.get("/api/render_rgb", params={**p, "flagged": 1})
    hatched = np.asarray(_png(resp))
    assert "X-Range-R" in resp.headers                  # still the per-scene stretch
    newly = (plain[..., 3] == 0) & (hatched[..., 3] == 255)
    assert newly.any()                                   # the flagged block, now opaque grey
    assert set(np.unique(hatched[newly][:, 0])) <= {sm.FLAGGED_BASE[0], sm.FLAGGED_STRIPE[0]}
    assert ((plain[..., 3] == 0) & (hatched[..., 3] == 0)).any()   # outside_aoi stays transparent


# -- tide ---------------------------------------------------------------------------------

def _ev(t, typ, v):
    return {"t": t, "type": typ, "v": v, "dt": tm._parse_t(t)}


def test_stage_at_cosine_and_trend():
    hilo = [_ev("2025-01-09 10:00", "L", 0.1), _ev("2025-01-09 16:00", "H", 0.9), _ev("2025-01-09 22:00", "L", 0.1)]
    t = dt.datetime(2025, 1, 9, 13, 0, tzinfo=dt.timezone.utc)
    s = tm.stage_at(hilo, t)
    assert s["stage_m"] == pytest.approx(0.5) and s["trend"] == "rising" and s["stage_frac"] == 0.5
    s2 = tm.stage_at(hilo, dt.datetime(2025, 1, 9, 17, 0, tzinfo=dt.timezone.utc))
    assert s2["trend"] == "falling" and s2["stage_m"] > 0.8
    with pytest.raises(ValueError):
        tm.stage_at(hilo, dt.datetime(2025, 1, 10, 3, 0, tzinfo=dt.timezone.utc))


def test_current_at_slack_flood_ebb():
    ev = [_ev("2025-01-09 10:00", "slack", 0.0), _ev("2025-01-09 13:00", "flood", 150.0),
          _ev("2025-01-09 16:00", "slack", 0.0), _ev("2025-01-09 19:00", "ebb", -120.0)]
    at = lambda h, m=0: tm.current_at(ev, dt.datetime(2025, 1, 9, h, m, tzinfo=dt.timezone.utc))
    assert at(10, 20)["current"] == "slack"
    f = at(13)
    assert f["current"] == "flood" and f["current_speed_cm_s"] == 150
    assert at(18)["current"] == "ebb"


def test_current_from_stage_uses_the_lags():
    hilo = [_ev("2025-01-09 10:00", "L", 0.1), _ev("2025-01-09 16:00", "H", 0.9)]
    lag = {"after_high": 135, "after_low": 161}
    at = lambda h, m=0: tm.current_from_stage(hilo, dt.datetime(2025, 1, 9, h, m, tzinfo=dt.timezone.utc), lag)["current"]
    assert at(12, 41) == "slack"          # low + 161 min
    assert at(15) == "flood"              # after the flood turn, before high + 135
    assert at(18, 15) == "slack"
    assert at(19) == "ebb"


def _fill_cache(d: Path, station: str, months=((2024, 12), (2025, 1), (2025, 2))):
    d.mkdir(parents=True, exist_ok=True)
    for y, m in months:
        rows = []
        day = dt.datetime(y, m, 1)
        while day.month == m:
            for h, typ, v in ((4, "L", 0.05), (10, "H", 0.85), (16, "L", 0.05), (22, "H", 0.85)):
                rows.append({"t": day.replace(hour=h).strftime("%Y-%m-%d %H:%M"), "v": v, "type": typ})
            day += dt.timedelta(days=1)
        (d / f"hilo_{station}_{y:04d}{m:02d}.json").write_text(json.dumps(rows), encoding="utf-8")


def test_tide_source_offline_from_cache(tmp_path):
    _fill_cache(tmp_path, "8722375")
    src = tm.TideSource(tmp_path, online=False)
    t = dt.datetime(2025, 1, 9, 13, 0, tzinfo=dt.timezone.utc)
    lbl = src.label(t, 27.17, -80.16)                       # St Lucie Inlet
    assert lbl["available"] and lbl["station"] == "8722375"
    assert lbl["trend"] == "falling" and lbl["current"] in ("flood", "slack", "ebb")
    assert "est." in tm.short_text(lbl)
    assert not src.label(t, 30.5, -81.5)["available"]       # no station within 60 km
    missing = src.label(t, 29.06, -80.92)                   # Ponce: nothing cached, offline
    assert not missing["available"] and "offline" in missing["reason"]


def test_tide_endpoint(client, dsf, tmp_path):
    # the route's TideSource: point it at a filled cache and keep it offline
    src = client.app.state.tide
    old = (src.cache_dir, src.online, dict(src._mem))
    _fill_cache(tmp_path, "8722375")
    src.cache_dir, src.online = tmp_path, False
    src._mem.clear()
    try:
        d = client.get(f"/api/files/{dsf['id']}/tide").json()
        assert d["available"] and d["station"] == "8722375"
        assert d["time_utc"] == "2025-01-09 16:05"
        assert d["text"].startswith("tide St")
        assert d["wind_ms"] == 6.4 and not d["wind_default"]
        assert d["text"].endswith(" · wind 6.4 m/s (windy)")
    finally:
        src.cache_dir, src.online = old[0], old[1]
        src._mem.clear(); src._mem.update(old[2])


def test_wind_label_calm_windy_default_missing():
    assert tm.wind_label({}) == {}
    assert tm.wind_label({"wind": "junk"}) == {}
    assert tm.wind_label({"wind": 3.21, "uoz": 0.28, "uwv": 2.0})["wind_text"] == "wind 3.2 m/s (calm)"
    assert tm.wind_label({"wind": np.float32(5.0)})["wind_text"] == "wind 5.0 m/s (windy)"
    d = tm.wind_label({"wind": 2.0, "uoz": 0.3, "uwv": 1.5})
    assert d["wind_default"] and "default ancillary" in d["wind_text"]


def test_apply_standard_linear_and_shipped_lagoon_standard():
    std = sm.Standard(name="t", kind="linear", label="t", channels=("a", "b", "c"),
                      params={"range": [[0, 0.01], [0, 0.02], [0, 0.04]]}, source={})
    v = np.array([[0.005, 0.03, -0.001, np.nan]])
    out = sm.apply_standard(std, [v, v, v], None)
    assert out[0, 0].tolist() == pytest.approx([0.5, 0.25, 0.125])
    assert out[0, 1].tolist() == pytest.approx([1.0, 1.0, 0.75])     # saturates
    assert out[0, 2].tolist() == [0.0, 0.0, 0.0]                      # negative -> black
    assert np.isnan(out[0, 3]).all()
    lag = sm.load_standards()["s2tc-l"]
    assert lag.kind == "linear" and lag.mask is None
    assert all(lo == 0 and 0.01 < hi < 0.03 for lo, hi in lag.params["range"])


def test_prefetch_makes_one_request_per_station_year(tmp_path, monkeypatch):
    src = tm.TideSource(tmp_path, online=True)
    calls = []

    def fake(kind, station, first, last, bin_=None):
        calls.append((kind, station, first.isoformat(), last.isoformat()))
        rows, d = [], first
        while d <= last:
            rows.append({"t": d.strftime("%Y-%m-%d 06:00"), "v": 0.5, "type": "H"})
            d += dt.timedelta(days=1)
        return rows

    monkeypatch.setattr(src, "_download", fake)
    (tmp_path / "hilo_8721147_202502.json").write_text("[]", encoding="utf-8")   # already cached
    n = src.prefetch(2024, 11, 2025, 3, pause_s=0, log_fn=lambda *_: None)
    n_series = len(src.stations) + sum(1 for s in src.stations if s.current)
    assert n == 2 * n_series                                   # 2024 and 2025, per series
    assert ("hilo", "8721147", "2025-01-01", "2025-03-31") in calls
    assert ("hilo", "8722213", "2024-11-01", "2024-12-31") in calls
    assert json.loads((tmp_path / "hilo_8721147_202502.json").read_text()) == []   # left alone
    jan = json.loads((tmp_path / "hilo_8722213_202501.json").read_text())
    assert len(jan) == 31 and all(r["t"].startswith("2025-01") for r in jan)
    assert src.prefetch(2024, 11, 2025, 3, pause_s=0, log_fn=lambda *_: None) == 0   # all cached now


def test_land_mask_maps_by_coordinates_and_unhatches_land(client, dsf, tmp_path):
    from viewer.server import landmask as lm
    from viewer.server.dataset import Grid
    # a 4 x 5 land tile on a 20 m lattice; a file grid offset by one pixel and at 20 m
    land = np.zeros((4, 5), dtype=bool); land[1, 2] = True; land[3, 4] = True
    Image.fromarray(land).convert("1").save(tmp_path / "t.land.png")
    (tmp_path / "t.land.json").write_text(json.dumps({"epsg": 32617, "x0": 110.0, "y0": 990.0, "dx": 20.0, "dy": -20.0,
                                                      "shape": [4, 5]}), encoding="utf-8")
    tiles = lm.load_land(tmp_path)
    assert len(tiles) == 1 and tiles[0].land.sum() == 2
    g = Grid(kind="projected", crs="EPSG:32617", space="EPSG:32617", x0=120.0, dx=20.0, y0=1000.0, dy=-20.0,
             units="m", bounds=(120.0, 920.0, 200.0, 1000.0), has_latlon=False, ny=4, nx=4)
    on = lm.land_on_grid(tiles, g)              # file col c has centre 130 + 20c -> tile col c + 1
    assert on.shape == (4, 4) and on[1, 1] and on[3, 3] and on.sum() == 2
    other = Grid(**{**g.__dict__, "crs": "EPSG:32618", "space": "EPSG:32618"})
    assert lm.land_on_grid(tiles, other) is None
    # the endpoint: with every flagged pixel declared land, flagged=1 hatches nothing
    p = {"file": dsf["id"], "r": "Rrs_B8A", "g": "Rrs_B04", "b": "Rrs_B03", "bbox": "583860,2998790,585460,3000000",
         "w": 80, "h": 60}
    cache = client.app.state.land_cache
    plain = np.asarray(_png(client.get("/api/render_rgb", params=p)))
    old = cache._tiles
    try:
        cache._items.clear()
        cache._tiles = [lm.LandTile(name="all", epsg=32617, x0=-1e7, y0=1e7, dx=1e7, dy=-1e7,
                                    land=np.ones((3, 3), dtype=bool))]
        img = np.asarray(_png(client.get("/api/render_rgb", params={**p, "flagged": 1})))
        assert (img[..., 3] == plain[..., 3]).all()
    finally:
        cache._tiles = old
        cache._items.clear()
