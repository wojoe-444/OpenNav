"""Streaming CSV batch routing: one distance and modeled ETA per coordinate pair, offline.

    opennav batch INPUT OUTPUT          ("-" means stdin / stdout)

Input header (exact names, any order, extra columns ignored):
    id,origin_lat,origin_lon,destination_lat,destination_lon,departure
`departure` is ISO 8601 and must carry a UTC offset (`2026-11-18T08:00:00-05:00` or `...Z`).
Output header: `id,distance_m,duration_s,error`, one output row per input row, in order.
A failed row has an empty distance/duration and a non-empty `error`; it is never a route.

Rows are read, routed and written one at a time, so memory does not grow with the file.
`--group-window N` opts in to a bounded variant (#59): up to N rows are buffered, rows that share an
origin and departure minute share one forward search when that provably gives the identical answer,
and results are still written in input order. Memory is bounded by N, not by the file.
Nothing here downloads or builds data: a trip is routed only if a prebuilt region graph for
its endpoints already exists (see `opennav data build`).
"""
from __future__ import annotations

import csv
import math
import sys
from itertools import islice
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Iterator, TextIO

from .models import RouteRequest
from .providers.base import ProviderError

INPUT_COLUMNS = ("id", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure")
OUTPUT_COLUMNS = ("id", "distance_m", "duration_s", "error")

# (engine, (lat, lon), (lat, lon), departure) -> (distance_m, duration_s)
RouteFn = Callable[[object, tuple, tuple, datetime], tuple]
# [(lat, lon), (lat, lon)] -> engine; raises ProviderError / ValueError when no prebuilt engine serves them
EngineFn = Callable[[list], object]
# (engine, origin, departure, [destination, ...]) -> [(distance_m, duration_s) | None, ...]; None = route that row alone
SharedFn = Callable[[object, tuple, datetime, list], list]


class BatchError(ValueError):
    """The batch cannot run or continue (bad header, unreadable input, unusable paths)."""


@dataclass
class BatchStats:
    rows: int = 0
    routed: int = 0
    failed: int = 0
    shared: int = 0  # rows answered from a shared-origin search (grouping only)


MAX_GROUP_WINDOW = 100_000  # rows buffered at most; keeps the opt-in mode's memory bounded


class Header:
    """Column positions of a validated input header."""

    def __init__(self, fields: list[str]):
        names = [f.strip() for f in fields]
        if names and names[0].startswith("﻿"):
            names[0] = names[0][1:].strip()
        missing = [c for c in INPUT_COLUMNS if c not in names]
        if missing:
            raise BatchError(f"input header is missing column(s): {', '.join(missing)} "
                             f"(expected {','.join(INPUT_COLUMNS)})")
        repeated = [c for c in INPUT_COLUMNS if names.count(c) > 1]
        if repeated:
            raise BatchError(f"input header repeats column(s): {', '.join(repeated)}")
        self.width = len(names)
        self.pos = {c: names.index(c) for c in INPUT_COLUMNS}


# ---- row validation
def parse_coordinate(text: str, name: str, limit: float) -> float:
    try:
        v = float(text.strip())
    except ValueError:
        raise ValueError(f"{name} {text!r} is not a number") from None
    if not math.isfinite(v):
        raise ValueError(f"{name} {text!r} is not finite")
    if not -limit <= v <= limit:
        raise ValueError(f"{name} {v:g} is outside -{limit:g} to {limit:g}")
    return v


def parse_departure(text: str) -> datetime:
    s = text.strip()
    if not s:
        raise ValueError("departure is empty")
    if s[-1] in "zZ":
        s = s[:-1] + "+00:00"  # fromisoformat only learned "Z" in Python 3.11
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"departure {text!r} is not an ISO 8601 date-time") from None
    if dt.utcoffset() is None:
        raise ValueError(f"departure {text!r} has no UTC offset (use e.g. 2026-11-18T08:00:00-05:00)")
    return dt


