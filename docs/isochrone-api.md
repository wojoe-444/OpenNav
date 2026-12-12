# Isochrones in Python: `Region.isochrone`

`Region.isochrone` draws drive-time bands around one place from a region you opened with
`opennav.open`. It is a thin layer over the same function the CLI, the `POST /api/isochrones`
endpoint and the viewer use (`opennav.isochrones.isochrones`, see [isochrones.md](isochrones.md)),
called with the region's already-loaded engine. The polygons, their accuracy and their warnings are
the same. It works offline: it reads only the prebuilt road graph and never downloads, rebuilds or
calls an online service.

```python
import opennav as nav

atl = nav.open("atlanta")
home = (33.749, -84.388)

# Where can I drive to in 10/20/30 minutes, leaving Wednesday at 8:00?
out = atl.isochrone(home, [10, 20, 30], depart="wed 08:00")

# From where can people drive here and arrive by 9:00 Wednesday?
back = atl.isochrone(home, [10, 20, 30], arrive="wed 09:00")

out                          # in Jupyter: a short text summary (bands, areas, traffic times, warnings)
out.geojson()                # FeatureCollection, smallest band first, [lon, lat] coordinates
out.band_of((33.80, -84.40)) # smallest band covering the point (10, 20 or 30), or None
out.contains((33.80, -84.40), 20)
out.polygon(20)              # shapely (Multi)Polygon in lon/lat, or None if nothing was reached
out.area_km2(20)
out.warnings                 # always read these with the result
```

## Arguments

| Argument | Meaning |
|---|---|
| `place` | Any form `Region.route` accepts: `(lat, lon)`, `nav.LatLon`, `"lat,lon"`, `{"lat", "lon"}`, or a street address resolved with the region's local address points. It must be inside the region. |
| `minutes` | One number or a list. Positive, at most 360, up to 24 distinct values. Sorted and de-duplicated. |
| `depart` | Departure time. Same forms as `Region.route`: `None`/`"now"`, a `datetime` (naive = region-local), `"wed 08:00"`, `"5pm"`, ISO. Default: now. |
| `arrive` | Arrival time, same forms. Give `depart` or `arrive`, not both. |
| `direction` | `"outbound"`: drive away from `place`. `"inbound"`: drive to `place`. Default: outbound with `depart`, inbound with `arrive`. |
| `traffic` | `True`: the time-of-day traffic model. `False`: free-flow speeds at any time. Default: the region's setting (`nav.open(..., traffic=...)`). |

Bad input raises `ValueError` (which includes `IsochroneError`). A place outside the region raises
`ValueError`, an address that is not in the local data raises `LookupError`.

## Direction and one-way roads

Both directions are searched on the directed road graph with the router's one-way, turn
restriction and turn-cost rules. Inbound is a search on the reversed graph, not the outbound polygon
reused. On a one-way street the two can differ a lot: from the middle of a one-way road, outbound
reaches the stretch ahead almost at once and the stretch behind only after driving around the block;
inbound is the opposite. The tests check this on a synthetic graph with a one-way road.

## Departure and arrival times

The traffic model is a snapshot: a search reads every road's modeled speed at one local weekday and
clock minute, which is how `Region.route` models a single departure as well.

* **`depart=T`.** One search, every band computed with the snapshot at T.
  * outbound: leave `place` at T.
  * inbound: leave anywhere at T and drive to `place`.
* **`arrive=T`.** Band *m* means "trips of at most *m* minutes that arrive by T". Each band is computed
  with the snapshot at its latest departure, **T - m**, so it needs one search per threshold. A point
  is in band *m* if it is in the band of any smaller-or-equal threshold too (leaving later and still
  arriving by T is also a trip of at most *m* minutes), so bands always contain the smaller ones.
  * inbound (default): drive to `place` and be there by T.
  * outbound: leave `place` and arrive elsewhere by T.

`iso.traffic_times` and each feature's `traffic_time` property give the snapshot used per band. With
`traffic=False` the times have no effect on the result.

### What this does not model

* **Departures between thresholds are not checked.** With `arrive`, only the departure times T - m for
  your thresholds are searched. With traffic changing quickly (the edges of a rush hour), a point that
  could arrive by T only by leaving at some other time in between is missed, so bands can be slightly
  smaller than a continuous-time answer. Adding thresholds tightens it, at one search each.
* **No time-dependent speeds within a trip.** A single search uses one snapshot for the whole trip,
  including long ones that cross into or out of a rush hour. This is the same limit as `Region.route`.
* **No waiting.** A trip never waits for traffic to clear.
* **Modeled, not observed, traffic.** The model reads only the local weekday and clock minute from its
  stored weekly profile. Calendar dates, holidays, weather, incidents, events and live conditions have
  no effect: the same weekday and time on two different dates gives identical bands. Results are
  predictions, not measurements.
* **"Minutes" are routing minutes.** They include the router's turn and intersection delays and its
  avoidance penalty for entering restricted (for example private or destination-only) roads, as route
  search costs do.

## GeoJSON

`iso.geojson()` returns a new dict each time:

```json
{
  "type": "FeatureCollection",
  "features": [
    {"type": "Feature",
     "geometry": {"type": "Polygon", "coordinates": [[[-84.39, 33.74], "..."]]},
     "properties": {"minutes": 10, "direction": "inbound",
                    "depart": null, "arrive": "2026-11-18T09:00:00-05:00",
                    "traffic": true, "traffic_time": "2026-11-18T08:50:00-05:00",
                    "region": "atlanta"}}
  ],
  "warnings": ["Approximate: reachable roads are widened by about 75 m on a 50 m grid, ..."]
}
```

Features are sorted by `minutes`, smallest first, and each contains the smaller ones. A band that
reached no road is left out. Geometry is `Polygon` or `MultiPolygon`, `[lon, lat]`.

## Accuracy and limits

These are the limits of the shared isochrone function, unchanged here (details in
[isochrones.md](isochrones.md#what-the-polygons-are-and-are-not)):

* Polygons are an approximation. Reachable roads are sampled onto a grid (at least 50 m) and widened
  by about 1.5 cells. The cell and widening are stated in `warnings`. Do not use boundaries at a finer
  scale than that.
* Reach is clipped where it meets the edge of the region's road network, and a warning names the
  affected bands. Land beyond the edge is missing, not unreachable.
* One place per call. For several origins, union or intersection, call `opennav.isochrones.isochrones`
  with `engine=region.engine`.
* Cost: one bounded search per call with `depart`, one per threshold with `arrive`, each over the
  region's graph. The engine is not copied or mutated, and nothing is cached between calls.
