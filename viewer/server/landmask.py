"""Static land masks (per satellite tile) for the "flagged" display.

The DSFOPT / C2RCCOPT products have no land class: land is ``flagged`` in
``pixel_status`` exactly like surf, glint and cloud. A land mask built from
the archive (pixels flagged in at least 90 % of clear scenes; see the
imagery_downloader record ``docs/analysis/2026-12-17-s2-standard-truecolour/
landmask``) tells the two apart, so the hatching shows only flagged water.

Shipped as ``viewer/standards/land/<name>.land.png`` (1-bit, white = land)
with ``<name>.land.json``: ``epsg``, ``x0``/``y0`` = centre of the first
column / row, ``dx`` > 0, ``dy`` < 0. A file is matched by CRS and
coordinates (nearest land pixel to each file pixel centre), so any grid in
the same CRS works (S2 20 m, Landsat 30 m...). Files in another CRS get no
land mask.
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

import numpy as np
from PIL import Image

from .dataset import Grid

LAND_DIR = Path(__file__).resolve().parent.parent / "standards" / "land"


@dataclass
class LandTile:
    name: str
    epsg: int
    x0: float
    y0: float
    dx: float
    dy: float
    land: np.ndarray          # bool (ny, nx), row 0 = north


def load_land(directory: Path = LAND_DIR) -> List[LandTile]:
    """Every ``*.land.png`` + ``*.land.json`` pair in ``directory``."""
    out: List[LandTile] = []
    if not directory.is_dir():
        return out
    for meta in sorted(directory.glob("*.land.json")):
        d = json.loads(meta.read_text(encoding="utf-8"))
        png = meta.with_name(meta.name[: -len(".json")] + ".png")
        with Image.open(png) as im:
            land = np.asarray(im.convert("1"), dtype=bool)
        if list(land.shape) != list(d["shape"]):
            raise ValueError(f"{png.name}: shape {land.shape} does not match {meta.name} {d['shape']}")
        if not (float(d["dx"]) > 0 > float(d["dy"])):
            raise ValueError(f"{meta.name}: needs dx > 0 > dy")
        out.append(LandTile(name=meta.name[: -len(".land.json")], epsg=int(d["epsg"]), x0=float(d["x0"]),
                            y0=float(d["y0"]), dx=float(d["dx"]), dy=float(d["dy"]), land=land))
    return out


def _grid_epsg(grid: Grid) -> Optional[int]:
    if not grid.crs:
        return None
    s = str(grid.crs).strip().upper()
    if s.startswith("EPSG:") and s[5:].isdigit():
        return int(s[5:])
    try:
        from pyproj import CRS
        return CRS.from_user_input(grid.crs).to_epsg()
    except Exception:
        return None


def land_on_grid(tiles: List[LandTile], grid: Grid) -> Optional[np.ndarray]:
    """Land (bool, the file's (ny, nx)) from every tile in the file's CRS, or
    None when no tile applies. Pixels no tile covers are not land."""
    if grid.kind != "projected" or grid.nx <= 0 or grid.ny <= 0:
        return None
    epsg = _grid_epsg(grid)
    use = [t for t in tiles if t.epsg == epsg]
    if not use:
        return None
    cx = grid.x0 + (np.arange(grid.nx) + 0.5) * grid.dx
    cy = grid.y0 + (np.arange(grid.ny) + 0.5) * grid.dy
    out = np.zeros((grid.ny, grid.nx), dtype=bool)
    hit = False
    for t in use:
        ci = np.rint((cx - t.x0) / t.dx).astype(np.int64)
        ri = np.rint((cy - t.y0) / t.dy).astype(np.int64)
        cv = np.flatnonzero((ci >= 0) & (ci < t.land.shape[1]))
        rv = np.flatnonzero((ri >= 0) & (ri < t.land.shape[0]))
        if cv.size == 0 or rv.size == 0:
            continue
        hit = True
        out[np.ix_(rv, cv)] |= t.land[np.ix_(ri[rv], ci[cv])]
    return out if hit else None


class LandCache:
    """Land on each file grid, LRU, thread-safe; tiles loaded once."""

    def __init__(self, directory: Path = LAND_DIR, max_items: int = 16):
        self.directory = directory
        self._tiles: Optional[List[LandTile]] = None
        self._items: "OrderedDict[tuple, Optional[np.ndarray]]" = OrderedDict()
        self._lock = threading.Lock()
        self.max_items = max_items

    @property
    def tiles(self) -> List[LandTile]:
        with self._lock:
            if self._tiles is None:
                self._tiles = load_land(self.directory)
            return self._tiles

    def get(self, grid: Grid) -> Optional[np.ndarray]:
        key = (grid.crs, grid.x0, grid.dx, grid.y0, grid.dy, grid.ny, grid.nx)
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
                return self._items[key]
        land = land_on_grid(self.tiles, grid)
        with self._lock:
            self._items[key] = land
            self._items.move_to_end(key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)
        return land
