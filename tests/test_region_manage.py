"""Explicit region install, inventory, update and remove (#69), fully offline.

Every test runs with the network denied and an empty temporary data dir (the `offline` fixture
from test_offline_defaults). "Downloads" are fake `overture.fetch_*` functions that write a
tiny synthetic Overture-shaped segments/addresses Parquet file, and the real graph builder
turns it into a routable graph, so install -> nav.open -> route is exercised end to end.
No real region data is read or written.
"""
from __future__ import annotations

import json
import os

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import opennav as nav
import opennav.data.regions as regions
import opennav.engine as engine_mod
from opennav import cli, manage
from opennav.data import overture
from opennav.geocode import OvertureGeocoder

from test_engine import S, seg
from test_offline_defaults import NetworkDenied, offline  # noqa: F401 - fixture

NAME = "testville"
BBOX = (-0.01, -0.01, 0.03, 0.02)
D_PT, F_PT = (0.0, 0.0), (0.0, 0.02)  # (lat, lon) of grid corners D and F on "Main Street"


def grid_rows(extra: bool = False) -> list[dict]:
    """A small Overture-shaped network (lon, lat): Main Street D-E-F along the equator, Oak Lane
    A-B-C one block north, and cross streets. `extra` adds a spur (a visibly different update)."""
    P = {"A": (0, S), "B": (S, S), "C": (2 * S, S), "D": (0, 0), "E": (S, 0), "F": (2 * S, 0), "G": (2 * S, -S)}
    rows = [
        seg("AB", [P["A"], P["B"]], [("A", 0), ("B", 1)], name="Oak Lane"),
        seg("BC", [P["B"], P["C"]], [("B", 0), ("C", 1)], name="Oak Lane"),
        seg("DE", [P["D"], P["E"]], [("D", 0), ("E", 1)], cls="primary", name="Main Street"),
        seg("EF", [P["E"], P["F"]], [("E", 0), ("F", 1)], cls="primary", name="Main Street"),
        seg("AD", [P["A"], P["D"]], [("A", 0), ("D", 1)], name="First Avenue"),
        seg("CF", [P["C"], P["F"]], [("C", 0), ("F", 1)], name="Third Avenue"),
    ]
    if extra:
        rows.append(seg("FG", [P["F"], P["G"]], [("F", 0), ("G", 1)], name="Spur Road"))
    return rows


class Fetcher:
    """Stands in for the Overture download functions; records calls, can fail on demand."""

    def __init__(self, release="2099-01-01.0"):
        self.release = release
        self.calls: list[tuple[str, str | None]] = []
        self.fail: str | None = None       # "segments" / "addresses": raise instead of writing
        self.empty = False                 # write a segments file with no rows
        self.extra_road = False            # add one more segment (a visibly different "update")

    def _write(self, kind, rows, out, release):
        self.calls.append((kind, release))
        if self.fail == kind:
            raise ConnectionError(f"simulated {kind} download failure")
        table = pa.Table.from_pylist(rows) if rows else pa.table({"id": pa.array([], pa.string())})
        table = table.replace_schema_metadata({b"opennav_release": release.encode(),
                                               b"opennav_bbox": ",".join(map(str, BBOX)).encode()})
        pq.write_table(table, out)
        return out

    def segments(self, bbox, out, release=None, log=print):
        assert bbox == BBOX and out.parent.name.startswith(".staging-")  # never written in place
        rows = [] if self.empty else grid_rows(extra=self.extra_road)
        return self._write("segments", rows, out, release)

    def addresses(self, bbox, out, release=None, log=print):
        assert bbox == BBOX and out.parent.name.startswith(".staging-")
        rows = [{"number": "10", "street": "Main Street", "postcode": "00001",
                 "bbox": {"xmin": 0.01, "xmax": 0.01, "ymin": 0.0, "ymax": 0.0}}]
        return self._write("addresses", rows, out, release)


