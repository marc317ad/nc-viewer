"""Fixed true-colour display standards (S2 Rrs B04/B03/B02).

A *standard* is a named preset: fixed per-channel numbers that every scene is
shown with, so the same water looks the same in every scene. Three kinds:

- ``two_domain`` (mode A): a fixed geographic mask splits the scene into a
  lagoon and an ocean domain, each with its own linear range per channel
  (min 0, max = an archive percentile). In an inlet blend zone a weight ``w``
  ramps from 0 (ocean side) to 1 (lagoon side) and each channel is shown as
  ``w * lagoon_stretch(Rrs) + (1 - w) * ocean_stretch(Rrs)``. The scale
  therefore differs across the barrier island.
- ``curve`` (mode B): one fixed nonlinear mapping per channel, the same
  everywhere, no mask. ``shown = ln(1 + v / k) / ln(1 + vmax / k)`` (log with
  a fixed floor ``k``), clipped to 0..1.
- ``linear`` (mode L): one linear range ``[min, max]`` per channel, the same
  everywhere, no mask. Made narrow on purpose (e.g. calm lagoon water), so
  water outside it saturates.

In both, negative Rrs maps to 0 (black): a visible warning, never hidden.

The mask is a GeoJSON FeatureCollection in EPSG:4326: one ``kind: ocean``
feature (Polygon/MultiPolygon, holes allowed) and ``kind: blend`` features
(one polygon per inlet). Everything outside both is lagoon. It is rasterized
on the fly to each file's grid with Pillow and cached per grid. Inside a blend
zone ``w = d_ocean / (d_ocean + d_lagoon)``, with the Euclidean distances (in
pixels) to the nearest ocean and lagoon pixel outside the zone, so ``w`` is
continuous across every zone edge: no seams.

Pure numpy + Pillow + pyproj (the viewer's existing dependencies).
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image, ImageDraw

from .dataset import Grid

STANDARDS_DIR = Path(__file__).resolve().parent.parent / "standards"

CLASS_LAGOON = 0
CLASS_OCEAN = 1
CLASS_BLEND = 2


# --------------------------------------------------------------------------
# presets
# --------------------------------------------------------------------------

@dataclass
class Standard:
    """One named display standard, loaded from ``standards/<name>.standard.json``."""

    name: str
    kind: str                                   # "two_domain" | "curve" | "linear"
    label: str
    channels: Tuple[str, str, str]              # band names the numbers were made for (R, G, B)
    params: dict                                # kind-specific numbers
    source: dict                                # sample description, date, record path
    mask: Optional[str] = None                  # mask file name (two_domain)
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name, "kind": self.kind, "label": self.label,
            "channels": list(self.channels), "params": self.params,
            "source": self.source, "mask": self.mask, "notes": self.notes,
        }


def _check_standard(d: dict, path: Path) -> Standard:
    kind = d.get("kind")
    if kind not in ("two_domain", "curve", "linear"):
        raise ValueError(f"{path.name}: kind must be two_domain, curve or linear, got {kind!r}")
    ch = d.get("channels")
    if not (isinstance(ch, list) and len(ch) == 3):
        raise ValueError(f"{path.name}: channels must list three band names")
    p = d.get("params") or {}
    if kind in ("two_domain", "linear"):
        for dom in (("lagoon", "ocean") if kind == "two_domain" else ("range",)):
            rng = p.get(dom)
            if not (isinstance(rng, list) and len(rng) == 3 and all(len(x) == 2 for x in rng)):
                raise ValueError(f"{path.name}: params.{dom} must be three [min, max] pairs")
            for lo, hi in rng:
                if not (float(hi) > float(lo)):
                    raise ValueError(f"{path.name}: params.{dom} needs max > min, got {lo}, {hi}")
        if kind == "two_domain" and not d.get("mask"):
            raise ValueError(f"{path.name}: a two_domain standard needs a mask file")
    else:
        for key in ("floor", "vmax"):
            v = p.get(key)
            if not (isinstance(v, list) and len(v) == 3 and all(float(x) > 0 for x in v)):
                raise ValueError(f"{path.name}: params.{key} must be three positive numbers")
    return Standard(
        name=d.get("name") or path.name[: -len(".standard.json")], kind=kind, label=d.get("label") or path.name,
        channels=tuple(ch), params=p, source=d.get("source") or {}, mask=d.get("mask"),
        notes=list(d.get("notes") or []),
    )


def load_standards(directory: Path = STANDARDS_DIR) -> Dict[str, Standard]:
    """Every ``*.standard.json`` preset in ``directory``. A broken preset
    raises: presets ship with the code."""
    out: Dict[str, Standard] = {}
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.standard.json")):
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        s = _check_standard(d, path)
        out[s.name] = s
    return out


# --------------------------------------------------------------------------
# mask: vector -> per-grid raster
# --------------------------------------------------------------------------

@dataclass
class MaskVector:
    ocean: List[List[np.ndarray]]               # polygons: [exterior, hole, hole...] in lon/lat
    zones: List[dict]                           # {"name", "inlet", "rings": [exterior lon/lat]}
    path: str

    @classmethod
    def load(cls, path: Path) -> "MaskVector":
        with open(path, encoding="utf-8") as fh:
            fc = json.load(fh)
        ocean: List[List[np.ndarray]] = []
        zones: List[dict] = []
        for f in fc.get("features", []):
            props = f.get("properties") or {}
            geom = f.get("geometry") or {}
            polys = _polygons(geom)
            if props.get("kind") == "ocean":
                ocean.extend(polys)
            elif props.get("kind") == "blend":
                for p in polys:
                    zones.append({"name": props.get("name", ""), "inlet": props.get("inlet", ""), "rings": p})
        if not ocean:
            raise ValueError(f"{path}: no 'ocean' feature")
        return cls(ocean=ocean, zones=zones, path=str(path))


def _polygons(geom: dict) -> List[List[np.ndarray]]:
    t = geom.get("type")
    c = geom.get("coordinates") or []
    if t == "Polygon":
        return [[np.asarray(r, dtype=np.float64)[:, :2] for r in c]]
    if t == "MultiPolygon":
        return [[np.asarray(r, dtype=np.float64)[:, :2] for r in p] for p in c]
    raise ValueError(f"mask geometry must be Polygon or MultiPolygon, got {t!r}")


@dataclass
class MaskRaster:
    """The mask on one grid: ``cls`` (uint8: 0 lagoon, 1 ocean, 2 blend) and
    ``w`` (float32 lagoon weight: 1 lagoon, 0 ocean, ramp in blend zones)."""

    cls: np.ndarray
    w: np.ndarray


def _to_pixel(ring_lonlat: np.ndarray, transformer, grid: Grid) -> List[Tuple[float, float]]:
    x, y = transformer.transform(ring_lonlat[:, 0], ring_lonlat[:, 1])
    col = (np.asarray(x) - grid.x0) / grid.dx
    row = (np.asarray(y) - grid.y0) / grid.dy
    # Pillow puts integer coordinates on pixel centres; ours are pixel edges.
    return list(zip((col - 0.5).tolist(), (row - 0.5).tolist()))


def _fill(polys: Sequence[List[np.ndarray]], transformer, grid: Grid) -> np.ndarray:
    img = Image.new("L", (grid.nx, grid.ny), 0)
    draw = ImageDraw.Draw(img)
    for rings in polys:
        draw.polygon(_to_pixel(rings[0], transformer, grid), fill=1, outline=1)
        for hole in rings[1:]:
            draw.polygon(_to_pixel(hole, transformer, grid), fill=0, outline=0)
    return np.asarray(img, dtype=np.uint8).astype(bool)


def _nearest_distance(targets: np.ndarray, queries: np.ndarray, chunk: int = 2048) -> np.ndarray:
    """Euclidean distance from each query (n, 2) to the nearest target (m, 2);
    inf when there are no targets."""
    out = np.full(len(queries), np.inf)
    if len(targets) == 0 or len(queries) == 0:
        return out
    t = targets.astype(np.float64)
    for i in range(0, len(queries), chunk):
        q = queries[i:i + chunk].astype(np.float64)
        d2 = ((q[:, None, :] - t[None, :, :]) ** 2).sum(-1)
        out[i:i + chunk] = np.sqrt(d2.min(axis=1))
    return out


def _edge_pixels(mask: np.ndarray) -> np.ndarray:
    """Pixels of ``mask`` with a 4-neighbour outside it (the only candidates
    for a nearest pixel seen from outside)."""
    m = mask
    inner = m.copy()
    inner[1:, :] &= m[:-1, :]
    inner[:-1, :] &= m[1:, :]
    inner[:, 1:] &= m[:, :-1]
    inner[:, :-1] &= m[:, 1:]
    return np.argwhere(m & ~inner)


def rasterize_mask(vec: MaskVector, grid: Grid) -> MaskRaster:
    if grid.kind != "projected" or not grid.crs or grid.nx <= 0 or grid.ny <= 0:
        raise ValueError("the display mask needs a projected grid with a known CRS")
    from pyproj import CRS, Transformer
    tr = Transformer.from_crs("EPSG:4326", CRS.from_user_input(grid.crs), always_xy=True)
    ocean = _fill(vec.ocean, tr, grid)
    cls = np.where(ocean, CLASS_OCEAN, CLASS_LAGOON).astype(np.uint8)
    w = np.where(ocean, 0.0, 1.0).astype(np.float32)
    for z in vec.zones:
        zm = _fill([z["rings"]], tr, grid)
        if not zm.any():
            continue
        rows, cols = np.nonzero(zm)
        span = max(rows.max() - rows.min(), cols.max() - cols.min()) + 2
        r0, r1 = max(0, rows.min() - span), min(grid.ny, rows.max() + span + 1)
        c0, c1 = max(0, cols.min() - span), min(grid.nx, cols.max() + span + 1)
        win_zone = zm[r0:r1, c0:c1]
        win_cls = cls[r0:r1, c0:c1]
        oc = (win_cls == CLASS_OCEAN) & ~win_zone
        lg = (win_cls == CLASS_LAGOON) & ~win_zone
        q = np.argwhere(win_zone)
        d_o = _nearest_distance(_edge_pixels(oc), q)
        d_l = _nearest_distance(_edge_pixels(lg), q)
        both_inf = ~np.isfinite(d_o) & ~np.isfinite(d_l)
        with np.errstate(invalid="ignore", divide="ignore"):
            wz = np.where(np.isfinite(d_o) & np.isfinite(d_l), d_o / (d_o + d_l),
                          np.where(np.isfinite(d_l), 0.0, 1.0))
        wz[both_inf] = 0.5
        win_w = w[r0:r1, c0:c1]
        win_w[win_zone] = wz.astype(np.float32)
        win_cls[win_zone] = CLASS_BLEND
    return MaskRaster(cls=cls, w=w)


class MaskCache:
    """Rasterized masks per (mask file, grid), LRU, thread-safe."""

    def __init__(self, max_items: int = 16):
        self._items: "OrderedDict[tuple, MaskRaster]" = OrderedDict()
        self._vectors: Dict[str, Tuple[float, MaskVector]] = {}
        self._lock = threading.Lock()
        self.max_items = max_items

    def _vector(self, path: Path) -> MaskVector:
        mtime = path.stat().st_mtime
        hit = self._vectors.get(str(path))
        if hit and hit[0] == mtime:
            return hit[1]
        vec = MaskVector.load(path)
        self._vectors[str(path)] = (mtime, vec)
        return vec

    def get(self, path: Path, grid: Grid) -> MaskRaster:
        key = (str(path), path.stat().st_mtime, grid.crs, grid.x0, grid.dx, grid.y0, grid.dy, grid.ny, grid.nx)
        with self._lock:
            hit = self._items.get(key)
            if hit is not None:
                self._items.move_to_end(key)
                return hit
            vec = self._vector(path)
        raster = rasterize_mask(vec, grid)       # outside the lock: may take ~1 s
        with self._lock:
            self._items[key] = raster
            self._items.move_to_end(key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)
        return raster


# --------------------------------------------------------------------------
# transfer functions
# --------------------------------------------------------------------------

def linear01(v: np.ndarray, lo: float, hi: float) -> np.ndarray:
    """``(v - lo) / (hi - lo)`` clipped to 0..1; NaN stays NaN."""
    with np.errstate(invalid="ignore"):
        return np.clip((v - lo) / (hi - lo), 0.0, 1.0)


def logfloor01(v: np.ndarray, floor: float, vmax: float) -> np.ndarray:
    """``ln(1 + v/k) / ln(1 + vmax/k)`` clipped to 0..1 (v <= 0 -> 0)."""
    with np.errstate(invalid="ignore"):
        t = np.log1p(np.maximum(v, 0.0) / floor) / np.log1p(vmax / floor)
        return np.clip(t, 0.0, 1.0)


def solve_log_curve(lagoon_anchor: float, ocean_anchor: float,
                    lagoon_at: float = 0.5, ocean_at: float = 0.9) -> Tuple[float, float]:
    """``(floor, vmax)`` of the log curve that puts ``lagoon_anchor`` at
    ``lagoon_at`` and ``ocean_anchor`` at ``ocean_at``. The two anchors are
    taken in increasing order (the darker domain goes to ``lagoon_at``): a
    monotone curve can only place the smaller value lower. Bisection on the
    floor; raises ValueError when no floor in 1e-7..10 fits."""
    a, b = sorted((float(lagoon_anchor), float(ocean_anchor)))
    if not (a > 0 and b > a):
        raise ValueError(f"anchors must be positive and distinct, got {lagoon_anchor}, {ocean_anchor}")
    # f(a)/f(b) = lagoon_at/ocean_at with f(v) = ln(1 + v/k): the ratio falls
    # monotonically from ~1 (k -> 0) to a/b (k -> inf), so a solution needs
    # a/b <= lagoon_at/ocean_at.
    target = lagoon_at / ocean_at

    def ratio(k: float) -> float:
        return float(np.log1p(a / k) / np.log1p(b / k))

    lo, hi = 1e-7, 10.0
    if not (ratio(hi) <= target <= ratio(lo)):
        raise ValueError(f"no log floor puts {a} at {lagoon_at} and {b} at {ocean_at}")
    for _ in range(200):
        mid = float(np.sqrt(lo * hi))
        if ratio(mid) > target:
            lo = mid
        else:
            hi = mid
    k = float(np.sqrt(lo * hi))
    # f(b) = ocean_at -> ln(1 + vmax/k) = ln(1 + b/k) / ocean_at
    vmax = float(k * np.expm1(np.log1p(b / k) / ocean_at))
    return k, vmax


#: exposure limits (stops): -3 = an 8x wider range, +1 = half the range
EXPOSURE_MIN = -3.0
EXPOSURE_MAX = 1.0


def apply_standard(std: Standard, sampled: Sequence[np.ndarray], w: Optional[np.ndarray],
                   exposure: float = 0.0) -> np.ndarray:
    """Three sampled channels (R, G, B; NaN = no data) -> float 0..1 (h, w, 3).
    ``w`` (lagoon weight, sampled to the same output grid) is required for
    two_domain and ignored otherwise. ``exposure`` (stops) multiplies every
    channel by ``2**exposure`` before the mapping, the same factor for R, G
    and B: -1 shows twice the standard's range, so a bright (windy) scene
    fits without clipping and its hues keep the standard's balance."""
    if not EXPOSURE_MIN <= float(exposure) <= EXPOSURE_MAX:
        raise ValueError(f"exposure must be within {EXPOSURE_MIN}..{EXPOSURE_MAX} stops, got {exposure}")
    gain = 2.0 ** float(exposure)
    out = []
    p = std.params
    for ch, v in enumerate(sampled):
        v = np.asarray(v, dtype=np.float64) * gain
        if std.kind == "two_domain":
            if w is None:
                raise ValueError("two_domain needs the mask weight")
            lag = linear01(v, *p["lagoon"][ch])
            oce = linear01(v, *p["ocean"][ch])
            ww = np.where(np.isfinite(w), w, 1.0)
            out.append(ww * lag + (1.0 - ww) * oce)
        elif std.kind == "linear":
            out.append(linear01(v, *p["range"][ch]))
        else:
            out.append(logfloor01(v, float(p["floor"][ch]), float(p["vmax"][ch])))
    return np.stack(out, axis=-1)


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

