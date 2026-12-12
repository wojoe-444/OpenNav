"""Exact parity check: opt-in native metro router vs stock Python, row by row, offline.

    python benchmarks/metro_parity.py --rows 2048 --seed 52 --minutes 1440 \
        --baseline-cache parity_baseline.json --report parity.json

Uses the deterministic corpus of `native_atlanta.py` (same seed => same rows) and the prebuilt Atlanta
graph plus the existing release library; it builds, downloads and installs nothing. Every row is routed by

* native: `NativeSearch.summary` (route captured from `NativeSearch.search`), and
* python: `route_summary` on a *stock* `Router` over the same graph (its own snap index and cost model;
  `--oracle metro` reuses the compact `MetroRouter` index instead, as `native_atlanta.py` does),

and the two outcomes are compared without rounding: distance and duration bit for bit, the error type and
message of failed rows, and the route (edge sequence, start/end fractions, routing cost). One bad row never
stops the run: any exception is recorded as that row's outcome.

Single process, single worker; BLAS/OpenMP threads are pinned to 1 before numpy loads. The Python baseline
costs seconds per row, so `--baseline-cache` stores it (keyed by input, graph file, engine sources and oracle
kind) and lets an interrupted run resume or another native variant be checked without re-routing Python.

Exit status: 0 no discrepancy, 1 discrepancies found, 2 the check could not run.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import io
import json
import math
import os
import platform
import struct
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
THREAD_VARIABLES = ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS',
                    'VECLIB_MAXIMUM_THREADS')
VARIANTS = ('alt', 'dijkstra', 'alt-eager', 'dijkstra-eager')
COST_RTOL = 1e-9  # routing cost is summed in a different order natively; metrics are compared exactly
CACHE_VERSION = 1


def limit_threads() -> None:
    """Call before numpy/scipy are first imported; later calls cannot undo an earlier import."""
    for name in THREAD_VARIABLES:
        os.environ[name] = '1'


# ---- outcomes -------------------------------------------------------------------------------------
@dataclass
class Outcome:
    """What one engine did with one trip. Floats are kept unrounded."""
    distance: float | None = None
    duration: float | None = None
    error: list | None = None  # [exception type, message]
    edges: list | None = None
    start_frac: float | None = None
    end_frac: float | None = None
    cost: float | None = None
    fallback: bool = False  # native only: the kernel declined and the Python router answered
    traffic_in_kernel: bool = False  # native only: weights came from the lazy-traffic features
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None


def _message(exc: BaseException) -> list:
    return [type(exc).__name__, str(exc)]


def _record_route(out: Outcome, path) -> None:
    out.edges = [int(e) for e in path.edges]
    out.start_frac, out.end_frac, out.cost = float(path.start_frac), float(path.end_frac), float(path.cost)


def run_native(native, trip) -> Outcome:
    """`NativeSearch.summary`, plus the route it chose."""
    seen = []
    original = native.search

    def spy(*args, **kwargs):
        path = original(*args, **kwargs)
        seen.append(path)
        return path

    fallbacks = native.fallbacks
    native.search = spy
    out = Outcome()
    started = perf_counter()
    try:
        out.distance, out.duration = native.summary(*trip)
    except Exception as exc:  # noqa: BLE001 - a crash on one row is itself a finding
        out.error = _message(exc)
    finally:
        del native.search
        out.seconds = perf_counter() - started
    out.fallback = native.fallbacks > fallbacks
    out.traffic_in_kernel = native._peak is not None
    if seen:
        _record_route(out, seen[-1])
    return out


def run_python(engine, trip) -> Outcome:
    """`route_summary`, plus the route the router chose. `engine` needs `.router` and `.graph`."""
    from opennav.engine.summary import route_summary
    router = engine.router
    seen = []
    original = router.search

    def spy(*args, **kwargs):
        paths = original(*args, **kwargs)
        seen.append(paths[0])
        return paths

    router.search = spy
    out = Outcome()
    started = perf_counter()
    try:
        out.distance, out.duration = route_summary(engine, *trip)
    except Exception as exc:  # noqa: BLE001
        out.error = _message(exc)
    finally:
        del router.search
        out.seconds = perf_counter() - started
    if seen:
        _record_route(out, seen[-1])
    return out


# ---- comparison -----------------------------------------------------------------------------------
def same_bits(a, b) -> bool:
    """Equal as IEEE doubles, bit for bit (NaN equals NaN, 0.0 differs from -0.0); None only equals None."""
    if a is None or b is None:
        return a is None and b is None
    return struct.pack('<d', a) == struct.pack('<d', b)


def _delta(a, b) -> dict:
    if a is None or b is None:
        return {}
    diff = a - b
    return dict(abs_diff=diff, rel_diff=diff / b if b else (0.0 if diff == 0 else math.inf))


def compare(native: Outcome, python: Outcome, cost_rtol: float = COST_RTOL) -> list[dict]:
    """Every way `native` departs from `python`; empty means identical (route cost within `cost_rtol`)."""
    found = []

    def add(kind, **detail):
        found.append(dict(kind=kind, **detail))

    if native.ok != python.ok:
        add('status', native=native.error or 'ok', python=python.error or 'ok')
        return found
    if not native.ok:
        if native.error != python.error:
            add('error', native=native.error, python=python.error)
        return found
    for kind in ('distance', 'duration'):
        a, b = getattr(native, kind), getattr(python, kind)
        if not same_bits(a, b):
            add(kind, native=a, python=b, **_delta(a, b))
    if native.edges != python.edges:
        shared = len(set(native.edges) & set(python.edges))
        add('route_edges', native_edges=len(native.edges), python_edges=len(python.edges), shared_edges=shared,
            native_head=native.edges[:6], python_head=python.edges[:6])
    for kind in ('start_frac', 'end_frac'):
        a, b = getattr(native, kind), getattr(python, kind)
        if not same_bits(a, b):
            add('route_' + kind, native=a, python=b, **_delta(a, b))
    if not same_bits(native.cost, python.cost):
        delta = _delta(native.cost, python.cost)
        if not abs(delta['rel_diff']) <= cost_rtol:
            add('route_cost', native=native.cost, python=python.cost, **delta)
    return found


@dataclass
class Tally:
    rows: int = 0
    both_ok: int = 0
    both_error: int = 0
    identical_errors: int = 0
    native_ok_python_error: int = 0
    native_error_python_ok: int = 0
    exact_metrics: int = 0  # distance and duration bit-identical
    identical_routes: int = 0  # same edges and fractions (cost may differ in the last bits)
    exact_cost: int = 0  # routing cost bit-identical as well
    max_cost_rel_diff: float = 0.0
    fallbacks: int = 0
    kernel_traffic_rows: int = 0
    native_seconds: float = 0.0
    python_seconds: float = 0.0
    discrepancy_rows: int = 0
    by_kind: dict = field(default_factory=dict)

    def add(self, native: Outcome, python: Outcome, found: list[dict]) -> None:
        self.rows += 1
        self.native_seconds += native.seconds
        self.python_seconds += python.seconds
        self.fallbacks += native.fallback
        self.kernel_traffic_rows += native.traffic_in_kernel
        if native.ok and python.ok:
            self.both_ok += 1
            self.exact_metrics += same_bits(native.distance, python.distance) and same_bits(
                native.duration, python.duration)
            routed = native.edges == python.edges and same_bits(native.start_frac, python.start_frac) and same_bits(
                native.end_frac, python.end_frac)
            self.identical_routes += routed
            self.exact_cost += routed and same_bits(native.cost, python.cost)
            if native.cost is not None and python.cost is not None and python.cost:
                self.max_cost_rel_diff = max(self.max_cost_rel_diff, abs(native.cost - python.cost) / abs(python.cost))
        elif not native.ok and not python.ok:
            self.both_error += 1
            self.identical_errors += native.error == python.error
        elif native.ok:
            self.native_ok_python_error += 1
        else:
            self.native_error_python_ok += 1
        if found:
            self.discrepancy_rows += 1
        for item in found:
            self.by_kind[item['kind']] = self.by_kind.get(item['kind'], 0) + 1


# ---- corpus ---------------------------------------------------------------------------------------
def load_corpus_module():
    """`native_atlanta.corpus`, loaded by path (benchmarks/ is not a package)."""
    spec = importlib.util.spec_from_file_location('native_atlanta', Path(__file__).with_name('native_atlanta.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_corpus(text: str) -> list[tuple[str, tuple]]:
    """[(id, (origin, destination, departure))] from an `opennav batch` input CSV."""
    from opennav.batch import Header, parse_row
    reader = csv.reader(io.StringIO(text))
    header = Header(next(reader))
    rows = []
    for fields in reader:
        trip, error = parse_row(fields, header)
        if error:
            raise ValueError(f'row {fields[0]!r} of the corpus is invalid: {error}')
        rows.append((fields[header.pos['id']], trip))
    return rows


# ---- python baseline cache ------------------------------------------------------------------------
def _file_digest(paths) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def baseline_key(input_sha: str, graph_path: Path, oracle: str) -> str:
    engine = ROOT / 'opennav' / 'engine'
    stat = graph_path.stat()
    parts = (CACHE_VERSION, input_sha, str(stat.st_size), str(stat.st_mtime_ns), oracle,
             _file_digest([*engine.glob('*.py'), engine / 'params.json']))
    return hashlib.sha256('|'.join(map(str, parts)).encode()).hexdigest()


class BaselineCache:
    """Python outcomes by row id, saved atomically so a killed run resumes where it stopped."""

    def __init__(self, path: Path | None, key: str):
        self.path, self.key, self.rows, self.dirty = path, key, {}, 0
        if path and path.is_file():
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                data = {}
            if data.get('version') == CACHE_VERSION and data.get('key') == key:
                self.rows = {row_id: Outcome(**value) for row_id, value in data['rows'].items()}

    def get(self, row_id: str) -> Outcome | None:
        return self.rows.get(row_id)

    def put(self, row_id: str, outcome: Outcome, every: int = 50) -> None:
        self.rows[row_id] = outcome
        self.dirty += 1
        if self.dirty >= every:
            self.save()

    def save(self) -> None:
        if not self.path or not self.dirty:
            return
        temporary = self.path.with_name(self.path.name + '.tmp')
        temporary.write_text(json.dumps(dict(version=CACHE_VERSION, key=self.key,
                                             rows={k: asdict(v) for k, v in self.rows.items()})), encoding='utf-8')
        os.replace(temporary, self.path)
        self.dirty = 0


# ---- the check ------------------------------------------------------------------------------------
def run_parity(rows, natives: dict, oracle, cache: BaselineCache | None = None, focus=(),
               cost_rtol: float = COST_RTOL, progress=None) -> dict:
    """Route `rows` [(id, trip)] natively (one `NativeSearch` per name in `natives`) and in Python.

    Returns {'variants': {name: {tally, discrepancies}}, 'focus': {id: {...outcomes}}}.
    """
    tallies = {name: Tally() for name in natives}
    discrepancies = {name: [] for name in natives}
    fallback_ids = {name: [] for name in natives}
    failed_ids = {name: [] for name in natives}
    focus_rows = {}
    cache = cache or BaselineCache(None, '')
    for number, (row_id, trip) in enumerate(rows, 1):
        python = cache.get(row_id)
        if python is None:
            python = run_python(oracle, trip)
            cache.put(row_id, python)
        outcomes = {}
        for name, native in natives.items():
            outcomes[name] = native_out = run_native(native, trip)
            found = compare(native_out, python, cost_rtol)
            tallies[name].add(native_out, python, found)
            if native_out.fallback:
                fallback_ids[name].append(row_id)
            if not native_out.ok:
                failed_ids[name].append(row_id)
            if found:
                discrepancies[name].append(dict(id=row_id, origin=trip[0], destination=trip[1],
                                                departure=trip[2].isoformat(), differences=found))
        if row_id in focus:
            focus_rows[row_id] = dict(python=asdict(python), **{name: asdict(out) for name, out in outcomes.items()})
        if progress:
            progress(number, len(rows), row_id)
    cache.save()
    return dict(variants={name: dict(tally=asdict(tallies[name]), discrepancies=discrepancies[name],
                                     native_fallback_ids=fallback_ids[name], native_failed_ids=failed_ids[name])
                          for name in natives}, focus=focus_rows)


def build_native(router, variant: str, library=None):
    from opennav.engine.native import NativeSearch
    return NativeSearch(router, landmarks=variant.startswith('alt'), lazy_traffic=not variant.endswith('eager'),
                        library=library)


def load_stock_oracle(graph):
    """A stock `Router` over the already loaded graph: its own snap index, turns and cost model."""
    from types import SimpleNamespace
    from opennav.engine.search import Router
    return SimpleNamespace(router=Router(graph), graph=graph)


def environment(library: Path, router, input_sha: str) -> dict:
    import numpy
    import scipy
    info = dict(python=platform.python_version(), platform=platform.platform(), numpy=numpy.__version__,
                scipy=scipy.__version__, library=str(library),
                library_sha256=hashlib.sha256(library.read_bytes()).hexdigest(), edges=router.g.n_edges,
                arcs=len(router.t_in), input_sha256=input_sha,
                thread_limits={name: os.environ.get(name) for name in THREAD_VARIABLES})
    try:
        import psutil
        info['peak_rss_bytes'] = getattr(psutil.Process().memory_info(), 'peak_wset', None)
    except ImportError:
        pass
    return info


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--region', default='atlanta', help='prebuilt region (the corpus generator is Atlanta-only)')
    p.add_argument('--rows', type=int, default=2048)
    p.add_argument('--seed', type=int, default=52)
    p.add_argument('--minutes', type=int, default=1440, help='departures cycle through this many minutes')
    p.add_argument('--variants', nargs='+', choices=VARIANTS, default=['alt'],
                   help='native configurations to check (alt = benchmark default: landmarks, lazy traffic)')
    p.add_argument('--oracle', choices=['stock', 'metro'], default='stock',
                   help='stock Router (own snap index) or the MetroRouter the benchmark reuses')
    p.add_argument('--only', nargs='+', metavar='ID', help='check just these row ids (corpus is still full-length)')
    p.add_argument('--focus', nargs='*', default=['611'], metavar='ID', help='row ids whose full outcomes are reported')
    p.add_argument('--cost-rtol', type=float, default=COST_RTOL)
    p.add_argument('--baseline-cache', type=Path, help='JSON file holding Python outcomes (resumable)')
    p.add_argument('--report', type=Path, help='write the full JSON report here')
    p.add_argument('--library', type=Path, help='native library (default: the release build)')
    return p


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    if min(args.rows, args.minutes) < 1:
        parser().error('rows and minutes must be positive')
    limit_threads()
    sys.path.insert(0, str(ROOT))
    started = perf_counter()
    try:
        from opennav.data.regions import region_dir, region_for
        from opennav.engine.native import library_path, load_region
        library = args.library or library_path()
        if not library.is_file():
            raise FileNotFoundError(f'native library not built: {library}')
        router = load_region(args.region)
        text = load_corpus_module().corpus(router.g, args.rows, args.seed, args.minutes)
        corpus = parse_corpus(text)
        for _, (origin, destination, _) in corpus:
            if region_for([origin, destination]) != args.region:
                raise ValueError(f'corpus leaves region {args.region!r}')
        input_sha = hashlib.sha256(text.encode()).hexdigest()
        if args.only:
            wanted = set(args.only)
            corpus = [row for row in corpus if row[0] in wanted]
            missing = wanted - {row[0] for row in corpus}
            if missing:
                raise ValueError(f'no such row id(s): {sorted(missing)}')
        oracle = router if args.oracle == 'metro' else None
        if oracle is None:
            oracle = load_stock_oracle(router.g)
        else:
            from types import SimpleNamespace
            oracle = SimpleNamespace(router=router, graph=router.g)
        natives = {name: build_native(router, name, args.library) for name in args.variants}
        cache = BaselineCache(args.baseline_cache, baseline_key(
            input_sha, region_dir(args.region) / 'graph.pkl', args.oracle))
    except (OSError, ValueError, ImportError) as exc:
        print(f'cannot run: {exc}', file=sys.stderr)
        return 2
    setup = perf_counter() - started
    resumed = len(cache.rows)

    def progress(done, total, row_id):
        if done % 25 == 0 or done == total:
            print(f'{done}/{total} rows (id {row_id}) {perf_counter() - started:.0f}s', file=sys.stderr, flush=True)

    result = run_parity(corpus, natives, oracle, cache, set(args.focus), args.cost_rtol, progress)
    report = dict(arguments={k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
                  environment=environment(library, router, input_sha), setup_s=setup, baseline_rows_resumed=resumed,
                  total_s=perf_counter() - started, **result)
    if args.report:
        args.report.write_text(json.dumps(report, indent=2), encoding='utf-8')
    failed = False
    for name, data in report['variants'].items():
        tally = data['tally']
        failed |= bool(data['discrepancies'])
        print(f"{name}: {tally['rows']} rows, {tally['both_ok']} routed by both, {tally['both_error']} failed in both "
              f"({tally['identical_errors']} identical errors), {tally['exact_metrics']} bit-identical metrics, "
              f"{tally['identical_routes']} identical routes ({tally['exact_cost']} bit-identical cost, max cost "
              f"rel diff {tally['max_cost_rel_diff']:.3g}), {tally['fallbacks']} native fallbacks, "
              f"{tally['discrepancy_rows']} discrepant rows {tally['by_kind']}; fallback rows "
              f"{data['native_fallback_ids']}")
        for row in data['discrepancies'][:20]:
            print('  ', json.dumps(row))
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
