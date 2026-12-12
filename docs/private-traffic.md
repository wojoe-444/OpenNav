# Private traffic overlays and local calibration

OpenNav's shared cost model (`engine/profile.py`, fitted by `opennav calibrate`) is the same for
everyone. A **private overlay** adds what only you know, for your own queries:

| Entry | Effect | Units | Applies to |
| --- | --- | --- | --- |
| `SpeedObservation` | Replaces the modeled time on a road with `length / speed` | `speed_kph` (km/h) | traffic-aware queries only |
| `TimeCost` | `time * multiplier + extra_s` per traversed directed edge | `multiplier` (×), `extra_s` (s) | traffic and free-flow queries |
| `Closure` | Removes the road from routing; endpoints on it use an open direction or fail | — | all queries |
| `live_snapshot(...)` | Speed observations you captured at one moment, expiring after `valid_for_min` | km/h, minutes | traffic-aware queries |

Every entry carries a required `Provenance(source, kind, collected, note)` and a `TimeWindow`
(weekdays, local `"HH:MM"` start/end that may wrap midnight, optional `valid_from`/`valid_until`).
Roads are named by a point (`Road(at=(lat, lon), heading_deg=...)`, resolved on the graph you
apply it to) or by edge ids pinned to one graph build (`graph_fingerprint`).

```python
from datetime import datetime
from opennav import overlay as ov
from opennav.engine import Engine
from opennav.models import RouteRequest

engine = Engine.load("atlanta")                     # the shared engine; never modified below
mine = ov.TrafficOverlay("my commute", [
    ov.Closure(ov.Road(at=(33.7490, -84.3880)), ov.Provenance("city notice", "manual"),
               window=ov.TimeWindow(valid_from=datetime(2026, 12, 1), valid_until=datetime(2027, 1, 15)),
               reason="bridge repair"),
    ov.SpeedObservation(ov.Road(at=(33.8000, -84.4100), heading_deg=180), speed_kph=22.0,
                        provenance=ov.Provenance("my dashcam log", "observation", "2026-11"),
                        window=ov.TimeWindow(days=(0, 1, 2, 3, 4), start="07:30", end="09:00")),
    ov.TimeCost(ov.Road(at=(33.7700, -84.3900)), ov.Provenance("school zone", "manual"), extra_s=45,
                window=ov.TimeWindow(days=(0, 1, 2, 3, 4), start="07:30", end="08:30")),
])
trip = ov.route_with_overlay(engine, RouteRequest("33.89,-84.49", "33.64,-84.44",
                                                  departure=datetime(2026, 12, 16, 8, 0)), mine)
est = trip.routes[0]
est.free_flow_s, est.modeled_s, est.overlay_s     # shared free flow, shared model, with your data
[(a.provenance.source, a.delta_s) for a in est.applied]   # which entries changed it, by how much
mine.save("my-overlay.json")                       # the only way an overlay is ever written
```

`trip.result` is an ordinary `RouteResult`; a route that used overlay entries gets a warning line
naming the overlay, so a copied answer still says it is not the shared model's.

## Use an overlay in a notebook

Pass the overlay to one trip on a loaded region. The usual endpoint formats,
region timezone, and alternative routes work as they do for ordinary trips.

```python
import opennav as nav

atl = nav.open("atlanta")
detour = atl.route((33.89, -84.49), (33.64, -84.44), depart="wed 08:00", overlay=mine)
detour.overlay.routes[0].modeled_s, detour.overlay.routes[0].overlay_s
detour.map()
```

Subsequent calls without `overlay=` use the original model. Matrices, isochrones,
the CLI and native routing do not apply these overlays.

## Three estimates, side by side

For every route, along the same path:

- `free_flow_s`: the shared model with no traffic (`Route.static_duration_s`).
- `modeled_s`: the shared model at the departure time: what you would get without the overlay.
- `overlay_s`: with your observations, time costs and closures (`Route.duration_s`).

`applied[i].delta_s` is the change one entry makes *on its own* on that path (entries on the same
edge do not add exactly: observations there are averaged first).

## No shared engine mutation

