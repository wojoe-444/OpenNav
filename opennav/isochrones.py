"""Travel-time isochrones (drive-time polygons) from OpenNav's local engine.

    from opennav.isochrones import isochrones
    fc = isochrones([[33.75, -84.39]], [10, 20, 30], "2026-11-18T08:00:00-05:00")

Everything here is a prediction from OpenNav's modeled time-of-day traffic, not observed traffic.

How a polygon is made. `opennav.engine.reachability.reachable_edges` streams the road segments
reachable within the largest threshold as numpy chunks of shape (N, 6):
`[lat1, lon1, seconds1, lat2, lon2, seconds2]` (seconds increase along each segment). Those are
sampled (vectorised) onto a local equirectangular grid, keeping the earliest arrival per cell. Each
cell is then widened by a small footprint (a minimum filter over the time grid), a threshold is a
`time <= minutes * 60` mask, and the mask is polygonised by merging its runs of cells into boxes
and unioning them. No per-edge buffering and no convex hull: unreachable gaps and holes (lakes,
parks, roads that are not connected) stay as gaps and holes. Because every threshold is cut from
the same time grid, the polygons are cumulative (each contains the smaller ones) by construction.

The result is an approximation: reachable roads are widened by roughly `buffer_m` metres on a grid
of `cell_m` metres, and both are reported in `warnings`. It uses only the prebuilt graph of an
already-built region and never downloads or rebuilds anything.
"""
from __future__ import annotations

import importlib
import json
import math
from datetime import datetime
from typing import Any, Iterable, Sequence

import numpy as np

DIRECTIONS = ("outbound", "inbound")
MODES = ("individual", "union", "intersection")
PROFILES = ("car",)

MAX_ORIGINS = 100
MAX_THRESHOLDS = 24
MAX_MINUTES = 360.0
MAX_POINTS = 100_000

MIN_CELL_M = 50.0          # finest grid cell
MAX_GRID_SIDE = 1600       # cells per side before the cell is coarsened
BUFFER_CELLS = 1.5         # reachable roads are widened by this many cells
SAMPLE_STEP_CELLS = 0.7    # spacing of samples along a segment, in cells
CHUNK_SAMPLES = 2_000_000  # most samples held in memory at once
CLIP_MARGIN_M = 500.0      # reach this close to the graph's edge counts as clipped
SIMPLIFY_CELLS = 0.25      # vertex-thinning tolerance, in cells (drops collinear points only)
COORD_PRECISION = 1e-6     # degrees (~0.1 m)

_M_PER_DEG_LAT = 111_132.0
_M_PER_DEG_LON = 111_320.0

NOTE = "Modeled predictions from OpenNav's local traffic model, not observed traffic."


class IsochroneError(ValueError):
    """A request that cannot be answered (bad input, or no prebuilt graph for the area)."""


# ----------------------------------------------------------------------------- validation

def _finite_number(v, name: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float, np.integer, np.floating)):
        raise IsochroneError(f"{name} must be a number, got {v!r}")
    f = float(v)
    if not math.isfinite(f):
        raise IsochroneError(f"{name} must be finite, got {v!r}")
    return f


def _origins(origins) -> list[tuple[float, float]]:
    if isinstance(origins, (str, bytes)) or not isinstance(origins, Iterable):
        raise IsochroneError("origins must be a list of [lat, lon] pairs")
    out = []
    for i, o in enumerate(origins):
        if isinstance(o, (str, bytes)) or not isinstance(o, Iterable):
            raise IsochroneError(f"origins[{i}] must be a [lat, lon] pair, got {o!r}")
        o = list(o)
        if len(o) != 2:
            raise IsochroneError(f"origins[{i}] must be a [lat, lon] pair, got {o!r}")
        lat, lon = _finite_number(o[0], f"origins[{i}] latitude"), _finite_number(o[1], f"origins[{i}] longitude")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise IsochroneError(f"origins[{i}] is out of range (lat -90..90, lon -180..180): {o!r}")
        out.append((lat, lon))
    if not out:
        raise IsochroneError("origins must contain at least one [lat, lon] pair")
    if len(out) > MAX_ORIGINS:
        raise IsochroneError(f"at most {MAX_ORIGINS} origins are supported, got {len(out)}")
    return out


