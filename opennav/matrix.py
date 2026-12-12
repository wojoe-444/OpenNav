"""Many-to-many travel times and distances over local summary routing (#71), fully offline.

    import opennav as nav
    atl = nav.open("atlanta")
    m = atl.matrix(origins, destinations, depart="wed 08:00")
    m.duration_s[i, j], m.distance_m[i, j], m.status[i, j]       # row i = origins[i], column j = destinations[j]
    for chunk in atl.iter_matrix(origins, destinations, depart="wed 08:00", chunk_rows=32):
        ...                                                        # bounded blocks of whole origin rows, in order

Every cell is the single best route that
`Region.route(origins[i], destinations[j], depart, alternatives=False)` reports, reduced to distance and modeled ETA: the same snapping, traffic weights, turn costs and partial first/last edges
(`engine.summary.route_summary`). Cells that share an origin reuse one forward search
(`engine.batch_search.shared_origin_summaries`, #59/#66) only where that search proves it gives the
identical answer; every other cell is routed on its own. No result is ever approximated.
(With alternatives on, `Region.route` re-sorts its candidates by reported ETA, so its recommended route is
occasionally one of its alternates; the matrix cell is then still one of that trip's options.)

Order and indices are stable: rows follow `origins` and columns follow `destinations`, exactly as
given, duplicates included. A cell that has no route is never a number: its distance and duration are
NaN and `status` says why (`unreachable`, `no_road`, `error`), with the message in `errors[(i, j)]`.
Units are always meters and seconds, as on `Trip.distance_m` and `Trip.result.best.duration_s`.

Memory is bounded by the chunk: a chunk holds at most `chunk_rows` whole origin rows (and never more
than `MAX_CHUNK_CELLS` cells unless a single row is wider), so `iter_matrix` streams arbitrarily many
origins. `Region.matrix` collects every chunk into one dense `Matrix` and refuses more than
`MAX_MATRIX_CELLS` cells; stream the chunks instead for anything bigger.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Iterable, Iterator, Sequence

import numpy as np

from .models import METERS_PER_MILE

__all__ = ["ERROR", "MAX_CHUNK_CELLS", "MAX_MATRIX_CELLS", "Matrix", "MatrixCell", "MatrixChunk", "NO_ROAD",
           "OK", "UNREACHABLE", "iter_matrix_chunks"]

OK = "ok"
UNREACHABLE = "unreachable"   # both ends are on roads, but no legal drive connects them
NO_ROAD = "no_road"           # an endpoint has no drivable road nearby
ERROR = "error"               # anything else (the message says what)
STATUSES = (OK, UNREACHABLE, NO_ROAD, ERROR)
_STATUS_DTYPE = "<U11"

DEFAULT_CHUNK_ROWS = 64
MAX_CHUNK_CELLS = 1_000_000      # cells held by one streamed chunk (unless one row is wider)
MAX_MATRIX_CELLS = 4_000_000     # cells `Region.matrix` will hold densely (~100 MB at most)

Point = tuple  # (lat, lon)
# (origin, destination) -> (distance_m, duration_s); raises for a trip with no answer
RouteOne = Callable[[Point, Point], tuple]
# (origin, [destination, ...]) -> [(distance_m, duration_s) | None, ...]; None = route that cell alone
SharedRow = Callable[[Point, list], list]


@dataclass(frozen=True)
class MatrixCell:
    """One origin/destination pair. `distance_m`/`duration_s` are NaN unless `status == "ok"`."""
    origin_index: int
    destination_index: int
    status: str
    distance_m: float
    duration_s: float
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == OK

    @property
    def minutes(self) -> float:
        return self.duration_s / 60.0

    @property
    def km(self) -> float:
        return self.distance_m / 1000.0

    @property
    def miles(self) -> float:
        return self.distance_m / METERS_PER_MILE

    def to_dict(self) -> dict:
        return {"origin_index": self.origin_index, "destination_index": self.destination_index,
                "status": self.status, "distance_m": None if not self.ok else self.distance_m,
                "duration_s": None if not self.ok else self.duration_s, "error": self.error}


class _Block:
    """Shared reading of a block of rows: arrays are (rows, destinations), indices are global."""
    origin_start: int
    distance_m: np.ndarray
    duration_s: np.ndarray
    status: np.ndarray
    errors: dict

    @property
    def shape(self) -> tuple[int, int]:
        return self.duration_s.shape  # type: ignore[return-value]

    @property
    def origin_indices(self) -> range:
        return range(self.origin_start, self.origin_start + self.shape[0])

    @property
    def ok(self) -> np.ndarray:
        return self.status == OK

    @property
    def minutes(self) -> np.ndarray:
        return self.duration_s / 60.0

    @property
    def km(self) -> np.ndarray:
        return self.distance_m / 1000.0

    @property
    def miles(self) -> np.ndarray:
        return self.distance_m / METERS_PER_MILE

    def counts(self) -> dict[str, int]:
        """How many cells have each status."""
        return {s: int((self.status == s).sum()) for s in STATUSES}

    def cell(self, i: int, j: int) -> MatrixCell:
        """The cell for global origin index `i` and destination index `j`."""
        r = i - self.origin_start
        if not 0 <= r < self.shape[0] or not 0 <= j < self.shape[1]:
            raise IndexError(f"cell ({i}, {j}) is outside rows {self.origin_indices} x {self.shape[1]} columns")
        return MatrixCell(i, j, str(self.status[r, j]), float(self.distance_m[r, j]), float(self.duration_s[r, j]),
                          self.errors.get((i, j)))

    def cells(self) -> Iterator[MatrixCell]:
        """Every cell, row-major (origin order, then destination order)."""
        rows, cols = self.shape
        for r in range(rows):
            for j in range(cols):
                yield self.cell(self.origin_start + r, j)

    def to_records(self) -> list[dict]:
        return [c.to_dict() for c in self.cells()]


@dataclass(eq=False)
class MatrixChunk(_Block):
    """A block of whole origin rows from a streamed matrix: rows `origin_indices`, every destination."""
    origin_start: int
    distance_m: np.ndarray
    duration_s: np.ndarray
    status: np.ndarray
    errors: dict = field(default_factory=dict)  # {(origin_index, destination_index): message}
    departure: datetime | None = None

    def __repr__(self) -> str:
        rows, cols = self.shape
        r = self.origin_indices
        return f"<MatrixChunk origins {r.start}..{r.stop - 1} x {cols} destinations: {self.counts()[OK]} ok>"


@dataclass(eq=False)
class Matrix(_Block):
    """A whole origin x destination matrix. Row i is `origins[i]`, column j is `destinations[j]`."""
    origins: tuple
    destinations: tuple
    departure: datetime
    distance_m: np.ndarray
    duration_s: np.ndarray
    status: np.ndarray
    errors: dict = field(default_factory=dict)
    origin_start: int = 0

    @classmethod
    def from_chunks(cls, origins: Sequence, destinations: Sequence, departure: datetime,
                    chunks: Iterable[MatrixChunk]) -> "Matrix":
        n, m = len(origins), len(destinations)
        dist = np.full((n, m), np.nan)
        dur = np.full((n, m), np.nan)
        status = np.full((n, m), ERROR, dtype=_STATUS_DTYPE)
        errors: dict = {}
        filled = 0
        for c in chunks:
            if c.origin_start != filled or c.shape[1] != m:
                raise ValueError("matrix chunks must cover the rows in order")
            r = slice(c.origin_start, c.origin_start + c.shape[0])
            dist[r], dur[r], status[r] = c.distance_m, c.duration_s, c.status
            errors.update(c.errors)
            filled += c.shape[0]
        if filled != n:
            raise ValueError(f"matrix chunks covered {filled} of {n} rows")
        return cls(tuple(origins), tuple(destinations), departure, dist, dur, status, errors)

    def __getitem__(self, ij: tuple[int, int]) -> MatrixCell:
        i, j = ij
        n, m = self.shape
        if i < 0:
            i += n
        if j < 0:
            j += m
        return self.cell(i, j)

    def __repr__(self) -> str:
        n, m = self.shape
        when = self.departure.isoformat(timespec="minutes")
        return f"<Matrix {n} origins x {m} destinations at {when}: {self.counts()}>"


# ---- computation
def _classify(message: str) -> str:
    if "no route found" in message:
        return UNREACHABLE
    if message.startswith("no drivable road"):
        return NO_ROAD
    return ERROR


def _text(e: BaseException) -> str:
    return " ".join(str(e).split()) or type(e).__name__


def _failure(e: BaseException) -> tuple[str, str]:
    """(status, message) for an exception raised while routing one cell."""
    from .providers.base import ProviderError
    msg = _text(e)
    if isinstance(e, (ValueError, ProviderError)):  # SummaryError / the provider's own messages
        return _classify(msg), msg
    return ERROR, f"routing failed: {type(e).__name__}: {msg}"


def _checked(result) -> tuple[float, float]:
    dist, dur = (float(x) for x in result)
    if not (math.isfinite(dist) and math.isfinite(dur)) or dist < 0 or dur < 0:
        raise ArithmeticError("router returned a non-finite or negative distance/duration")
    return dist, dur


def summary_route_fns(engine, departure: datetime, traffic: bool = True) -> tuple[RouteOne, SharedRow | None]:
    """The per-cell router and the shared-origin row router for `engine` at `departure`.

    With traffic on (the default, and what `route_summary` models) cells use `route_summary` and rows
    may share a search. With traffic off, each cell asks the full provider for its single best route
    with traffic off, exactly as `Region.route` would, and nothing is shared."""
    if not traffic:
        from .models import RouteRequest
        from .providers.opennav_local import OpenNavProvider
        provider = OpenNavProvider(traffic_model=False, alternatives=0)

        def one_static(o, d):
            req = RouteRequest(f"{o[0]},{o[1]}", f"{d[0]},{d[1]}", departure=departure, alternatives=False)
            best = provider.route_points(engine, req, o, d).best
            return best.distance_m, best.duration_s
        return one_static, None

    from .engine import batch_search
    from .engine.summary import route_summary

    def one(o, d):
        return route_summary(engine, o, d, departure)

    if not batch_search.supported(engine):
        return one, None

    def shared(o, dests):
        return batch_search.shared_origin_summaries(engine, o, departure, dests)
    return one, shared


def _snap_failures(engine, points: Sequence[Point]) -> dict[Point, str]:
    """{point: message} for the distinct points that have no drivable road nearby."""
    snap = getattr(getattr(engine, "router", None), "snap", None)
    if snap is None:
        return {}
    bad: dict[Point, str] = {}
    for p in dict.fromkeys(points):
        try:
            snap(*p)
        except ValueError as e:
            bad[p] = _text(e)
        except Exception:  # noqa: BLE001 - the per-cell route reports it properly
            pass
    return bad


def check_chunk_rows(chunk_rows) -> int:
    if not isinstance(chunk_rows, int) or isinstance(chunk_rows, bool) or chunk_rows < 1:
        raise ValueError(f"chunk_rows must be a whole number of rows >= 1, got {chunk_rows!r}")
    return chunk_rows


def iter_matrix_chunks(engine, origins: Sequence[Point], destinations: Sequence[Point], departure: datetime, *,
                       chunk_rows: int = DEFAULT_CHUNK_ROWS, traffic: bool = True,
                       route_one: RouteOne | None = None, shared_row: SharedRow | None = None,
                       ) -> Iterator[MatrixChunk]:
    """Stream the matrix as `MatrixChunk`s of whole origin rows, in origin order.

    `origins`/`destinations` are validated (lat, lon) tuples; `departure` is timezone-aware, read in its
    own offset by the traffic model. `route_one`/`shared_row` override the routers (tests and
    benchmarks); by default they come from `summary_route_fns`. Rows within a chunk that repeat an
    origin reuse that origin's row; a destination listed twice is searched once per row."""
    check_chunk_rows(chunk_rows)
    if departure.tzinfo is None or departure.utcoffset() is None:
        raise ValueError(f"departure must be timezone-aware, got {departure!r}")
    origins = [tuple(map(float, p)) for p in origins]
    destinations = [tuple(map(float, p)) for p in destinations]
    if route_one is None:
        route_one, default_shared = summary_route_fns(engine, departure, traffic)
        shared_row = shared_row or default_shared
    m = len(destinations)
    rows_per_chunk = max(1, min(chunk_rows, MAX_CHUNK_CELLS // max(m, 1)))
    unique_dests = list(dict.fromkeys(destinations))
    col_of = {d: k for k, d in enumerate(unique_dests)}
    cols_of: list[list[int]] = [[] for _ in unique_dests]  # unique destination -> its columns
    for j, d in enumerate(destinations):
        cols_of[col_of[d]].append(j)
    bad_dest = _snap_failures(engine, unique_dests)
    for start in range(0, len(origins), rows_per_chunk):
        block = origins[start:start + rows_per_chunk]
        bad_origin = _snap_failures(engine, block)
        r = len(block)
        dist = np.full((r, m), np.nan)
        dur = np.full((r, m), np.nan)
        status = np.full((r, m), OK, dtype=_STATUS_DTYPE)
        errors: dict = {}
        done: dict[Point, int] = {}  # origin -> row in this chunk already computed
        for k, o in enumerate(block):
            i = start + k
            if o in done:  # a duplicate origin: the same search, the same answers
                src = done[o]
                dist[k], dur[k], status[k] = dist[src], dur[src], status[src]
                for j in range(m):
                    if (start + src, j) in errors:
                        errors[(i, j)] = errors[(start + src, j)]
                continue
            done[o] = k
            if o in bad_origin:  # route_summary snaps the origin first, so this is every cell's answer
                status[k] = NO_ROAD
                for j in range(m):
                    errors[(i, j)] = bad_origin[o]
                continue
            row = _route_row(o, unique_dests, bad_dest, route_one, shared_row)
            for u, (st, val, msg) in enumerate(row):
                for j in cols_of[u]:
                    status[k, j] = st
                    if st == OK:
                        dist[k, j], dur[k, j] = val
                    else:
                        errors[(i, j)] = msg
        yield MatrixChunk(start, dist, dur, status, errors, departure)


def _route_row(o: Point, dests: list, bad_dest: dict, route_one: RouteOne,
               shared_row: SharedRow | None) -> list[tuple[str, tuple | None, str | None]]:
    """(status, (distance_m, duration_s) | None, message | None) per destination of one origin."""
    todo = [u for u, d in enumerate(dests) if d not in bad_dest]
    answers: dict[int, tuple] = {}
    if shared_row is not None and len(todo) > 1:
        try:
            got = shared_row(o, [dests[u] for u in todo])
            if len(got) == len(todo):
                for u, a in zip(todo, got):
                    if a is not None:
                        try:
                            answers[u] = _checked(a)
                        except Exception:  # noqa: BLE001 - routed alone below
                            pass
        except Exception:  # noqa: BLE001 - every cell is routed alone below
            answers = {}
    out: list[tuple[str, tuple | None, str | None]] = []
    for u, d in enumerate(dests):
        if d in bad_dest:
            out.append((NO_ROAD, None, bad_dest[d]))
        elif u in answers:
            out.append((OK, answers[u], None))
        else:
            try:
                out.append((OK, _checked(route_one(o, d)), None))
            except Exception as e:  # noqa: BLE001 - one failed cell never stops the matrix
                st, msg = _failure(e)
                out.append((st, None, msg))
    return out
