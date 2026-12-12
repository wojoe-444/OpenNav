"""Rust acceleration for OpenNav: the in-process native line-graph search (#64, #73).

    from opennav import accel
    if accel.available():
        g = accel.Graph(node_lat, node_lon, tail, head, length_m, arc_in, arc_out)
        r = accel.Router(g, edge_time, arc_cost, arc_real)      # exact search
        route = r.route([(edge, frac)], [(edge, frac)])         # -> accel.Route
        routes = r.route_many([(src, dst), ...])                # Route or None per pair

Release wheels of `opennav` ship the compiled extension as `opennav._native`, so nothing else
needs installing. The engine, CLI and batch paths never import this module: without the
extension OpenNav works exactly as before and only `opennav.accel` is unavailable.

Resolution order, so that one process can never mix two copies:

1. `opennav._native`, the extension built into this `opennav` installation (wheel or editable).
2. `opennav_native._native`, the standalone developer build from `bindings/` (`maturin develop`),
   used only when the bundled one is absent.

`origin()` says which file was loaded. The API (Graph, Router, Route, NoRouteError,
FRACTION_SLACK) is documented in bindings/README.md; `require()` raises a clear ImportError
when no extension is installed.
"""
from __future__ import annotations

import importlib
from types import ModuleType

__all__ = ["FRACTION_SLACK", "Graph", "NoRouteError", "Route", "Router", "__version__",
           "available", "origin", "require"]

_CANDIDATES = ("opennav._native", "opennav_native._native")
_module: ModuleType | None = None
_errors: list[str] = []

for _name in _CANDIDATES:
    try:
        _module = importlib.import_module(_name)
        break
    except ImportError as exc:  # absent, or built for another platform/ABI
        _errors.append(f"{_name}: {exc}")

if _module is not None:
    Graph = _module.Graph
    Router = _module.Router
    Route = _module.Route
    NoRouteError = _module.NoRouteError
    FRACTION_SLACK = _module.FRACTION_SLACK
    __version__ = _module.__version__


def available() -> bool:
    """True when a native extension was found and imported."""
    return _module is not None


def origin() -> tuple[str, str] | None:
    """(module name, file path) of the loaded extension, or None when there is none."""
    if _module is None:
        return None
    return _module.__name__, str(_module.__file__)


def require() -> ModuleType:
    """The loaded extension module, or ImportError explaining how to get one."""
    if _module is None:
        raise ImportError(
            "OpenNav's Rust extension is not installed. Install a binary opennav wheel for this "
            "platform, or build from source with a Rust toolchain (>= 1.85): "
            "OPENNAV_NATIVE=required pip install . (tried: " + "; ".join(_errors) + ")")
    return _module


def __getattr__(name: str):
    if name in {"Graph", "Router", "Route", "NoRouteError", "FRACTION_SLACK", "__version__"}:
        require()
    raise AttributeError(f"module 'opennav.accel' has no attribute {name!r}")
