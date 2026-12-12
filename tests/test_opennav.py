import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from opennav import cases, polyline, render
from opennav.models import RouteRequest
from opennav.providers import GoogleRoutesProvider, OSRMProvider, ProviderError
from opennav.timeparse import parse_departure

ET = ZoneInfo("America/New_York")


# ---------- polyline ----------

def test_polyline_known_vector():
    # Example from Google's polyline algorithm documentation.
    pts = [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
    assert polyline.encode(pts) == "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
    assert polyline.decode("_p~iF~ps|U_ulLnnqC_mqNvxq`@") == pts


def test_polyline6_roundtrip():
    pts = [(33.879123, -84.512345), (33.640111, -84.443333)]
    assert polyline.decode(polyline.encode(pts, 6), 6) == pts


# ---------- departure parsing ----------

NOW = datetime(2026, 11, 11, 13, 50, tzinfo=ET)  # a Wednesday


def test_parse_now():
    assert parse_departure("now") is None


def test_parse_weekday_next_occurrence():
    assert parse_departure("wed 08:00", now=NOW) == datetime(2026, 11, 18, 8, 0, tzinfo=ET)
    assert parse_departure("wednesday 5pm", now=NOW) == datetime(2026, 11, 11, 17, 0, tzinfo=ET)
    assert parse_departure("fri 7:30am", now=NOW) == datetime(2026, 11, 13, 7, 30, tzinfo=ET)


def test_parse_iso_and_clock():
    assert parse_departure("2026-12-01T08:15", now=NOW) == datetime(2026, 12, 1, 8, 15, tzinfo=ET)
    assert parse_departure("9am", now=NOW) == datetime(2026, 11, 12, 9, 0, tzinfo=ET)


def test_parse_bad():
    with pytest.raises(ValueError):
        parse_departure("someday", now=NOW)


# ---------- Google provider (offline, synthetic payload in the real response shape) ----------

def _line(a, b, n=10):
    return [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1)]


def _route(points_per_step, instructions, duration, static, description, intervals, warnings=(), labels=("DEFAULT_ROUTE",)):
    steps, full = [], []
    for pts, text in zip(points_per_step, instructions):
        full += pts if not full else pts[1:]
        steps.append(
            {
                "distanceMeters": round(polyline.length_m(pts)),
                "staticDuration": f"{round(polyline.length_m(pts) / 25)}s",
                "polyline": {"encodedPolyline": polyline.encode(pts)},
                "navigationInstruction": {"maneuver": "STRAIGHT", "instructions": text},
            }
        )
    return {
        "distanceMeters": round(polyline.length_m(full)),
        "duration": f"{duration}s",
        "staticDuration": f"{static}s",
        "description": description,
        "warnings": list(warnings),
        "routeLabels": list(labels),
        "polyline": {"encodedPolyline": polyline.encode(full)},
        "travelAdvisory": {"speedReadingIntervals": intervals},
        "legs": [
            {
                "startLocation": {"latLng": {"latitude": full[0][0], "longitude": full[0][1]}},
                "endLocation": {"latLng": {"latitude": full[-1][0], "longitude": full[-1][1]}},
                "steps": steps,
            }
        ],
    }


HOME, I75, AIRPORT_EXIT, AIRPORT = (33.880, -84.500), (33.870, -84.460), (33.660, -84.430), (33.641, -84.444)
I285_W = (33.760, -84.560)


