"""`Region.isochrone`: drive-time polygons for notebooks, on the region you already opened.

    import opennav as nav
    atl = nav.open("atlanta")
    iso = atl.isochrone((33.749, -84.388), [10, 20, 30], depart="wed 08:00")    # where can I get to?
    back = atl.isochrone((33.749, -84.388), [10, 20, 30], arrive="wed 09:00")   # who can get here by 9?
    iso.geojson(), iso.band_of((33.80, -84.40)), iso.contains((33.80, -84.40), 20), iso.warnings

This is a thin layer over `opennav.isochrones.isochrones` (the function the CLI, HTTP endpoint and
viewer use), called with the region's loaded engine, so polygons, warnings and accuracy are the same.
It adds what a notebook needs: the region's place and time parsing (addresses, "wed 08:00", naive
datetimes as region-local time), arrival-time queries, and a small result object.

Time semantics. The traffic model is a snapshot: one search reads every road's modeled speed at one
local weekday and clock minute (exactly as `Region.route` does for one departure). So:

* `depart=T` (default: now): one search, every band uses the snapshot at T.
  outbound = drive away from the place leaving at T; inbound = leave elsewhere at T and drive to it.
* `arrive=T`: band m is "trips of at most m minutes that arrive by T", so it is computed with the
  snapshot at its latest departure, T - m (one search per threshold). A point counts as inside band m
  if it is inside the band of any threshold m' <= m (leaving at T - m' and arriving by T is also a trip
  of at most m minutes that arrives by T), so bands stay cumulative. Departures between thresholds are
  not checked, so with traffic on a band can be slightly smaller than a continuous-time answer.
  inbound (the default with `arrive`) = drive to the place and be there by T; outbound = leave the place
  and arrive elsewhere by T.

Direction follows the road graph's one-way and turn rules in both cases; inbound is a search on the
reversed graph, not the outbound polygon reused. Nothing here downloads, rebuilds or calls a service.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .isochrones import DIRECTIONS, IsochroneError, _thresholds, isochrones

__all__ = ["Isochrone", "isochrone"]

TRAFFIC_LIMITS = (
    "Traffic is a modeled weekly profile read at the local weekday and clock minute shown in "
    "`traffic_times`; dates, holidays, weather, incidents and live conditions have no effect.")


@dataclass(frozen=True)
class Isochrone:
    """Cumulative drive-time bands around one place, from `Region.isochrone`.

    `bands` maps minutes to a shapely (Multi)Polygon in lon/lat, or None when nothing was reached.
    `time` is the departure (`kind == "depart"`) or arrival (`kind == "arrive"`) asked for, and
    `traffic_times` the snapshot each band was computed at (with `arrive`, band m uses `time - m`).
    """

    place: Any                      # opennav.LatLon
    minutes: tuple[float, ...]
    direction: str
    kind: str                       # "depart" or "arrive"
    time: datetime
    traffic: bool
    region: str
    bands: dict[float, Any]
    traffic_times: dict[float, datetime]
    warnings: tuple[str, ...]
    _features: tuple[dict, ...] = field(repr=False, default=())

    @property
    def depart(self) -> datetime | None:
        return self.time if self.kind == "depart" else None

    @property
    def arrive(self) -> datetime | None:
        return self.time if self.kind == "arrive" else None

    def polygon(self, minutes: float):
        """The shapely geometry of one band (lon/lat), or None if it is empty."""
        return self.bands[self._key(minutes)]

    def band_of(self, point) -> float | None:
        """The smallest threshold whose band covers `point` (any `LatLon.parse` form), else None."""
        import shapely
        from .api import LatLon
        p = LatLon.parse(point)
        for m in self.minutes:
            g = self.bands[m]
            if g is not None and shapely.intersects_xy(g, p.lon, p.lat):
                return m
        return None

    def contains(self, point, minutes: float | None = None) -> bool:
        """Whether `point` is inside the band for `minutes` (default: the largest band)."""
        m = self.minutes[-1] if minutes is None else self._key(minutes)
        b = self.band_of(point)
        return b is not None and b <= m

    def area_km2(self, minutes: float) -> float:
        """Approximate area of one band in km^2 (local equirectangular projection)."""
        import math
        import shapely
        from shapely import affinity
        g = self.polygon(minutes)
        if g is None:
            return 0.0
        lat0 = self.place.lat
        g = affinity.scale(g, xfact=111.320 * math.cos(math.radians(lat0)), yfact=111.132, origin=(0, 0))
        return float(shapely.area(g))

    def geojson(self) -> dict:
        """A GeoJSON FeatureCollection (`[lon, lat]`), smallest band first, plus `warnings`.

        Each feature's properties: `minutes`, `direction`, `depart` / `arrive` (ISO, one is null),
        `traffic`, `traffic_time` (the snapshot this band was computed at; with `arrive` the band also
        includes the smaller bands, computed at their own times) and `region`.
        """
        return {"type": "FeatureCollection", "features": json.loads(json.dumps(list(self._features))),
                "warnings": list(self.warnings)}

    def to_dict(self) -> dict:
        return self.geojson()

    def _key(self, minutes: float) -> float:
        for m in self.minutes:
            if abs(m - float(minutes)) < 1e-9:
                return m
        raise KeyError(f"no {minutes:g}-minute band; bands: {[_num(m) for m in self.minutes]}")

    def text(self) -> str:
        when = f"{'leaving' if self.kind == 'depart' else 'arriving by'} {self.time:%a %Y-%m-%d %H:%M %Z}"
        how = "from" if self.direction == "outbound" else "to"
        lines = [f"Drive-time bands {how} {self.place} ({self.direction}), {when}, "
                 f"{'modeled traffic' if self.traffic else 'free flow'}, region {self.region}"]
        for m in self.minutes:
            g = self.bands[m]
            area = f"{self.area_km2(m):,.1f} km2" if g is not None else "nothing reached"
            lines.append(f"  {_num(m):>6g} min  {area}   (traffic at {_clock(self.traffic_times[m])})")
        lines += [f"  note: {w}" for w in self.warnings]
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.text()

    def __repr__(self) -> str:
        return (f"<Isochrone {self.direction} {self.kind} {self.time.isoformat()} "
                f"{[_num(m) for m in self.minutes]} min>")

    def _repr_html_(self) -> str:  # Jupyter
        import html
        return f"<pre>{html.escape(self.text())}</pre>"


def _clock(t: datetime) -> str:
    return t.strftime("%a %H:%M:%S" if t.second or t.microsecond else "%a %H:%M")


def _num(m: float):
    return int(m) if float(m).is_integer() else m


def isochrone(region, place, minutes, *, depart=None, arrive=None, direction: str | None = None,
              traffic: bool | None = None) -> Isochrone:
    """Implementation of `Region.isochrone`; see the module docstring for the semantics."""
    if depart is not None and arrive is not None:
        raise ValueError("give either depart or arrive, not both")
    kind = "arrive" if arrive is not None else "depart"
    if direction is None:
        direction = "inbound" if kind == "arrive" else "outbound"
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}, got {direction!r}")
    if traffic is None:
        traffic = bool(getattr(region._provider, "traffic_model", True))
    if not isinstance(traffic, bool):
        raise ValueError(f"traffic must be True or False, got {traffic!r}")
    thresholds = _thresholds([minutes] if isinstance(minutes, (int, float)) else minutes)
    p = region.resolve(place)
    when = region.departure(arrive if kind == "arrive" else depart)

    if kind == "depart":
        runs = [(when, thresholds)]
    else:
        # band m: latest departure that can still arrive by `when` within m minutes
        # Travel minutes are elapsed time, including across daylight-saving changes.
        arrival_utc = when.astimezone(timezone.utc)
        runs = [((arrival_utc - timedelta(minutes=m)).astimezone(when.tzinfo), [m]) for m in thresholds]

    import shapely
    from shapely.geometry import shape
    raw: dict[float, Any] = {}
    snapshot: dict[float, datetime] = {}
    warnings: list[str] = []
    for t, ms in runs:
        try:
            fc = isochrones([[p.lat, p.lon]], ms, t, direction=direction, traffic=traffic,
                            engine=region.engine)
        except IsochroneError as e:
            raise ValueError(str(e)) from None
        got = {float(f["properties"]["minutes"]): shape(f["geometry"]) for f in fc["features"]}
        for m in ms:
            raw[m] = got.get(float(m))
            snapshot[m] = t
        for w in fc["warnings"]:
            if w not in warnings:
                warnings.append(w)
    if traffic:
        warnings.append(TRAFFIC_LIMITS)

    bands: dict[float, Any] = {}
    acc = None
    for m in thresholds:  # ascending: each band includes the smaller ones (already true for one snapshot)
        g = raw[m]
        if kind == "arrive" and acc is not None:
            g = acc if g is None else shapely.union(acc, g)
        bands[m] = g
        acc = g

    features = []
    for m in thresholds:
        g = bands[m]
        if g is None or g.is_empty:
            bands[m] = None
            continue
        features.append({
            "type": "Feature",
            "geometry": json.loads(shapely.to_geojson(g)),
            "properties": {"minutes": _num(m), "direction": direction,
                           "depart": when.isoformat() if kind == "depart" else None,
                           "arrive": when.isoformat() if kind == "arrive" else None,
                           "traffic": traffic, "traffic_time": snapshot[m].isoformat(), "region": region.name},
        })
    return Isochrone(place=p, minutes=tuple(thresholds), direction=direction, kind=kind, time=when,
                     traffic=traffic, region=region.name, bands=bands, traffic_times=snapshot,
                     warnings=tuple(warnings), _features=tuple(features))