@pytest.fixture()
def fake(offline, monkeypatch):
    f = Fetcher()
    monkeypatch.setitem(regions.REGIONS, NAME, BBOX)
    monkeypatch.setattr(overture, "fetch_segments", f.segments)
    monkeypatch.setattr(overture, "fetch_addresses", f.addresses)
    monkeypatch.setattr(overture, "latest_release", lambda: f.release)
    OvertureGeocoder._table.cache_clear()
    yield f
    OvertureGeocoder._table.cache_clear()


def quiet(*a, **k):
    pass


def snapshot(d):
    return {p.name: p.read_bytes() for p in sorted(d.iterdir())}


def leftovers(root):
    return sorted(p.name for p in root.iterdir() if p.name.startswith("."))


# ---------------------------------------------------------------- install + inventory

def test_nothing_installed_is_offline_and_empty(fake):
    assert nav.installed_regions() == []
    info = nav.inspect(NAME)
    assert not info.installed and info.status == "not installed" and info.size_bytes == 0
    assert info.bbox == BBOX and fake.calls == []
    with pytest.raises(nav.RegionNotAvailable):
        nav.open(NAME)  # open never downloads, even for a configured region


def test_download_installs_inventories_and_routes(fake):
    info = nav.download(NAME, log=quiet)
    assert fake.calls == [("segments", "2099-01-01.0")]
    assert info.status == "ready" and info.usable and info.graph_current and not info.has_addresses
    assert info.release == "2099-01-01.0" and info.data_bbox == BBOX and info.managed
    assert info.components["segments"].rows == len(grid_rows())
    assert info.size_bytes == sum(p.stat().st_size for p in info.path.iterdir() if p.name != "region.json")
    manifest = json.loads((info.path / "region.json").read_text())
    assert manifest["bbox"] == list(BBOX) and manifest["components"]["graph"]["release"] == "2099-01-01.0"
    assert [i.name for i in nav.installed_regions()] == [NAME]
    assert leftovers(info.path.parent) == []  # no staging dir, backup or lock left behind

    trip = nav.open(NAME).route(D_PT, F_PT, depart="2026-11-18T08:00")
    assert trip.miles > 0 and "Main St" in trip.summary


def test_download_when_installed_does_nothing(fake):
    nav.download(NAME, log=quiet)
    before = snapshot(nav.inspect(NAME).path)
    msgs = []
    info = nav.download(NAME, log=msgs.append)
    assert fake.calls == [("segments", "2099-01-01.0")] and "already installed" in msgs[0]
    assert snapshot(info.path) == before


def test_optional_addresses_are_added_without_touching_roads(fake):
    nav.download(NAME, log=quiet)
    d = nav.inspect(NAME).path
    roads = {n: (d / n).read_bytes() for n in ("segments.parquet", "graph.pkl")}
    region = nav.open(NAME)
    with pytest.raises(LookupError):
        region.geocode("10 Main Street")  # no address data yet (and that result is cached)

    info = nav.download(NAME, addresses=True, log=quiet)
    assert fake.calls[-1] == ("addresses", "2099-01-01.0") and info.has_addresses
    assert {n: (d / n).read_bytes() for n in roads} == roads
    assert NAME not in engine_mod._LOADED  # caches dropped: the next open sees the new files
    assert nav.open(NAME).geocode("10 Main Street") == (0.0, 0.01)


def test_pinned_release_and_bad_release_names(fake):
    info = nav.download(NAME, release="2098-05-05.1", log=quiet)
    assert fake.calls == [("segments", "2098-05-05.1")] and info.release == "2098-05-05.1"
    with pytest.raises(manage.RegionDataError, match="invalid Overture release"):
        nav.update(NAME, release="../../evil", log=quiet)
    fake.release = "../bad"
    with pytest.raises(manage.RegionDataError, match="unexpected Overture release"):
        nav.update(NAME, log=quiet)
    assert nav.inspect(NAME).release == "2098-05-05.1"