def _thresholds(thresholds) -> list[float]:
    if isinstance(thresholds, (str, bytes)) or not isinstance(thresholds, Iterable):
        raise IsochroneError("thresholds must be a list of positive minutes")
    vals = [_finite_number(t, f"thresholds[{i}]") for i, t in enumerate(thresholds)]
    if not vals:
        raise IsochroneError("thresholds must contain at least one value")
    for v in vals:
        if v <= 0:
            raise IsochroneError(f"thresholds must be positive minutes, got {v:g}")
        if v > MAX_MINUTES:
            raise IsochroneError(f"thresholds above {MAX_MINUTES:g} minutes are not supported, got {v:g}")
    vals = sorted(set(vals))
    if len(vals) > MAX_THRESHOLDS:
        raise IsochroneError(f"at most {MAX_THRESHOLDS} distinct thresholds are supported, got {len(vals)}")
    return vals


def _departure(departure) -> datetime:
    if isinstance(departure, str):
        text = departure.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            raise IsochroneError(f"departure must be an ISO 8601 time with a UTC offset, got {departure!r}") from None
    elif isinstance(departure, datetime):
        dt = departure
    else:
        raise IsochroneError("departure must be an offset-aware ISO 8601 string or datetime")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise IsochroneError(f"departure must include a UTC offset (e.g. 2026-11-18T08:00:00-05:00), got {departure!r}")
    return dt


def _points(points) -> np.ndarray:
    """GeoJSON Point FeatureCollection -> (n, 2) array of [lon, lat]."""
    if points is None:
        return np.empty((0, 2))
    if not isinstance(points, dict) or points.get("type") != "FeatureCollection" \
            or not isinstance(points.get("features"), list):
        raise IsochroneError("points must be a GeoJSON FeatureCollection of Point features")
    feats = points["features"]
    if len(feats) > MAX_POINTS:
        raise IsochroneError(f"at most {MAX_POINTS} points are supported, got {len(feats)}")
    out = np.empty((len(feats), 2))
    for i, f in enumerate(feats):
        geom = f.get("geometry") if isinstance(f, dict) else None
        if not isinstance(geom, dict) or geom.get("type") != "Point":
            raise IsochroneError(f"points.features[{i}] must be a Point feature")
        c = geom.get("coordinates")
        if not isinstance(c, (list, tuple)) or len(c) < 2:
            raise IsochroneError(f"points.features[{i}] has no [lon, lat] coordinates")
        lon, lat = _finite_number(c[0], f"points.features[{i}] longitude"), _finite_number(c[1], f"points.features[{i}] latitude")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise IsochroneError(f"points.features[{i}] is out of range: {list(c)!r}")
        out[i] = lon, lat
    return out


# ----------------------------------------------------------------------------- engine

def _offline_engine(origins: list[tuple[float, float]]):
    """The engine for the region covering `origins`, from its prebuilt graph only.

    Never calls `ensure_region`: no download, no rebuild (even when graph.py is newer than the pickle).
    """
    from .data.regions import region_dir, region_for
    from . import engine as engine_mod
    try:
        region = region_for(origins)
    except ValueError as e:
        raise IsochroneError(str(e)) from None
    cached = engine_mod._LOADED.get(region)
    if cached is not None:
        return cached
    path = region_dir(region) / "graph.pkl"
    if not path.exists():
        raise IsochroneError(f"the road graph for region {region!r} has not been built ({path} is missing); "
                             "isochrones only use a prebuilt graph and never download or rebuild one")
    eng = engine_mod.Engine(engine_mod.RoadGraph.load(path))
    engine_mod._LOADED[region] = eng
    return eng


class _Grid:
    """A local equirectangular grid (metres) covering the graph's bounding box."""

    def __init__(self, lat_min: float, lat_max: float, lon_min: float, lon_max: float):
        self.lat0 = (lat_min + lat_max) / 2
        self.lon0 = lon_min
        self.kx = _M_PER_DEG_LON * math.cos(math.radians(self.lat0))
        self.ky = _M_PER_DEG_LAT
        w = (lon_max - lon_min) * self.kx
        h = (lat_max - lat_min) * self.ky
        self.cell = max(MIN_CELL_M, max(w, h) / MAX_GRID_SIDE)
        pad = (math.ceil(BUFFER_CELLS) + 2) * self.cell
        self.x0 = -pad
        self.y0 = (lat_min - self.lat0) * self.ky - pad
        self.nx = int(math.ceil((w + 2 * pad) / self.cell))
        self.ny = int(math.ceil((h + 2 * pad) / self.cell))
        self.width_m, self.height_m = w, h
        self.clip_margin = max(2 * self.cell, min(CLIP_MARGIN_M, 0.02 * max(w, h)))

    def xy(self, lat, lon):
        return (np.asarray(lon) - self.lon0) * self.kx, (np.asarray(lat) - self.lat0) * self.ky

    def lonlat(self, x, y):
        return x / self.kx + self.lon0, y / self.ky + self.lat0

    @property
    def buffer_m(self) -> float:
        return BUFFER_CELLS * self.cell

    def footprint(self) -> np.ndarray:
        r = int(math.ceil(BUFFER_CELLS))
        yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
        return (xx * xx + yy * yy) <= BUFFER_CELLS * BUFFER_CELLS + 1e-9


