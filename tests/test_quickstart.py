"""The offline quickstart: the generated Fernbrook demo region and examples/quickstart.ipynb.

Everything runs with sockets denied, Overture downloads made to fail loudly and an empty
private data dir. The notebook is executed cell by cell in-process (always) and, when
nbclient and ipykernel are installed, in a real Jupyter kernel as well.
"""
from __future__ import annotations

import ast
import json
import pickle
import runpy
import socket
import sys
from pathlib import Path

import pyarrow.parquet as pq
import pytest

import opennav as nav
from opennav.data import overture
from opennav.engine.graph import F_BRIDGE, MOTORWAY, RoadGraph
from opennav.render import RouteMap

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
NOTEBOOK = EXAMPLES / "quickstart.ipynb"
PEAK, MIDDAY = "2026-12-16T08:00", "2026-12-16T12:00"  # a Wednesday
_CONNECT, _CREATE_CONNECTION = socket.socket.connect, socket.create_connection


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    """No sockets, no Overture fetches, no pickles, and a private (empty) data dir."""
    def deny(*a, **k):
        raise AssertionError("network access attempted")

    def no_pickle(*a, **k):
        raise AssertionError("the demo must not read or write pickles")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(overture, "fetch_segments", deny)
    monkeypatch.setattr(RoadGraph, "save", no_pickle)
    monkeypatch.setattr(RoadGraph, "load", staticmethod(no_pickle))
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.syspath_prepend(str(EXAMPLES))
    sys.modules.pop("fernbrook", None)
    yield tmp_path / "data"
    sys.modules.pop("fernbrook", None)


@pytest.fixture()
def fernbrook():
    import fernbrook
    return fernbrook


@pytest.fixture(scope="module")
def town():
    """One built demo region for the read-only routing tests (built offline, see `offline`)."""
    sys.path.insert(0, str(EXAMPLES))
    try:
        import fernbrook
        return fernbrook.open_demo()
    finally:
        sys.path.remove(str(EXAMPLES))
        sys.modules.pop("fernbrook", None)


# ---- the generated data

def test_segments_are_deterministic_and_small(fernbrook, tmp_path):
    a = fernbrook.write_segments(tmp_path / "a" / "segments.parquet")
    b = fernbrook.write_segments(tmp_path / "b" / "segments.parquet")
    assert pq.read_table(a).equals(pq.read_table(b))
    assert fernbrook.segments() == fernbrook.segments()
    assert 400 <= len(fernbrook.segments()) <= 1000
    assert a.stat().st_size < 100_000
    assert pq.read_schema(a).metadata[b"opennav_demo"] == b"fernbrook"


def test_open_demo_needs_no_data_dir_pickle_or_network(fernbrook, offline):
    town = fernbrook.open_demo()
    assert isinstance(town, nav.Region) and town.name == "fernbrook" and town.timezone == "UTC"
    assert 300 <= town.engine.graph.n_nodes and town.engine.graph.n_edges <= 2000
    assert not offline.exists()  # nothing written to the OpenNav data dir
    assert "fernbrook" not in nav.regions()  # not a configured download region


def test_cli_writes_segments(fernbrook, tmp_path, monkeypatch, capsys):
    out = tmp_path / "fern.parquet"
    monkeypatch.setattr(sys, "argv", ["fernbrook.py", str(out)])
    runpy.run_path(str(EXAMPLES / "fernbrook.py"), run_name="__main__")
    assert pq.read_table(out).num_rows == len(fernbrook.segments())
    assert "Fernbrook road segments" in capsys.readouterr().out


def test_only_bridges_cross_the_river(town, fernbrook):
    g = town.engine.graph
    river_lon = fernbrook._ll(fernbrook.RIVER_X_KM, 0)[1]
    for e in range(g.n_edges):
        lons = g.edge_geom(e)[:, 1]
        if lons.min() < river_lon < lons.max():
            assert g.flags[e] & F_BRIDGE, g.names[g.name_idx[e]]
    assert (g.cls == MOTORWAY).any()


# ---- routing on the demo

def test_places_resolve_inside_the_town(town, fernbrook):
    for name, p in fernbrook.PLACES.items():
        assert town.contains(p)
        assert town.resolve(name.upper()) == p  # names are case-insensitive
    with pytest.raises(LookupError):
        town.resolve("Atlantis Plaza")


def test_alternatives_are_distinct_roads(town):
    trip = town.route("Old Mill", "Fernbrook Station", depart=PEAK)
    assert len(trip.options) >= 2
    assert "Lakeshore Expy" in trip.summary
    assert any("Lakeshore Expy" not in alt.summary for alt in trip.alternatives)
    assert all(alt.minutes >= trip.minutes for alt in trip.alternatives)
    assert trip.departure.isoformat() == "2026-12-16T08:00:00+00:00"


def test_peak_traffic_slows_the_expressway(town):
    peak = town.route("Old Mill", "Harbor Market", depart=PEAK)
    noon = town.route("Old Mill", "Harbor Market", depart=MIDDAY)
    assert peak.delay_minutes > noon.delay_minutes + 1.0
    assert peak.minutes > noon.minutes
    assert peak.free_flow_minutes == pytest.approx(noon.free_flow_minutes)


