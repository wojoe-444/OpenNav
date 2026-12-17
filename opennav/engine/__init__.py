"""OpenNav's own routing engine (OpenStreetMap data via Overture Maps).

    from opennav.engine import Engine
    eng = Engine.load("atlanta")          # local data only; never downloads
    result = eng.route(request)

Download road data explicitly with region download, region update or data build.
`Engine.load` uses local files and raises `RegionNotBuiltError` with the command to
run when data is missing.
"""
from __future__ import annotations

import copy
import json
from collections import OrderedDict
from dataclasses import asdict
from pathlib import Path

from .graph import RoadGraph, build_graph, code_mtime
from .profile import CostModel, Params
from .search import Router

_LOADED: dict[str, "Engine"] = {}


def __getattr__(name):
    # The download client and region table load on first use (pyarrow, requests: never in a routing worker).
    if name == "overture":
        from ..data import overture
        return overture
    if name in ("REGIONS", "region_dir"):
        from ..data import regions
        return getattr(regions, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class RegionNotBuiltError(FileNotFoundError):
    """A region's road data is not in the local data dir, and the caller did not ask to download it."""


def build_command(name: str) -> str:
    return f"opennav data build --region {name}"


def ensure_region(name: str, log=print, download: bool = False) -> Path:
    """The road graph for a region; returns the graph path.

    A current graph is used as is. A missing or outdated graph (graph.py or access.py newer than the pickle)
    is rebuilt from the local segments file, which needs no network. Only with `download=True`
    (the explicit `opennav data build` command) are missing segments downloaded from Overture;
    otherwise a `RegionNotBuiltError` names the command to run.
    """
    from ..data import overture  # pyarrow + requests: only when a region is (re)built
    from ..data.regions import REGIONS, region_dir
    if name not in REGIONS:
        raise RegionNotBuiltError(f"unknown region {name!r}; configured regions: {sorted(REGIONS)}")
    d = region_dir(name)
    graph_path = d / "graph.pkl"
    seg_path = d / "segments.parquet"
    if graph_path.exists() and graph_path.stat().st_mtime >= code_mtime():
        return graph_path
    if not seg_path.exists():
        if not download:
            state = "is out of date" if graph_path.exists() else "has not been built"
            raise RegionNotBuiltError(
                f"the road graph for region {name!r} {state} and its road data is not in {d}; "
                f"run `{build_command(name)}` once (a one-time ~450 MB download from Overture Maps). "
                "Routing never downloads data on its own.")
        overture.fetch_segments(REGIONS[name], seg_path, log=log)
    build_graph(seg_path, log=log).save(graph_path)
    return graph_path


def params_key(params: Params) -> str:
    """Canonical, value-based identity of a parameter set (what invalidates a custom engine)."""
    return json.dumps(asdict(params), sort_keys=True)


class Engine:
    """A road graph plus the mutable pieces that depend on cost parameters.

    `Engine.load(region)` returns the shared *default* engine, cached per region for the life of
    the process: nothing in this package mutates it. Anything that needs other parameters (a
    provider with `params=`, calibration) gets its own engine from `with_params` / `fork`. Those
    reuse the immutable road graph and the router's static structure (turn arcs, snap index) but
    have their own `CostModel` (free-flow times, node context, traffic caches), turn costs and
    per-query weights, so they can never leak into the default engine or each other.
    """

    MAX_VARIANTS = 4  # custom-parameter engines kept per engine (least recently used dropped)

    def __init__(self, graph: RoadGraph, params: Params | None = None, *, router: Router | None = None):
        self.graph = graph
        self.model = CostModel(graph, params)
        self.router = router.with_model(self.model) if router is not None else Router(graph, self.model)
        self._variants: OrderedDict[str, Engine] = OrderedDict()

    @classmethod
    def load(cls, region: str, log=print) -> "Engine":
        """The shared default engine for a region, from local data only (never downloads).

        Raises `RegionNotBuiltError` (with the build command) when the region's data is missing."""
        if region not in _LOADED:
            _LOADED[region] = cls(RoadGraph.load(ensure_region(region, log=log)))
        return _LOADED[region]

    def fork(self, params: Params | None = None) -> "Engine":
        """A new, uncached engine for the same graph that owns a private copy of `params`
        (default: a copy of this engine's). Mutate `fork.model.p` freely, then `fork.model.recompute()`;
        this engine is unaffected. Used by calibration."""
        return Engine(self.graph, copy.deepcopy(params if params is not None else self.model.p),
                      router=self.router)

    def with_params(self, params: Params) -> "Engine":
        """The engine for this graph under `params`, built once per distinct parameter *values*.

        Cache key = the full parameter values (`params_key`), so changing any field, even in place
        on the same `Params` object, yields a different key and builds (then caches) a new engine;
        reverting the values finds the earlier engine again. Parameters equal to this engine's
        return this engine. The engine holds a private copy of the parameters, so later mutation
        of the caller's object cannot change a cached engine. At most `MAX_VARIANTS` are kept.
        """
        key = params_key(params)
        if key == params_key(self.model.p):
            return self
        eng = self._variants.get(key)
        if eng is None:
            eng = self.fork(params)
            self._variants[key] = eng
            while len(self._variants) > self.MAX_VARIANTS:
                self._variants.popitem(last=False)
        self._variants.move_to_end(key)
        return eng