def parse_row(fields: list[str], header: Header):
    """((origin, destination, departure), None) for a valid row, else (None, message)."""
    if len(fields) != header.width:
        return None, f"expected {header.width} fields, got {len(fields)}"
    p = header.pos
    try:
        o = (parse_coordinate(fields[p["origin_lat"]], "origin_lat", 90.0),
             parse_coordinate(fields[p["origin_lon"]], "origin_lon", 180.0))
        d = (parse_coordinate(fields[p["destination_lat"]], "destination_lat", 90.0),
             parse_coordinate(fields[p["destination_lon"]], "destination_lon", 180.0))
        when = parse_departure(fields[p["departure"]])
    except ValueError as e:
        return None, str(e)
    return (o, d, when), None


# ---- routing (offline)
def prebuilt_engine(points: list):
    """The engine for a region whose graph is already built; never downloads or builds."""
    from .data.regions import region_dir, region_for
    from .engine import Engine
    name = region_for(points)  # ValueError when no region covers the points
    graph = region_dir(name) / "graph.pkl"
    code = Path(__file__).with_name("engine") / "graph.py"
    if not graph.exists() or graph.stat().st_mtime < code.stat().st_mtime:
        # Engine.load would rebuild (and possibly download) here; a batch must not.
        raise ProviderError(f"region {name!r} is not prebuilt; run `opennav data build --region {name}` first")
    return Engine.load(name)


def baseline_route(eng, origin, destination, departure) -> tuple[float, float]:
    """Single best route, no alternatives, via the interactive router (the parity oracle)."""
    from .providers import OpenNavProvider
    req = RouteRequest(origin=f"{origin[0]},{origin[1]}", destination=f"{destination[0]},{destination[1]}",
                       departure=departure, alternatives=False)
    result = OpenNavProvider().route_points(eng, req, origin, destination)
    if not result.routes:
        raise ProviderError("no route found")
    best = result.best
    return best.distance_m, best.duration_s


def default_route_fn() -> RouteFn:
    """The distance/ETA fast path (#55) when present, else the baseline `route_points` call."""
    try:
        from .engine.summary import route_summary
    except ImportError:
        return baseline_route
    return route_summary


def default_shared_fn(route_fn: RouteFn) -> SharedFn | None:
    """The shared-origin search (#59), but only when `route_fn` is the real `route_summary`: it
    reproduces that function's answers, not those of an arbitrary stand-in."""
    try:
        from .engine import batch_search, summary
    except ImportError:
        return None
    if route_fn is not summary.route_summary:
        return None

    def shared(engine, origin, departure, destinations):
        if not batch_search.supported(engine):
            return [None] * len(destinations)
        return batch_search.shared_origin_summaries(engine, origin, departure, destinations)
    return shared


def check_window(window: int) -> int:
    if not isinstance(window, int) or isinstance(window, bool) or not 0 <= window <= MAX_GROUP_WINDOW:
        raise BatchError(f"group window must be a whole number of rows from 1 to {MAX_GROUP_WINDOW:,} "
                         f"(0 turns grouping off), got {window!r}")
    return window


def _check_result(result) -> tuple[float, float]:
    try:
        dist, dur = result
        dist, dur = float(dist), float(dur)
    except (TypeError, ValueError):
        raise ProviderError("router returned no (distance, duration)") from None
    if not (math.isfinite(dist) and math.isfinite(dur)) or dist < 0 or dur < 0:
        raise ProviderError("router returned a non-finite or negative distance/duration")
    return dist, dur


def _message(e: BaseException) -> str:
    return " ".join(str(e).split()) or type(e).__name__


def _failure_text(e: BaseException) -> str:
    if isinstance(e, (ProviderError, ValueError)):
        return _message(e)
    return f"routing failed: {type(e).__name__}: {_message(e)}"  # keep one output per input; name the cause


def _route_row(route_fn: RouteFn, engine_fn: EngineFn, o, d, when) -> tuple[float, float]:
    return _check_result(route_fn(engine_fn([o, d]), o, d, when))