def test_sweep_matches_individual_routes(town, fernbrook):
    table = fernbrook.sweep(town, "Old Mill", "Harbor Market", start="2026-12-16T06:00", count=6, interval_min=30)
    rows = table.rows
    assert [r.departure.strftime("%H:%M") for r in rows] == ["06:00", "06:30", "07:00", "07:30", "08:00", "08:30"]
    peak = town.route("Old Mill", "Harbor Market", depart=PEAK, alternatives=False)
    assert rows[4].duration_s == pytest.approx(peak.result.best.duration_s)
    for r in rows:
        assert (r.arrival - r.departure).total_seconds() == pytest.approx(r.duration_s, abs=1e-6)
    assert rows[0].earliest_arrival and sum(r.shortest_drive for r in rows) >= 1
    assert "EARLIEST ARRIVAL" in str(table) and "not observed traffic" in str(table)
    assert "<table>" in table._repr_html_()
    with pytest.raises(ValueError):
        fernbrook.sweep(town, "Old Mill", "Harbor Market", start=PEAK, count=0)


def test_sweep_html_escapes_text(town, fernbrook):
    table = fernbrook.sweep(town, "Old Mill", "Harbor Market", start=PEAK, count=1)
    table.rows[0].road = "<script>x</script>"
    assert "<script>" not in table._repr_html_()


def test_demo_map_is_offline_and_credits_fictional_data(town, fernbrook):
    trip = town.route("Old Mill", "Fernbrook Station", depart=PEAK)
    m = trip.map(attribution=fernbrook.ATTRIBUTION)
    assert isinstance(m, RouteMap)
    assert "Fictional demo roads" in m.html and "OpenStreetMap" not in m.html
    assert "http://" not in m.html.replace("http://www.w3.org/2000/svg", "") and "https://" not in m.html


# ---- the notebook

def _code_cells() -> list[str]:
    nb = json.loads(NOTEBOOK.read_text(encoding="utf-8"))
    return ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]


def test_notebook_is_clean_and_portable():
    text = NOTEBOOK.read_text(encoding="utf-8")
    nb = json.loads(text)
    assert nb["metadata"]["kernelspec"]["name"] == "python3"
    for cell in nb["cells"]:
        if cell["cell_type"] == "code":
            assert cell["outputs"] == [] and cell["execution_count"] is None  # committed without outputs
    for marker in ("Users\\", "/home/", "/Users/", "AppData", "api_key", "GOOGLE"):
        assert marker not in text
    sources = "\n".join(_code_cells())
    assert "nav.open(" not in sources  # the runnable cells never touch a real region
    for needed in (".route(", ".options", ".map(", "sweep("):
        assert needed in sources


def test_notebook_runs_in_process(monkeypatch):
    """Execute every code cell in order, as Jupyter would (last expression is displayed)."""
    monkeypatch.chdir(EXAMPLES)
    ns: dict = {"__name__": "__main__"}
    shown = []
    for i, src in enumerate(_code_cells()):
        tree = ast.parse(src)
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        exec(compile(tree, f"<cell {i}>", "exec"), ns)  # noqa: S102 - our own notebook
        if last is not None:
            value = eval(compile(ast.Expression(last.value), f"<cell {i}>", "eval"), ns)  # noqa: S307
            shown.append(value)
            html = getattr(value, "_repr_html_", None)
            if html:
                assert html()  # renders without error
    trip = ns["trip"]
    assert len(trip.options) >= 2
    assert any(isinstance(v, RouteMap) for v in shown)
    assert any(type(v).__name__ == "SweepTable" for v in shown)
    assert len(ns["sweep"].rows) == 12


def test_notebook_runs_in_a_kernel(tmp_path, monkeypatch):
    """The real thing: a fresh Jupyter kernel. The test process talks to the kernel over
    loopback sockets, so here the network guard is installed inside the kernel instead."""
    nbformat = pytest.importorskip("nbformat")
    nbclient = pytest.importorskip("nbclient")
    pytest.importorskip("ipykernel")
    monkeypatch.setattr(socket.socket, "connect", _CONNECT)
    monkeypatch.setattr(socket, "create_connection", _CREATE_CONNECTION)
    monkeypatch.setenv("PYTHONPATH", str(Path(nav.__file__).resolve().parents[1]))
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(var, "http://127.0.0.1:9")  # anything that ignores the guard still cannot leave
    nb = nbformat.read(NOTEBOOK, as_version=4)
    guard = nbformat.v4.new_code_cell(
        "import socket\n_attempts = []\n"
        "def _deny(*a, **k):\n    _attempts.append(a)\n    raise OSError('network disabled for this test')\n"
        "socket.socket.connect = _deny\nsocket.create_connection = _deny\n"
        "import opennav.data.overture as _ov\n_ov.fetch_segments = _deny\n")
    check = nbformat.v4.new_code_cell("assert _attempts == [], _attempts\nprint('NO-NETWORK-OK')")
    nb.cells = [guard, *nb.cells, check]
    client = nbclient.NotebookClient(nb, timeout=180, kernel_name="python3",
                                     resources={"metadata": {"path": str(EXAMPLES)}})
    client.execute()  # raises CellExecutionError on any failing cell
    outputs = [o for c in nb.cells if c.cell_type == "code" for o in c.outputs]
    assert not [o for o in outputs if o.output_type == "error"]
    assert any("NO-NETWORK-OK" in o.get("text", "") for o in outputs)
    html = [o["data"]["text/html"] for o in outputs if "text/html" in o.get("data", {})]
    assert any('<iframe ' in h and 'sandbox="allow-scripts"' in h and 'srcdoc=' in h for h in html)
    assert any("<table>" in h for h in html)  # the sweep rendered
