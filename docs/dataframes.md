# pandas, Polars and GeoPandas (`opennav.frames`)

Optional adapters that read coordinate tables and write `Region.matrix`, `Region.iter_matrix` and
`Trip` results as DataFrames. They are thin wrappers: every number comes from the same routing as
`Region.matrix` and `Region.route` (see [matrix.md](matrix.md) and [python.md](python.md)), unchanged.
Everything runs offline.

Choose the optional libraries you need. From the repository root, run one of these commands.

```sh
python -m pip install ".[pandas]"
python -m pip install ".[polars]"
python -m pip install ".[geopandas]"  # also installs pandas and pyproj
python -m pip install ".[pandas,polars,geopandas]"  # all three
```

`import opennav` and `import opennav.frames` load none of them. A function that needs a missing one
raises `ImportError` naming the package.

```python
import opennav as nav
import pandas as pd
from opennav import frames

atl = nav.open("atlanta")
stores = pd.DataFrame({"lat": [33.7490, 33.7756], "lon": [-84.3880, -84.3963]}, index=["mid", "tech"])
homes = pd.read_csv("homes.csv")                     # columns: home_id, lat, lon

df = frames.matrix_frame(atl, stores, homes.set_index("home_id"), depart="wed 08:00")
df.head()
#    origin_index  destination_index origin_id destination_id status  distance_m  duration_s error
# 0             0                  0       mid            h01     ok     12873.4      1162.7  None

ok = df[df.status == "ok"]
ok.pivot_table(index="origin_id", columns="destination_id", values="duration_s")  # wide, if IDs are unique
```

## Inputs

`origins` and `destinations` can be a pandas DataFrame, a Polars DataFrame, a GeoDataFrame, or
anything `Region.matrix` already accepts (a list of `(lat, lon)`, `"lat,lon"`, addresses...).
`frames.points_from_frame(frame)` returns the `(ids, [(lat, lon), ...])` the other functions use.

* **Coordinate order.** Tables name their columns: `lat="lat"`, `lon="lon"` by default; pass
  `lat="y", lon="x"` (or anything else) to change them. Nothing is inferred from position.
* **CRS.** Coordinates are WGS84 degrees. A GeoDataFrame's point geometry is reprojected to
  EPSG:4326 first (x = longitude, y = latitude), so a projected frame (say EPSG:3857 or a state
  plane) works directly. A GeoDataFrame with no CRS is refused instead of guessed. A GeoDataFrame
  without an active geometry falls back to its `lat`/`lon` columns.
* **Row IDs.** From the column named by `id=`; otherwise the pandas index; otherwise (Polars)
  the row position 0..n-1. `origin_ids=`/`destination_ids=` override them, or add IDs to plain
  lists. IDs are copied to the output as written (strings, numbers, tuples; Polars stores tuples or
  mixed types in an `Object` column so nothing is coerced). Duplicate IDs and duplicate coordinates
  are kept: every input row has its own row or column in the result.
* **Missing values.** A missing (`None`/`NaN`/null), non-numeric or empty-geometry coordinate raises
  `ValueError` naming the row number and its ID, before anything is routed. Out-of-range
  coordinates are rejected by `Region.matrix` the same way (`origins[3]: ...`). Drop or fill such
  rows first; an unroutable *valid* coordinate is a status, not an error (below).
* With `destinations=None` the matrix is origins x origins and the destination IDs are the origin IDs.

## Matrix tables

`matrix_frame(region, origins, destinations=None, depart=None, *, backend="pandas", ...)` and
`to_frame(matrix_or_chunk, ...)` give one row per cell, row-major (all destinations of origin 0,
then origin 1, ...):

| column | meaning |
| --- | --- |
| `origin_index`, `destination_index` | position in the inputs (global, also in streamed chunks) |
| `origin_id`, `destination_id` | the row IDs, when there are any |
| `status` | `ok`, `unreachable`, `no_road` or `error` (pandas `Categorical` / Polars `Enum`) |
| `distance_m` | road distance in **meters** |
| `duration_s` | modeled drive time in **seconds** |
| `error` | why a cell failed; empty for `ok` cells |