def iter_results(records: Iterable[list[str]], header: Header, route_fn: RouteFn,
                 engine_fn: EngineFn, stats: BatchStats) -> Iterator[list[str]]:
    """Yield one output row per input record, lazily and in order."""
    for fields in records:
        stats.rows += 1
        rid = fields[header.pos["id"]] if header.pos["id"] < len(fields) else ""
        parsed, err = parse_row(fields, header)
        if err is None:
            o, d, when = parsed
            try:
                dist, dur = _route_row(route_fn, engine_fn, o, d, when)
            except Exception as e:
                err = _failure_text(e)
        if err is None:
            stats.routed += 1
            yield [rid, f"{dist:.1f}", f"{dur:.1f}", ""]
        else:
            stats.failed += 1
            yield [rid, "", "", err]


def _fill_window(records: Iterator[list[str]], size: int) -> tuple[list[list[str]], BatchError | None]:
    """Up to `size` records. A BatchError mid-way is returned, not raised, so the rows already
    read are still routed and written before the run stops (as in the streaming mode)."""
    chunk: list[list[str]] = []
    try:
        chunk.extend(islice(records, size))
    except BatchError as e:
        return chunk, e
    return chunk, None


def _route_window(chunk: list[list[str]], header: Header, route_fn: RouteFn, engine_fn: EngineFn,
                  shared_fn: SharedFn | None, stats: BatchStats) -> list[list[str]]:
    """Output rows for `chunk`, in input order. Duplicate ids are just rows: order comes from position.

    Valid rows are grouped by (engine, origin, departure minute). A group of two or more is offered
    to `shared_fn`; any row it declines (None) or returns something unusable for is routed alone with
    `route_fn`, exactly as the streaming mode would, so a decline never changes an answer or an error.
    """
    from .engine.batch_search import weights_key
    out: list[list[str] | None] = [None] * len(chunk)
    trips: list = [None] * len(chunk)
    groups: dict[tuple, list[int]] = {}
    engines: dict[tuple, object] = {}
    for i, fields in enumerate(chunk):
        stats.rows += 1
        rid = fields[header.pos["id"]] if header.pos["id"] < len(fields) else ""
        parsed, err = parse_row(fields, header)
        if err is None:
            o, d, when = parsed
            try:
                eng = engine_fn([o, d])
            except Exception as e:
                err = _failure_text(e)
            else:
                trips[i] = (rid, eng, o, d, when)
                key = (id(eng), o, weights_key(when))
                groups.setdefault(key, []).append(i)
                engines[key] = eng
        if err is not None:
            stats.failed += 1
            out[i] = [rid, "", "", err]
    for key, idxs in groups.items():
        answers: list = [None] * len(idxs)
        if shared_fn is not None and len(idxs) > 1:
            _, eng, o, _, when = trips[idxs[0]]
            try:
                got = shared_fn(engines[key], o, when, [trips[j][3] for j in idxs])
                answers = [None if a is None else _check_result(a) for a in got]
            except Exception:
                answers = [None] * len(idxs)
            if len(answers) != len(idxs):
                answers = [None] * len(idxs)
        for j, ans in zip(idxs, answers):
            rid, eng, o, d, when = trips[j]
            if ans is not None:
                stats.shared += 1
            else:
                try:
                    ans = _route_row(route_fn, lambda _pts, eng=eng: eng, o, d, when)
                except Exception as e:
                    stats.failed += 1
                    out[j] = [rid, "", "", _failure_text(e)]
                    continue
            stats.routed += 1
            out[j] = [rid, f"{ans[0]:.1f}", f"{ans[1]:.1f}", ""]
    return out  # type: ignore[return-value]


