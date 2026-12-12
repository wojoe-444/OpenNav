"""Offline regression tests for the self-contained HTML route map and notebook display."""

import html
import json
import re
import shutil
import subprocess
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from opennav import render
from opennav.models import Route, RouteRequest, RouteResult, Step

ET = ZoneInfo("America/New_York")
HOSTILE = '</script><img src=x onerror="alert(1)"><!-- &   é <script>alert(2)</script>'


def _line(a, b, n=20):
    return [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1)]


def _result(provider="opennav", summary="I-75 S", origin="Smyrna, GA", alternates=True):
    a, mid, b = (33.880123, -84.500456), (33.760001, -84.430002), (33.641987, -84.444321)
    leg1, leg2 = _line(a, mid), _line(mid, b)
    best = Route(
        duration_s=2400, distance_m=30000, static_duration_s=1980, summary=summary,
        labels=["DEFAULT_ROUTE"], warnings=["Restricted usage road"], traffic_note="Traffic adds about 7 min",
        steps=[Step("Head south on " + summary, 15000, 1200, notes=["Toll road"], geometry=leg1),
               Step("Arrive at destination", 15000, 1200, geometry=leg2)],
        geometry=leg1 + leg2[1:],
    )
    routes = [best]
    if alternates:
        routes.append(Route(duration_s=2760, distance_m=32000, summary="I-285 S",
                            geometry=_line(a, (33.70, -84.56)) + _line((33.70, -84.56), b)[1:]))
    return RouteResult(request=RouteRequest(origin, "Airport", datetime(2026, 11, 18, 8, 0, tzinfo=ET)),
                       provider=provider, routes=routes, comparison_note="Fastest of 2 routes")


def _payload(doc: str) -> dict:
    m = re.search(r'<script type="application/json" id="route-data">(.*?)</script>', doc, re.S)
    assert m, "embedded route data missing"
    return json.loads(m.group(1))


def _script(doc: str) -> str:
    return re.findall(r"<script>(.*?)</script>", doc, re.S)[-1]


def test_template_markers_in_user_text_are_literal():
    doc = render.to_html(_result(origin="__TITLE__"), title="__DATA__")
    assert "<title>__DATA__</title>" in doc
    assert _payload(doc)["origin"] == "__TITLE__"


def test_no_remote_resources_and_csp():
    doc = render.to_html(_result())
    # The only URL in the page is the SVG namespace identifier, which is never fetched.
    urls = set(re.findall(r"(?:https?:)?//[\w.-]+\.[a-z]{2,}[^\s\"'<>)]*", doc))
    assert urls == {"http://www.w3.org/2000/svg"}
    assert not re.search(r"\b(src|href)\s*=", doc, re.I)
    assert "@import" not in doc and "url(" not in doc
    assert "fetch(" not in doc and "XMLHttpRequest" not in doc and "WebSocket" not in doc
    assert "default-src 'none'" in doc and "Content-Security-Policy" in doc
    for lib in ("leaflet", "unpkg", "tile.openstreetmap", "googleapis"):
        assert lib not in doc.lower()


def test_page_is_pure_ascii():
    doc = render.to_html(_result(summary="Café Rd → I-75", origin="São Paulo"))
    doc.encode("ascii")  # survives cp1252 Path.write_text on Windows
    assert _payload(doc)["origin"] == "São Paulo"


def test_geometry_alternates_and_order_preserved():
    res = _result()
    data = _payload(render.to_html(res))
    assert [r["rank"] for r in data["routes"]] == [0, 1]
    assert data["routes"][0]["summary"] == "I-75 S" and data["routes"][1]["summary"] == "I-285 S"
    for route, drawn in zip(res.routes, data["routes"]):
        assert len(drawn["coords"]) == len(route.geometry)
        for (lat, lon), (x, y) in zip(route.geometry, drawn["coords"]):
            assert abs(x - lon) <= 5e-7 and abs(y - lat) <= 5e-7
    best = data["routes"][0]
    assert best["duration"] == "40 min" and best["distance"] == "18.6 mi" and best["delay"] == "7 min"
    assert best["warnings"] == ["Restricted usage road"]
    assert [s["text"] for s in best["steps"]] == ["Head south on I-75 S", "Arrive at destination"]
    assert best["steps"][0]["bbox"] == [-84.500456, 33.760001, -84.430002, 33.880123]
    assert data["comparison"] == "Fastest of 2 routes"