#: overlay colours (RGB): lagoon|ocean boundary, blend-zone outline
OVERLAY_BOUNDARY = (255, 0, 255)
OVERLAY_BLEND = (255, 220, 0)


def to_rgba(shown01: np.ndarray) -> np.ndarray:
    """(h, w, 3) floats 0..1 (NaN = no data) -> (h, w, 4) uint8, alpha 0 where any channel is NaN."""
    valid = np.isfinite(shown01).all(axis=-1)
    rgba = np.zeros(shown01.shape[:2] + (4,), dtype=np.uint8)
    with np.errstate(invalid="ignore"):
        rgba[..., :3] = np.rint(np.nan_to_num(shown01, nan=0.0) * 255.0).clip(0, 255).astype(np.uint8)
    rgba[..., 3] = np.where(valid, 255, 0).astype(np.uint8)
    rgba[~valid, :3] = 0
    return rgba


#: hatched grey for flagged pixels: base and stripe colours, stripe period / width (output px)
FLAGGED_BASE = (128, 128, 128)
FLAGGED_STRIPE = (200, 200, 200)
FLAGGED_PERIOD, FLAGGED_WIDTH = 6, 2


def draw_flagged(rgba: np.ndarray, flagged_sampled: np.ndarray) -> np.ndarray:
    """Paint flagged pixels (``flagged_sampled`` > 0.5) that have no
    value (alpha 0) as opaque diagonal grey hatching, in place, so they read
    differently from land and no-data, which stay transparent."""
    f = np.nan_to_num(np.asarray(flagged_sampled, dtype=np.float64), nan=0.0) > 0.5
    f &= rgba[..., 3] == 0
    if not f.any():
        return rgba
    yy, xx = np.indices(f.shape)
    stripe = ((xx + yy) % FLAGGED_PERIOD) < FLAGGED_WIDTH
    for ch in range(3):
        rgba[..., ch] = np.where(f, np.where(stripe, FLAGGED_STRIPE[ch], FLAGGED_BASE[ch]), rgba[..., ch])
    rgba[..., 3] = np.where(f, 255, rgba[..., 3])
    return rgba