def _engine_bounds(engine) -> tuple[float, float, float, float]:
    g = getattr(engine, "graph", None)
    try:
        lat, lon = np.asarray(g.node_lat, dtype=float), np.asarray(g.node_lon, dtype=float)
    except AttributeError:
        raise IsochroneError("engine has no road graph (node_lat / node_lon)") from None
    if lat.size == 0:
        raise IsochroneError("the engine's road graph is empty")
    return float(lat.min()), float(lat.max()), float(lon.min()), float(lon.max())


# ----------------------------------------------------------------------------- rasterising

def _splat(grid: _Grid, tgrid: np.ndarray, seg: np.ndarray, limit_s: float, boundary: list) -> int:
    """Min-splat one (N, 6) chunk of segments into `tgrid`; returns samples dropped outside the grid.

    `boundary` is [earliest arrival near the graph's edge] (a one-element list, updated in place).
    """
    s1, s2 = seg[:, 2], seg[:, 5]
    keep = np.isfinite(seg).all(axis=1) & (np.minimum(s1, s2) <= limit_s)
    if not keep.all():
        seg = seg[keep]
    if not len(seg):
        return 0
    x1, y1 = grid.xy(seg[:, 0], seg[:, 1])
    x2, y2 = grid.xy(seg[:, 3], seg[:, 4])
    ta, tb = seg[:, 2], seg[:, 5]
    length = np.hypot(x2 - x1, y2 - y1)
    step = SAMPLE_STEP_CELLS * grid.cell
    n = np.ceil(length / step).astype(np.int64) + 1
    # Bound memory: split the chunk so each piece makes at most CHUNK_SAMPLES samples.
    csum = np.cumsum(n)
    cuts = np.searchsorted(csum, np.arange(CHUNK_SAMPLES, csum[-1] + CHUNK_SAMPLES, CHUNK_SAMPLES), side="right")
    bounds = sorted({0, len(n), *[int(c) for c in cuts if 0 < c < len(n)]})
    dropped = 0
    for a, b in zip(bounds, bounds[1:]):
        nn = n[a:b]
        total = int(nn.sum())
        seg_of = np.repeat(np.arange(a, b), nn)
        start = np.cumsum(nn) - nn
        k = np.arange(total) - np.repeat(start, nn)
        frac = k / np.maximum(nn - 1, 1)[seg_of - a]
        t = ta[seg_of] + frac * (tb[seg_of] - ta[seg_of])
        ok = t <= limit_s
        x = x1[seg_of] + frac * (x2[seg_of] - x1[seg_of])
        y = y1[seg_of] + frac * (y2[seg_of] - y1[seg_of])
        ix = np.floor((x - grid.x0) / grid.cell).astype(np.int64)
        iy = np.floor((y - grid.y0) / grid.cell).astype(np.int64)
        inside = (ix >= 0) & (ix < grid.nx) & (iy >= 0) & (iy < grid.ny)
        dropped += int((ok & ~inside).sum())
        ok &= inside
        if not ok.any():
            continue
        ix, iy, t = ix[ok], iy[ok], t[ok]
        np.minimum.at(tgrid.ravel(), iy * grid.nx + ix, t.astype(np.float32))
        # earliest arrival close to the edge of the road network (the region may clip the reach)
        xx, yy = x[ok], y[ok]
        edge = _near_edge(grid, xx, yy)
        if edge.any():
            boundary[0] = min(boundary[0], float(t[edge].min()))
    return dropped


