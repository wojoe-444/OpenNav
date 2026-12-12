import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from opennav.viewer import compare, server


def test_divergence_finds_the_detour():
    # a goes straight east; b detours ~1.1 km north, ~0.9 km east, and back (~3.1 km off a).
    a = [(33.75, -84.40 + i * 0.001) for i in range(31)]
    b = a[:10] + [(33.76, -84.39 + i * 0.001) for i in range(11)] + a[21:]
    runs = compare.divergence(b, a)
    assert len(runs) == 1
    assert 2800 < runs[0]["length_m"] < 3400
    assert compare.divergence(a, a) == []


@pytest.fixture
def api_server(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>OpenNav</title>")
    (static / "assets").mkdir()
    (static / "assets" / "app.js").write_text("export {}")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(server.Api(), static))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _get(url, method="GET"):
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_api_without_ground_truth(api_server, monkeypatch):
    def no_graph(case, truth):
        assert truth is None
        raise RuntimeError("no road graph in this test")
    monkeypatch.setitem(compare.MODELS, "opennav", no_graph)
    status, body = _get(f"{api_server}/api/cases")
    assert status == 200
    cases = json.loads(body)
    assert any(c["id"] == "smyrna-to-atl" and c["has_truth"] is False for c in cases)

    status, body = _get(f"{api_server}/api/cases/smyrna-to-atl")
    d = json.loads(body)
    assert status == 200 and d["official"] is None and "opennav case run" in d["official_error"]
    assert "no road graph" in d["modeled_error"] and "score" not in d

    assert _get(f"{api_server}/api/cases/nope")[0] == 404
    assert _get(f"{api_server}/api/cases/smyrna-to-atl/rerun")[0] == 404  # POST only


def test_static_falls_back_to_index(api_server):
    status, body = _get(f"{api_server}/some/page")
    assert status == 200 and b"OpenNav" in body
    status, body = _get(f"{api_server}/../../etc/passwd")
    assert b"root:" not in body


def test_module_scripts_get_a_javascript_type(api_server):
    with urllib.request.urlopen(f"{api_server}/assets/app.js") as r:
        assert r.headers["Content-Type"].startswith("text/javascript")


def test_bind_skips_a_busy_port():
    busy = server.bind("127.0.0.1", 0, server.make_handler(server.Api()))
    port = busy.server_address[1]
    try:
        other = server.bind("127.0.0.1", port, server.make_handler(server.Api()))
        assert other.server_address[1] != port
        other.server_close()
    finally:
        busy.server_close()


# ---------------------------------------------------------------- cache invalidation (issue #22)
#
# Synthetic cases, truth files and params in temp dirs, with a fake model: no road graph, no
# network, no committed data.

import os
import time

from opennav import cases as cases_mod
from opennav import scoring
from opennav.cases import UnusableTruthError
from opennav.models import Route, RouteRequest, RouteResult

CASE_ID = "synthetic"


class FakeEnv:
    def __init__(self, tmp_path):
        self.root = tmp_path
        self.case_path = tmp_path / "cases" / f"{CASE_ID}.json"
        self.params_path = tmp_path / "params.json"
        self.truth_dir = tmp_path / "ground_truth" / CASE_ID
        self.calls = []
        self.write_case("Origin A")

    def write_case(self, origin):
        self.case_path.parent.mkdir(exist_ok=True)
        self.case_path.write_text(json.dumps({"id": CASE_ID, "origin": origin, "destination": "Dest B"}))

    def write_params(self, **values):
        self.params_path.write_text(json.dumps(values))

    def write_truth(self, name, duration_s, usable=True, keep_mtime_of=None):
        path = self.truth_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        stat = path.stat() if path.exists() else None
        path.write_text(json.dumps({"duration_s": duration_s, "usable": usable}))
        if stat is not None and keep_mtime_of:  # same name, same size, same mtime
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        return path


