# Python API

A small, notebook-friendly layer over the local OpenNav engine. It works offline: it reads
only road data that is already on your machine, and it never calls Google or any other
online provider.

```python
import opennav as nav

atl = nav.open("atlanta")          # load the prebuilt region once and reuse it
trip = atl.route((33.8976, -84.4945), (33.6392, -84.4430), depart="wed 08:00")

trip.minutes          # e.g. 41.3: modeled drive time of the recommended route, with traffic
trip.free_flow_minutes, trip.delay_minutes
trip.miles, trip.km, trip.distance_m
trip.summary          # e.g. "I-285 W and I-85 S"
trip.warnings         # e.g. restricted or private road notices
trip.steps            # list[opennav.Step]: instruction, distance_m, duration_s, road, ...
trip.alternatives     # list[RouteOption], fastest first (same fields as above)
trip.geojson()        # FeatureCollection, recommended route first, [lon, lat] coordinates
trip.to_dict()        # the normalized RouteResult as JSON-ready data
print(trip)           # the Maps-style text panel the CLI prints
trip                  # in Jupyter: the same panel as HTML
```

## Getting the data

`nav.open(name)` loads the region's road graph from the local data dir (`$OPENNAV_DATA_DIR`,
else `%APPDATA%\opennav`, `~/Library/Application Support/opennav` or `~/.local/share/opennav`).
Build it once from the command line:

```bash
opennav data build --region atlanta    # ~450 MB download from Overture Maps, then a local build
```

If the data is not there, `nav.open` raises `nav.RegionNotAvailable` with that command
instead of downloading. `nav.regions()` lists configured regions and whether each
is available locally. If the graph is older than the graph builder but the downloaded road
segments are present, it is rebuilt locally (no network).

The engine is cached per process, so calling `nav.open("atlanta")` again is cheap.

## Inputs

Origins and destinations accept:

| Form | Example |
| --- | --- |
| `nav.LatLon` | `nav.LatLon(33.8976, -84.4945)` |
| `(lat, lon)` tuple or list | `(33.8976, -84.4945)` |
| mapping | `{"lat": 33.8976, "lon": -84.4945}` (`lng` also accepted) |
| `"lat,lon"` string | `"33.8976,-84.4945"` |
| street address | `"55 Trinity Ave SW, Atlanta, GA 30303"` |

Coordinates are validated (finite, latitude within +-90, longitude within +-180) and must
fall in the region's bounding box, otherwise `ValueError`. Addresses are looked up only in the
region's local Overture address points (`atl.geocode(text)` does just that step). Coverage is
uneven (City of Atlanta yes, most of Cobb County not yet); an address that is missing or
matches several points raises `LookupError` - pass coordinates instead.

`depart` accepts:

- `None` or `"now"`: the current time in the region's timezone (America/New_York for Atlanta);
- a `datetime`: timezone-aware converted to region-local time, naive is taken as region-local time;
- a string understood by the CLI: `"wed 08:00"`, `"fri 5:30pm"`, `"5pm"`, `"2026-11-18T08:00"`.

`trip.departure` is the exact, timezone-aware departure that was modeled.

`atl.route(..., alternatives=False)` returns only the recommended route.
`nav.open("atlanta", alternatives=1, traffic=False)` changes the defaults for that `Region`
(alternatives requested per route, and whether the time-of-day traffic model is applied).

## Results

`Region.route` returns a `Trip`. Its readable properties (`minutes`, `free_flow_minutes`,
`delay_minutes`, `distance_m`, `km`, `miles`, `summary`, `warnings`, `steps`, `geometry`,
`traffic_note`) describe the recommended route. `trip.options` is every route as a
`RouteOption` (recommended first, `rank` 0); `trip.alternatives` is `options[1:]`. Each
`RouteOption` has the same readable fields plus `geojson()` for a single Feature, and the
underlying `opennav.Route` as `.route`. `trip.result` is the full `opennav.RouteResult`, the
same object the CLI and the scorer use, so anything that consumes those works unchanged.

Durations are the engine's modeled estimates, not live traffic.

## Batches and notebooks

Load once, route many times:

```python
import pandas as pd

atl = nav.open("atlanta")
rows = []
for o, d in pairs:
    t = atl.route(o, d, depart="2026-11-18T08:00", alternatives=False)
    rows.append({"minutes": t.minutes, "miles": t.miles, "via": t.summary})
pd.DataFrame(rows)
```

For thousands of pairs from a CSV, `opennav batch` (see the README) shares work between
trips with the same origin and is faster than a Python loop.

## Your own engine

`nav.Region(engine, name, timezone=..., bbox=None)` wraps an `opennav.engine.Engine` you
already have, for example one built from your own Overture extract or one with calibrated
parameters (`Engine.load("atlanta").with_params(params)`).

## Native line-graph search

`opennav.accel` exposes the Rust search that ships in the `opennav` wheel (#64, #73): `Graph`,
`Router`, `route` and `route_many` over a line graph that you supply. It is a separate,
lower-level API: `nav.open`, `Region.route` and the CLI do not use it. Check
`accel.available()` first. See `bindings/README.md` for the API and `docs/packaging.md` for
platforms.

## Limitations

- Regions: only those in `opennav/data/regions.py` (Atlanta today). `nav.open` does not
  build arbitrary areas.
- The first `nav.open` of a region loads the whole region graph into memory (Atlanta:
  ~1M edges); later opens in the same process reuse it.
- Address lookup is exact house-number + street matching over local address points: no fuzzy
  matching, place names or POIs.
- Times are modeled from a calibrated free-flow and time-of-day model (see the README), not
  live or historical traffic feeds.