`overlay_engine(engine, overlay, departure)` returns a view that shares the immutable road graph and
the router's read-only structure (turn arcs, snap index) and owns everything else: a cost-model
wrapper, its weights, and (only while a closure is active) a filtered copy of the turn arcs. It never
assigns to `engine`, `engine.model`, `engine.router`, the per-region engine cache or
`engine/params.json`. `tests/test_private_overlay.py` routes with closures, costs and observations
and then checks the shared engine's free-flow times, peak times, turn costs, arcs, parameters, cache
and plain routes are bit-identical.

Because overlay windows can be date-bound (snapshots, temporary closures), the view caches weights on
the full departure minute, not the weekday-and-clock key the shared router uses.

## Local calibration (separate from Google comparisons)

`opennav calibrate` fits the shared parameters to stored Google Routes responses: developer ground
truth, written to `engine/params.json`. **Local calibration** is a different tool for a different
purpose:

```python
from opennav.local_calibration import calibrate_local
fit = calibrate_local(engine, mine, min_samples=5)   # timed SpeedObservations only
fit.groups                       # per road group: ratio_raw, ratio_applied, samples, applied
mine_engine = engine.with_params(fit.params)          # a separate cached engine
```

It reads only the observations you pass (each needs `observed_at`), compares the observed time with
the shared model's traffic-aware time at that moment, and per road group takes the samples-weighted
median ratio, clipped to `clip=(0.5, 2.0)`. Groups below `min_samples` are left alone. It returns a
private `Params` copy and never saves it, never reads `cases/`, and never changes the shared engine
(`with_params` builds a separate engine).

## Files and units

`TrafficOverlay.to_dict()` / `save()` / `load()` use JSON with the same field names. Unit-less keys
are rejected with a hint instead of guessed: `{"speed": 30}` fails with *did you mean 'speed_kph'?*,
`{"delay": 5}` with *'extra_s'*. Datetimes are ISO 8601 without a UTC offset (local wall-clock time,
the clock the traffic model reads). Files carry `"version": 1`.

## Privacy

- Nothing in these modules opens a socket, logs, or writes a file unless you call `save`. The tests
  run with sockets denied.
- `route_with_overlay` takes `"lat,lon"` only, so no address is looked up anywhere.
- Live snapshots are user-supplied. OpenNav never fetches traffic; a snapshot expires on its own
  (`valid_for_min`, default 15) so stale data stops applying.
- Overlays are never added to the shared engine cache, so another caller in the same process cannot
  see them.

## Cost

`python benchmarks/overlay_benchmark.py --grid 160 --trips 30 --entries 300` (a generated
101,760-edge grid, 300 entries of which 100 are closures; Windows 11, Python 3.12, one core):

| | per trip | peak extra Python memory, one query |
| --- | --- | --- |
| shared engine | 71.0 ms | 17.8 MB |
| with overlay (prebuilt `OverlayIndex`) | 74.6 ms | 28.4 MB |

Resolving the 300 road points once took 0.23 s. The extra memory is the filtered turn-arc copy (only
while closures are active) and per-query edge-time arrays, about 100 bytes per edge, freed after the
query. Overlays are opt-in, so the default routing path and its resource use (#52) are unchanged.

## Limitations

- **Python router only.** Overlays go through `opennav.engine.search.Router`. The native summary
  kernel (`opennav.engine.native`), batch routing and isochrones do not read overlays yet.
- Region packs and CLI commands do not load private overlays. Supply one explicitly
  to `Region.route` in Python.
- **Closures are fixed at the departure.** A closure that starts or ends mid-trip is applied as it
  stands when you leave. Observations and costs are also evaluated at the departure time, as the
  shared traffic model is.
- **Road points snap to one road piece** (the stretch between two intersections) per entry; a longer
  closure needs several points or pinned edge ids. A point near a junction can pick the cross street,
  so use `max_snap_m` and `heading_deg` to be precise.
- **Observations replace, they don't blend.** While active, an observation is the edge's time; there
  is no weighting against the model by sample count beyond averaging observations together.
- **Local calibration is coarse:** one ratio per road group, no time-of-day split, and restricted
  roads and parking aisles are not fitted. It cannot tell a slow road from a slow time of day.
- **Congestion labels** reflect the shared model plus observations; custom time costs are not traffic
  and do not create "slowdown" labels.
