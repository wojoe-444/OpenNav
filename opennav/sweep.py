"""Departure-time sweep: when does the preferred road change as you leave later?

Resolves the endpoints and loads the local engine once, then asks the local
provider for the best route at each of N evenly spaced departures. Every sample
is evaluated independently. All numbers are modeled predictions from OpenNav's
own traffic model, never observed or live traffic.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .models import RouteRequest
from .render import fmt_duration

MIN_SAMPLES = 1
MAX_SAMPLES = 96


@dataclass
class SweepSample:
    departure: datetime  # timezone-aware, in the sweep's zone
    arrival: datetime
    duration_s: float
    static_duration_s: float | None
    summary: str
    earliest_arrival: bool = False
    shortest_drive: bool = False

    @property
    def delay_s(self) -> float | None:
        """Modeled delay versus free flow (None when the provider gives no free-flow time)."""
        if self.static_duration_s is None:
            return None
        return max(0.0, self.duration_s - self.static_duration_s)

    def to_dict(self) -> dict:
        return {
            "departure": self.departure.isoformat(),
            "arrival": self.arrival.isoformat(),
            "duration_s": self.duration_s,
            "static_duration_s": self.static_duration_s,
            "delay_s": self.delay_s,
            "summary": self.summary,
            "earliest_arrival": self.earliest_arrival,
            "shortest_drive": self.shortest_drive,
        }


@dataclass
class SweepResult:
    origin: str
    destination: str
    samples: list[SweepSample]

    def to_dict(self) -> dict:
        return {"origin": self.origin, "destination": self.destination,
                "modeled": True, "samples": [s.to_dict() for s in self.samples]}


def validate(start: datetime | None, count: int, interval_min: float) -> None:
    if start is None or start.tzinfo is None:
        raise ValueError("sweep needs an explicit, timezone-aware start (not 'now'), e.g. --start 'wed 07:00'")
    if isinstance(count, bool) or not isinstance(count, int) or not MIN_SAMPLES <= count <= MAX_SAMPLES:
        raise ValueError(f"count must be a whole number from {MIN_SAMPLES} to {MAX_SAMPLES}, got {count!r}")
    if isinstance(interval_min, bool) or not math.isfinite(interval_min) or interval_min <= 0:
        raise ValueError(f"interval must be a positive number of minutes, got {interval_min!r}")


def departures(start: datetime, count: int, interval_min: float) -> list[datetime]:
    """`count` departures spaced by real elapsed time, shown in the start's own zone.

    Stepping is done in UTC so a sweep that crosses midnight or a DST change spaces
    departures by true minutes (wall-clock addition would skip or repeat an hour).
    """
    validate(start, count, interval_min)
    base = start.astimezone(timezone.utc)
    step = timedelta(minutes=interval_min)
    return [(base + i * step).astimezone(start.tzinfo) for i in range(count)]


def run_sweep(provider, origin: str, destination: str, start: datetime, count: int = 5,
              interval_min: float = 15) -> SweepResult:
    """Sweep departures with `provider` (OpenNavProvider or any object with
    resolve / engine / route_points). Endpoints and the engine are set up once."""
    when = departures(start, count, interval_min)  # validates before any geocoding or engine load
    o = provider.resolve(origin)
    d = provider.resolve(destination)
    eng = provider.engine([o, d])
    samples = []
    for dep in when:
        req = RouteRequest(origin=origin, destination=destination, departure=dep, alternatives=True)
        best = provider.route_points(eng, req, o, d).best
        arrival = (dep.astimezone(timezone.utc) + timedelta(seconds=best.duration_s)).astimezone(dep.tzinfo)
        samples.append(SweepSample(dep, arrival, best.duration_s, best.static_duration_s, best.summary))
    _mark(samples)
    return SweepResult(origin, destination, samples)


def _mark(samples: list[SweepSample]) -> None:
    """Flag the earliest arrival and the shortest drive separately. Ties are compared at
    whole-second resolution and every tied sample is flagged."""
    first = min(s.arrival.astimezone(timezone.utc).replace(microsecond=0) for s in samples)
    shortest = min(round(s.duration_s) for s in samples)
    for s in samples:
        s.earliest_arrival = s.arrival.astimezone(timezone.utc).replace(microsecond=0) == first
        s.shortest_drive = round(s.duration_s) == shortest


def format_sweep(res: SweepResult) -> str:
    zone = res.samples[0].departure.tzname() or ""
    rows = [("Depart", "Arrive", "ETA", "Delay", "Via", "")]
    for s in res.samples:
        marks = ", ".join(m for m, on in (("earliest arrival", s.earliest_arrival),
                                          ("shortest drive", s.shortest_drive)) if on)
        delay = "n/a" if s.delay_s is None else f"+{fmt_duration(s.delay_s)}" if round(s.delay_s / 60) else "none"
        rows.append((s.departure.strftime("%a %H:%M"), s.arrival.strftime("%a %H:%M"),
                     fmt_duration(s.duration_s), delay, s.summary or "-", marks))
    w = [max(len(r[i]) for r in rows) for i in range(5)]
    out = [f"From: {res.origin}", f"To:   {res.destination}", f"Times in {zone}. Delay is versus free flow.", ""]
    for r in rows:
        out.append("  ".join(r[i].ljust(w[i]) for i in range(5)) + (f"  {r[5]}" if r[5] else ""))
    out += ["", "Modeled predictions from OpenNav's traffic model, not live or observed traffic."]
    return "\n".join(out)
