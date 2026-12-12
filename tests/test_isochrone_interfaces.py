import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

import pytest

from opennav import cli, isochrone_cli
from opennav.providers.base import ProviderError
from opennav.viewer import server

DEPARTURE = "2026-11-18T08:00:00-05:00"
FC = {"type": "FeatureCollection", "features": [], "warnings": ["approximate"], "point_bands": []}


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake(origins, thresholds, departure, **kwargs):
        seen.append((origins, thresholds, departure, kwargs))
        return FC

    monkeypatch.setattr(isochrone_cli, "_isochrones", fake)
    return seen


def run_cli(argv, capsys):
    code = cli.main(["isochrone", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_passes_arguments_and_prints_geojson(calls, capsys):
    code, out, err = run_cli(["--origin", "33.75,-84.39", "--origin", "33.9,-84.5", "--minutes", "15", "30",
                              "--departure", DEPARTURE, "--mode", "union", "--no-traffic"], capsys)
    assert code == 0
    assert json.loads(out) == FC
    assert "warning: approximate" in err
    origins, thresholds, departure, kwargs = calls[0]
    assert origins == [(33.75, -84.39), (33.9, -84.5)]
    assert thresholds == [15, 30]
    assert departure == datetime(2026, 11, 18, 8, tzinfo=timezone(timedelta(hours=-5)))
    assert kwargs == {"direction": "outbound", "traffic": False, "mode": "union", "profile": "car", "points": None}


def test_cli_reads_points_and_writes_output_without_overwriting(calls, capsys, tmp_path):
    pts = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": [-84.4, 33.8]}}]}
    pts_path = tmp_path / "pts.geojson"
    pts_path.write_text(json.dumps(pts))
    out_path = tmp_path / "out.geojson"
    base = ["--origin", "33.75,-84.39", "--minutes", "20", "--departure", DEPARTURE, "--points", str(pts_path)]
    code, out, _ = run_cli([*base, "--output", str(out_path)], capsys)
    assert code == 0 and out == ""
    assert json.loads(out_path.read_text()) == FC
    assert calls[0][3]["points"] == pts
    code, _, err = run_cli([*base, "--output", str(out_path)], capsys)
    assert code == 2 and "already exists" in err and len(calls) == 1


@pytest.mark.parametrize("argv, message", [
    (["--origin", "abc", "--minutes", "15", "--departure", DEPARTURE], "LAT,LON"),
    (["--origin", "91,0", "--minutes", "15", "--departure", DEPARTURE], "outside"),
    (["--origin", "33,-84", "--minutes", "0", "--departure", DEPARTURE], "above 0"),
    (["--origin", "33,-84", "--minutes", "15", "15", "--departure", DEPARTURE], "distinct"),
    (["--origin", "33,-84", "--minutes", "15", "--departure", "2026-11-18T08:00"], "UTC offset"),
    (["--origin", "33,-84", "--minutes", "15", "--departure", "soon"], "ISO 8601"),
    (["--origin", "33,-84", "--minutes", "15", "--departure", DEPARTURE, "--points", "missing.json"], "--points"),
])
def test_cli_rejects_bad_input_without_computing(calls, capsys, argv, message):
    code, _, err = run_cli(argv, capsys)
    assert code == 2 and message in err and not calls


def test_cli_engine_errors_exit_2(monkeypatch, capsys):
    def boom(*a, **k):
        raise ProviderError("no prebuilt region covers these origins")

    monkeypatch.setattr(isochrone_cli, "_isochrones", boom)
    code, _, err = run_cli(["--origin", "1,1", "--minutes", "5", "--departure", DEPARTURE], capsys)
    assert code == 2 and "no prebuilt region" in err


def valid_body(**over):
    body = {"origins": [[33.75, -84.39]], "thresholds": [15, 30], "departure": DEPARTURE}
    body.update(over)
    return body


@pytest.mark.parametrize("over, message", [
    ({"origins": []}, "non-empty"),
    ({"origins": [[1, 2]] * 11}, "at most 10 origins"),
    ({"origins": [[1, "x"]]}, "number"),
    ({"origins": [[True, 2]]}, "number"),
    ({"origins": [[1e999, 2]]}, "finite"),
    ({"thresholds": [181]}, "at most 180"),
    ({"thresholds": list(range(1, 10))}, "at most 8 thresholds"),
    ({"origins": [[1, 2]] * 6, "thresholds": [1, 2, 3, 4, 5, 6, 7]}, "origins x thresholds"),
    ({"departure": "2026-11-18T08:00"}, "UTC offset"),
    ({"departure": 5}, "departure"),
    ({"mode": "all"}, "mode"),
    ({"direction": "sideways"}, "direction"),
    ({"profile": "bike"}, "profile"),
    ({"traffic": "yes"}, "traffic"),
    ({"points": {"type": "FeatureCollection", "features": [{"geometry": {"type": "LineString"}}]}}, "Point"),
    ({"points": {"type": "FeatureCollection", "features": [
        {"geometry": {"type": "Point", "coordinates": [-84, 99]}}]}}, "outside"),
    ({"surprise": 1}, "unknown field"),
])
def test_parse_request_rejects(over, message):
    with pytest.raises(isochrone_cli.IsochroneRequestError, match=message):
        isochrone_cli.parse_request(valid_body(**over))


def test_parse_request_defaults():
    req = isochrone_cli.parse_request(valid_body())
    assert (req.direction, req.traffic, req.mode, req.profile, req.points) == ("outbound", True, "individual", "car", None)


@pytest.fixture
def api_server(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html>")
    api = server.Api()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(api, static))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", api
    httpd.shutdown()
    httpd.server_close()


def post(url, data, headers=None):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    req = urllib.request.Request(url + "/api/isochrones", data=raw, method="POST",
                                 headers=headers if headers is not None else {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_post_returns_the_feature_collection(api_server, calls):
    url, _ = api_server
    status, body = post(url, valid_body(direction="outbound", mode="intersection", traffic=False, profile="car"))
    assert status == 200 and body == FC
    assert calls[0][3]["mode"] == "intersection" and calls[0][3]["traffic"] is False


@pytest.mark.parametrize("data, status, message", [
    (valid_body(mode="bad"), 400, "mode"),
    (b"{not json", 400, "valid"),
    (b"\xff\xfe", 400, "valid"),
    (b"[" * 200000, 400, "valid"),
    (b"[]", 400, "JSON object"),
], ids=["bad-mode", "malformed", "not-utf8", "deeply-nested", "not-an-object"])
def test_post_rejects_bad_requests(api_server, calls, data, status, message):
    url, _ = api_server
    got, body = post(url, data)
    assert got == status and message in body["error"] and not calls


def test_post_bounds_the_body(api_server, calls):
    url, _ = api_server
    # The server rejects the declared size before reading. Sending the body
    # can race its connection close and hide the 413 behind a broken pipe.
    got, body = post(url, b"", headers={
        "Content-Type": "application/json",
        "Content-Length": str(server.MAX_BODY_BYTES + 1),
    })
    assert got == 413 and "larger" in body["error"] and not calls


def test_post_only(api_server, calls):
    url, _ = api_server
    req = urllib.request.Request(url + "/api/isochrones", method="GET")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 404


def test_post_engine_errors_are_safe(api_server, monkeypatch):
    url, _ = api_server

    def user_error(*a, **k):
        raise ProviderError("no prebuilt region covers these origins")

    monkeypatch.setattr(isochrone_cli, "_isochrones", user_error)
    status, body = post(url, valid_body())
    assert status == 422 and "no prebuilt region" in body["error"]

    def crash(*a, **k):
        raise RuntimeError("C:\\secret\\path exploded")

    monkeypatch.setattr(isochrone_cli, "_isochrones", crash)
    status, body = post(url, valid_body())
    assert status == 500 and "secret" not in body["error"] and "RuntimeError" not in body["error"]


def test_post_serializes_engine_access(api_server, monkeypatch):
    url, _ = api_server
    active, peak, lock = [0], [0], threading.Lock()

    def slow(*a, **k):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return FC

    monkeypatch.setattr(isochrone_cli, "_isochrones", slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(post(url, valid_body())[0])) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [200] * 4 and peak[0] == 1


def test_post_reports_busy_engine(api_server, calls, monkeypatch):
    url, api = api_server
    monkeypatch.setattr(server, "ISOCHRONE_WAIT_S", 0.05)
    with api.comparer._lock:
        status, body = post(url, valid_body())
    assert status == 503 and "busy" in body["error"] and not calls