def _route(duration_s, summary):
    return RouteResult(RouteRequest("o", "d"), "fake", [Route(duration_s=duration_s, distance_m=1000, summary=summary)])


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = FakeEnv(tmp_path)
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cases_mod, "CASES_DIR", e.case_path.parent)
    monkeypatch.setattr(compare, "PARAMS_PATH", e.params_path)

    def fake_truth(case, provider):
        for path in reversed(cases_mod.stored_payloads(case.id, provider.name)):
            raw = json.loads(path.read_text())
            if raw["usable"]:
                return _route(raw["duration_s"], "official"), raw, path
        if cases_mod.stored_payloads(case.id, provider.name):
            raise UnusableTruthError("nothing replayable")
        return None

    def fake_model(case, truth):
        e.calls.append((case.origin, truth is not None))
        # Reads the parameters the way run_opennav does, so a parameter change shows up here.
        return _route(compare.current_params().signal_delay_s, f"modeled from {case.origin}")

    monkeypatch.setattr(compare, "latest_truth", fake_truth)
    monkeypatch.setitem(compare.MODELS, "opennav", fake_model)
    monkeypatch.setattr(scoring, "score", lambda ours, truth: type("S", (), {
        "to_dict": lambda self: {"total": ours.best.duration_s - truth.best.duration_s}})())
    return e


def _modeled(payload):
    return payload["modeled"]["routes"][0]["duration_s"]


def test_unchanged_inputs_hit_the_cache(env):
    env.write_truth("google__1.json", 100)
    c = compare.Comparer()
    first = c.compare(CASE_ID)
    assert c.compare(CASE_ID) is first and len(env.calls) == 1
    assert c.cases()[0]["scores"]["opennav"] == first["score"]["total"]


def test_same_name_truth_replacement_is_a_miss_even_with_same_size_and_mtime(env):
    env.write_truth("google__1.json", 100)
    c = compare.Comparer()
    assert c.compare(CASE_ID)["official"]["routes"][0]["duration_s"] == 100
    env.write_truth("google__1.json", 200, keep_mtime_of=True)  # same name, size and mtime
    assert c.cases()[0]["scores"]["opennav"] is None  # the listing does not show the stale score
    fresh = c.compare(CASE_ID)
    assert fresh["official"]["routes"][0]["duration_s"] == 200 and len(env.calls) == 2
    assert fresh["score"]["total"] == 18.0 - 200


def test_new_truth_file_and_selection_changes(env):
    c = compare.Comparer()
    assert c.compare(CASE_ID)["official"] is None            # missing truth is handled and cached
    assert c.compare(CASE_ID)["official"] is None and len(env.calls) == 1
    env.write_truth("google__1.json", 100)
    assert c.compare(CASE_ID)["official_file"] == "google__1.json"
    env.write_truth("google__2.json", 300)                    # newer file becomes the selected truth
    assert c.compare(CASE_ID)["official_file"] == "google__2.json"
    env.write_truth("google__3.json", 5, usable=False)        # newest is unusable: falls back to 2 ...
    assert c.compare(CASE_ID)["official_file"] == "google__2.json"
    env.write_truth("google__2.json", 400)                    # ... so editing 2 must be noticed
    assert c.compare(CASE_ID)["official"]["routes"][0]["duration_s"] == 400
    for p in env.truth_dir.glob("*.json"):
        p.unlink()
    assert c.compare(CASE_ID)["official"] is None             # truth deleted again


def test_editing_the_case_json_is_a_miss(env):
    env.write_truth("google__1.json", 100)
    c = compare.Comparer()
    c.compare(CASE_ID)
    env.write_case("Origin B")
    out = c.compare(CASE_ID)
    assert out["case"]["origin"] == "Origin B" and out["modeled"]["routes"][0]["summary"] == "modeled from Origin B"
    assert [call[0] for call in env.calls] == ["Origin A", "Origin B"]


def test_params_change_reaches_the_model_result(env):
    env.write_truth("google__1.json", 100)
    c = compare.Comparer()
    assert _modeled(c.compare(CASE_ID)) == 18.0               # no params file: defaults
    env.write_params(signal_delay_s=40.0)
    assert _modeled(c.compare(CASE_ID)) == 40.0
    assert _modeled(c.compare(CASE_ID)) == 40.0 and len(env.calls) == 2
    env.write_params(signal_delay_s=7.0)
    assert _modeled(c.compare(CASE_ID)) == 7.0
    env.params_path.unlink()                                  # file removed: back to defaults
    assert _modeled(c.compare(CASE_ID)) == 18.0


