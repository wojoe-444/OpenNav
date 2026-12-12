"""Offline tests for portable `.opennav` packs (#70): round trip (pack -> validate -> route in place and after
unpack, identical to the source package and to the monolithic oracle), determinism, transfer, version errors,
corruption, unsafe member paths and bounded reads. Synthetic data only; no network, no pickle."""
from __future__ import annotations

import hashlib
import json
import random
import struct
from pathlib import Path

import pytest

from opennav.engine.graph import build_graph
from opennav.engine.profile import CostModel, Params
from opennav.engine.search import Router
from opennav.tiles import SnapError, TileIntegrityError, TileRouter, TileStore, build_tiles
from opennav.tiles import pack as P
from opennav.tiles.pack import (PREAMBLE, PackError, PackIntegrityError, PackVersionError, PackedTileStore,
                                UnsafePathError, check_member_path, open_pack, read_header, unpack, validate)
from opennav.tiles.snap import write_snap_order
from test_tiles import ROUTES, WHEN, assert_same, fx, grid_rows, near, write_parquet  # noqa: F401  (fx: fixture)

QUIET = dict(log=lambda *_: None)


@pytest.fixture(scope="module")
def packed(fx, tmp_path_factory):
    d = tmp_path_factory.mktemp("pack")
    out = d / "fixture.opennav"
    P.pack(fx["out"], out)
    return dict(fx, pack=out, dir=d)


def _rewrite_header(src: Path, dst: Path, mutate) -> None:
    """Re-emit a pack with an edited header but a *valid* header checksum, so only deeper checks can object."""
    data = src.read_bytes()
    _, version, hlen, _ = PREAMBLE.unpack(data[:PREAMBLE.size])
    h = json.loads(data[PREAMBLE.size:PREAMBLE.size + hlen])
    mutate(h)
    raw = json.dumps(h, sort_keys=True, separators=(",", ":")).encode()
    first = PREAMBLE.size + hlen + (-(PREAMBLE.size + hlen)) % P.ALIGN  # where the payloads start
    assert PREAMBLE.size + len(raw) <= first, "test helper: edited header must fit before the payloads"
    head = PREAMBLE.pack(P.PACK_MAGIC, version, len(raw), hashlib.sha256(raw).digest()) + raw
    dst.write_bytes(head + b"\0" * (first - len(head)) + data[first:])


# --------------------------------------------------------------------------- round trip
def test_pack_validate_and_summary(packed):
    r = validate(packed["pack"])
    st = packed["store"]
    assert r["deep"] and r["tiles"] == st.n_tiles == 2
    assert r["data_version"] == "fixture-1" and r["manifest_hash"] == st.manifest["manifest_hash"]
    assert r["pack_bytes"] == packed["pack"].stat().st_size
    h = read_header(packed["pack"])
    assert h.entries[0].path == "manifest.json"
    assert all(e.offset % P.ALIGN == 0 for e in h.entries)
    assert {e.path for e in h.entries} >= {"manifest.json", "tiles/00000.otile", "tiles/00001.otile"}


@pytest.mark.parametrize("traffic,when", [(False, None), (True, WHEN)])
@pytest.mark.parametrize("a,b", ROUTES)
def test_routes_in_place_match_oracle(packed, a, b, traffic, when):
    with open_pack(packed["pack"], verify="full") as st:
        router = TileRouter(st, packed["params"], cache_bytes=0)
        assert assert_same(packed, router, near(a), near(b), when, traffic).edges


