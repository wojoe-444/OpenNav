"""opennav.accel: one importable Rust extension, from one place, answering real queries (#73).

Offline. Without a compiled extension only the pure-Python behaviour is checked, unless
OPENNAV_EXPECT_NATIVE=1 (set in CI for builds that must contain it), which turns a missing or
misplaced extension into a failure instead of a skip.
"""
import importlib.util
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

import opennav
from opennav import accel

PKG = Path(opennav.__file__).resolve().parent
EXPECT = os.environ.get("OPENNAV_EXPECT_NATIVE") == "1"


def _ext_files():
    return sorted(p.name for p in PKG.iterdir()
                  if p.name.startswith("_native.") and p.suffix in {".pyd", ".so"})


def test_engine_and_cli_never_import_the_extension():
    code = ("import sys, opennav.cli, opennav.api, opennav.engine.search, opennav.batch; "
            "print(any(m in sys.modules for m in ('opennav._native', 'opennav_native', 'opennav.accel')))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_at_most_one_bundled_build():
    assert len(_ext_files()) <= 1, f"stale or duplicate extension builds in {PKG}: {_ext_files()}"


def test_missing_extension_is_a_clear_import_error():
    if accel.available():
        assert accel.require().__name__ == accel.origin()[0]
        return
    assert not EXPECT, "OPENNAV_EXPECT_NATIVE=1 but no extension could be imported"
    assert accel.origin() is None
    with pytest.raises(ImportError, match="Rust extension is not installed"):
        accel.require()
    with pytest.raises(ImportError):
        accel.Router  # noqa: B018


needs_native = pytest.mark.skipif(not accel.available() and not EXPECT, reason="no Rust extension")


@needs_native
def test_bundled_extension_wins_and_lives_in_this_package():
    name, path = accel.origin()
    if _ext_files() or EXPECT:
        # Built into this opennav (wheel or editable): it must be the copy that loads, never a
        # standalone opennav_native or a stray build elsewhere on sys.path.
        assert name == "opennav._native", (name, path)
        assert Path(path).resolve().parent == PKG, path
        if importlib.util.find_spec("opennav_native") is not None:
            pytest.fail("opennav_native is installed alongside the bundled extension; uninstall it")
    else:
        assert name == "opennav_native._native", (name, path)


@needs_native
def test_real_native_query():
    g = accel.Graph([0, 0, 0, 0.001], [0, 0.001, 0.002, 0.0015], [0, 1, 1, 3], [1, 2, 3, 2],
                    [100.0, 100.0, 80.0, 80.0], [0, 0, 2], [1, 2, 3])
    blocked = accel.Router(g, [10.0, 10.0, 40.0, 40.0], [math.inf, 41.0, 40.0], [1.0, 1.0, 0.0])
    r = blocked.route([(0, 0.0)], [(1, 1.0), (3, 1.0)])
    assert list(r.edges) == [0, 2, 3]
    assert r.cost == pytest.approx(91.0) and r.distance_m == pytest.approx(260.0)
    assert blocked.route_many([([(0, 0.0)], [(1, 1.0)])]) == [None]
    assert isinstance(accel.NoRouteError("x"), LookupError)
