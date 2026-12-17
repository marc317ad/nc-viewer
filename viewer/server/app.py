"""FastAPI application: thin routes over catalog / dataset / stats / render.

Every route follows plan section 4 exactly. Routes parse parameters, call
the pinned module functions and serialise; no data logic lives here.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np
from fastapi import Body, FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..launch import code_fingerprint
from . import colormaps as cmaps
from . import landmask as land_mod
from . import render as render_mod
from . import standard as std_mod
from . import stats as stats_mod
from . import tide as tide_mod
from .cache import ArrayCache
from .catalog import Catalog
from .config import ViewerConfig
from .dataset import STATUS_MEANINGS, DatasetHandle, DatasetRegistry
from .workspaces import WorkspaceStore

log = logging.getLogger("viewer")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# The page and its ES modules are revalidated on every load (a 304 when the
# ETag still matches). Without it a browser caches the modules heuristically
# for a tenth of their age since last modification (days, for files untouched
# for weeks), so a plain reload keeps running the old code after an update.
_REVALIDATE = {"Cache-Control": "no-cache"}


class _RevalidatingStatic(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.update(_REVALIDATE)
        return response


def _parse_bbox(text: str):
    try:
        parts = [float(p) for p in text.split(",")]
    except ValueError:
        raise HTTPException(400, "bbox must be four comma-separated numbers")
    if len(parts) != 4:
        raise HTTPException(400, "bbox must be xmin,ymin,xmax,ymax")
    xmin, ymin, xmax, ymax = parts
    if not (xmax > xmin and ymax > ymin):
        raise HTTPException(400, "bbox must have xmax > xmin and ymax > ymin")
    return (xmin, ymin, xmax, ymax)


def _check_size(w: int, h: int) -> None:
    if w < 1 or h < 1 or w > render_mod.MAX_OUTPUT_PX or h > render_mod.MAX_OUTPUT_PX:
        raise HTTPException(400, f"w and h must be in 1..{render_mod.MAX_OUTPUT_PX}")


def create_app(config: ViewerConfig) -> FastAPI:
    app = FastAPI(
        title="NetCDF imagery viewer",
        version=__version__,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,
    )
    cache = ArrayCache(config.cache_mb * 1024 * 1024)
    catalog = Catalog(config)
    registry = DatasetRegistry(catalog, cache)
    app.state.config = config
    app.state.cache = cache
    app.state.catalog = catalog
    app.state.registry = registry

    # -- helpers -------------------------------------------------------------
    scan_lock = threading.Lock()

    def _scan(reason: str) -> None:
        t0 = time.perf_counter()
        catalog.scan()
        log.info("catalog scan (%s): %d files in %.2fs", reason, len(catalog.entries()), time.perf_counter() - t0)

    def _ensure_scanned() -> bool:
        """Run the first scan on demand. A page kept open across a server
        restart asks for file ids before it ever fetches the catalog again;
        without this every such request fails with 'unknown file id'.
        Returns True when it scanned."""
        if catalog.scanned_at is not None:
            return False
        with scan_lock:
            if catalog.scanned_at is not None:
                return False
            _scan("first request")
            return True

    def _handle(file_id: str) -> DatasetHandle:
        try:
            try:
                return registry.get(file_id)
            except KeyError:
                if not _ensure_scanned():
                    raise
                return registry.get(file_id)
        except KeyError:
            raise HTTPException(404, f"unknown file id {file_id!r}; refresh the catalog or use /api/open")
        except FileNotFoundError as exc:
            raise HTTPException(404, f"file is gone: {exc}")
        except Exception as exc:  # unreadable / not a NetCDF
            log.exception("cannot open %s", file_id)
            raise HTTPException(422, f"cannot open file: {exc}")

    def _band(handle: DatasetHandle, name: str):
        try:
            return handle.band(name)
        except KeyError:
            raise HTTPException(404, f"unknown band {name!r} in {Path(handle.path).name}")

    def _read(handle: DatasetHandle, name: str):
        try:
            return handle.read_band(name)
        except KeyError:
            raise HTTPException(404, f"unknown band {name!r}")
        except Exception as exc:
            log.exception("cannot read %s:%s", handle.path, name)
            raise HTTPException(422, f"cannot read band {name!r}: {exc}")

    # -- catalog -------------------------------------------------------------
    @app.get("/api/config")
    def api_config():
        return {
            "roots": [r.to_dict() for r in config.roots],
            "host": config.host,
            "port": config.port,
            "cache_mb": config.cache_mb,
            "version": __version__,
            "build": code_fingerprint(),
            "cache": cache.stats(),
        }

    @app.get("/api/catalog")
    def api_catalog(refresh: int = 0):
        if refresh:
            with scan_lock:
                _scan("refresh")
        else:
            _ensure_scanned()
        return {
            "scanned_at": catalog.scanned_at,
            "roots": catalog.roots_summary(),
            "files": [e.to_dict() for e in catalog.entries()],
        }

    @app.get("/api/open")
    def api_open(path: str):
        try:
            entry = catalog.register_path(path)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        return entry.to_dict()

    # -- files ---------------------------------------------------------------
    @app.get("/api/files/{file_id}/bands")
    def api_bands(file_id: str):
        handle = _handle(file_id)
        return handle.info_dict(file_id)

    @app.get("/api/files/{file_id}/meta")
    def api_meta(file_id: str):
        handle = _handle(file_id)
        try:
            return handle.metadata()
        except Exception as exc:
            log.exception("metadata failed for %s", file_id)
            raise HTTPException(422, f"cannot read metadata: {exc}")

    @app.get("/api/files/{file_id}/bands/{band}/stats")
    def api_stats(file_id: str, band: str):
        handle = _handle(file_id)
        _band(handle, band)
        try:
            return stats_mod.band_stats(handle, band)
        except Exception as exc:
            log.exception("stats failed for %s:%s", file_id, band)
            raise HTTPException(422, f"cannot compute stats: {exc}")

    @app.get("/api/files/{file_id}/value")
    def api_value(file_id: str, band: str, x: float, y: float):
        handle = _handle(file_id)
        _band(handle, band)
        try:
            return handle.value_at(band, x, y).to_dict()
        except Exception as exc:
            log.exception("value failed for %s:%s", file_id, band)
            raise HTTPException(422, f"cannot read value: {exc}")

    # -- rendering -----------------------------------------------------------
    @app.get("/api/colormaps")
    def api_colormaps():
        names = cmaps.colormap_names()
        return {
            "names": names,
            "flags": cmaps.flag_palette_names(),
            # exact tables so the client colorbars match the rendered images
            "luts": {n: cmaps.get_lut(n)[:, :3].tolist() for n in names},
            "palettes": {
                "status": [
                    {"value": v, "name": STATUS_MEANINGS.get(v, str(v)), "rgb": list(rgb)}
                    for v, rgb in sorted(cmaps.STATUS_COLOURS.items())
                ],
                "status_other": list(cmaps.STATUS_OTHER),
                "mask": {"set": list(cmaps.BIT_SET), "clear": list(cmaps.BIT_CLEAR)},
                "count": {"zero": list(cmaps.COUNT_ZERO), "ramp": [list(c) for c in cmaps.COUNT_RAMP]},
            },
        }

    @app.get("/api/render")
    def api_render(
        file: str,
        band: str,
        bbox: str,
        w: int,
        h: int,
        op: str = "band",
        file2: Optional[str] = None,
        band2: Optional[str] = None,
        vmin: Optional[float] = None,
        vmax: Optional[float] = None,
        cmap: Optional[str] = None,
        scale: str = Query("linear", pattern="^(linear|log)$"),
        bit: Optional[int] = None,
    ):
        box = _parse_bbox(bbox)
        _check_size(w, h)
        handle = _handle(file)
        binfo = _band(handle, band)
        arr = _read(handle, band)
        t0 = time.perf_counter()
        headers = {"Cache-Control": "no-store"}
        try:
            if op == "band":
                if binfo.kind in ("float", "latlon") and (vmin is None or vmax is None):
                    st = stats_mod.band_stats(handle, band)
                    if vmin is None:
                        vmin = st.get("p2") if st.get("p2") is not None else 0.0
                    if vmax is None:
                        vmax = st.get("p98") if st.get("p98") is not None else 1.0
                png = render_mod.render_band(
                    arr, handle.grid, box, w, h,
                    kind=binfo.kind, vmin=vmin, vmax=vmax, cmap=cmap, scale=scale,
                    bit=bit, flag_masks=binfo.flag_masks,
                )
                if vmin is not None:
                    headers["X-Vmin"] = repr(float(vmin))
                if vmax is not None:
                    headers["X-Vmax"] = repr(float(vmax))
            elif op == "diff":
                if not file2 or not band2:
                    raise HTTPException(400, "op=diff needs file2 and band2")
                handle2 = _handle(file2)
                _band(handle2, band2)
                if handle2.grid.space != handle.grid.space:
                    raise HTTPException(400, "diff needs both files in the same space (same CRS)")
                arr2 = _read(handle2, band2)
                png, used = render_mod.render_diff(
                    arr, handle.grid, arr2, handle2.grid, box, w, h,
                    vmax=vmax, cmap=cmap or "RdBu_r",
                )
                headers["X-Diff-Vmax"] = repr(float(used))
            else:
                raise HTTPException(400, f"unknown op {op!r}")
        except HTTPException:
            raise
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc))
        headers["X-Render-Ms"] = f"{(time.perf_counter() - t0) * 1000:.1f}"
        return Response(content=png, media_type="image/png", headers=headers)

    @app.get("/api/render_rgb")
    def api_render_rgb(
        file: str,
        r: str,
        g: str,
        b: str,
        bbox: str,
        w: int,
        h: int,
        rmin: Optional[float] = None,
        rmax: Optional[float] = None,
        gmin: Optional[float] = None,
        gmax: Optional[float] = None,
        bmin: Optional[float] = None,
        bmax: Optional[float] = None,
        shared: int = 0,
        scale: str = Query("linear", pattern="^(linear|log)$"),
        gamma: float = 1.0,
        standard: Optional[str] = None,
        exposure: float = Query(0.0, ge=std_mod.EXPOSURE_MIN, le=std_mod.EXPOSURE_MAX),
        overlay: int = 0,
        flagged: int = 0,
    ):
        """False-colour composite of three float bands of one file (R, G, B).

        ``standard=<name>`` renders with a fixed display standard instead
        (``/api/standards``): its numbers replace every range, ``shared``,
        ``scale`` and ``gamma``; the three bands must carry the standard's
        channel match keys. ``exposure`` (stops, with a standard only) scales
        Rrs by 2**exposure before the standard's mapping: -1 doubles the
        range for all three channels at once, so hues keep their balance.
        ``flagged=1`` paints pixels that the product flagged inside its
        processing area (``pixel_status`` bit *flagged*, not *outside_aoi*:
        surf, glint, haze...) in a hatched grey instead of leaving them
        transparent like land and no-data; a file without ``pixel_status``
        is drawn as usual.
        ``overlay=1`` outlines the display mask
        (magenta: lagoon|ocean, yellow: inlet blend zones). The response
        names the standard in ``X-Standard``.

        Each channel is stretched over its own ``[min, max]``; a missing bound
        comes from that band's p2 / p98. ``shared=1`` applies one range (the
        union of the three) to every channel so relative brightness between
        the bands is kept. ``gamma`` > 1 brightens the dark end. The ranges
        used come back as ``X-Range-R`` / ``-G`` / ``-B`` (``min,max``)."""
        box = _parse_bbox(bbox)
        _check_size(w, h)
        handle = _handle(file)
        names = (r, g, b)
        for name in names:
            info = _band(handle, name)
            if info.kind not in ("float", "latlon"):
                raise HTTPException(400, f"rgb channels must be float bands; {name!r} is {info.kind}")
        arrays = [_read(handle, name) for name in names]
        t0 = time.perf_counter()
        if standard or overlay or flagged:
            return _render_standard(handle, names, arrays, box, w, h, standard, bool(overlay), t0,
                                    (rmin, rmax, gmin, gmax, bmin, bmax, shared, scale, gamma), exposure,
                                    bool(flagged))
        bounds = [(rmin, rmax), (gmin, gmax), (bmin, bmax)]
        ranges = []
        try:
            for name, (lo, hi) in zip(names, bounds):
                if lo is None or hi is None:
                    st = stats_mod.band_stats(handle, name)
                    if lo is None:
                        lo = st.get("p2") if st.get("p2") is not None else 0.0
                    if hi is None:
                        hi = st.get("p98") if st.get("p98") is not None else 1.0
                ranges.append((float(lo), float(hi)))
            if shared:
                lo = min(x[0] for x in ranges)
                hi = max(x[1] for x in ranges)
                ranges = [(lo, hi)] * 3
            png = render_mod.render_rgb(
                arrays, [handle.grid] * 3, box, w, h, ranges=ranges, scale=scale, gamma=gamma,
            )
        except HTTPException:
            raise
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc))
        headers = {"Cache-Control": "no-store", "X-Render-Ms": f"{(time.perf_counter() - t0) * 1000:.1f}"}
        for key, (lo, hi) in zip(("X-Range-R", "X-Range-G", "X-Range-B"), ranges):
            headers[key] = f"{lo!r},{hi!r}"
        return Response(content=png, media_type="image/png", headers=headers)

    # -- display standards ----------------------------------------------------
    standards = std_mod.load_standards()
    mask_cache = std_mod.MaskCache()
    app.state.standards = standards
    app.state.mask_cache = mask_cache

    def _mask_path(std: Optional[std_mod.Standard]) -> Optional[Path]:
        names = [std.mask] if std is not None and std.mask else [x.mask for x in standards.values() if x.mask]
        for n in names:
            p = std_mod.STANDARDS_DIR / n
            if p.is_file():
                return p
        return None

    @app.get("/api/standards")
    def api_standards():
        return {"standards": [dict(s.to_dict(), mask_available=bool(_mask_path(s)) if s.mask else None)
                              for s in standards.values()],
                "mask": (_mask_path(None).name if _mask_path(None) else None)}

    land_cache = land_mod.LandCache()
    app.state.land_cache = land_cache

    def _flagged_raster(handle) -> Optional[np.ndarray]:
        """Pixels flagged inside the processing area (``pixel_status`` bit
        *flagged* set, *outside_aoi* not set, not outside the swath) as
        float32 1/0, or None."""
        try:
            info = handle.band("pixel_status")
        except KeyError:
            return None
        names = list(info.flag_meanings or [])
        masks = list(info.flag_masks or [])
        if "flagged" not in names or len(masks) != len(names):
            return None
        fb = int(masks[names.index("flagged")])
        ob = int(masks[names.index("outside_aoi")]) if "outside_aoi" in names else 0
        st = np.ma.filled(np.ma.asarray(_read(handle, "pixel_status")), 0).astype(np.int64)
        out = ((st & fb) != 0) & ((st & ob) == 0)
        # ACOLITE also flags pixels outside the sensor swath (l2_flags bit
        # ``flag_exponent_outofscene``): those are missing data, not surf or glint
        exp = (getattr(handle, "_global_attrs", {}) or {}).get("flag_exponent_outofscene")
        if exp is not None:
            try:
                handle.band("l2_flags")
                fl = np.ma.filled(np.ma.asarray(_read(handle, "l2_flags")), 0).astype(np.int64)
                out &= ((fl >> int(np.asarray(exp).ravel()[0])) & 1) == 0
            except (KeyError, TypeError, ValueError, IndexError):
                pass
        # land is flagged too (no land class): leave it dark, using the archive land mask
        land = land_cache.get(handle.grid)
        if land is not None and land.shape == out.shape:
            out &= ~land
        return out.astype(np.float32)

    def _render_standard(handle, names, arrays, box, w, h, name, overlay, t0, manual, exposure=0.0, flagged=False):
        std = None
        if name:
            std = standards.get(name)
            if std is None:
                raise HTTPException(404, f"unknown display standard {name!r}; available: {', '.join(standards) or 'none'}")
            keys = [_band(handle, n).match_key for n in names]
            if keys != list(std.channels):
                raise HTTPException(400, f"standard {name!r} is for channels {'/'.join(std.channels)}, "
                                         f"this composite is {'/'.join(str(k) for k in keys)}")
        needs_mask = overlay or (std is not None and std.kind == "two_domain")
        mask = None
        if needs_mask:
            mp = _mask_path(std)
            if mp is None:
                raise HTTPException(404, "the display mask file is missing")
            try:
                mask = mask_cache.get(mp, handle.grid)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
        try:
            sampled = [render_mod.sample_to_grid(a, handle.grid, box, w, h) for a in arrays]
            if std is not None:
                wsm = render_mod.sample_to_grid(mask.w, handle.grid, box, w, h) if std.kind == "two_domain" else None
                rgba = std_mod.to_rgba(std_mod.apply_standard(std, sampled, wsm, exposure))
            else:
                # overlay on the ordinary per-scene / manual stretch
                rmin, rmax, gmin, gmax, bmin, bmax, shared, scale, gamma = manual
                ranges = []
                for nm, (lo, hi) in zip(names, [(rmin, rmax), (gmin, gmax), (bmin, bmax)]):
                    if lo is None or hi is None:
                        st = stats_mod.band_stats(handle, nm)
                        lo = st.get("p2") if lo is None else lo
                        hi = st.get("p98") if hi is None else hi
                    ranges.append((float(lo if lo is not None else 0.0), float(hi if hi is not None else 1.0)))
                if shared:
                    ranges = [(min(r[0] for r in ranges), max(r[1] for r in ranges))] * 3
                glut = render_mod._gamma_lut(gamma)
                rgba = np.zeros((h, w, 4), dtype=np.uint8)
                valid = np.ones((h, w), dtype=bool)
                for ch, (v, (lo, hi)) in enumerate(zip(sampled, ranges)):
                    idx, ok = render_mod.stretch_to_bytes(v, lo, hi, scale)
                    rgba[..., ch] = glut[idx] if glut is not None else idx
                    valid &= ok
                rgba[..., 3] = np.where(valid, 255, 0)
                rgba[~valid, :3] = 0
            if flagged:
                fr = _flagged_raster(handle)
                if fr is not None:
                    std_mod.draw_flagged(rgba, render_mod.sample_to_grid(fr, handle.grid, box, w, h))
            if overlay:
                cls = render_mod.sample_to_grid(mask.cls.astype(np.float32), handle.grid, box, w, h)
                std_mod.draw_overlay(rgba, cls)
            png = render_mod.encode_png(rgba)
        except HTTPException:
            raise
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc))
        headers = {"Cache-Control": "no-store", "X-Render-Ms": f"{(time.perf_counter() - t0) * 1000:.1f}"}
        if std is not None:
            headers["X-Standard"] = std.name
        else:
            for key, (lo, hi) in zip(("X-Range-R", "X-Range-G", "X-Range-B"), ranges):
                headers[key] = f"{lo!r},{hi!r}"
        return Response(content=png, media_type="image/png", headers=headers)

    # -- tide label ----------------------------------------------------------------
    tide_src = tide_mod.TideSource(Path(config.tide_cache_dir), online=config.tide_online)
    app.state.tide = tide_src

    def _acquired(handle, file_id: str) -> Optional[_dt.datetime]:
        raw = (getattr(handle, "_global_attrs", {}) or {}).get("isodate")
        if raw:
            try:
                t = _dt.datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
                return t if t.tzinfo else t.replace(tzinfo=_dt.timezone.utc)
            except ValueError:
                pass
        try:
            stamp = catalog.get(file_id).datetime
        except Exception:
            stamp = None
        if stamp:
            try:
                return _dt.datetime.fromisoformat(stamp).replace(tzinfo=_dt.timezone.utc)
            except ValueError:
                return None
        return None

    @app.get("/api/files/{file_id}/tide")
    def api_tide(file_id: str, x: Optional[float] = None, y: Optional[float] = None):
        """Tide label at the acquisition time for the station nearest world
        point (x, y) in the file's CRS (default: the file's centre), plus the
        file's wind (ACOLITE ``wind`` global) when it has one."""
        handle = _handle(file_id)
        wind = tide_mod.wind_label(getattr(handle, "_global_attrs", {}) or {})
        lbl = _tide_label(handle, file_id, x, y)
        lbl.update(wind)
        lbl["text"] = " · ".join(s for s in (lbl.get("text", ""), wind.get("wind_text", "")) if s)
        return lbl

    def _tide_label(handle, file_id: str, x: Optional[float], y: Optional[float]) -> dict:
        if not tide_src.stations:
            return {"available": False, "reason": "no tide stations configured", "text": ""}
        when = _acquired(handle, file_id)
        if when is None:
            return {"available": False, "reason": "acquisition time unknown", "text": "tide: acquisition time unknown"}
        g = handle.grid
        if g.kind != "projected" or not g.crs:
            return {"available": False, "reason": "file has no projected grid", "text": ""}
        if x is None or y is None:
            x = (g.bounds[0] + g.bounds[2]) / 2
            y = (g.bounds[1] + g.bounds[3]) / 2
        try:
            from pyproj import CRS, Transformer
            lon, lat = Transformer.from_crs(CRS.from_user_input(g.crs), "EPSG:4326", always_xy=True).transform(x, y)
            lbl = tide_src.label(when, lat, lon)
        except Exception as exc:  # network, cache, projection
            log.warning("tide label failed for %s: %s", file_id, exc)
            lbl = {"available": False, "reason": f"tide unavailable: {exc}"}
        lbl["text"] = tide_mod.short_text(lbl)
        return lbl

    # -- workspaces ----------------------------------------------------------
    workspaces = WorkspaceStore(Path(config.workspaces_dir))
    app.state.workspaces = workspaces

    @app.get("/api/workspaces")
    def api_workspaces():
        return {"dir": str(workspaces.directory), "workspaces": workspaces.list()}

    @app.get("/api/workspaces/{name}")
    def api_workspace_get(name: str):
        try:
            doc = workspaces.get(name)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except (OSError, json.JSONDecodeError) as exc:
            raise HTTPException(422, f"cannot read workspace {name!r}: {exc}")
        if doc is None:
            raise HTTPException(404, f"no saved workspace {name!r}")
        return doc

    @app.put("/api/workspaces/{name}")
    def api_workspace_put(name: str, workspace: dict = Body(..., embed=True)):
        try:
            return workspaces.put(name, workspace)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except OSError as exc:
            raise HTTPException(500, f"cannot save workspace {name!r}: {exc}")

    @app.delete("/api/workspaces/{name}")
    def api_workspace_delete(name: str):
        try:
            gone = workspaces.delete(name)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not gone:
            raise HTTPException(404, f"no saved workspace {name!r}")
        return {"deleted": name}

    # -- frontend ------------------------------------------------------------
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html", headers=_REVALIDATE)

    if STATIC_DIR.is_dir():
        app.mount("/static", _RevalidatingStatic(directory=str(STATIC_DIR)), name="static")

    @app.exception_handler(Exception)
    async def _unhandled(request, exc):  # pragma: no cover - safety net
        log.exception("unhandled error on %s", request.url.path)
        return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})

    return app
