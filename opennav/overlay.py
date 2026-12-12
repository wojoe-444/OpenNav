"""Private, local traffic overlays: your own observations, time costs and road closures.

An overlay is a small description of what *you* know about the roads that the shared model does
not: travel speeds you measured, a fixed extra cost on a road you want to avoid, a closed
bridge. It is applied per query on top of an engine and never changes that engine, its cache,
`engine/params.json` or anything another caller sees (see `opennav.engine.overlay`).

    from opennav import overlay as ov
    o = ov.TrafficOverlay(name="my commute", entries=[
        ov.Closure(ov.Road(at=(33.75, -84.39)), ov.Provenance("city notice 2026-12-01", "manual"),
                   window=ov.TimeWindow(valid_from=datetime(2026, 12, 1), valid_until=datetime(2027, 1, 15))),
        ov.SpeedObservation(ov.Road(at=(33.80, -84.41), heading_deg=180), speed_kph=22.0,
                            provenance=ov.Provenance("my dashcam log", "observation"),
                            window=ov.TimeWindow(days=(0, 1, 2, 3, 4), start="07:30", end="09:00")),
    ])
    trip = ov.route_with_overlay(engine, request, o)
    trip.routes[0].free_flow_s, trip.routes[0].modeled_s, trip.routes[0].overlay_s

Units are part of every field name: speeds in km/h (`speed_kph`), times in seconds (`extra_s`,
`*_s`), headings in degrees clockwise from north, clock times as local "HH:MM" and datetimes as
naive local wall-clock time (the clock the engine's traffic model reads). JSON files use the same
names, and a key without its unit (`speed`, `delay`) is rejected rather than guessed.

Privacy: nothing here touches the network, logs, or writes a file unless you call
`TrafficOverlay.save`. Provenance is required on every entry so an estimate can always say
whose data changed it.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Union

import numpy as np

FORMAT_VERSION = 1
KINDS = ("observation", "snapshot", "manual", "calibration")
MAX_SPEED_KPH = 250.0


class OverlayError(ValueError):
    """An overlay that cannot be applied as written (bad units, unknown road, wrong graph...)."""


def _minutes(text: str) -> int:
    try:
        h, m = text.split(":")
        v = int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        raise OverlayError(f"clock time {text!r} must be 'HH:MM' (local, 24 h)") from None
    if not (0 <= int(m) < 60 and 0 <= v <= 24 * 60):
        raise OverlayError(f"clock time {text!r} is outside 00:00-24:00")
    return v


@dataclass(frozen=True)
class Provenance:
    """Where an entry came from. `source` is free text you choose (never sent anywhere)."""

    source: str
    kind: str = "manual"            # observation | snapshot | manual | calibration
    collected: str | None = None    # when the data was gathered, free text or ISO date
    note: str = ""

    def __post_init__(self):
        if not self.source or not str(self.source).strip():
            raise OverlayError("provenance.source is required (say where the data came from)")
        if self.kind not in KINDS:
            raise OverlayError(f"provenance.kind {self.kind!r} must be one of {KINDS}")


@dataclass(frozen=True)
class TimeWindow:
    """When an entry applies, in local wall-clock time.

    `days`: weekdays (Monday = 0). `start`/`end`: "HH:MM"; `end` is exclusive, "24:00" allowed,
    and `start > end` wraps past midnight (the part after midnight belongs to the next day, so
    a Friday 22:00-02:00 window covers Saturday 01:00). `valid_from`/`valid_until` (naive local
    datetimes, `until` exclusive) bound the window to a date range, e.g. a closure's duration or
    a live snapshot's expiry.
    """

    days: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)
    start: str = "00:00"
    end: str = "24:00"
    valid_from: datetime | None = None
    valid_until: datetime | None = None

    def __post_init__(self):
        object.__setattr__(self, "days", tuple(sorted(set(int(d) for d in self.days))))
        if not self.days or any(d < 0 or d > 6 for d in self.days):
            raise OverlayError(f"window days {self.days} must be weekdays 0 (Monday) to 6 (Sunday)")
        _minutes(self.start), _minutes(self.end)
        for v in (self.valid_from, self.valid_until):
            if v is not None and v.tzinfo is not None:
                raise OverlayError("valid_from/valid_until are naive local times (no timezone), like departures")
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise OverlayError("valid_until must be after valid_from")

    def contains(self, when: datetime) -> bool:
        when = when.replace(tzinfo=None)
        if self.valid_from is not None and when < self.valid_from:
            return False
        if self.valid_until is not None and when >= self.valid_until:
            return False
        m = when.hour * 60 + when.minute
        s, e = _minutes(self.start), _minutes(self.end)
        if s <= e:
            return when.weekday() in self.days and s <= m < e
        # wraps midnight: evening part on a listed day, morning part on the day after one
        return (m >= s and when.weekday() in self.days) or (m < e and (when.weekday() - 1) % 7 in self.days)

    @property
    def always(self) -> bool:
        return (len(self.days) == 7 and _minutes(self.start) == 0 and _minutes(self.end) == 1440
                and self.valid_from is None and self.valid_until is None)


ALWAYS = TimeWindow()


@dataclass(frozen=True)
class Road:
    """Which directed graph edges an entry is about.

    `at=(lat, lon)`: the road piece nearest that point (highways included), both directions, or
    only the direction within 45 degrees of `heading_deg` when given. Resolved on the graph an
    overlay is applied to, so it survives rebuilds of that region.
    `edges`: explicit directed edge ids of one graph build. Edge ids change between builds, so
    an overlay that uses them must set `TrafficOverlay.graph_fingerprint` to that build's
    `opennav.engine.overlay.graph_fingerprint(graph)`; applying it to any other graph is refused.
    """

    at: tuple[float, float] | None = None
    heading_deg: float | None = None
    edges: tuple[int, ...] = ()
    max_snap_m: float = 50.0

    def __post_init__(self):
        object.__setattr__(self, "edges", tuple(int(e) for e in self.edges))
        if self.at is not None:
            object.__setattr__(self, "at", (float(self.at[0]), float(self.at[1])))
            lat, lon = self.at
            if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
                raise OverlayError(f"road point {self.at} is not a valid (lat, lon)")
        if (self.at is None) == (not self.edges):
            raise OverlayError("a road needs exactly one of `at=(lat, lon)` or `edges=(...)`")
        if self.heading_deg is not None and self.at is None:
            raise OverlayError("heading_deg needs `at`; explicit edges are already directed")


@dataclass(frozen=True)
class SpeedObservation:
    """A travel speed you observed on a road, in km/h, during `window`.

    While the window is active the observed time (length / speed) replaces the modeled time on
    those edges; several active observations on one edge are averaged by travel time (the
    harmonic mean of their speeds). Observations are traffic: they apply only to traffic-aware
    queries, never to free-flow estimates.
    """

    road: Road
    speed_kph: float
    provenance: Provenance
    window: TimeWindow = ALWAYS
    observed_at: datetime | None = None   # when the sample was taken (used by local calibration)
    samples: int = 1                       # how many raw measurements this speed summarizes

    def __post_init__(self):
        if not (math.isfinite(self.speed_kph) and 0 < self.speed_kph <= MAX_SPEED_KPH):
            raise OverlayError(f"speed_kph={self.speed_kph} must be in (0, {MAX_SPEED_KPH}]; "
                               "use a Closure for a road you cannot drive")
        if self.samples < 1:
            raise OverlayError("samples must be >= 1")


@dataclass(frozen=True)
class TimeCost:
    """A custom time cost on a road: `time * multiplier + extra_s` seconds per traversal.

    Applied after observations, during `window`, to traffic-aware and free-flow queries alike.
    `extra_s` is charged once per traversed directed edge (prorated on a partly driven first or
    last edge, like every edge time). Costs from several active entries combine: multipliers
    multiply, extra seconds add. They are real time in the reported duration, not a hidden
    routing penalty, so they should describe something you expect to wait (a school zone, a
    slow gate) rather than a preference.
    """

    road: Road
    provenance: Provenance
    multiplier: float = 1.0
    extra_s: float = 0.0
    window: TimeWindow = ALWAYS

    def __post_init__(self):
        if not (math.isfinite(self.multiplier) and 0 < self.multiplier <= 100):
            raise OverlayError(f"multiplier={self.multiplier} must be in (0, 100]")
        if not (math.isfinite(self.extra_s) and 0 <= self.extra_s <= 86_400):
            raise OverlayError(f"extra_s={self.extra_s} must be in [0, 86400] seconds")


@dataclass(frozen=True)
class Closure:
    """The road cannot be driven during `window`: routes avoid it, and a trip that starts or ends
    on it only uses an open direction (or fails with a clear error when none is open)."""

    road: Road
    provenance: Provenance
    window: TimeWindow = ALWAYS
    reason: str = ""


Entry = Union[SpeedObservation, TimeCost, Closure]


@dataclass
class TrafficOverlay:
    """A named, private set of entries. Apply with `route_with_overlay` or `overlay_engine`."""

    name: str = "private overlay"
    entries: list[Entry] = field(default_factory=list)
    graph_fingerprint: str | None = None  # required to apply entries that use explicit edge ids

    def active(self, when: datetime | None) -> list[tuple[int, Entry]]:
        """(index, entry) pairs whose window contains `when` (None: always-on entries only)."""
        return [(i, e) for i, e in enumerate(self.entries)
                if (e.window.always if when is None else e.window.contains(when))]

    # ---- JSON (explicit units; unknown or unit-less keys are refused)
    def to_dict(self) -> dict:
        return {"version": FORMAT_VERSION, "name": self.name, "graph_fingerprint": self.graph_fingerprint,
                "entries": [_entry_to_dict(e) for e in self.entries]}

    @classmethod
    def from_dict(cls, data: dict) -> "TrafficOverlay":
        if data.get("version") != FORMAT_VERSION:
            raise OverlayError(f"overlay version {data.get('version')!r} is not supported (expected {FORMAT_VERSION})")
        _only(data, {"version", "name", "graph_fingerprint", "entries"}, "overlay")
        return cls(name=data.get("name", "private overlay"), graph_fingerprint=data.get("graph_fingerprint"),
                   entries=[_entry_from_dict(d, i) for i, d in enumerate(data.get("entries", []))])

    def save(self, path: str | Path) -> Path:
        """Write the overlay to a local JSON file (the only way it is ever written anywhere)."""
        p = Path(path)
        p.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        return p

    @classmethod
    def load(cls, path: str | Path) -> "TrafficOverlay":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def live_snapshot(speeds: dict[Road, float], taken_at: datetime, provenance: Provenance,
                  valid_for_min: float = 15.0) -> list[SpeedObservation]:
    """Speeds (km/h) you captured at one moment, valid for `valid_for_min` minutes after it.

    A snapshot is user-supplied: OpenNav never fetches one. It expires on its own, so a stale
    snapshot silently stops applying instead of skewing later departures."""
    if provenance.kind != "snapshot":
        provenance = Provenance(provenance.source, "snapshot", provenance.collected or taken_at.isoformat(),
                                provenance.note)
    if not (valid_for_min > 0):
        raise OverlayError("valid_for_min must be positive")
    w = TimeWindow(valid_from=taken_at, valid_until=taken_at + timedelta(minutes=valid_for_min))
    return [SpeedObservation(road, float(kph), provenance, window=w, observed_at=taken_at)
            for road, kph in speeds.items()]


# ---- (de)serialization helpers
_TYPES = {"speed": SpeedObservation, "time_cost": TimeCost, "closure": Closure}
_TYPE_NAME = {v: k for k, v in _TYPES.items()}
_FIELDS = {"speed": {"type", "road", "speed_kph", "provenance", "window", "observed_at", "samples"},
           "time_cost": {"type", "road", "provenance", "window", "multiplier", "extra_s"},
           "closure": {"type", "road", "provenance", "window", "reason"}}
_UNITLESS = {"speed": "speed_kph", "delay": "extra_s", "extra": "extra_s", "delay_s": "extra_s",
             "time": "extra_s", "kph": "speed_kph", "mph": "speed_kph (convert: mph * 1.609344)",
             "speed_mph": "speed_kph (convert: mph * 1.609344)"}


def _only(d: dict, allowed: set, what: str) -> None:
    extra = set(d) - allowed
    if extra:
        hints = [f"{k!r} (did you mean {_UNITLESS[k]!r}?)" if k in _UNITLESS else repr(k) for k in sorted(extra)]
        raise OverlayError(f"{what}: unknown key(s) {', '.join(hints)}; allowed: {sorted(allowed)}")


def _dt(v):
    return None if v is None else datetime.fromisoformat(v)


def _window_to_dict(w: TimeWindow) -> dict:
    return {"days": list(w.days), "start": w.start, "end": w.end,
            "valid_from": w.valid_from.isoformat() if w.valid_from else None,
            "valid_until": w.valid_until.isoformat() if w.valid_until else None}


def _road_to_dict(r: Road) -> dict:
    if r.at is not None:
        return {"at": list(r.at), "heading_deg": r.heading_deg, "max_snap_m": r.max_snap_m}
    return {"edges": list(r.edges)}


def _entry_to_dict(e: Entry) -> dict:
    t = _TYPE_NAME[type(e)]
    d: dict[str, Any] = {"type": t, "road": _road_to_dict(e.road),
                         "provenance": {"source": e.provenance.source, "kind": e.provenance.kind,
                                        "collected": e.provenance.collected, "note": e.provenance.note},
                         "window": _window_to_dict(e.window)}
    if t == "speed":
        d.update(speed_kph=e.speed_kph, samples=e.samples,
                 observed_at=e.observed_at.isoformat() if e.observed_at else None)
    elif t == "time_cost":
        d.update(multiplier=e.multiplier, extra_s=e.extra_s)
    else:
        d.update(reason=e.reason)
    return d


def _entry_from_dict(d: dict, i: int) -> Entry:
    t = d.get("type")
    if t not in _TYPES:
        raise OverlayError(f"entry {i}: type {t!r} must be one of {sorted(_TYPES)}")
    _only(d, _FIELDS[t], f"entry {i} ({t})")
    if "provenance" not in d:
        raise OverlayError(f"entry {i}: provenance is required")
    road = dict(d.get("road") or {})
    _only(road, {"at", "heading_deg", "edges", "max_snap_m"}, f"entry {i} road")
    w = dict(d.get("window") or {})
    _only(w, {"days", "start", "end", "valid_from", "valid_until"}, f"entry {i} window")
    prov = dict(d["provenance"])
    _only(prov, {"source", "kind", "collected", "note"}, f"entry {i} provenance")
    kw: dict[str, Any] = dict(
        road=Road(at=tuple(road["at"]) if road.get("at") is not None else None,
                  heading_deg=road.get("heading_deg"), edges=tuple(road.get("edges") or ()),
                  max_snap_m=road.get("max_snap_m", 50.0)),
        provenance=Provenance(**prov),
        window=TimeWindow(days=tuple(w.get("days", range(7))), start=w.get("start", "00:00"),
                          end=w.get("end", "24:00"), valid_from=_dt(w.get("valid_from")),
                          valid_until=_dt(w.get("valid_until"))))
    if t == "speed":
        if "speed_kph" not in d:
            raise OverlayError(f"entry {i}: speed entries need 'speed_kph'")
        kw.update(speed_kph=float(d["speed_kph"]), observed_at=_dt(d.get("observed_at")),
                  samples=int(d.get("samples", 1)))
    elif t == "time_cost":
        kw.update(multiplier=float(d.get("multiplier", 1.0)), extra_s=float(d.get("extra_s", 0.0)))
    else:
        kw.update(reason=d.get("reason", ""))
    return _TYPES[t](**kw)


# ---- routing with an overlay, and what it changed
@dataclass
class AppliedEntry:
    """One overlay entry that touched a route: how many of its edges the route drives and the
    seconds it added (negative: saved) relative to the shared model on that same path."""

    index: int
    type: str
    provenance: Provenance
    edges_on_route: int
    delta_s: float


@dataclass
class RouteEstimate:
    """Three estimates for one route, all in seconds, all along the same path:

    - `free_flow_s`: shared model, no traffic (Route.static_duration_s)
    - `modeled_s`: shared model at the departure time (what you would get without the overlay)
    - `overlay_s`: with the overlay's observations, time costs and closures (Route.duration_s)
    """

    free_flow_s: float
    modeled_s: float
    overlay_s: float
    applied: list[AppliedEntry]


@dataclass
class OverlayResult:
    result: Any                     # opennav.models.RouteResult, routed with the overlay
    routes: list[RouteEstimate]     # parallel to result.routes
    overlay_name: str
    closures_active: list[AppliedEntry]  # every closure in force at the departure (edges_on_route = 0)


def route_with_overlay(engine, request, overlay: TrafficOverlay, *, traffic: bool = True,
                       alternatives: int = 2, clock=None) -> OverlayResult:
    """Route `request` on `engine` with `overlay` applied, without touching `engine`.

    `request.origin`/`destination` must be "lat,lon" here (no geocoding, so no address is
    looked up anywhere). The departure (or `clock()`, default now) is read as local time.
    """
    from .providers.base import ProviderError
    from .providers.opennav_local import OpenNavProvider, parse_latlon

    o, d = parse_latlon(request.origin), parse_latlon(request.destination)
    if o is None or d is None:
        raise ProviderError("route_with_overlay needs 'lat,lon' origin and destination")
    prov = OpenNavProvider(alternatives=alternatives, traffic_model=traffic, clock=clock)
    if request.departure is None:
        request = replace(request, departure=prov._clock())
    return _route_points(engine, request, overlay, prov, o, d)


def _route_points(engine, request, overlay, prov, o, d) -> OverlayResult:
    """Apply the same resolved endpoints and departure to every part of the query."""
    from .engine.overlay import overlay_engine

    departure = request.departure
    traffic = prov.traffic_model
    view = overlay_engine(engine, overlay, departure)
    result = prov.route_points(view, request, o, d)

    paths = view.router.last_paths
    # route_points sorts routes by duration (stable sort); repeat it to line paths up with routes
    durs = [float(np.add(*view.router.path_times(p)).sum()) for p in paths]
    paths = [paths[i] for i in sorted(range(len(paths)), key=lambda i: durs[i])]
    estimates = []
    for route, p in zip(result.routes, paths):
        modeled = view.base_duration(p, departure, traffic)
        estimates.append(RouteEstimate(free_flow_s=float(route.static_duration_s),
                                       modeled_s=modeled, overlay_s=float(route.duration_s),
                                       applied=view.applied(p, departure, traffic)))
        n = len(estimates[-1].applied)
        if n:
            route.warnings.append(f"Estimate uses {n} private overlay entr{'y' if n == 1 else 'ies'} "
                                  f"from '{overlay.name}'")
    closures = [AppliedEntry(i, "closure", e.provenance, 0, 0.0) for i, e in overlay.active(departure)
                if isinstance(e, Closure)]
    return OverlayResult(result=result, routes=estimates, overlay_name=overlay.name, closures_active=closures)
