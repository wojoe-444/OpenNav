"""`python -m opennav.tiles` build / verify, offline."""
from __future__ import annotations

import sys

from opennav.tiles.__main__ import main

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
from test_tiles import fixture_rows, write_parquet  # noqa: E402


def test_cli_build_then_verify_then_detect_corruption(tmp_path, capsys):
    pqt = write_parquet(fixture_rows(), tmp_path / "s.parquet")
    pkg = tmp_path / "pkg"
    assert main(["build", str(pqt), str(pkg), "--tile-edges", "10"]) == 0
    assert main(["verify", str(pkg)]) == 0
    assert "ok:" in capsys.readouterr().out
    f = next((pkg / "tiles").glob("*.otile"))
    b = bytearray(f.read_bytes())
    b[-1] ^= 0xFF
    f.write_bytes(bytes(b))
    assert main(["verify", str(pkg)]) == 1
    assert "SHA-256" in capsys.readouterr().err