# ---------------------------------------------------------------- update

def test_update_replaces_data_and_invalidates_the_engine(fake):
    nav.download(NAME, addresses=True, log=quiet)
    old = nav.open(NAME)
    n_old = old.engine.graph.n_edges
    fake.release, fake.extra_road = "2099-02-02.0", True
    info = nav.update(NAME, log=quiet)
    assert fake.calls[-2:] == [("segments", "2099-02-02.0"), ("addresses", "2099-02-02.0")]
    assert info.release == "2099-02-02.0" and info.components["addresses"].release == "2099-02-02.0"
    new = nav.open(NAME)
    assert new.engine is not old.engine and new.engine.graph.n_edges > n_old
    assert leftovers(info.path.parent) == []


def test_update_no_addresses_keeps_the_address_file(fake):
    nav.download(NAME, addresses=True, log=quiet)
    d = nav.inspect(NAME).path
    addr = (d / "addresses.parquet").read_bytes()
    fake.release = "2099-03-03.0"
    info = nav.update(NAME, addresses=False, log=quiet)
    assert fake.calls[-1] == ("segments", "2099-03-03.0")
    assert (d / "addresses.parquet").read_bytes() == addr
    assert info.release == "2099-03-03.0" and info.components["addresses"].release == "2099-01-01.0"


@pytest.mark.parametrize("failure", ["segments", "addresses", "empty", "build"])
def test_failed_update_preserves_the_existing_installation(fake, monkeypatch, failure):
    nav.download(NAME, addresses=True, log=quiet)
    d = nav.inspect(NAME).path
    before = snapshot(d)
    region = nav.open(NAME)
    if failure in ("segments", "addresses"):
        fake.fail = failure
        err = ConnectionError
    elif failure == "empty":
        fake.empty = True
        err = manage.RegionDataError
    else:
        def broken(*a, **k):
            raise MemoryError("simulated build failure")
        monkeypatch.setattr(engine_mod, "build_graph", broken)
        err = MemoryError
    with pytest.raises(err):
        nav.update(NAME, log=quiet)
    assert snapshot(d) == before and leftovers(d.parent) == []
    assert engine_mod._LOADED[NAME] is region.engine  # nothing changed, nothing invalidated
    assert nav.open(NAME).route(D_PT, F_PT, depart="2026-11-18T08:00").miles > 0


def test_failed_first_download_leaves_nothing(fake):
    fake.fail = "segments"
    with pytest.raises(ConnectionError):
        nav.download(NAME, log=quiet)
    assert nav.installed_regions() == [] and not nav.inspect(NAME).path.exists()
    assert leftovers(nav.inspect(NAME).path.parent) == []


def test_legacy_refresh_is_staged(fake):
    args = ["data", "build", "--region", NAME, "--refresh", "--addresses"]
    assert cli.main(args) == 0
    d = nav.inspect(NAME).path
    before = snapshot(d)
    fake.fail = "addresses"
    assert cli.main(args) == 2
    assert snapshot(d) == before


def test_update_preserves_unmanaged_files(fake):
    d = nav.download(NAME, log=quiet).path
    (d / "notes.txt").write_text("keep me")
    before = snapshot(d)
    fake.calls.clear()
    with pytest.raises(manage.RegionDataError, match="unmanaged entry"):
        nav.update(NAME, log=quiet)
    assert snapshot(d) == before and not fake.calls


def test_update_requires_an_installation(fake):
    with pytest.raises(manage.RegionDataError, match="not installed; use download"):
        nav.update(NAME, log=quiet)
    assert fake.calls == []


