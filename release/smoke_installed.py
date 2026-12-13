"""Offline smoke test for an *installed* opennav, run by verify_release.py inside a fresh venv.

Run it with `python -I` from outside the checkout, so only the installed distribution is
importable. It blocks every socket before routing, so any network access fails the run. It
routes the generated Fernbrook demo town (no downloaded data) and prints one JSON line with the
answer. verify_release.py compares that line across installs (native wheel, upgraded install,
pure-Python sdist install): the engine never uses the Rust extension, so they must be identical.

  python -I smoke_installed.py --fernbrook PATH/TO/examples/fernbrook.py
"""

import argparse
import importlib.util
import json
import socket
import sys
from pathlib import Path


def _deny(*_args, **_kwargs):
    raise AssertionError("network access attempted during the offline smoke test")


def block_network() -> None:
    socket.socket.connect = _deny  # type: ignore[method-assign]
    socket.socket.connect_ex = _deny  # type: ignore[method-assign]
    socket.create_connection = _deny  # type: ignore[assignment]
    socket.getaddrinfo = _deny  # type: ignore[assignment]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fernbrook", required=True, type=Path)
    args = ap.parse_args()

    import opennav

    root = Path(opennav.__file__).resolve().parent
    assert root.is_relative_to(Path(sys.prefix).resolve()), f"opennav imported from {root}, not the venv"

    block_network()
    spec = importlib.util.spec_from_file_location("fernbrook", args.fernbrook)
    assert spec and spec.loader
    fernbrook = importlib.util.module_from_spec(spec)
    sys.modules["fernbrook"] = fernbrook
    spec.loader.exec_module(fernbrook)

    town = fernbrook.open_demo()
    out = {}
    for a, b in (("Old Mill", "Fernbrook Station"), ("Old Mill", "Harbor Market")):
        trip = town.route(a, b, depart="2026-12-16T08:00")
        assert trip.minutes > 0 and trip.distance_m > 0, (a, b, trip.minutes, trip.distance_m)
        out[f"{a} -> {b}"] = {
            "minutes": round(trip.minutes, 6),
            "distance_m": round(trip.distance_m, 3),
            "routes": len(trip.options),
        }
    from opennav import accel

    print(json.dumps({"ok": True, "accel": accel.available(), "routes": out}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
