"""Distance and ETA of the single best route, without building directions.

`route_summary(engine, origin, destination, departure)` runs the same snapping, traffic
weights, turn costs and partial first/last edge fractions as the full provider
(`OpenNavProvider.route_points` with no alternatives), then stops: no guidance steps,
no geometry, no congestion descriptions, no summary text, no alternates. For the same
engine and inputs the two agree exactly (see tests/test_summary.py).

It is meant for batch work on pre-resolved coordinates (#52, #53), so it takes
(lat, lon) tuples and an explicit timezone-aware departure, and always uses the traffic
model.
"""
from __future__ import annotations

import math
from datetime import datetime

from .search import traversed_fractions


class SummaryError(ValueError):
    """A trip that has no summary: bad input, no drivable road nearby, or no route."""


def _point(name: str, value) -> tuple[float, float]:
    try:
        lat, lon = value
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise SummaryError(f"{name} must be a (lat, lon) pair of numbers, got {value!r}") from None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise SummaryError(f"{name} {value!r}: latitude and longitude must be finite numbers")
    if not -90.0 <= lat <= 90.0:
        raise SummaryError(f"{name} {value!r}: latitude {lat:g} is outside -90 to 90")
    if not -180.0 <= lon <= 180.0:
        raise SummaryError(f"{name} {value!r}: longitude {lon:g} is outside -180 to 180")
    return lat, lon


def route_summary(engine, origin: tuple[float, float], destination: tuple[float, float],
                  departure: datetime) -> tuple[float, float]:
    """(distance_m, duration_s) of the best route, with time-of-day traffic at `departure`.

    `origin` and `destination` are (lat, lon). `departure` must carry an explicit UTC
    offset; as in the full provider, the traffic model reads its wall clock and weekday in
    that offset, so pass the departure in the region's local time. Distance counts only
    the driven part of the first and last edge and each pass over an edge that is driven
    twice; duration adds turn and intersection delays. Raises `SummaryError` (a
    `ValueError`) for invalid input, an origin or destination with no drivable road, or
    an unreachable pair.
    """
    if not isinstance(departure, datetime) or departure.tzinfo is None or departure.utcoffset() is None:
        raise SummaryError(f"departure must be a datetime with an explicit UTC offset, got {departure!r}")
    o = _point("origin", origin)
    d = _point("destination", destination)
    g, router = engine.graph, engine.router
    try:
        src = router.snap(*o)
        dst = router.snap(*d)
        (path,) = router.search(src, dst, departure, traffic=True, alternatives=0)
    except ValueError as e:
        raise SummaryError(str(e)) from None
    times, turns = router.path_times(path)
    lengths = g.length_m[path.edges] * traversed_fractions(len(path.edges), path.start_frac, path.end_frac)
    return float(lengths.sum()), float((times + turns).sum())