@pytest.fixture
def google_payload():
    best = _route(
        [_line(HOME, I75), _line(I75, AIRPORT_EXIT, 40), _line(AIRPORT_EXIT, AIRPORT)],
        [
            "Turn right onto Lake Park Dr",
            "Merge onto I-75 S\nParts of this road may be closed at certain times or days",
            "Take exit 72 toward Airport Blvd",
        ],
        duration=2400,
        static=1980,
        description="I-75 S and I-85 S",
        intervals=[
            {"endPolylinePointIndex": 15, "speed": "NORMAL"},
            {"startPolylinePointIndex": 15, "endPolylinePointIndex": 25, "speed": "SLOW"},
            {"startPolylinePointIndex": 25, "endPolylinePointIndex": 60, "speed": "NORMAL"},
        ],
        warnings=["This route has restricted usage or private roads."],
    )
    alt = _route(
        [_line(HOME, I285_W), _line(I285_W, AIRPORT, 40)],
        ["Head west on Cobb Pkwy", "Merge onto I-285 S"],
        duration=2760,
        static=2100,
        description="I-285 S",
        intervals=[
            {"endPolylinePointIndex": 15, "speed": "NORMAL"},
            {"startPolylinePointIndex": 15, "endPolylinePointIndex": 35, "speed": "TRAFFIC_JAM"},
            {"startPolylinePointIndex": 35, "endPolylinePointIndex": 50, "speed": "NORMAL"},
        ],
        labels=("DEFAULT_ROUTE_ALTERNATE",),
    )
    return {"provider": "google", "fetched_at": "2026-11-11T18:55:00+00:00", "departure": "2026-11-18T08:00:00-05:00",
            "response": {"routes": [best, alt]}}


REQ = RouteRequest("46 Rumson Ct, Smyrna, GA 30080", "6000 S Terminal Pkwy, Atlanta, GA 30337",
                   datetime(2026, 11, 18, 8, 0, tzinfo=ET))


def test_google_request_body():
    body = GoogleRoutesProvider(api_key="x").build_body(REQ)
    assert body["departureTime"] == "2026-11-18T13:00:00Z"
    assert body["routingPreference"] == "TRAFFIC_AWARE_OPTIMAL"
    assert body["computeAlternativeRoutes"] is True
    assert body["origin"] == {"address": REQ.origin}
    assert GoogleRoutesProvider(api_key="x").build_body(RouteRequest("33.1,-84.2", "x"))["origin"] == {
        "location": {"latLng": {"latitude": 33.1, "longitude": -84.2}}
    }


def test_google_parse(google_payload):
    res = GoogleRoutesProvider(api_key="x").parse(REQ, google_payload)
    best = res.best
    assert best.duration_s == 2400 and best.static_duration_s == 1980
    assert best.traffic_delay_s == 420
    assert best.summary == "I-75 S and I-85 S"
    assert best.warnings == ["This route has restricted usage or private roads."]
    assert len(best.steps) == 3
    assert [s.road for s in best.steps] == ["Lake Park Dr", "I-75 S", "Airport Blvd"]
    assert best.steps[1].instruction == "Merge onto I-75 S"
    assert best.steps[1].notes == ["Parts of this road may be closed at certain times or days"]
    # Delay goes to the congested step; step times add up to the route's traffic time.
    assert sum(s.duration_s for s in best.steps) == pytest.approx(2400)
    assert best.steps[0].duration_s < best.steps[1].duration_s - 420
    assert best.congestion and best.congestion[0].road == "I-75 S" and best.congestion[0].level == "SLOW"
    assert "Traffic adds about 7 min" in best.traffic_note
    assert len(res.alternates) == 1
    assert res.alternates[0].congestion[0].level == "TRAFFIC_JAM"
    assert "avoids slowdown on I-285 S" in res.comparison_note
    assert "6 min slower" in res.comparison_note
    assert len(best.geometry) == 61