def test_untrusted_labels_are_escaped():
    doc = render.to_html(_result(summary=HOSTILE, origin=HOSTILE), title=HOSTILE)
    lowered = doc.lower()
    # Exactly the two script elements we emit, and nothing injected.
    assert lowered.count("<script") == 2 and lowered.count("</script>") == 2
    assert "<img" not in lowered and "<!--" not in doc
    data = _payload(doc)
    assert data["origin"] == HOSTILE and data["routes"][0]["summary"] == HOSTILE  # round-trips exactly
    title = re.search(r"<title>(.*?)</title>", doc, re.S).group(1)
    assert html.unescape(title) == HOSTILE
    # The renderer only writes untrusted text through textContent.
    js = _script(doc)
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "document.write" not in js


@pytest.mark.parametrize("provider,expected", [
    ("opennav", "OpenStreetMap contributors"),
    ("osrm", "OpenStreetMap contributors"),
    ("google", "Google"),
    ("custom", "Route data: custom"),
])
def test_attribution(provider, expected):
    assert expected in _payload(render.to_html(_result(provider=provider)))["attribution"]


def test_attribution_override():
    doc = render.to_html(_result(), attribution="Data © My County GIS")
    assert _payload(doc)["attribution"] == "Data © My County GIS"


def test_zoom_controls_present():
    doc = render.to_html(_result())
    for needed in ('id="zin"', 'id="zout"', 'id="fit"', '"wheel"', "pointerdown", "keydown", "fitAll"):
        assert needed in doc


def test_routes_without_geometry_or_steps():
    res = RouteResult(request=RouteRequest("a", "b"), provider="osrm",
                      routes=[Route(duration_s=59, distance_m=10, summary="")])
    data = _payload(render.to_html(res))
    assert data["depart"] == "Now"
    assert data["routes"][0]["coords"] == [] and data["routes"][0]["steps"] == []
    assert data["routes"][0]["summary"] == "Recommended route"
    assert data["routes"][0]["delay"] is None


def test_notebook_display():
    res = _result()
    m = render.show_map(res, height=480)
    out = m._repr_html_()
    assert out.startswith("<iframe ") and "height:480px" in out
    assert 'sandbox="allow-scripts"' in out
    srcdoc = re.search(r'srcdoc="([^"]*)"', out).group(1)
    assert html.unescape(srcdoc) == render.to_html(res) == m.html
    assert "<script" not in out  # scripts only live inside the escaped srcdoc
    with pytest.raises(ValueError):
        render.RouteMap(res, height=100)


def test_notebook_save(tmp_path):
    p = render.show_map(_result()).save(tmp_path / "route.html")
    assert p.read_text(encoding="ascii") == render.to_html(_result())


def test_large_route_stays_compact():
    pts = _line((33.0, -85.0), (35.0, -83.0), 20000)
    res = RouteResult(request=RouteRequest("a", "b"), provider="opennav",
                      routes=[Route(duration_s=9000, distance_m=300000, summary="Long", geometry=pts)])
    doc = render.to_html(res)
    assert len(_payload(doc)["routes"][0]["coords"]) == len(pts)
    assert len(doc) < 30 * len(pts) + 40_000  # ~25 bytes per point plus a fixed page


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_renderer_script_parses():
    js = _script(render.to_html(_result()))
    proc = subprocess.run(["node", "-e", "new Function(require('fs').readFileSync(0,'utf8'))"],
                          input=js, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
