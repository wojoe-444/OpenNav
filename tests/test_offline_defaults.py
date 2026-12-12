"""Local routing is the default and nothing downloads or goes online unless asked (#61).

Every test runs with the network denied (sockets, DNS, `requests` and the Overture download
functions all raise) and an empty temporary data dir, so a regression shows up as a test
failure instead of a download. Routing that should succeed uses the three-node synthetic graph
from test_engine_isolation, injected into the engine cache: no data files, no params.json.
"""
from __future__ import annotations

import json
import os
import socket
from datetime import datetime

import pytest
import requests

import opennav.data.regions as regions
import opennav.engine as engine_mod
from opennav import cli
from opennav.cases import Case
from opennav.data import overture
from opennav.engine import Engine, RegionNotBuiltError, ensure_region
from opennav.engine.profile import Params
from opennav.geocode import OvertureGeocoder
from opennav.models import RouteRequest
from opennav.providers import GoogleRoutesProvider, OpenNavProvider, OSRMProvider, ProviderError
from opennav.viewer import compare

from test_engine_isolation import A, C, tiny_graph

O = f"{A[0]},{A[1] + 0.0005}"
D = f"{C[0] - 0.0005},{C[1]}"


class NetworkDenied(AssertionError):
    pass


@pytest.fixture()
def offline(tmp_path, monkeypatch):
    """No network of any kind, an empty data dir and an empty engine cache."""
    def deny(*a, **k):
        raise NetworkDenied("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(requests.Session, "request", deny)
    monkeypatch.setattr(overture, "fetch_segments", deny)
    monkeypatch.setattr(overture, "fetch_addresses", deny)
    monkeypatch.setattr(overture, "fetch", deny)
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    monkeypatch.setattr(engine_mod, "_LOADED", {})
    return tmp_path


@pytest.fixture()
def tiny_region(offline, monkeypatch):
    """A prebuilt (in memory) engine that every point routes to."""
    eng = Engine(tiny_graph(), Params())
    monkeypatch.setitem(engine_mod._LOADED, "tiny", eng)
    monkeypatch.setattr(regions, "region_for", lambda points: "tiny")
    return eng


def _graph_files(data: os.PathLike, name: str = "atlanta"):
    d = regions.region_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    return d / "graph.pkl", d / "segments.parquet"


# ---------------------------------------------------------------- engine loading

def test_engine_load_never_downloads_a_missing_region(offline):
    with pytest.raises(RegionNotBuiltError) as e:
        Engine.load("atlanta")
    msg = str(e.value)
    assert "opennav data build --region atlanta" in msg and "never downloads" in msg
    assert "atlanta" not in engine_mod._LOADED
    assert not (offline / "regions" / "atlanta" / "segments.parquet").exists()


def test_engine_load_reports_an_outdated_graph_without_segments(offline):
    graph, _ = _graph_files(offline)
    graph.write_bytes(b"old")
    os.utime(graph, (0, 0))  # older than engine/graph.py
    with pytest.raises(RegionNotBuiltError, match="out of date.*opennav data build --region atlanta"):
        Engine.load("atlanta")


def test_outdated_graph_is_rebuilt_from_local_segments_without_network(offline, monkeypatch):
    graph, seg = _graph_files(offline)
    seg.write_bytes(b"local")
    built = []

    class Fake:
        def save(self, path):
            built.append(path)

    monkeypatch.setattr(engine_mod, "build_graph", lambda path, log=print: Fake())
    assert ensure_region("atlanta") == graph and built == [graph]


def test_unknown_region_is_an_error_not_a_download(offline):
    with pytest.raises(RegionNotBuiltError, match="unknown region 'nowhere'"):
        Engine.load("nowhere")


def test_explicit_build_still_downloads(offline, monkeypatch):
    calls = []

    class Fake:
        def save(self, path):
            path.write_bytes(b"g")

    def fetch_segments(bbox, out, log=print):
        calls.append((bbox, out))
        out.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(overture, "fetch_segments", fetch_segments)
    monkeypatch.setattr(engine_mod, "build_graph", lambda path, log=print: Fake())
    path = ensure_region("atlanta", download=True)
    assert path.exists() and calls == [(regions.REGIONS["atlanta"], path.with_name("segments.parquet"))]


def test_data_build_cli_is_the_command_that_downloads(offline, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(engine_mod, "ensure_region", lambda name, download=False: seen.append((name, download)) or "g")
    assert cli.main(["data", "build", "--region", "atlanta"]) == 0
    assert seen == [("atlanta", True)]


# ---------------------------------------------------------------- CLI routing

def test_route_defaults_to_opennav():
    import argparse
    from opennav import cli as c
    p = argparse.ArgumentParser()
    c._add_output_args(p, "opennav")
    assert p.parse_args([]).provider == "opennav"


def test_route_cli_routes_offline_by_default(tiny_region, capsys):
    code = cli.main(["route", O, D, "--depart", "2024-01-08T08:00", "--tz", "UTC", "--format", "json"])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert json.loads(out.out)["provider"] == "opennav"
    assert "sending" not in out.err  # no online-provider notice


def test_route_cli_without_data_is_actionable_and_offline(offline, capsys):
    code = cli.main(["route", "33.90,-84.40", "33.70,-84.30", "--depart", "wed 08:00"])
    err = capsys.readouterr().err
    assert code == 2 and "opennav data build --region atlanta" in err


def test_route_cli_address_without_address_data_never_goes_online(tiny_region, capsys):
    code = cli.main(["route", "123 Peachtree St NE, Atlanta, GA 30303", D])
    err = capsys.readouterr().err
    assert code == 2
    assert "--addresses" in err and "never goes online" in err and "lat,lon" in err


def test_online_provider_needs_explicit_choice_and_says_so(offline, capsys):
    code = cli.main(["route", "123 Main St", "456 Elm St", "--provider", "google"])
    err = capsys.readouterr().err
    assert code == 2  # no API key, so the provider refuses before any request
    assert "routes.googleapis.com" in err and "GOOGLE_MAPS_API_KEY" in err


def test_sweep_cli_is_offline(offline, capsys):
    code = cli.main(["sweep", "33.90,-84.40", "33.70,-84.30", "--start", "wed 07:00", "--count", "2"])
    assert code == 2 and "opennav data build --region atlanta" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [[], ["--refresh"]])
def test_case_run_needs_explicit_provider_to_fetch(offline, capsys, extra):
    assert cli.main(["case", "run", "smyrna-to-atl", *extra]) == 2
    assert "--provider google" in capsys.readouterr().err


def test_osrm_notice_redacts_credentials():
    target = OSRMProvider("https://user:password@router.example/path?key=private").network_target()
    assert "router.example" in target and "password" not in target and "private" not in target


def test_provider_online_flags():
    assert OpenNavProvider.online is False
    assert GoogleRoutesProvider.online is True and OSRMProvider.online is True


# ---------------------------------------------------------------- local provider and geocoder

def test_local_provider_routes_with_network_denied(tiny_region):
    req = RouteRequest(origin=O, destination=D, departure=datetime(2024, 1, 8, 8, 0))
    res = OpenNavProvider().route(req)
    assert res.provider == "opennav" and res.routes and res.best.distance_m > 0


def test_geocoder_reads_only_local_address_files(offline):
    g = OvertureGeocoder(["atlanta"])
    assert g.geocode("123 Peachtree St NE, Atlanta, GA 30303") is None
    assert g.missing_address_data() == ["atlanta"]


def test_partial_address_coverage_gives_the_plain_message(offline):
    class Partial:
        regions = ["a", "b"]

        def geocode(self, text):
            return None

        def missing_address_data(self):
            return ["b"]

    with pytest.raises(ProviderError, match="could not geocode .* from local address points"):
        OpenNavProvider(geocoder=Partial()).resolve("1 Main St")


# ---------------------------------------------------------------- viewer computation

def _case(**points) -> Case:
    return Case(id="tiny", origin="1 Main St", destination="2 Main St",
                departure="2024-01-08T08:00:00", timezone="UTC", **points)


def test_viewer_model_runs_offline(tiny_region, monkeypatch, tmp_path):
    monkeypatch.setattr(compare, "PARAMS_PATH", tmp_path / "params.json")
    res = compare.run_opennav(_case(origin_point=O, destination_point=D), None)
    assert res.routes and res.provider == "opennav"


def test_viewer_model_without_data_errors_instead_of_downloading(offline, monkeypatch, tmp_path):
    monkeypatch.setattr(compare, "PARAMS_PATH", tmp_path / "params.json")
    with pytest.raises(RegionNotBuiltError, match="opennav data build"):
        compare.run_opennav(_case(origin_point="33.90,-84.40", destination_point="33.70,-84.30"), None)
    with pytest.raises(ProviderError, match="--addresses"):
        compare.run_opennav(_case(), None)  # no points: local geocoder only, no address data