def test_interrupted_swap_is_rolled_back(fake):
    info = nav.download(NAME, log=quiet)
    before = snapshot(info.path)
    root = info.path.parent
    # A crash after moving the old install aside and before moving the new one in:
    os.replace(info.path, root / f".old-{NAME}-0123abcd")
    (root / f".staging-{NAME}-89abcdef").mkdir()
    nav.download(NAME, log=quiet)  # any change recovers first, then finds nothing to download
    assert snapshot(info.path) == before and leftovers(root) == [] and len(fake.calls) == 1


def test_concurrent_change_is_refused(fake):
    nav.download(NAME, log=quiet)
    lock = nav.inspect(NAME).path.parent / f".{NAME}.lock"
    lock.write_text("12345")
    with pytest.raises(manage.RegionDataError, match="another opennav process"):
        nav.update(NAME, log=quiet)
    assert len(fake.calls) == 1 and lock.exists()


# ---------------------------------------------------------------- remove

def test_place_index_lifetime_across_region_changes(fake):
    from opennav.places import PlaceIndex, build_place_index
    d = nav.download(NAME, addresses=True, log=quiet).path
    places = d / "places.parquet"
    pq.write_table(pa.Table.from_pylist([{"names": {"primary": "Station"},
                                         "bbox": {"xmin": 0.01, "ymin": 0.0, "xmax": 0.01, "ymax": 0.0}}]), places)
    original = places.read_bytes()
    index, _ = build_place_index(NAME)
    assert PlaceIndex.for_region(NAME).search("10 Main Street").status == "found"
    nav.update(NAME, addresses=False, log=quiet)
    assert PlaceIndex.for_region(NAME).search("Station").status == "found"
    nav.update(NAME, addresses=True, log=quiet)
    assert not index.exists() and places.read_bytes() == original
    build_place_index(NAME)
    nav.remove(NAME, addresses_only=True, log=quiet)
    assert not index.exists() and places.read_bytes() == original
    build_place_index(NAME)
    assert PlaceIndex.for_region(NAME).search("10 Main Street", kind="address").status == "missing_data"
    nav.remove(NAME, log=quiet)
    assert not d.exists()


def test_remove_addresses_only_then_everything(fake):
    nav.download(NAME, addresses=True, log=quiet)
    nav.open(NAME)
    info = nav.remove(NAME, addresses_only=True, log=quiet)
    assert info.installed and not info.has_addresses and info.status == "ready"
    assert "addresses" not in json.loads((info.path / "region.json").read_text())["components"]
    with pytest.raises(manage.RegionDataError, match="no address data"):
        nav.remove(NAME, addresses_only=True, log=quiet)
    info = nav.remove(NAME, log=quiet)
    assert not info.installed and not info.path.exists() and NAME not in engine_mod._LOADED
    assert nav.installed_regions() == [] and leftovers(info.path.parent) == []
    with pytest.raises(nav.RegionNotAvailable):
        nav.open(NAME)
    with pytest.raises(manage.RegionDataError, match="not installed"):
        nav.remove(NAME, log=quiet)
    assert fake.calls == [("segments", "2099-01-01.0"), ("addresses", "2099-01-01.0")]


def test_unconfigured_leftover_region_is_listed_and_removable(fake):
    d = regions.region_dir("old-city")
    d.mkdir(parents=True)
    (d / "graph.pkl").write_bytes(b"x" * 10)
    (d / "notes.txt").write_text("not ours")
    (d.parent / "Not A Region").mkdir()  # ignored: not a valid region name
    [info] = nav.installed_regions()
    assert info.name == "old-city" and not info.configured and info.size_bytes == 10
    assert info.status == "ready"  # inventory reads metadata only; it does not validate graphs
    with pytest.raises(manage.RegionDataError, match="unknown region"):
        nav.download("old-city", log=quiet)
    with pytest.raises(manage.RegionDataError, match="unmanaged entry"):
        nav.remove("old-city", log=quiet)
    assert (d / "notes.txt").read_text() == "not ours"
    (d / "notes.txt").unlink()
    nav.remove("old-city", log=quiet)
    assert not d.exists()