Values are exactly `Matrix.distance_m[i, j]` and `Matrix.duration_s[i, j]` (the tests compare them
bit for bit). Convert units in the frame, e.g. `df.duration_s / 60`.

**Failed cells** keep their row. Their distance and duration are missing: `NaN` in pandas and
GeoPandas, `null` in Polars (never `NaN` there, so `is_null()` finds them). The status says why and
`error` holds the same message as `Matrix.errors[(i, j)]`.

pandas frames also carry `df.attrs` with `distance_unit="m"`, `duration_unit="s"`, `crs` and the
ISO `departure` that was modeled.

`backend="geopandas"` adds a straight origin -> destination `LineString` per cell in EPSG:4326, for
mapping flows. It is a desire line, not the road path. Pass `geometry=False` to skip it.

## Streaming

`iter_matrix_frames(...)` takes the same arguments plus `chunk_rows` and yields one table per
`Region.iter_matrix` chunk, in origin order:

```python
for part in frames.iter_matrix_frames(atl, origins_df, homes_df, depart="wed 08:00",
                                       backend="polars", chunk_rows=32):
    part.write_parquet(f"out/matrix-{part['origin_index'][0]:06d}.parquet")
```

It is lazy like `iter_matrix`: a chunk is routed only when you ask for the next frame. Every
input is still read and validated before the first chunk. Concatenating the frames gives
exactly `matrix_frame(...)`.

## Trips

`trips_frame(trips, backend="pandas", ids=None)` gives one row per `Trip` (its recommended route):
`status`, origin/destination lat/lon, `departure` (timezone-aware), `distance_m`, `duration_s`,
`static_duration_s` (free flow), `traffic_delay_s`, `summary`, `alternatives` (how many) and `error`.
An item may also be an exception or message for a trip that failed. It becomes a row with that
status and message, so the output stays aligned with your input. With `backend="geopandas"` the
geometry is the route path as a `LineString` in EPSG:4326, `None` for failed rows.

`route_frame(region, origins, destinations, depart)` routes row k to row k (pairwise, not a
matrix). It uses one `Region.route` call per row (`alternatives=False` by default) and returns
`trips_frame` of the results, IDs from the origins. For many-to-many use `matrix_frame`, which
shares work between cells.

## Memory and speed

The table is an extra copy on top of the routing result. From `benchmarks/frames_overhead.py`
(synthetic 1,000 x 1,000 matrix, 5% failed cells, string IDs; Windows 11, 16-thread AMD, Python 3.12,
pandas 3.1, Polars 2.2):

| | conversion | memory |
| --- | --- | --- |
| `Matrix` arrays (distance, duration, status) | n/a | 60 B/cell |
| pandas long table, with IDs | 0.38 s (2.6 M cells/s) | ~100 B/cell |
| Polars long table, with IDs | 0.12 s (8 M cells/s) | ~59 B/cell |

So a dense `matrix_frame` at the `MAX_MATRIX_CELLS` limit (4,000,000 cells) needs roughly
0.25 GB for the `Matrix` plus 0.25-0.4 GB for the table. Conversion is small next to routing.
For larger matrices, or to stay within a fixed budget, stream with `iter_matrix_frames` and write
each part out. Peak memory is then about one chunk (`chunk_rows` x destinations cells) of each, plus
the input IDs and points.

## Limitations

* Inputs are read eagerly: the whole origin and destination tables (IDs and points) are held
  in memory. Polars `LazyFrame`s must be `collect()`ed first.
* A wide (origin x destination) layout is left to `pivot`/`pivot_table`, since it needs unique IDs.
* GeoPandas matrix geometry is a straight line between the endpoints, not the driven route. Route
  geometry is available per trip (`trips_frame(..., backend="geopandas")`).
* `route_frame` routes pairs one at a time. It is a convenience, not a batch engine; for large
  pair lists use `opennav batch` or `matrix_frame`.
* OpenNav requires offline PROJ settings for reprojection. If your notebook enables
  PROJ networking, supply EPSG:4326 points or call `pyproj.network.set_network_enabled(False)`
  before conversion. OpenNav leaves the session setting unchanged.
