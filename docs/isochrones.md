# Isochrones: drive-time bands from the command line, HTTP and the viewer

An isochrone here is a set of nested polygons: everything a car can reach (or reach the origin from)
within each time threshold, starting at a given departure time. All three surfaces call the same
function, `opennav.isochrones.isochrones(origins, thresholds, departure, *, direction, traffic, mode,
profile, points)`, and share one request validator (`opennav/isochrone_cli.py`), so they accept and
reject the same inputs.

In a notebook, `Region.isochrone` wraps the same function for one place with departure or arrival
times: see [isochrone-api.md](isochrone-api.md).

Everything is offline and modeled. Nothing is downloaded or built: a request is answered only if the
prebuilt road graph of the region that covers the origins already exists (`opennav data build`).
Results are predictions from OpenNav's time-of-day traffic model, not observed traffic.

## Request fields

| Field | CLI flag | JSON key | Meaning |
|---|---|---|---|
| origins | `--origin LAT,LON` (repeat) | `origins`: `[[lat, lon], ...]` | One polygon set per origin, or a combined one (see `mode`) |
| thresholds | `--minutes 15 30` | `thresholds`: `[15, 30]` | Minutes, above 0, distinct. One nested polygon per threshold |
| departure | `--departure ISO` | `departure` | ISO 8601 **with a UTC offset**: `2026-11-18T08:00:00-05:00` or `...Z`. A naive time is rejected, never guessed |
| direction | `--direction` | `direction` | `outbound` (default): travel away from the origin. `inbound`: travel toward it |
| traffic | `--no-traffic` turns it off | `traffic` (default `true`) | `false` is free-flow speed at any time of day |
| mode | `--mode` | `mode` | `individual` (default): one polygon per origin and threshold. `union`: reachable from any origin. `intersection`: reachable from every origin |
| profile | `--profile` | `profile` | `car` (the only profile) |
| points | `--points FILE` | `points` | Optional GeoJSON `FeatureCollection` of `Point` features (`[lon, lat]`), each assigned to a band |

`--output PATH` writes the GeoJSON to a new file (an existing file is never overwritten, and that
check happens before any computation). Without it the GeoJSON goes to stdout and warnings go to
stderr, so the output is safe to pipe.

## Command line

```
python -m opennav isochrone \
    --origin 33.7490,-84.3880 --origin 33.9304,-84.3733 \
    --minutes 15 30 45 \
    --departure 2026-11-18T08:00:00-05:00 \
    --mode individual --output atlanta-8am.geojson
```

Exit status is 0 on success and 2 on a bad argument or an unanswerable request (for example no
prebuilt region covers the origins); the message goes to stderr. The CLI accepts up to 100 origins,
24 thresholds, 360 minutes and 100,000 points.

## HTTP: `POST /api/isochrones`

Served by `opennav serve` on the same host and port as the rest of the viewer API (127.0.0.1 by
default). The body is a JSON object with the keys above; `origins`, `thresholds` and `departure` are
required, the rest default as shown.

```
curl -s -X POST http://127.0.0.1:8765/api/isochrones -H "Content-Type: application/json" -d '{
  "origins": [[33.749, -84.388]],
  "thresholds": [15, 30],
  "departure": "2026-11-18T08:00:00-05:00",
  "direction": "outbound", "traffic": true, "mode": "individual", "profile": "car"
}'
```

The response is the function's result, unchanged: a GeoJSON `FeatureCollection` of `Polygon` /
`MultiPolygon` features whose properties are `minutes`, `origin_index` (null for `union` and
`intersection`), `mode`, `direction`, `departure` and `traffic`, plus two extra top-level members:

* `warnings`: strings (the approximation, regional clipping, origins that reached no road).
  Always show them with the result.
* `point_bands`: when `points` was sent, one `{point_index, origin_index, minutes}` per point and
  output group, where `minutes` is the smallest threshold whose polygon covers the point, or `null`.

Because bands are cumulative, an empty list of features is possible (no road reached); check
`warnings`.

### Limits and status codes

The endpoint is stricter than the CLI because it can be driven by a browser tab:

| Limit | Value |
|---|---|
| Request body | 1 MiB (a larger `Content-Length` is refused with 413 without reading the body; a missing one with 411) |
| Origins | 10 |
| Thresholds | 8, each at most 180 minutes |
| Origins x thresholds | 40 |
| Points | 5,000 |
| Unknown JSON keys | rejected |

| Status | Meaning |
|---|---|
| 200 | GeoJSON result |
| 400 | Body is not UTF-8 JSON, is not an object, or a field is invalid or over a limit |
| 411 / 413 | Missing `Content-Length` / body too large |
| 422 | The request is well formed but cannot be answered (for example no prebuilt region covers the origins) |
| 500 | Unexpected failure. The response says only `isochrone computation failed; see the server log`; details (exception type and message) are printed to the server's stderr, never returned |
| 503 | The engine stayed busy for 120 s; retry |

Only one engine run happens at a time. The viewer's case comparisons and isochrone requests share one
lock around the shared road graph, so a long isochrone request delays case runs and vice versa;
concurrent requests queue rather than run in parallel.

## Comparing in the viewer: `#/isochrones`

The web app's `#/isochrones` page (open the viewer with `opennav serve`) calls this endpoint to draw
the bands on the map and to compare runs side by side, for example the same origin at 08:00 and at
12:00, `traffic` on and off, or `outbound` and `inbound`. The page sends the same JSON as above, so any
comparison shown there can be reproduced exactly with `curl` or the CLI by copying its parameters.
Comparison is between two requests; the server holds no state between them.

## What the polygons are, and are not

* **Approximation.** Reachable road geometry is sampled onto a grid (cell size and widening distance
  are stated in `warnings`; cells are at least 50 m), widened slightly, thresholded and
  polygonised. Edges are generalised and very narrow gaps between roads fill in. There is no convex hull:
  water, parks and unconnected areas stay as gaps and holes. Do not use the boundary for legal,
  eligibility or safety decisions at a finer scale than the stated cell.
* **Cumulative.** Every threshold is cut from one time grid, so each polygon contains the smaller ones.
* **Regional limits.** Only regions listed in `opennav/data/regions.py` with a built graph can be
  answered (today: `atlanta`). All origins in one request must fall inside one region. If reach touches
  the edge of the region's road network, it is clipped there and a warning names the origin and
  thresholds; land beyond the edge is missing from the polygon, not "unreachable".
* **Traffic is a snapshot, not live.** With `traffic: true` the model reads only the *local weekday
  and clock minute* of `departure` (in the offset you supply) from its stored weekly profile. The calendar
  date, holidays, weather, incidents and current conditions have no effect, so two departures on different
  dates with the same weekday and time give identical bands. `traffic: false` ignores the time of day
  entirely.