def test_unpack_round_trip_is_byte_identical_and_routes(packed, tmp_path):
    dest = unpack(packed["pack"], tmp_path / "region")
    src = packed["out"]
    want = {p.relative_to(src).as_posix(): p.read_bytes() for p in src.rglob("*") if p.is_file()}
    got = {p.relative_to(dest).as_posix(): p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    assert got == want
    assert not [p for p in tmp_path.iterdir() if p.name != "region"]  # staging directory gone
    router = TileRouter(TileStore(dest, verify="full"), packed["params"])
    for a, b in ROUTES:
        assert_same(packed, router, near(a), near(b))


def test_pack_is_deterministic_and_survives_transfer(packed, tmp_path):
    again = tmp_path / "again.opennav"
    P.pack(packed["out"], again)
    assert again.read_bytes() == packed["pack"].read_bytes()
    # "transfer": copied in odd-sized chunks to another place under another name, then used there
    moved = tmp_path / "elsewhere" / "copy.OPENNAV"
    moved.parent.mkdir()
    with open(packed["pack"], "rb") as r, open(moved, "wb") as w:
        while b := r.read(7919):
            w.write(b)
    validate(moved)
    with open_pack(moved) as st:
        assert_same(packed, TileRouter(st, packed["params"]), near("A"), near("H"))
    # repacking an unpacked copy reproduces the same bytes
    dest = unpack(moved, tmp_path / "u")
    P.pack(dest, tmp_path / "re.opennav")
    assert (tmp_path / "re.opennav").read_bytes() == packed["pack"].read_bytes()


def test_grid_region_with_sidecar_round_trip(tmp_path):
    """Many tiles + a snap-order sidecar: the sidecar travels, verifies and is used after unpack; the in-place
    reader routes identically to the unpacked directory wherever snapping is unambiguous."""
    rng = random.Random(70)
    rows, _ = grid_rows(rng)
    g = build_graph(write_parquet(rows, tmp_path / "grid.parquet"), **QUIET)
    params = Params()
    src = tmp_path / "pkg"
    build_tiles(g, src, params=params, tile_target_edges=25, data_version="grid-70", **QUIET)
    write_snap_order(g, src)
    out = tmp_path / "grid.opennav"
    info = P.pack(src, out)
    assert info["tiles"] >= 6 and any(e.path.startswith("snap-order/") for e in read_header(out).entries)
    validate(out)
    dest = unpack(out, tmp_path / "grid")
    with_sidecar = TileRouter(TileStore(dest, verify="full"), params, snap_order=True)  # sidecar intact
    assert with_sidecar.snap_order is not None
    source = TileRouter(TileStore(src), params, snap_order=False)
    oracle = Router(g, CostModel(g, params))
    with open_pack(out) as st:
        with pytest.raises(TileIntegrityError):
            TileRouter(st, params, snap_order=True)  # sidecars are only served after unpacking (documented)
        in_pack = TileRouter(st, params, cache_bytes=2 * max(t["bytes"] for t in st.tiles))
        assert in_pack.snap_order is None
        compared = 0
        for _ in range(40):
            o = (33.0 + rng.uniform(0, 0.024), -0.018 + rng.uniform(0, 0.032))
            d = (33.0 + rng.uniform(0, 0.024), -0.018 + rng.uniform(0, 0.032))
            try:
                a = in_pack.route(o, d, WHEN)
            except SnapError:
                continue
            b = source.route(o, d, WHEN)  # same semantics (no sidecar): must be bit-identical
            assert [e.key for e in a.edges] == [e.key for e in b.edges]
            assert (a.distance_m, a.duration_s, a.cost) == (b.distance_m, b.duration_s, b.cost)
            c = with_sidecar.route(o, d, WHEN)  # monolith-ordered snapping: equal up to float rounding
            assert c.duration_s == pytest.approx(oracle_route_dur(oracle, g, o, d), rel=1e-9)
            compared += 1
        assert compared >= 20


def oracle_route_dur(oracle, g, o, d):
    (path,) = oracle.search(oracle.snap(*o), oracle.snap(*d), WHEN, traffic=True, alternatives=0)
    times, turns = oracle.path_times(path)
    return float((times + turns).sum())


def test_cli_pack_validate_unpack_info(packed, tmp_path, capsys):
    out = tmp_path / "cli.opennav"
    assert P.main(["pack", str(packed["out"]), str(out)]) == 0
    assert P.main(["pack", str(packed["out"]), str(out)]) == 1  # refuses to overwrite
    assert P.main(["pack", str(packed["out"]), str(out), "--overwrite"]) == 0
    assert P.main(["validate", str(out)]) == 0
    assert P.main(["validate", str(out), "--quick"]) == 0
    assert P.main(["info", str(out)]) == 0
    assert P.main(["unpack", str(out), str(tmp_path / "x")]) == 0
    assert P.main(["unpack", str(out), str(tmp_path / "x")]) == 1  # destination not empty
    bad = tmp_path / "bad.opennav"
    bad.write_bytes(out.read_bytes()[:-1])
    assert P.main(["validate", str(bad)]) == 1
    assert "FAILED" in capsys.readouterr().err


# --------------------------------------------------------------------------- refusals at pack time
def test_pack_refuses_broken_or_unsafe_sources(packed, tmp_path):
    src = packed["out"]
    with pytest.raises(PackError):
        P.pack(src, src / "inside.opennav")
    broken = tmp_path / "broken"
    unpack(packed["pack"], broken)
    t = broken / "tiles" / "00001.otile"
    b = bytearray(t.read_bytes())
    b[-1] ^= 1
    t.write_bytes(bytes(b))
    with pytest.raises(TileIntegrityError):
        P.pack(broken, tmp_path / "never.opennav")
    assert not (tmp_path / "never.opennav").exists()
    odd = tmp_path / "odd"
    unpack(packed["pack"], odd)
    (odd / "notes with space.txt").write_text("x")
    with pytest.raises(UnsafePathError):
        P.pack(odd, tmp_path / "odd.opennav")


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "a/../../b", "C:/x", "c:x", "a\\b", "", ".", "..",
                                  "a//b", "tiles/", ".hidden", "CON", "tiles/nul.otile", "a/b.", "x" * 300,
                                  "/".join("d" * 9), "space name"])