def test_google_requires_key(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    with pytest.raises(ProviderError):
        GoogleRoutesProvider().fetch_raw(REQ)


def test_renderers(google_payload):
    res = GoogleRoutesProvider(api_key="x").parse(REQ, google_payload)
    text = render.to_text(res)
    assert "40 min" in text and "via I-75 S and I-85 S" in text
    assert "restricted usage" in text and "Alternate routes:" in text
    gj = render.to_geojson(res)
    assert gj["features"][0]["geometry"]["coordinates"][0] == [HOME[1], HOME[0]]
    d = res.to_dict()
    assert polyline.decode(d["routes"][0]["encoded_polyline"])[0] == HOME
    json.dumps(d)  # serializable
    assert "id=\"route-data\"" in render.to_html(res)


# ---------- OSRM provider (offline) ----------

def test_osrm_parse():
    geo = polyline.encode(_line(HOME, AIRPORT), 6)
    raw = {
        "fetched_at": "2026-11-11T18:55:00+00:00",
        "response": {
            "code": "Ok",
            "routes": [
                {
                    "duration": 1900.0,
                    "distance": 39000.0,
                    "geometry": geo,
                    "legs": [
                        {
                            "summary": "I 75, I 85",
                            "steps": [
                                {"distance": 100, "duration": 20, "name": "Rumson Ct", "geometry": geo,
                                 "maneuver": {"type": "depart", "modifier": "left"}},
                                {"distance": 38900, "duration": 1880, "name": "", "ref": "I 75", "geometry": geo,
                                 "maneuver": {"type": "merge", "modifier": "slight right"}},
                            ],
                        }
                    ],
                }
            ],
            "waypoints": [{"location": [HOME[1], HOME[0]], "name": "Rumson Ct"}, {"location": [AIRPORT[1], AIRPORT[0]]}],
        },
    }
    req = RouteRequest(f"{HOME[0]},{HOME[1]}", f"{AIRPORT[0]},{AIRPORT[1]}")
    res = OSRMProvider().parse(req, raw)
    assert res.best.summary == "I 75 and I 85"
    assert res.best.steps[1].instruction == "Merge slight right onto I 75"
    assert res.best.traffic_delay_s == 0
    assert res.origin_resolved.endswith("(Rumson Ct)")


def test_osrm_rejects_addresses():
    with pytest.raises(ProviderError):
        OSRMProvider().fetch_raw(REQ)


# ---------- cases ----------

def test_pilot_case_loads():
    case = cases.Case.load("smyrna-to-atl")
    assert "Rumson" in case.origin
    req = case.request(now=NOW)
    assert req.departure == datetime(2026, 11, 18, 8, 0, tzinfo=ET)


def test_run_case_uses_stored_payload(tmp_path, monkeypatch, google_payload):
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    tmp_path = tmp_path / "ground_truth"
    case = cases.Case.load("smyrna-to-atl")
    stored = tmp_path / case.id / "google__20261111T185500Z.json"
    stored.parent.mkdir(parents=True)
    stored.write_text(json.dumps(google_payload))

    class NoNetwork(GoogleRoutesProvider):
        def fetch_raw(self, request):
            raise AssertionError("should not call the API when a stored response exists")

    res, path, fetched = cases.run_case(case, NoNetwork(api_key="x"))
    assert path == stored and not fetched
    assert res.request.departure == datetime(2026, 11, 18, 8, 0, tzinfo=ET)
    rows = {name: ok for name, _, _, ok in cases.compare_to_observed(res, case.observed)}
    assert rows["duration_min"] and rows["summary"] and rows["warning"] and rows["alternates"]


def test_data_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    assert cases.truth_dir() == tmp_path / "ground_truth"
    monkeypatch.delenv("OPENNAV_DATA_DIR")
    assert cases.ROOT not in cases.data_dir().parents  # never inside the repo by default


# ---------- replaying stored "now" trips (issue #8) ----------

UTC = ZoneInfo("UTC")


def _store(tmp_path, monkeypatch, payload, stamp="20261111T185500Z", case_id="smyrna-to-atl"):
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    path = cases.truth_dir() / case_id / f"google__{stamp}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def _now_payload(google_payload, fetched_at, **extra):
    """A trip requested for "now": no departure; only the provider fetch timestamp."""
    p = {k: v for k, v in google_payload.items() if k != "departure"}
    p["departure"] = None
    p["fetched_at"] = fetched_at
    p.update(extra)
    return p


@pytest.mark.parametrize("fetched_at, expected", [
    # UTC date differs from the local date: 02:30Z on Nov 12 is 21:30 EST on Nov 11.
    ("2026-11-12T02:30:00.123456+00:00", datetime(2026, 11, 11, 21, 30, 0, 123456, tzinfo=ET)),
    # Winter offset (EST, UTC-5) and summer offset (EDT, UTC-4), same UTC hour.
    ("2026-01-15T13:00:00+00:00", datetime(2026, 1, 15, 8, 0, tzinfo=ET)),
    ("2026-07-15T12:00:00+00:00", datetime(2026, 7, 15, 8, 0, tzinfo=ET)),
    # Spring-forward day: 06:59Z is 01:59 EST, 07:00Z is 03:00 EDT.
    ("2026-03-08T06:59:00+00:00", datetime(2026, 3, 8, 1, 59, tzinfo=ET)),
    ("2026-03-08T07:00:00+00:00", datetime(2026, 3, 8, 3, 0, tzinfo=ET)),
])
def test_now_trip_replays_at_fetch_time_in_case_timezone(tmp_path, monkeypatch, google_payload, fetched_at, expected):
    _store(tmp_path, monkeypatch, _now_payload(google_payload, fetched_at))
    case = cases.Case.load("smyrna-to-atl")
    dep = cases.latest_truth(case, GoogleRoutesProvider())[0].request.departure
    assert dep == expected                      # same instant
    assert dep.utcoffset() == expected.utcoffset()  # and rendered in the case timezone, not UTC
    assert dep.hour == expected.hour and dep.day == expected.day


def test_now_trip_uses_case_timezone_not_new_york(tmp_path, monkeypatch, google_payload):
    _store(tmp_path, monkeypatch, _now_payload(google_payload, "2026-11-12T02:30:00+00:00"))
    case = cases.Case.load("smyrna-to-atl")
    case.timezone = "America/Los_Angeles"
    dep = cases.latest_truth(case, GoogleRoutesProvider())[0].request.departure
    assert (dep.day, dep.hour, dep.minute) == (11, 18, 30)


def test_explicit_departure_beats_fetched_at(tmp_path, monkeypatch, google_payload):
    # fetched long after the (future) explicit departure was chosen; the explicit time wins.
    p = dict(google_payload, fetched_at="2026-11-12T02:30:00+00:00", departure="2026-11-18T08:00:00-05:00")
    _store(tmp_path, monkeypatch, p)
    dep = cases.latest_truth(cases.Case.load("smyrna-to-atl"), GoogleRoutesProvider())[0].request.departure
    assert dep == datetime(2026, 11, 18, 8, 0, tzinfo=ET) and dep.tzinfo is not None
    assert dep.utcoffset() == datetime(2026, 11, 18, 8, 0, tzinfo=ET).utcoffset()


def test_legacy_record_without_departure_key_uses_request_body(tmp_path, monkeypatch, google_payload):
    p = {k: v for k, v in google_payload.items() if k != "departure"}
    p["request_body"] = {"departureTime": "2026-11-18T13:00:00Z"}
    _store(tmp_path, monkeypatch, p)
    dep = cases.latest_truth(cases.Case.load("smyrna-to-atl"), GoogleRoutesProvider())[0].request.departure
    assert dep == datetime(2026, 11, 18, 8, 0, tzinfo=ET)


def test_now_trip_replay_ignores_the_clock(tmp_path, monkeypatch, google_payload):
    """Identical replays under different clocks: neither the system clock nor `now` matters."""
    import datetime as dtmod
    _store(tmp_path, monkeypatch, _now_payload(google_payload, "2026-11-12T02:30:00+00:00"))
    case = cases.Case.load("smyrna-to-atl")
    first = cases.latest_truth(case, GoogleRoutesProvider())[0].request.departure

    class FrozenLater(dtmod.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2030, 6, 1, 12, 0, tzinfo=tz or dtmod.timezone.utc)

    monkeypatch.setattr(cases, "datetime", FrozenLater)
    second = cases.latest_truth(case, GoogleRoutesProvider())[0].request.departure
    res, _, fetched = cases.run_case(case, GoogleRoutesProvider(api_key="x"))
    assert not fetched
    assert first == second == res.request.departure
    assert first.isoformat() == second.isoformat() == res.request.departure.isoformat()


@pytest.mark.parametrize("mutate", [
    lambda p: (p.pop("departure"), p.pop("fetched_at")),                     # neither
    lambda p: p.update(departure=None, fetched_at=None),
    lambda p: p.update(departure=None, fetched_at="not a timestamp"),
    lambda p: p.update(departure=None, fetched_at="2026-11-12T02:30:00"),    # no offset: ambiguous
    lambda p: p.update(departure="garbage", fetched_at="2026-11-12T02:30:00+00:00"),  # no silent fallback
    lambda p: p.update(departure=None, fetched_at=12345),
])
def test_unusable_record_is_a_clear_error_and_left_untouched(tmp_path, monkeypatch, google_payload, mutate):
    p = dict(google_payload)
    mutate(p)
    path = _store(tmp_path, monkeypatch, p)
    before = path.read_bytes()
    case = cases.Case.load("smyrna-to-atl")
    with pytest.raises(cases.UnusableTruthError) as e:
        cases.latest_truth(case, GoogleRoutesProvider())
    assert path.name in str(e.value) and "--refresh" in str(e.value)
    with pytest.raises(ValueError):  # run_case without refresh fails the same way; the CLI reports ValueErrors
        cases.run_case(case, GoogleRoutesProvider(api_key="x"))
    assert path.read_bytes() == before


def test_unusable_newest_record_falls_back_to_next_newest_usable(tmp_path, monkeypatch, google_payload):
    old = _store(tmp_path, monkeypatch, _now_payload(google_payload, "2026-11-11T18:55:00+00:00"), stamp="20261111T185500Z")
    bad = {k: v for k, v in google_payload.items() if k not in ("departure", "fetched_at")}
    _store(tmp_path, monkeypatch, bad, stamp="20261201T000000Z")
    found = cases.latest_truth(cases.Case.load("smyrna-to-atl"), GoogleRoutesProvider())
    assert found[2] == old
    assert found[0].request.departure == datetime(2026, 11, 11, 13, 55, tzinfo=ET)


def test_no_stored_payload_is_still_none(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    assert cases.latest_truth(cases.Case.load("smyrna-to-atl"), GoogleRoutesProvider()) is None


def test_bench_scores_at_the_replayed_fetch_time(tmp_path, monkeypatch, google_payload):
    """bench.run_case must route and score at the same timestamp the stored trip is replayed at."""
    from opennav import bench

    seen = {}

    class FakeEngineProvider:
        def resolve(self, text):
            return (33.9, -84.5)

        def engine(self, pts):
            return object()

        def route_points(self, eng, req, o, d):
            seen["departure"] = req.departure
            return GoogleRoutesProvider().parse(req, google_payload)

    _store(tmp_path, monkeypatch, _now_payload(google_payload, "2026-11-12T02:30:00+00:00"))
    monkeypatch.setattr(bench, "score", lambda ours, truth: "scored")
    case = cases.Case.load("smyrna-to-atl")
    ours, truth, s = bench.run_case(case, FakeEngineProvider(), own_geocoder=True)
    assert s == "scored"
    assert seen["departure"] == truth.request.departure == datetime(2026, 11, 11, 21, 30, tzinfo=ET)


def test_calibrate_matches_use_the_replayed_fetch_time(tmp_path, monkeypatch, google_payload):
    """calibrate.collect labels each matched route with latest_truth's departure (not None / not the clock)."""
    from opennav import calibrate

    _store(tmp_path, monkeypatch, _now_payload(google_payload, "2026-11-12T02:30:00+00:00"))
    monkeypatch.setattr(calibrate, "list_cases", lambda: ["smyrna-to-atl"])

    class StopHere(Exception):
        pass

    def stop(router, geom):
        raise StopHere

    monkeypatch.setattr(calibrate, "match_polyline", stop)

    class Router:
        def _weights(self, *a):
            pass

    class Eng:
        graph, router = object(), Router()

    seen = {}
    real = calibrate.latest_truth

    def spy(case, prov):
        found = real(case, prov)
        seen["departure"] = found[0].request.departure
        return found

    monkeypatch.setattr(calibrate, "latest_truth", spy)
    with pytest.raises(StopHere):  # stop once truth is loaded; matching needs a real graph
        calibrate.collect(Eng(), log=lambda *_: None)
    assert seen["departure"] == datetime(2026, 11, 11, 21, 30, tzinfo=ET)