def iter_windowed_results(records: Iterator[list[str]], header: Header, route_fn: RouteFn, engine_fn: EngineFn,
                          stats: BatchStats, window: int, shared_fn: SharedFn | None = None) -> Iterator[list[str]]:
    """Like `iter_results`, but reads `window` records at a time (never more) and may share searches."""
    while True:
        chunk, stop = _fill_window(records, window)
        yield from _route_window(chunk, header, route_fn, engine_fn, shared_fn, stats)
        if stop is not None:
            raise stop
        if len(chunk) < window:
            return


def _records(reader) -> Iterator[list[str]]:
    """CSV records, skipping blank lines; unreadable input becomes a BatchError."""
    try:
        for fields in reader:
            if fields:
                yield fields
    except csv.Error as e:
        raise BatchError(f"input is not readable CSV near line {reader.line_num}: {e}") from None
    except UnicodeDecodeError as e:
        raise BatchError(f"input is not valid UTF-8: {e.reason} at byte {e.start}") from None


def run_batch(src: TextIO, open_dst: Callable[[], TextIO], route_fn: RouteFn | None = None,
              engine_fn: EngineFn | None = None, window: int = 0,
              shared_fn: SharedFn | None = None) -> BatchStats:
    """Stream `src` to the stream `open_dst()` returns. `open_dst` is called only once the input
    header is valid, so a bad input creates no output. The caller closes what it opened.

    `window` 0 (the default) routes and flushes one row at a time. `window` N >= 1 buffers up to N
    rows, shares forward searches inside that buffer where provably identical (`shared_fn`, by default
    the real `route_summary` only), and flushes once per buffer; output order is always input order."""
    check_window(window)
    route_fn = route_fn or default_route_fn()
    if window and shared_fn is None:
        shared_fn = default_shared_fn(route_fn)
    records = _records(csv.reader(src))
    try:
        header = Header(next(records))
    except StopIteration:
        raise BatchError("input is empty (expected a header row)") from None
    dst = open_dst()
    writer = csv.writer(dst, lineterminator="\n")
    writer.writerow(OUTPUT_COLUMNS)
    stats = BatchStats()
    engine_fn = engine_fn or prebuilt_engine
    if not window:
        for row in iter_results(records, header, route_fn, engine_fn, stats):
            writer.writerow(row)
            dst.flush()  # a consumer of "-" sees each result as it is produced
        return stats
    results = iter_windowed_results(records, header, route_fn, engine_fn, stats, window, shared_fn)
    pending = 0
    try:
        for row in results:
            writer.writerow(row)
            pending += 1
            if pending >= window:
                dst.flush()
                pending = 0
    finally:
        dst.flush()  # rows already routed stay written even if the input then fails
    return stats


def run_batch_files(input_path: str, output_path: str, route_fn: RouteFn | None = None,
                    engine_fn: EngineFn | None = None, window: int = 0,
                    shared_fn: SharedFn | None = None) -> BatchStats:
    """Path wrapper; "-" is stdin / stdout. Never overwrites: OUTPUT is created exclusively, an
    existing file (including INPUT) is refused."""
    check_window(window)
    if input_path != "-":
        if not Path(input_path).is_file():
            raise BatchError(f"input file not found: {input_path}")
    opened: list[TextIO] = []

    def open_dst() -> TextIO:
        if output_path == "-":
            return sys.stdout
        try:
            f = open(output_path, "x", newline="", encoding="utf-8")  # "x": never clobbers
        except FileExistsError:
            raise BatchError(f"output already exists, refusing to overwrite: {output_path}") from None
        except OSError as e:
            raise BatchError(f"cannot create output {output_path}: {e.strerror or e}") from None
        opened.append(f)
        return f

    # An existing OUTPUT is refused up front; a missing one is created only after the header checks out.
    if output_path != "-" and Path(output_path).exists():
        raise BatchError(f"output already exists, refusing to overwrite: {output_path}")
    src = sys.stdin if input_path == "-" else open(input_path, newline="", encoding="utf-8-sig")
    try:
        return run_batch(src, open_dst, route_fn, engine_fn, window, shared_fn)
    finally:
        for f in opened:
            f.close()
        if src is not sys.stdin:
            src.close()
