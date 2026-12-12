"""Optional pandas, Polars and GeoPandas adapters for `Region.matrix`, `Region.iter_matrix` and `Trip` (#79).

    import opennav as nav
    from opennav import frames

    atl = nav.open("atlanta")
    stores = pd.DataFrame({"store": ["a", "b"], "lat": [...], "lon": [...]}).set_index("store")
    homes = gpd.read_file("homes.gpkg")                         # any CRS; reprojected to EPSG:4326

    df = frames.matrix_frame(atl, stores, homes, depart="wed 08:00")          # long pandas table
    for part in frames.iter_matrix_frames(atl, stores, homes, backend="polars", chunk_rows=32):
        part.write_parquet(...)                                                  # one bounded frame per chunk
    frames.trips_frame(trips, backend="geopandas")                             # routes as LineStrings

None of pandas, Polars, GeoPandas or pyproj is a dependency of OpenNav: each is imported only by the
function that needs it, and a missing one raises ImportError naming the package. `import opennav` and
`import opennav.frames` import none of them.

Conventions (see docs/dataframes.md):

* Coordinates are WGS84 latitude/longitude. Table inputs name their columns (`lat=`, `lon=`), so order is
  never guessed; GeoDataFrames use point geometry (x = lon, y = lat) after reprojection to EPSG:4326, and
  one with no CRS is refused rather than assumed.
* Row IDs: the pandas index, a column (`id=`), or the row position for Polars. They are carried to every
  output row unchanged, duplicates included; outputs are in input order (origin-major).
* Units are in the column names: `distance_m` (meters) and `duration_s` (seconds), the same numbers as
  `Matrix` / `Trip`. Nothing is rounded or converted.
* A cell or trip with no route has a `status` other than "ok", its message in `error`, and a missing
  distance and duration: NaN in pandas/GeoPandas, null in Polars. A missing input coordinate is an error
  naming the row, raised before any routing, just like a bad coordinate passed to `Region.matrix`.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Iterator, Sequence

import numpy as np

__all__ = ["BACKENDS", "matrix_frame", "iter_matrix_frames", "points_from_frame", "route_frame",
           "to_frame", "trips_frame"]

BACKENDS = ("pandas", "polars", "geopandas")
WGS84 = "EPSG:4326"
_PIP = {"pandas": "pandas", "polars": "polars", "geopandas": "geopandas", "shapely": "shapely"}


def _need(module: str):
    """Import an optional library, or raise ImportError saying how to get it."""
    import importlib
    try:
        return importlib.import_module(module)
    except ImportError as e:
        raise ImportError(f"opennav.frames needs the optional package {_PIP.get(module, module)!r} for this; "
                          f"install it with `pip install {_PIP.get(module, module)}`") from e


def _check_backend(backend: str) -> str:
    if backend not in BACKENDS:
        raise ValueError(f"backend must be one of {BACKENDS}, not {backend!r}")
    return backend


def _kind(frame: Any) -> str:
    """'geopandas', 'pandas' or 'polars' for a supported frame, without importing anything."""
    mod = type(frame).__module__.split(".")[0]
    names = {c.__name__ for c in type(frame).__mro__}
    if mod == "geopandas" or "GeoDataFrame" in names:
        return "geopandas"
    if mod == "pandas" and "DataFrame" in names:
        return "pandas"
    if mod == "polars" and "DataFrame" in names:
        return "polars"
    if mod == "polars" and "LazyFrame" in names:
        raise TypeError("collect() the Polars LazyFrame first: points are resolved eagerly")
    raise TypeError(f"expected a pandas, Polars or GeoPandas DataFrame, not {type(frame).__name__}")


# ---- inputs
def points_from_frame(frame: Any, *, lat: str = "lat", lon: str = "lon", id: str | None = None,
                      name: str = "points") -> tuple[list, list[tuple[float, float]]]:
    """(ids, [(lat, lon), ...]) from a pandas, Polars or GeoPandas frame, in row order.

    pandas/Polars read the `lat`/`lon` columns. A GeoDataFrame uses its point geometry, reprojected to
    EPSG:4326 (a frame without a CRS is refused); if it has no geometry column, its `lat`/`lon` columns.
    IDs come from column `id` if given, else the pandas index, else the row position (Polars).
    Missing, non-numeric or non-point values raise ValueError naming the row and its ID."""
    kind = _kind(frame)
    n = frame.height if kind == "polars" else len(frame)
    if id is not None:
        if id not in frame.columns:
            raise KeyError(f"{name}: no id column {id!r} (columns: {list(frame.columns)})")
        ids = frame[id].to_list()
    elif kind == "polars":
        ids = list(range(n))
    else:
        ids = frame.index.to_list()

    if kind == "geopandas" and _has_geometry(frame):
        lats, lons = _geometry_latlon(frame, ids, name)
    else:
        for col in (lat, lon):
            if col not in frame.columns:
                raise KeyError(f"{name}: no {col!r} column (columns: {list(frame.columns)}); "
                               f"pass lat=/lon= to name the coordinate columns")
        lats, lons = frame[lat].to_list(), frame[lon].to_list()

    points = []
    for k in range(n):
        try:
            y, x = _number(lats[k]), _number(lons[k])
        except (TypeError, ValueError):
            raise ValueError(f"{name} row {k} (id {ids[k]!r}): lat/lon must be numbers, got "
                             f"{lats[k]!r}, {lons[k]!r}") from None
        if y is None or x is None:
            raise ValueError(f"{name} row {k} (id {ids[k]!r}): missing coordinate (lat={lats[k]!r}, "
                             f"lon={lons[k]!r}); drop or fill the row first")
        points.append((y, x))
    return ids, points


def _number(v) -> float | None:
    if v is None:
        return None
    f = float(v)
    return None if math.isnan(f) else f


def _has_geometry(gdf) -> bool:
    try:
        return gdf.geometry is not None
    except AttributeError:  # a GeoDataFrame with no active geometry column
        return False


def _geometry_latlon(gdf, ids, name):
    if gdf.crs is None:
        raise ValueError(f"{name}: GeoDataFrame has no CRS; set one (gdf.set_crs(...)) so coordinates "
                         f"can be read as WGS84 lat/lon")
    geo = gdf.geometry
    if not geo.crs.equals(WGS84):
        from pyproj import network
        if network.is_network_enabled():
            raise ValueError(f"{name}: disable PROJ networking before reprojection "
                             "(pyproj.network.set_network_enabled(False)) or supply EPSG:4326 points")
        geo = geo.to_crs(WGS84)
    lats, lons = [], []
    for k, g in enumerate(geo):
        if g is None or g.is_empty:
            lats.append(None)
            lons.append(None)
            continue
        if g.geom_type != "Point":
            raise ValueError(f"{name} row {k} (id {ids[k]!r}): geometry must be a Point, not {g.geom_type}")
        lats.append(g.y)
        lons.append(g.x)
    return lats, lons


def _places(places: Any, *, lat: str, lon: str, id: str | None, name: str) -> tuple[list | None, list]:
    """(ids or None, places) for a frame or for any plain list `Region.matrix` accepts."""
    if places is None:
        return None, None
    try:
        _kind(places)
    except TypeError:
        return None, list(places)  # a list of places: Region.resolve validates them
    return points_from_frame(places, lat=lat, lon=lon, id=id, name=name)


# ---- matrix outputs
def to_frame(block, *, backend: str = "pandas", origin_ids: Sequence | None = None,
             destination_ids: Sequence | None = None, geometry: bool = True,
             points: tuple[Sequence, Sequence] | None = None):
    """A `Matrix` or `MatrixChunk` as a long table: one row per cell, row-major (origin, then destination).

    Columns: origin_index, destination_index, [origin_id, destination_id,] status, distance_m (meters),
    duration_s (seconds), error. Indices are global (a chunk's rows keep their place in the whole
    matrix). `origin_ids`/`destination_ids` cover the whole matrix and are looked up by those indices.
    Failed cells: status != "ok", message in `error`, NaN (pandas/GeoPandas) or null (Polars) values.
    With backend="geopandas" and `geometry`, each row gets a straight origin->destination LineString
    in EPSG:4326 (a desire line, not the route). A `Matrix` carries its points; for a chunk pass
    `points=(origins, destinations)` as resolved (lat, lon) pairs for the whole matrix."""
    _check_backend(backend)
    from .matrix import STATUSES
    rows, m = block.shape
    o_idx = np.repeat(np.arange(block.origin_start, block.origin_start + rows, dtype=np.int64), m)
    d_idx = np.tile(np.arange(m, dtype=np.int64), rows)
    status = block.status.reshape(-1)
    errors: list = [None] * (rows * m)
    for (i, j), msg in block.errors.items():
        errors[(i - block.origin_start) * m + j] = msg
    cols: dict[str, Any] = {"origin_index": o_idx, "destination_index": d_idx}
    if origin_ids is not None:
        _check_len("origin_ids", origin_ids, block.origin_start + rows, at_least=True)
        cols["origin_id"] = _take(origin_ids, o_idx)
    if destination_ids is not None:
        _check_len("destination_ids", destination_ids, m)
        cols["destination_id"] = _take(destination_ids, d_idx)
    dist = block.distance_m.reshape(-1)
    dur = block.duration_s.reshape(-1)

    if backend == "polars":
        pl = _need("polars")
        ok = status == "ok"
        df = pl.DataFrame({
            **{k: _pl_series(pl, k, v) for k, v in cols.items()},
            "status": pl.Series("status", status.tolist(), dtype=pl.Enum(list(STATUSES))),
            "distance_m": pl.Series("distance_m", dist).set(pl.Series(~ok), None),
            "duration_s": pl.Series("duration_s", dur).set(pl.Series(~ok), None),
            "error": pl.Series("error", errors, dtype=pl.String),
        })
        return df

    pd = _need("pandas")
    df = pd.DataFrame({**cols,
                       "status": pd.Categorical(status, categories=list(STATUSES)),
                       "distance_m": dist, "duration_s": dur,
                       "error": pd.Series(errors, dtype=object)})
    departure = getattr(block, "departure", None)
    df.attrs.update({"distance_unit": "m", "duration_unit": "s", "crs": WGS84,
                     "departure": None if departure is None else departure.isoformat()})
    if backend == "pandas":
        return df
    gpd = _need("geopandas")
    shapely = _need("shapely")
    geom = None
    if geometry:
        if points is None:
            if not hasattr(block, "origins"):
                raise ValueError("desire-line geometry for a chunk needs points=(origins, destinations); "
                                 "or pass geometry=False")
            points = (block.origins, block.destinations)
        o = np.asarray(points[0], dtype=float).reshape(-1, 2)
        d = np.asarray(points[1], dtype=float).reshape(-1, 2)
        coords = np.stack([o[o_idx][:, ::-1], d[d_idx][:, ::-1]], axis=1)  # (lon, lat) pairs
        geom = shapely.linestrings(coords)
    return gpd.GeoDataFrame(df, geometry=geom, crs=WGS84 if geom is not None else None)


def _pl_series(pl, name, values):
    """A Polars column holding `values` exactly: inferred when Polars can store them losslessly,
    else an Object column (mixed types or tuples, which Polars would otherwise coerce)."""
    if any(isinstance(v, tuple) for v in values):  # Polars would turn tuples into lists
        return pl.Series(name, values, dtype=pl.Object)
    try:
        return pl.Series(name, values, strict=True)
    except Exception:  # noqa: BLE001 - polars raises several types for mixed values
        return pl.Series(name, values, dtype=pl.Object)


def _check_len(label, ids, n, at_least=False):
    got = len(ids)
    if got < n if at_least else got != n:
        raise ValueError(f"{label} has {got} entries for {n} {'rows' if 'origin' in label else 'columns'}")


def _id_array(ids: Sequence) -> np.ndarray:
    """IDs as a 1-D object array, values untouched (tuples stay tuples). Built once per matrix."""
    if isinstance(ids, np.ndarray) and ids.dtype == object and ids.ndim == 1:
        return ids
    if hasattr(ids, "to_list"):  # pandas Index/Series, Polars Series: keep the values as written
        ids = ids.to_list()
    ids = list(ids)
    out = np.empty(len(ids), dtype=object)
    out[:] = ids
    return out


def _take(ids: Sequence, idx: np.ndarray) -> list:
    return _id_array(ids)[idx].tolist()


def matrix_frame(region, origins, destinations=None, depart=None, *, backend: str = "pandas",
                 lat: str = "lat", lon: str = "lon", id: str | None = None,
                 origin_ids: Sequence | None = None, destination_ids: Sequence | None = None,
                 chunk_rows: int = 64, alternatives: bool = False, geometry: bool = True):
    """`region.matrix(origins, destinations, depart)` as a long table (see `to_frame`).

    `origins`/`destinations` may be frames (read with `points_from_frame`; their IDs become
    origin_id/destination_id) or any list `Region.matrix` accepts. `destinations=None` is the square
    origins x origins matrix. Limited to `opennav.matrix.MAX_MATRIX_CELLS` like `Region.matrix`; the
    table adds roughly 60-100 bytes per cell on top of it, so stream big ones with `iter_matrix_frames`."""
    _check_backend(backend)
    o_ids, o_pts, d_ids, d_pts = _matrix_args(origins, destinations, lat, lon, id, origin_ids, destination_ids)
    m = region.matrix(o_pts, d_pts, depart, chunk_rows=chunk_rows, alternatives=alternatives)
    return to_frame(m, backend=backend, origin_ids=o_ids, destination_ids=d_ids, geometry=geometry)


def iter_matrix_frames(region, origins, destinations=None, depart=None, *, backend: str = "pandas",
                       lat: str = "lat", lon: str = "lon", id: str | None = None,
                       origin_ids: Sequence | None = None, destination_ids: Sequence | None = None,
                       chunk_rows: int = 64, alternatives: bool = False) -> Iterator:
    """Stream `region.iter_matrix(...)` as one long table per chunk (see `to_frame`), in origin order.

    Each frame holds the cells of at most `chunk_rows` whole origin rows; only the chunk being consumed
    is routed or held, so memory depends on `chunk_rows` x destinations, not on the number of origins.
    Concatenating every frame gives exactly `matrix_frame(...)`. Every input is validated before the
    first chunk is routed. GeoPandas frames carry the same desire lines as `matrix_frame`."""
    _check_backend(backend)
    o_ids, o_pts, d_ids, d_pts = _matrix_args(origins, destinations, lat, lon, id, origin_ids, destination_ids)
    o_pts = [_resolve(region, p, "origins", k) for k, p in enumerate(o_pts)]
    d_pts = o_pts if d_pts is None else [_resolve(region, p, "destinations", k) for k, p in enumerate(d_pts)]
    chunks = region.iter_matrix(o_pts, d_pts, depart, chunk_rows=chunk_rows, alternatives=alternatives)
    return _frames(chunks, backend, o_ids, d_ids, (o_pts, d_pts))


def _frames(chunks, backend, o_ids, d_ids, points):
    for c in chunks:
        yield to_frame(c, backend=backend, origin_ids=o_ids, destination_ids=d_ids, points=points)


def _matrix_args(origins, destinations, lat, lon, id, origin_ids, destination_ids):
    o_ids, o_pts = _places(origins, lat=lat, lon=lon, id=id, name="origins")
    if destinations is None:
        d_ids, d_pts = o_ids, None
        destination_ids = origin_ids if destination_ids is None else destination_ids
    else:
        d_ids, d_pts = _places(destinations, lat=lat, lon=lon, id=id, name="destinations")
    o_ids = o_ids if origin_ids is None else origin_ids
    d_ids = d_ids if destination_ids is None else destination_ids
    o_ids = None if o_ids is None else _id_array(o_ids)
    d_ids = None if d_ids is None else _id_array(d_ids)
    if o_ids is not None:
        _check_len("origin_ids", o_ids, len(o_pts))
    if d_ids is not None:
        _check_len("destination_ids", d_ids, len(o_pts if d_pts is None else d_pts))
    return o_ids, o_pts, d_ids, d_pts


# ---- trips
_TRIP_COLUMNS = ("status", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure",
                 "distance_m", "duration_s", "static_duration_s", "traffic_delay_s", "summary",
                 "alternatives", "error")


def _trip_row(trip) -> dict:
    best = trip.result.best
    return {"status": "ok", "origin_lat": trip.origin.lat, "origin_lon": trip.origin.lon,
            "destination_lat": trip.destination.lat, "destination_lon": trip.destination.lon,
            "departure": trip.departure, "distance_m": float(best.distance_m),
            "duration_s": float(best.duration_s),
            "static_duration_s": None if best.static_duration_s is None else float(best.static_duration_s),
            "traffic_delay_s": None if best.traffic_delay_s is None else float(best.traffic_delay_s),
            "summary": best.summary, "alternatives": len(trip.result.routes) - 1, "error": None}


def _failed_row(err: BaseException | str) -> dict:
    from .matrix import _failure
    status, msg = _failure(err) if isinstance(err, BaseException) else ("error", str(err))
    return {**{c: None for c in _TRIP_COLUMNS}, "status": status, "error": msg}


def trips_frame(trips: Iterable, *, backend: str = "pandas", ids: Sequence | None = None):
    """One row per `Trip` (its recommended route), in order, with optional `ids` as an `id` column.

    An item may also be an exception (or message) for a trip that failed: it becomes a row with
    status "unreachable"/"no_road"/"error", the message in `error` and missing numbers, so the
    output stays aligned with the input. Units: meters and seconds, as on `Trip.result.best`.
    backend="geopandas" adds the route path as a LineString in EPSG:4326 (None for failed rows)."""
    _check_backend(backend)
    trips = list(trips)
    if ids is not None:
        ids = ids.to_list() if hasattr(ids, "to_list") else list(ids)
        _check_len("ids", ids, len(trips))
    rows, paths = [], []
    for t in trips:
        if isinstance(t, (BaseException, str)):
            rows.append(_failed_row(t))
            paths.append(None)
        else:
            rows.append(_trip_row(t))
            paths.append(t.result.best.geometry)
    cols: dict[str, list] = {} if ids is None else {"id": ids}
    for c in _TRIP_COLUMNS:
        cols[c] = [r[c] for r in rows]
    from .matrix import STATUSES
    if backend == "polars":
        pl = _need("polars")
        num = {"origin_lat", "origin_lon", "destination_lat", "destination_lon", "distance_m", "duration_s",
               "static_duration_s", "traffic_delay_s"}
        series = []
        for k, v in cols.items():
            if k in num:
                series.append(pl.Series(k, v, dtype=pl.Float64))
            elif k == "status":
                series.append(pl.Series(k, v, dtype=pl.Enum(list(STATUSES))))
            elif k == "alternatives":
                series.append(pl.Series(k, v, dtype=pl.Int64))
            elif k in ("summary", "error"):
                series.append(pl.Series(k, v, dtype=pl.String))
            else:
                series.append(_pl_series(pl, k, v))
        return pl.DataFrame(series)
    pd = _need("pandas")
    df = pd.DataFrame(cols)
    for c in ("origin_lat", "origin_lon", "destination_lat", "destination_lon", "distance_m", "duration_s",
              "static_duration_s", "traffic_delay_s"):
        df[c] = df[c].astype(float)
    df["alternatives"] = df["alternatives"].astype("Int64")
    df["status"] = pd.Categorical(df["status"], categories=list(STATUSES))
    df["departure"] = pd.Series(cols["departure"])
    df.attrs.update({"distance_unit": "m", "duration_unit": "s", "crs": WGS84})
    if backend == "pandas":
        return df
    gpd = _need("geopandas")
    shapely = _need("shapely")
    geom = [None if p is None or len(p) < 2 else shapely.LineString([(x, y) for y, x in p]) for p in paths]
    return gpd.GeoDataFrame(df, geometry=gpd.GeoSeries(geom, crs=WGS84), crs=WGS84)


def route_frame(region, origins, destinations, depart=None, *, backend: str = "pandas",
                lat: str = "lat", lon: str = "lon", id: str | None = None, alternatives: bool = False):
    """Route row k of `origins` to row k of `destinations` (pairwise, not a matrix) as `trips_frame`.

    Both may be frames (same length; the origins' IDs become the `id` column) or lists of places.
    Inputs are validated up front; a pair that cannot be routed becomes a failed row rather than
    stopping the rest. Each pair is one `Region.route` call: use `matrix_frame` for many-to-many."""
    o_ids, o_pts = _places(origins, lat=lat, lon=lon, id=id, name="origins")
    _, d_pts = _places(destinations, lat=lat, lon=lon, id=id, name="destinations")
    if len(o_pts) != len(d_pts):
        raise ValueError(f"origins has {len(o_pts)} rows but destinations has {len(d_pts)}")
    o_res = [_resolve(region, p, "origins", k) for k, p in enumerate(o_pts)]
    d_res = [_resolve(region, p, "destinations", k) for k, p in enumerate(d_pts)]
    when = region.departure(depart)
    out: list = []
    for o, d in zip(o_res, d_res):
        try:
            out.append(region.route(o, d, depart=when, alternatives=alternatives))
        except Exception as e:  # noqa: BLE001 - one failed pair never stops the table
            out.append(e)
    return trips_frame(out, backend=backend, ids=o_ids)


def _resolve(region, place, name, k):
    try:
        return region.resolve(place)
    except (ValueError, LookupError) as e:
        raise type(e)(f"{name}[{k}]: {e}") from None