def test_unsafe_member_paths_rejected(path):
    with pytest.raises(UnsafePathError):
        check_member_path(path)


def test_safe_member_paths_accepted():
    for p in ("manifest.json", "tiles/00000.otile", "snap-order/00003.u32", "a_b/c-d.e"):
        assert check_member_path(p) == p


# --------------------------------------------------------------------------- corruption, versions, layout
def _flip(src: Path, dst: Path, at: int) -> None:
    b = bytearray(src.read_bytes())
    b[at] ^= 0x40
    dst.write_bytes(bytes(b))


def _all_fail(path: Path, tmp_path: Path, exc=PackIntegrityError):
    with pytest.raises(exc):
        validate(path)
    with pytest.raises(exc):
        PackedTileStore(path, verify="full").close()
    dest = tmp_path / "dest"
    with pytest.raises(exc):
        unpack(path, dest)
    assert not dest.exists()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".dest.unpack-")]


def test_corrupt_tile_payload(packed, tmp_path):
    h = read_header(packed["pack"])
    e = h.by_path["tiles/00001.otile"]
    bad = tmp_path / "bad.opennav"
    _flip(packed["pack"], bad, e.offset + e.size // 2)
    validate(bad, deep=False)  # listing is intact; only payload hashing finds it
    _all_fail(bad, tmp_path)
    with open_pack(bad) as st:  # lazily opened: fails closed at the moment the tile is read
        with pytest.raises(TileIntegrityError):
            st.load(1)
        st.load(0)


def test_corrupt_manifest_and_header_and_magic(packed, tmp_path):
    h = read_header(packed["pack"])
    m = h.by_path["manifest.json"]
    for name, at in (("manifest", m.offset + 10), ("header", PREAMBLE.size + 5), ("magic", 0),
                     ("header-sha", 20)):
        bad = tmp_path / f"{name}.opennav"
        _flip(packed["pack"], bad, at)
        sub = tmp_path / name
        sub.mkdir()
        _all_fail(bad, sub)


def test_truncated_appended_and_empty(packed, tmp_path):
    data = packed["pack"].read_bytes()
    for name, blob in (("trunc", data[:-100]), ("trunc-head", data[:30]), ("append", data + b"\0"),
                       ("empty", b""), ("pad", data[:PREAMBLE.size + 100])):
        bad = tmp_path / f"{name}.opennav"
        bad.write_bytes(blob)
        sub = tmp_path / name
        sub.mkdir()
        _all_fail(bad, sub)


def test_newer_pack_version_is_a_version_error(packed, tmp_path):
    data = bytearray(packed["pack"].read_bytes())
    struct.pack_into("<I", data, 8, P.PACK_VERSION + 1)
    bad = tmp_path / "v2.opennav"
    bad.write_bytes(bytes(data))
    with pytest.raises(PackVersionError, match="newer"):
        read_header(bad)
    _all_fail(bad, tmp_path, PackVersionError)


def test_unsupported_tile_schema_is_a_version_error(packed, tmp_path):
    bad = tmp_path / "schema.opennav"
    _rewrite_header(packed["pack"], bad, lambda h: h["content"].update(schema_version=99))
    _all_fail(bad, tmp_path, PackVersionError)


@pytest.mark.parametrize("mutate", [
    lambda h: h["files"][1].update(path="../evil.otile"),
    lambda h: h["files"][1].update(path="C:/evil"),
    lambda h: h["files"][1].update(path="Manifest.json"),        # case-insensitive duplicate of manifest.json
    lambda h: h["files"][1].update(path="manifest.json/x"),      # file/directory clash
])
def test_unsafe_paths_inside_a_pack(packed, tmp_path, mutate):
    bad = tmp_path / "paths.opennav"
    _rewrite_header(packed["pack"], bad, mutate)
    with pytest.raises(UnsafePathError):
        read_header(bad)
    _all_fail(bad, tmp_path, UnsafePathError)
    assert not (tmp_path / "evil.otile").exists()


@pytest.mark.parametrize("mutate", [
    lambda h: h["files"][1].update(offset=h["files"][1]["offset"] + P.ALIGN),   # overlaps / off layout
    lambda h: h["files"][1].update(size=h["files"][1]["size"] + 1),
    lambda h: h["files"][1].update(sha256="0" * 64),                             # disagrees with manifest
    lambda h: h.update(pack_bytes=h["pack_bytes"] + 1),
    lambda h: h["files"].pop(),                                                  # a tile goes missing
    lambda h: h["content"].update(data_version="other"),                         # summary vs manifest
    lambda h: h.update(format="zip"),
])
def test_inconsistent_headers(packed, tmp_path, mutate):
    bad = tmp_path / "hdr.opennav"
    _rewrite_header(packed["pack"], bad, mutate)
    _all_fail(bad, tmp_path)


def test_oversized_header_length_is_refused_without_reading_it(packed, tmp_path):
    data = bytearray(packed["pack"].read_bytes())
    struct.pack_into("<I", data, 12, P.MAX_HEADER_BYTES + 1)
    bad = tmp_path / "huge.opennav"
    bad.write_bytes(bytes(data))
    with pytest.raises(PackIntegrityError, match="out of bounds"):
        read_header(bad)


def test_unpack_refuses_nonempty_destination_and_leaves_it_alone(packed, tmp_path):
    dest = tmp_path / "busy"
    dest.mkdir()
    (dest / "keep.txt").write_text("mine")
    with pytest.raises(PackError):
        unpack(packed["pack"], dest)
    assert [p.name for p in dest.iterdir()] == ["keep.txt"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert unpack(packed["pack"], empty) == empty and (empty / "manifest.json").is_file()


def test_reads_are_chunked(packed, tmp_path, monkeypatch):
    """No single read during validate/unpack exceeds CHUNK or one tile, so memory does not grow with the pack."""
    monkeypatch.setattr(P, "CHUNK", 4096)
    biggest = max(t["bytes"] for t in packed["store"].tiles)
    hdr = read_header(packed["pack"])
    limit = max(4096, biggest, hdr.by_path["manifest.json"].size, len(json.dumps(hdr.header)) + 64)
    seen = []
    real_open = open

    class Spy:
        def __init__(self, f):
            self.f = f

        def read(self, n=-1):
            assert n is not None and n >= 0, "unbounded read"
            seen.append(n)
            return self.f.read(n)

        def __getattr__(self, k):
            return getattr(self.f, k)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

    def spy_open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        return Spy(f) if Path(file) == packed["pack"] and "r" in mode else f

    monkeypatch.setattr("builtins.open", spy_open)
    validate(packed["pack"])
    unpack(packed["pack"], tmp_path / "chunked")
    assert seen and max(seen) <= limit
