"""Departure-time sweep: the same trip evaluated at evenly spaced departures.

Everything here is a prediction from OpenNav's local engine and its modeled
time-of-day traffic, not observed traffic. Each departure is routed
independently (a fresh search, nothing carried over) with the endpoints
resolved and the engine loaded once.

The provider only needs `resolve(text) -> (lat, lon)`, `engine(points)` and
`route_points(engine, request, origin, destination) -> RouteResult`
(`OpenNavProvider` has all three), so tests can pass a synthetic one.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import RouteRequest
from .providers.base import ProviderError
from .render import fmt_distance, fmt_duration
from .timeparse import parse_departure

MIN_COUNT, MAX_COUNT = 1, 96
TIE_TOLERANCE_S = 0.5  # durations closer than this are the same minute-level answer

NOTE = "Modeled predictions from OpenNav's local traffic model, not observed traffic."


@dataclass
class SweepRow:
    departure: datetime  # tz-aware, in the sweep's timezone
    arrival: datetime
    duration_s: float
    free_flow_s: float | None
    delay_s: float | None  # duration minus free flow; None when free flow is unknown
    distance_m: float
    road: str  # the preferred route's summary
    route_changed: bool = False  # preferred road differs from the previous departure's
    earliest_arrival: bool = False
    shortest_drive: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d["departure"], d["arrival"] = self.departure.isoformat(), self.arrival.isoformat()
        return d


@dataclass
class Sweep:
    origin: str
    destination: str
    tz: str
    interval_min: float
    rows: list[SweepRow]
    note: str = NOTE

    def to_dict(self) -> dict:
        return {"origin": self.origin, "destination": self.destination, "tz": self.tz,
                "interval_min": self.interval_min, "note": self.note,
                "rows": [r.to_dict() for r in self.rows]}


def validate(count: int, interval_min: float) -> None:
    if isinstance(count, bool) or not isinstance(count, int) or not MIN_COUNT <= count <= MAX_COUNT:
        raise ValueError(f"--count must be a whole number from {MIN_COUNT} to {MAX_COUNT}, got {count!r}")
    if not isinstance(interval_min, (int, float)) or isinstance(interval_min, bool) \
            or not math.isfinite(interval_min) or interval_min <= 0:
        raise ValueError(f"--interval-min must be a positive number of minutes, got {interval_min!r}")


def departures(start: datetime, count: int, interval_min: float, tz: str) -> list[datetime]:
    """`count` departures spaced `interval_min` apart in real elapsed time (so a
    daylight-saving change does not stretch or squeeze the spacing), shown in `tz`."""
    zone = ZoneInfo(tz)
    base = start.astimezone(timezone.utc)
    return [(base + timedelta(minutes=interval_min * i)).astimezone(zone) for i in range(count)]


def run_sweep(provider, origin: str, destination: str, start: str | None, count: int,
              interval_min: float, tz: str = "America/New_York", now: datetime | None = None) -> Sweep:
    validate(count, interval_min)
    if start is None or not start.strip() or start.strip().lower() == "now":
        raise ValueError('a sweep needs an explicit --start such as "wed 07:00" ("now" is not accepted)')
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(f"unknown timezone {tz!r}") from None
    first = parse_departure(start, tz, now=now)
    when = departures(first, count, interval_min, tz)

    # Resolve and load once; every departure then gets its own independent search.
    o, d = provider.resolve(origin), provider.resolve(destination)
    eng = provider.engine([o, d])
    rows: list[SweepRow] = []
    for dep in when:
        req = RouteRequest(origin=origin, destination=destination, departure=dep, alternatives=False)
        result = provider.route_points(eng, req, o, d)
        if not result.routes:
            raise ProviderError(f"no route found for departure {dep.isoformat()}")
        best = result.best
        free = best.static_duration_s
        rows.append(SweepRow(
            departure=dep, arrival=(dep.astimezone(timezone.utc) + timedelta(seconds=best.duration_s)).astimezone(dep.tzinfo),
            duration_s=best.duration_s, free_flow_s=free,
            delay_s=None if free is None else max(0.0, best.duration_s - free),
            distance_m=best.distance_m, road=best.summary,
        ))
    mark(rows)
    return Sweep(origin=origin, destination=destination, tz=tz, interval_min=interval_min, rows=rows)


def mark(rows: list[SweepRow]) -> None:
    """Flag the earliest arrival and the shortest drive separately. Ties are all
    flagged; waiting can shorten the drive while arriving later, so the two
    flags can land on different rows."""
    if not rows:
        return
    # timestamps, not datetimes: same-zone aware datetimes compare by wall clock, which is
    # ambiguous across a daylight-saving fall-back
    best_arrival = min(r.arrival.timestamp() for r in rows)
    best_drive = min(r.duration_s for r in rows)
    for i, r in enumerate(rows):
        r.earliest_arrival = r.arrival.timestamp() - best_arrival < TIE_TOLERANCE_S
        r.shortest_drive = r.duration_s - best_drive < TIE_TOLERANCE_S
        r.route_changed = i > 0 and r.road != rows[i - 1].road


def _clock(dt: datetime, ref: datetime) -> str:
    """HH:MM, with the weekday when the date differs from `ref` (midnight rollover)."""
    s = dt.strftime("%H:%M")
    return s if dt.date() == ref.date() else f"{dt:%a} {s}"


def to_text(sweep: Sweep) -> str:
    head = ["Departs", "Arrives", "ETA", "Delay vs free flow", "Via", ""]
    body = []
    for r in sweep.rows:
        flags = []
        if r.earliest_arrival:
            flags.append("EARLIEST ARRIVAL")
        if r.shortest_drive:
            flags.append("SHORTEST DRIVE")
        if r.route_changed:
            flags.append("route changed")
        body.append([
            f"{r.departure:%a %H:%M}", _clock(r.arrival, r.departure), fmt_duration(r.duration_s),
            "n/a" if r.delay_s is None else f"+{fmt_duration(r.delay_s)}" if r.delay_s >= 30 else "none",
            r.road or "-", ", ".join(flags),
        ])
    widths = [max(len(row[i]) for row in [head, *body]) for i in range(len(head))]
    fmt = lambda row: "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip()  # noqa: E731
    first = sweep.rows[0]
    lines = [f"{sweep.origin} -> {sweep.destination}   ({fmt_distance(first.distance_m)}, times in {sweep.tz})",
             "", fmt(head), fmt(["-" * w for w in widths]), *(fmt(r) for r in body), "", sweep.note]
    return "\n".join(lines)