# ---------------------------------------------------------------- safety

@pytest.mark.parametrize("bad", ["", "..", "../atlanta", "a/b", "a\\b", "Atlanta", ".staging-x", "x" * 65, None])
def test_unsafe_names_are_refused(fake, bad):
    for fn in (nav.inspect, nav.download, nav.update, nav.remove):
        with pytest.raises(manage.RegionDataError, match="invalid region name"):
            fn(bad) if fn is nav.inspect else fn(bad, log=quiet)
    assert fake.calls == []


def test_linked_region_dir_is_refused(fake, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "graph.pkl").write_bytes(b"keep me")
    link = regions.region_dir(NAME)
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    with pytest.raises(manage.RegionDataError, match="link"):
        nav.remove(NAME, log=quiet)
    assert (outside / "graph.pkl").read_bytes() == b"keep me"
    assert nav.installed_regions() == []


def test_damaged_files_are_reported_not_raised(fake):
    info = nav.download(NAME, log=quiet)
    (info.path / "segments.parquet").write_bytes(b"not parquet")
    info = nav.inspect(NAME)
    assert info.status == "damaged" and "not a readable Parquet file" in info.problems[0]


def test_inventory_never_loads_graphs(fake, monkeypatch):
    nav.download(NAME, log=quiet)
    monkeypatch.setattr(engine_mod.RoadGraph, "load", lambda *a: pytest.fail("graph loaded"))
    assert nav.installed_regions()[0].status == "ready"
    assert cli.main(["region", "inspect", NAME]) == 0


# ---------------------------------------------------------------- CLI

def test_cli_round_trip(fake, capsys):
    assert cli.main(["region", "list"]) == 0
    assert "no regions installed" in capsys.readouterr().out

    assert cli.main(["region", "download", NAME, "--addresses"]) == 0
    out, err = capsys.readouterr()
    assert "downloading Overture Maps data over HTTPS" in err and f"{NAME}: ready" in out
    assert "release    2099-01-01.0" in out and "addresses" in out

    assert cli.main(["region", "list", "--format", "json"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["name"] == NAME and row["has_addresses"] and row["bbox"] == list(BBOX)
    assert row["size_bytes"] > 0 and row["source"].startswith("Overture Maps")

    assert cli.main(["region", "list", "--all", "--format", "json"]) == 0
    assert {r["name"] for r in json.loads(capsys.readouterr().out)} == set(regions.REGIONS)

    fake.release = "2099-04-04.0"
    assert cli.main(["region", "update", NAME, "--no-addresses", "--format", "json"]) == 0
    info = json.loads(capsys.readouterr().out)[0]
    assert info["release"] == "2099-04-04.0" and info["components"]["addresses"]["release"] == "2099-01-01.0"

    assert cli.main(["region", "remove", NAME]) == 1  # needs --yes
    assert "rerun with --yes" in capsys.readouterr().err and nav.inspect(NAME).installed
    assert cli.main(["region", "remove", NAME, "--yes"]) == 0
    assert not nav.inspect(NAME).installed


def test_cli_errors_are_actionable(fake, capsys):
    assert cli.main(["region", "update", NAME]) == 2
    assert "use download first" in capsys.readouterr().err
    assert cli.main(["region", "inspect", "nowhere"]) == 2
    assert "unknown region" in capsys.readouterr().err
    fake.fail = "segments"
    assert cli.main(["region", "download", NAME]) == 2
    assert "simulated segments download failure" in capsys.readouterr().err


def test_real_downloads_are_denied_in_these_tests(offline, monkeypatch):
    """Sanity check of the harness: without the fakes, a download reaches the (denied) network."""
    monkeypatch.setitem(regions.REGIONS, NAME, BBOX)
    with pytest.raises(NetworkDenied):
        nav.download(NAME, log=quiet)
    assert nav.installed_regions() == []