def draw_overlay(rgba: np.ndarray, cls_sampled: np.ndarray) -> np.ndarray:
    """Outline the mask on an RGBA image in place: magenta where the lagoon
    and ocean classes meet, yellow around blend zones. ``cls_sampled`` is the
    class raster sampled to the output grid (NaN outside the file)."""
    c = np.where(np.isfinite(cls_sampled), cls_sampled, -1).astype(np.int16)
    edge_lo = np.zeros(c.shape, dtype=bool)
    edge_bl = np.zeros(c.shape, dtype=bool)
    for a, b in ((c[:, :-1], c[:, 1:]), (c[:-1, :], c[1:, :])):
        valid = (a >= 0) & (b >= 0) & (a != b)
        lo = valid & (a != CLASS_BLEND) & (b != CLASS_BLEND)
        bl = valid & ((a == CLASS_BLEND) | (b == CLASS_BLEND))
        if a.shape[1] != c.shape[1]:          # horizontal neighbours
            edge_lo[:, :-1] |= lo; edge_bl[:, :-1] |= bl
        else:
            edge_lo[:-1, :] |= lo; edge_bl[:-1, :] |= bl
    rgba[edge_lo, :3] = OVERLAY_BOUNDARY
    rgba[edge_bl, :3] = OVERLAY_BLEND
    rgba[edge_lo | edge_bl, 3] = 255
    return rgba
