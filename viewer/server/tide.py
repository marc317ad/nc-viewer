"""Tide label for a scene: predicted stage and flood/ebb/slack at the
acquisition time, from the NOAA CO-OPS prediction station nearest the view.

Stations are listed in ``standards/tide_stations.json``. Predictions come from
the public CO-OPS data API (high/low tide predictions, and current
predictions where a current station is given) and are cached per station and
month as JSON in the cache directory, so a prefetched cache works offline:

    python -m viewer.server.tide --prefetch 2017-01 2026-12

Stage: cosine interpolation between the bracketing high and low waters (the
NOAA method for subordinate stations), in metres above MLLW, plus the fraction
of that half-cycle's range and rising/falling.

Flood/ebb/slack: from the current station's max/slack events where the
station has one (sign of the cosine-interpolated major-axis velocity; slack
within ``SLACK_MIN`` minutes of a predicted slack). Elsewhere it is estimated
from the tide curve shifted by the station's ``lag_minutes`` (slack after high
water before the ebb, slack after low water before the flood) and labelled
"est."; stations with ``stage_only`` get no flood/ebb.

Tide stage is a label only: it never changes the display.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import math
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

log = logging.getLogger("viewer.tide")

API = "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
APP = "nc_viewer"
SLACK_MIN = 30
TIMEOUT_S = 15
PREFETCH_PAUSE_S = 2.0   # between prefetch requests: the CO-OPS gateway answers 403 to bursts
STATIONS_FILE = Path(__file__).resolve().parent.parent / "standards" / "tide_stations.json"
DEFAULT_CACHE = Path(__file__).resolve().parent.parent / "tide_cache"


@dataclass
class Station:
    id: str
    name: str
    inlet: str
    lat: float
    lon: float
    current: Optional[dict] = None        # {"id": "FPI0901", "bin": 9}
    lag_minutes: Optional[dict] = None    # {"after_high": 135, "after_low": 161}
    stage_only: bool = False
    note: str = ""


def load_stations(path: Path = STATIONS_FILE) -> Tuple[List[Station], dict]:
    if not path.is_file():
        return [], {}
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    st = [Station(**{k: v for k, v in s.items() if k in Station.__dataclass_fields__}) for s in d.get("stations", [])]
    return st, {k: v for k, v in d.items() if k != "stations"}


def _parse_t(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc)


def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = math.sin((lat2 - lat1) * p / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2
    return 12742.0 * math.asin(math.sqrt(a))


class TideSource:
    """Predictions per station and month: memory, then the JSON cache, then the API."""

    def __init__(self, cache_dir: Path = DEFAULT_CACHE, stations_file: Path = STATIONS_FILE, online: bool = True):
        self.cache_dir = Path(cache_dir)
        self.stations, self.meta = load_stations(stations_file)
        self.online = online
        self._mem: Dict[tuple, list] = {}
        self._lock = threading.Lock()

    # -- fetching -------------------------------------------------------------
    def _fetch(self, params: dict) -> dict:
        url = API + "?" + urllib.parse.urlencode({**params, "application": APP, "format": "json", "time_zone": "gmt", "units": "metric"})
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as r:
            return json.loads(r.read().decode("utf-8"))

    def _month(self, kind: str, station: str, year: int, month: int, bin_: Optional[int] = None) -> list:
        key = (kind, station, bin_, year, month)
        with self._lock:
            if key in self._mem:
                return self._mem[key]
        path = self._path(kind, station, year, month, bin_)
        name = path.name
        rows = None
        if path.is_file():
            with open(path, encoding="utf-8") as fh:
                rows = json.load(fh)
        elif self.online:
            first = dt.date(year, month, 1)
            last = (first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
            rows = self._download(kind, station, first, last, bin_)
            self._store(path, rows)
        if rows is None:
            raise FileNotFoundError(f"no cached predictions {name} and the tide source is offline")
        with self._lock:
            self._mem[key] = rows
        return rows

    def _path(self, kind: str, station: str, year: int, month: int, bin_: Optional[int] = None) -> Path:
        return self.cache_dir / f"{kind}_{station}{'_b' + str(bin_) if bin_ is not None else ''}_{year:04d}{month:02d}.json"

    def _store(self, path: Path, rows: list) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(rows, fh)
        tmp.replace(path)

    def _download(self, kind: str, station: str, first: dt.date, last: dt.date, bin_: Optional[int] = None) -> list:
        """Predictions from ``first`` to ``last`` (dates, inclusive) as cache rows."""
        p = {"begin_date": first.strftime("%Y%m%d"), "end_date": last.strftime("%Y%m%d"), "station": station}
        if kind == "hilo":
            d = self._fetch({**p, "product": "predictions", "datum": "MLLW", "interval": "hilo"})
            if "predictions" not in d:
                raise RuntimeError(f"NOAA {station} hilo: {d.get('error', d)}")
            return [{"t": r["t"], "v": float(r["v"]), "type": r["type"]} for r in d["predictions"]]
        q = {**p, "product": "currents_predictions", "interval": "MAX_SLACK"}
        if bin_ is not None:
            q["bin"] = str(bin_)
        d = self._fetch(q)
        cp = (d.get("current_predictions") or {}).get("cp")
        if cp is None:
            raise RuntimeError(f"NOAA {station} currents: {d.get('error', d)}")
        return [{"t": r["Time"], "type": r["Type"], "v": float(r.get("Velocity_Major", 0.0))} for r in cp]

    def prefetch(self, y0: int, m0: int, y1: int, m1: int, pause_s: float = PREFETCH_PAUSE_S, log_fn=print) -> int:
        """Fill the cache for every station and month from (y0, m0) to (y1, m1):
        one request per station and calendar year (only for years with a
        month missing), split into the monthly cache files. Returns the
        number of requests made."""
        months = []
        y, m = y0, m0
        while (y, m) <= (y1, m1):
            months.append((y, m))
            m += 1
            if m == 13:
                y, m = y + 1, 1
        series = [("hilo", s.id, None) for s in self.stations]
        series += [("cur", s.current["id"], s.current.get("bin")) for s in self.stations if s.current]
        n = 0
        for kind, sid, bin_ in series:
            for year in sorted({y for y, _ in months}):
                want = [(y, m) for y, m in months if y == year and not self._path(kind, sid, y, m, bin_).is_file()]
                if not want:
                    continue
                first = dt.date(year, min(m for _, m in want), 1)
                lm = max(m for _, m in want)
                last = (dt.date(year, lm, 28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
                if n:
                    time.sleep(pause_s)
                rows = self._download(kind, sid, first, last, bin_)
                n += 1
                for y, m in want:
                    key = f"{y:04d}-{m:02d}"
                    self._store(self._path(kind, sid, y, m, bin_), [r for r in rows if r["t"].startswith(key)])
                log_fn(f"{kind} {sid} {year}: {len(want)} months, {len(rows)} rows")
        return n

    def _series(self, kind: str, station: str, t: dt.datetime, bin_: Optional[int] = None) -> list:
        out = []
        for k in (-1, 0, 1):
            y, m = t.year, t.month + k
            if m == 0:
                y, m = y - 1, 12
            elif m == 13:
                y, m = y + 1, 1
            out.extend(self._month(kind, station, y, m, bin_))
        return sorted(({**r, "dt": _parse_t(r["t"])} for r in out), key=lambda r: r["dt"])

    # -- labels ---------------------------------------------------------------
    def nearest(self, lat: float, lon: float) -> Optional[Tuple[Station, float]]:
        best = None
        for s in self.stations:
            d = _haversine_km(lat, lon, s.lat, s.lon)
            if best is None or d < best[1]:
                best = (s, d)
        return best

    def label(self, when: dt.datetime, lat: float, lon: float, max_km: Optional[float] = None) -> dict:
        when = when.astimezone(dt.timezone.utc)
        near = self.nearest(lat, lon)
        max_km = max_km if max_km is not None else float(self.meta.get("max_distance_km", 60))
        if not near or near[1] > max_km:
            return {"available": False, "reason": "no tide station within %.0f km" % max_km}
        st, dist = near
        out = {"available": True, "station": st.id, "station_name": st.name, "inlet": st.inlet,
               "distance_km": round(dist, 1), "time_utc": when.strftime("%Y-%m-%d %H:%M")}
        try:
            out.update(stage_at(self._series("hilo", st.id, when), when))
        except Exception as exc:
            return {"available": False, "station": st.id, "station_name": st.name, "reason": f"tide predictions unavailable: {exc}"}
        if st.stage_only:
            out.update(current=None, current_source="none", current_note=st.note or "stage only")
            return out
        if st.current:
            try:
                ev = self._series("cur", st.current["id"], when, st.current.get("bin"))
                out.update(current_at(ev, when))
                out["current_source"] = f"predicted current {st.current['id']}"
                return out
            except Exception as exc:
                log.warning("current predictions for %s: %s", st.current["id"], exc)
        if st.lag_minutes:
            out.update(current_from_stage(self._series("hilo", st.id, when), when, st.lag_minutes))
            out["current_source"] = "est. from tide curve + lag"
        return out


def stage_at(hilo: list, t: dt.datetime) -> dict:
    prev = next((r for r in reversed(hilo) if r["dt"] <= t), None)
    nxt = next((r for r in hilo if r["dt"] > t), None)
    if prev is None or nxt is None or prev["type"] == nxt["type"]:
        raise ValueError("no bracketing high/low water")
    span = (nxt["dt"] - prev["dt"]).total_seconds()
    f = (t - prev["dt"]).total_seconds() / span
    h = (prev["v"] + nxt["v"]) / 2 + (prev["v"] - nxt["v"]) / 2 * math.cos(math.pi * f)
    lo, hi = (prev["v"], nxt["v"]) if prev["type"] == "L" else (nxt["v"], prev["v"])
    return {
        "stage_m": round(h, 3),
        "stage_frac": round((h - lo) / (hi - lo), 2) if hi > lo else None,
        "trend": "rising" if prev["type"] == "L" else "falling",
        "prev": {"type": prev["type"], "t": prev["t"], "v": prev["v"]},
        "next": {"type": nxt["type"], "t": nxt["t"], "v": nxt["v"]},
    }


def current_at(events: list, t: dt.datetime) -> dict:
    slacks = [r for r in events if r["type"] == "slack"]
    if slacks:
        ns = min(slacks, key=lambda r: abs((r["dt"] - t).total_seconds()))
        if abs((ns["dt"] - t).total_seconds()) <= SLACK_MIN * 60:
            return {"current": "slack", "current_speed_cm_s": None}
    prev = next((r for r in reversed(events) if r["dt"] <= t), None)
    nxt = next((r for r in events if r["dt"] > t), None)
    if prev is None or nxt is None:
        raise ValueError("no bracketing current events")
    f = (t - prev["dt"]).total_seconds() / (nxt["dt"] - prev["dt"]).total_seconds()
    v = prev["v"] + (nxt["v"] - prev["v"]) * (1 - math.cos(math.pi * f)) / 2
    state = "flood" if v > 0 else "ebb"
    return {"current": state, "current_speed_cm_s": round(abs(v))}


def current_from_stage(hilo: list, t: dt.datetime, lag: dict) -> dict:
    turns = []
    for r in hilo:
        if r["type"] == "H":
            turns.append((r["dt"] + dt.timedelta(minutes=float(lag["after_high"])), "ebb"))
        else:
            turns.append((r["dt"] + dt.timedelta(minutes=float(lag["after_low"])), "flood"))
    turns.sort()
    near = min(turns, key=lambda x: abs((x[0] - t).total_seconds()))
    if abs((near[0] - t).total_seconds()) <= SLACK_MIN * 60:
        return {"current": "slack", "current_speed_cm_s": None}
    prev = next((x for x in reversed(turns) if x[0] <= t), None)
    if prev is None:
        raise ValueError("no turn before the time")
    return {"current": prev[1], "current_speed_cm_s": None}


#: wind at or above this (m/s) is labelled windy: wind-driven resuspension
#: and whitecaps brighten the water (Standard L is built from calmer scenes)
WIND_WINDY_MS = 5.0


def wind_label(global_attrs: dict) -> dict:
    """The file's wind from ACOLITE's ``wind`` global (m/s, the ancillary
    wind ACOLITE used: MERRA-2 when ancillary data loaded). ACOLITE's
    defaults (uoz 0.3, uwv 1.5, wind 2) mean the ancillary failed: then the
    wind is marked *default*. Returns {} when the file has no wind."""
    def num(key):
        try:
            v = float(np.asarray(global_attrs.get(key)).ravel()[0])
        except (TypeError, ValueError, IndexError):
            return None
        return v if np.isfinite(v) else None
    w = num("wind")
    if w is None:
        return {}
    default = num("uoz") == 0.3 and num("uwv") == 1.5
    words = "default ancillary, not measured" if default else ("windy" if w >= WIND_WINDY_MS else "calm")
    return {"wind_ms": w, "wind_default": default, "wind_text": f"wind {w:.1f} m/s ({words})"}


def short_text(lbl: dict) -> str:
    if not lbl.get("available"):
        return "tide: " + lbl.get("reason", "unavailable")
    s = f"tide {lbl['inlet']} ({lbl['station']}): {lbl['stage_m']:.2f} m MLLW, {lbl['trend']}"
    if lbl.get("stage_frac") is not None:
        s += f" ({round(100 * lbl['stage_frac'])}% of range)"
    cur = lbl.get("current")
    if cur:
        s += f" · {cur}" + (" (est.)" if lbl.get("current_source", "").startswith("est") else "")
    elif lbl.get("current_note"):
        s += f" · {lbl['current_note']}"
    return s


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Prefetch NOAA tide/current predictions into the viewer's tide cache.")
    ap.add_argument("--prefetch", nargs=2, metavar=("FROM", "TO"), help="months YYYY-MM YYYY-MM inclusive")
    ap.add_argument("--cache", default=str(DEFAULT_CACHE))
    ap.add_argument("--pause", type=float, default=PREFETCH_PAUSE_S, help="seconds between requests")
    a = ap.parse_args(argv)
    src = TideSource(Path(a.cache))
    if a.prefetch:
        y0, m0 = map(int, a.prefetch[0].split("-")); y1, m1 = map(int, a.prefetch[1].split("-"))
        n = src.prefetch(y0, m0, y1, m1, pause_s=a.pause)
        print(f"{n} requests; cache in {src.cache_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