def _near_edge(grid: _Grid, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    m = grid.clip_margin
    pad = (math.ceil(BUFFER_CELLS) + 2) * grid.cell
    ymin = grid.y0 + pad
    return (x < m) | (x > grid.width_m - m) | (y < ymin + m) | (y > ymin + grid.height_m - m)


def _run_polygons(mask: np.ndarray, grid: _Grid):
    """Boolean mask -> shapely (Multi)Polygon in grid metres, or None when empty."""
    import shapely
    if not mask.any():
        return None
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    r0, r1, c0, c1 = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1
    sub = mask[r0:r1, c0:c1]
    padded = np.zeros((sub.shape[0], sub.shape[1] + 2), dtype=np.int8)
    padded[:, 1:-1] = sub
    d = np.diff(padded, axis=1)
    iy, xs = np.nonzero(d == 1)
    _, xe = np.nonzero(d == -1)          # row-major order pairs each run's start with its end
    order = np.lexsort((iy, xe, xs))
    iy, xs, xe = iy[order], xs[order], xe[order]
    new = np.ones(len(iy), dtype=bool)
    new[1:] = (xs[1:] != xs[:-1]) | (xe[1:] != xe[:-1]) | (iy[1:] != iy[:-1] + 1)
    first = np.flatnonzero(new)
    last = np.append(first[1:], len(iy)) - 1
    x_lo = grid.x0 + (xs[first] + c0) * grid.cell
    x_hi = grid.x0 + (xe[first] + c0) * grid.cell
    y_lo = grid.y0 + (iy[first] + r0) * grid.cell
    y_hi = grid.y0 + (iy[last] + 1 + r0) * grid.cell
    poly = shapely.union_all(shapely.box(x_lo, y_lo, x_hi, y_hi))
    return shapely.simplify(poly, SIMPLIFY_CELLS * grid.cell, preserve_topology=True)


def _to_lonlat(geom, grid: _Grid):
    """Grid metres -> valid, RFC 7946-oriented lon/lat (Multi)Polygon, or None when empty."""
    import shapely
    from shapely.geometry import MultiPolygon, Polygon
    from shapely.geometry.polygon import orient

    def tf(xy):
        lon, lat = grid.lonlat(xy[:, 0], xy[:, 1])
        return np.column_stack([lon, lat])

    g = shapely.transform(geom, tf)
    g = shapely.set_precision(g, COORD_PRECISION)
    if not g.is_valid:
        g = shapely.make_valid(g)
    parts = [p for p in getattr(g, "geoms", [g]) if isinstance(p, Polygon) and not p.is_empty]
    if not parts:
        return None
    parts = [orient(p, 1.0) for p in parts]
    return parts[0] if len(parts) == 1 else MultiPolygon(parts)


# ----------------------------------------------------------------------------- public API

def isochrones(origins, thresholds, departure, *, direction: str = "outbound", traffic: bool = True,
               mode: str = "individual", profile: str = "car", points=None, engine=None) -> dict[str, Any]:
    """Cumulative travel-time polygons around `origins`, as a GeoJSON FeatureCollection.

    origins     [[lat, lon], ...]
    thresholds  positive minutes; one polygon per threshold, each containing the smaller ones
    departure   offset-aware ISO 8601 string or datetime; its wall-clock time drives the traffic model
    direction   "outbound" (travel away from the origin) or "inbound" (travel toward it)
    mode        "individual": one polygon per origin and threshold (origin_index = 0-based)
                "union": reachable from any origin (origin_index null)
                "intersection": reachable from every origin (origin_index null)
    points      optional GeoJSON FeatureCollection of Points to classify

    Each feature has properties `minutes, origin_index, mode, direction, departure, traffic`. Empty
    polygons are omitted. Top level extras: `warnings` (strings: the approximation, regional
    clipping) and `point_bands`: one `{point_index, origin_index, minutes}` per point and output
    group, where `minutes` is the smallest threshold whose polygon covers the point, else null.
    Raises IsochroneError (a ValueError) for bad input or when the region's graph is not prebuilt.
    """
    import shapely
    from scipy import ndimage

    if direction not in DIRECTIONS:
        raise IsochroneError(f"direction must be one of {', '.join(DIRECTIONS)}, got {direction!r}")
    if mode not in MODES:
        raise IsochroneError(f"mode must be one of {', '.join(MODES)}, got {mode!r}")
    if profile not in PROFILES:
        raise IsochroneError(f"unsupported profile {profile!r}; only {', '.join(PROFILES)} is available")
    if not isinstance(traffic, (bool, np.bool_)):
        raise IsochroneError(f"traffic must be true or false, got {traffic!r}")
    traffic = bool(traffic)
    origin_list = _origins(origins)
    minutes = _thresholds(thresholds)
    when = _departure(departure)
    pts = _points(points)

    eng = engine if engine is not None else _offline_engine(origin_list)
    lat_min, lat_max, lon_min, lon_max = _engine_bounds(eng)
    for i, (lat, lon) in enumerate(origin_list):
        if not (lat_min <= lat <= lat_max and lon_min <= lon <= lon_max):
            raise IsochroneError(f"origins[{i}] ({lat:g}, {lon:g}) is outside the road network's coverage")

    reach = importlib.import_module("opennav.engine.reachability")
    grid = _Grid(lat_min, lat_max, lon_min, lon_max)
    foot = grid.footprint()
    limit_s = max(minutes) * 60.0
    thresholds_s = np.array(minutes, dtype=np.float32) * 60.0

    warnings: list[str] = [
        f"Approximate: reachable roads are widened by about {grid.buffer_m:.0f} m on a {grid.cell:.0f} m grid, "
        "so edges are generalised and narrow gaps between roads fill in. " + NOTE]
    clipped: list[tuple[int, list[float]]] = []
    empty_origins: list[int] = []
    dropped = 0

    agg = np.full((grid.ny, grid.nx), np.inf, dtype=np.float32)     # union: min raw time; intersection: max
    if mode == "intersection":
        agg[:] = -np.inf
    groups: list[tuple[int | None, np.ndarray]] = []                # (origin_index, widened time grid)

    for oi, (lat, lon) in enumerate(origin_list):
        tgrid = np.full((grid.ny, grid.nx), np.inf, dtype=np.float32)
        boundary = [math.inf]
        for chunk in reach.reachable_edges(eng, (lat, lon), when, limit_s, direction=direction, traffic=traffic):
            arr = np.asarray(chunk, dtype=np.float64)
            if arr.size == 0:
                continue
            if arr.ndim != 2 or arr.shape[1] != 6:
                raise IsochroneError(f"reachable_edges must yield (N, 6) arrays, got shape {arr.shape}")
            dropped += _splat(grid, tgrid, arr, limit_s, boundary)
        if not np.isfinite(tgrid).any():
            empty_origins.append(oi)
        if boundary[0] < math.inf:
            hit = [m for m in minutes if m * 60.0 >= boundary[0]]
            if hit:
                clipped.append((oi, hit))
        if mode == "individual":
            groups.append((oi, ndimage.minimum_filter(tgrid, footprint=foot, mode="constant", cval=np.inf)))
        elif mode == "union":
            np.minimum(agg, tgrid, out=agg)
        else:
            np.maximum(agg, ndimage.minimum_filter(tgrid, footprint=foot, mode="constant", cval=np.inf), out=agg)
    if mode == "union":
        groups.append((None, ndimage.minimum_filter(agg, footprint=foot, mode="constant", cval=np.inf)))
    elif mode == "intersection":
        groups.append((None, agg))

    if empty_origins:
        warnings.append("No roads were reached from origin" + ("s " if len(empty_origins) > 1 else " ")
                        + ", ".join(str(i) for i in empty_origins) + " (0-based); it has no polygon.")
    if clipped:
        parts = "; ".join(f"origin {i}: {', '.join(f'{m:g}' for m in hit)} min" for i, hit in clipped)
        warnings.append("Reach touches the edge of the region's road network and is clipped there, so areas "
                        f"beyond it are missing from these polygons ({parts}).")
    if dropped:
        warnings.append(f"{dropped} reachable samples fell outside the road network's bounds and were ignored.")

    departure_text = when.isoformat()
    features: list[dict] = []
    group_polys: list[tuple[int | None, list[tuple[float, Any]]]] = []
    for oi, tg in groups:
        polys: list[tuple[float, Any]] = []
        for m, ts in zip(minutes, thresholds_s):
            geom = _run_polygons(tg <= ts, grid)
            ll = None if geom is None else _to_lonlat(geom, grid)
            if ll is None:
                continue
            polys.append((m, ll))
            features.append({
                "type": "Feature",
                "geometry": json.loads(shapely.to_geojson(ll)),
                "properties": {"minutes": int(m) if float(m).is_integer() else m, "origin_index": oi,
                               "mode": mode, "direction": direction, "departure": departure_text,
                               "traffic": traffic},
            })
        group_polys.append((oi, polys))

    point_bands: list[dict] = []
    if len(pts):
        bands = {}
        for oi, polys in group_polys:
            band = np.full(len(pts), np.nan)
            for m, ll in reversed(polys):                      # largest first so the smallest wins
                hit = shapely.intersects_xy(ll, pts[:, 0], pts[:, 1])
                band[hit] = m
            bands[oi] = band
        for pi in range(len(pts)):
            for oi, _ in group_polys:
                v = bands[oi][pi]
                point_bands.append({"point_index": pi, "origin_index": oi,
                                    "minutes": None if np.isnan(v) else (int(v) if float(v).is_integer() else float(v))})

    return {"type": "FeatureCollection", "features": features, "warnings": warnings, "point_bands": point_bands}