def test_forced_rerun_runs_again_and_replaces_the_entry(env):
    env.write_truth("google__1.json", 100)
    c = compare.Comparer()
    first = c.compare(CASE_ID)
    again = c.compare(CASE_ID, rerun=True)
    assert again is not first and len(env.calls) == 2
    assert c.compare(CASE_ID) is again and len(env.calls) == 2  # later plain requests hit the rerun


def test_obsolete_versions_are_evicted_per_case_and_model(env):
    env.write_truth("google__1.json", 100)
    c = compare.Comparer()
    for i in range(5):
        env.write_params(signal_delay_s=float(i))
        c.compare(CASE_ID)
    assert list(c._cache) == [(CASE_ID, "opennav")]
    # another model for the same case keeps its own entry
    compare.MODELS["other"] = lambda case, truth: _route(1.0, "other")
    try:
        c.compare(CASE_ID, "other")
        env.write_params(signal_delay_s=99.0)
        c.compare(CASE_ID)
        assert sorted(c._cache) == [(CASE_ID, "opennav"), (CASE_ID, "other")]
    finally:
        del compare.MODELS["other"]


def test_runs_stay_single_file_and_concurrent_requests_share_one_run(env, monkeypatch):
    env.write_truth("google__1.json", 100)
    active, peak = [0], [0]

    def slow_model(case, truth):
        active[0] += 1
        peak[0] = max(peak[0], active[0])
        env.calls.append(case.origin)
        time.sleep(0.05)
        active[0] -= 1
        return _route(1.0, "slow")

    monkeypatch.setitem(compare.MODELS, "opennav", slow_model)
    c = compare.Comparer()
    out = []
    threads = [threading.Thread(target=lambda: out.append(c.compare(CASE_ID))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 1 and len(env.calls) == 1 and all(o is out[0] for o in out)
    threads = [threading.Thread(target=lambda: c.compare(CASE_ID, rerun=True)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 1 and len(env.calls) == 4               # each explicit rerun ran, one at a time


def test_run_opennav_applies_edited_params_to_the_existing_graph(tmp_path, monkeypatch):
    """No fake model: the real run_opennav on a tiny synthetic graph. Editing params.json changes
    the result on the next call, from the same graph and untouched default engine."""
    from test_engine_isolation import A, C, tiny_graph

    import opennav.data.regions as regions
    import opennav.engine as engine_mod
    from opennav.engine import Engine
    from opennav.engine.profile import Params

    default = Engine(tiny_graph(), Params())
    monkeypatch.setitem(engine_mod._LOADED, "tiny", default)
    monkeypatch.setattr(regions, "region_for", lambda points: "tiny")
    params_path = tmp_path / "params.json"
    monkeypatch.setattr(compare, "PARAMS_PATH", params_path)
    case = cases_mod.Case(
        id="tiny", origin="o", destination="d", departure="2024-01-08T08:00:00", timezone="UTC",
        origin_point=f"{A[0]},{A[1] + 0.0005}", destination_point=f"{C[0] - 0.0005},{C[1]}")

    def duration():
        return compare.run_opennav(case, None).best.duration_s

    base = duration()                                         # no params file: defaults
    params_path.write_text(json.dumps({"signal_delay_s": 400.0}))
    slow = duration()
    assert slow > base + 300                                  # the new value reached the result
    params_path.write_text(json.dumps({"signal_delay_s": 200.0}))
    mid = duration()
    assert base < mid < slow
    params_path.unlink()
    assert duration() == base                                 # defaults again, same shared engine
    assert default.model.p.signal_delay_s == Params().signal_delay_s
    assert default.graph is engine_mod._LOADED["tiny"].graph
    assert all(v.graph is default.graph for v in default._variants.values())
