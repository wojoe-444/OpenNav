"""Departure sweep: synthetic provider only, no engine, network or region data."""
from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from opennav import cli
from opennav.models import Route, RouteResult
from opennav.providers.base import ProviderError
from opennav.sweep import run_sweep, to_text

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 11, 13, 50, tzinfo=ET)  # a Wednesday


class FakeProvider:
    """Drive time and road chosen per departure by `plan(departure) -> (drive_s, road)`."""

    def __init__(self, plan, free_s=600.0):
        self.plan, self.free_s = plan, free_s
        self.resolved, self.engines, self.requests = [], 0, []

    def resolve(self, text):
        self.resolved.append(text)
        return (33.0, -84.0) if text == "A" else (34.0, -85.0)

    def engine(self, points):
        self.engines += 1
        return "engine"

    def route_points(self, eng, request, o, d):
        assert eng == "engine"
        self.requests.append(request)
        drive, road = self.plan(request.departure)
        route = Route(duration_s=drive, static_duration_s=self.free_s, distance_m=10000.0, summary=road)
        return RouteResult(request=request, provider="fake", routes=[route])


def sweep(plan, start="wed 07:00", count=5, interval=15, tz="America/New_York", **kw):
    return run_sweep(FakeProvider(plan, **kw), "A", "B", start, count, interval, tz, now=NOW)


def test_waiting_shortens_drive_but_arrives_later():
    # 07:00 -> 40 min (arr 07:40); 07:15 -> 30 (07:45); 07:30 -> 20 (07:50); 07:45 -> 19 (08:04)
    drives = {(7, 0): 40, (7, 15): 30, (7, 30): 20, (7, 45): 19}
    s = sweep(lambda d: (drives[(d.hour, d.minute)] * 60.0, "I-75"), count=4)
    assert [r.earliest_arrival for r in s.rows] == [True, False, False, False]
    assert [r.shortest_drive for r in s.rows] == [False, False, False, True]
    assert s.rows[0].arrival == datetime(2026, 11, 18, 7, 40, tzinfo=ET)
    assert s.rows[0].delay_s == 40 * 60 - 600
    text = to_text(s)
    assert "EARLIEST ARRIVAL" in text and "SHORTEST DRIVE" in text
    assert "modeled predictions" in text.lower()


def test_ties_are_all_marked():
    s = sweep(lambda d: (1200.0, "I-75"), count=1)
    assert s.rows[0].earliest_arrival and s.rows[0].shortest_drive
    # Same duration at every departure: every row ties on shortest drive, only the first arrives earliest.
    s = sweep(lambda d: (1200.0, "I-75"), count=3)
    assert [r.shortest_drive for r in s.rows] == [True, True, True]
    assert [r.earliest_arrival for r in s.rows] == [True, False, False]
    # Different departures that land on the same arrival instant tie for earliest arrival.
    drives = {0: 1800.0, 15: 900.0}
    s = sweep(lambda d: (drives[d.minute], "I-75"), count=2)
    assert [r.earliest_arrival for r in s.rows] == [True, True]
    assert [r.shortest_drive for r in s.rows] == [False, True]


def test_midnight_rollover():
    s = sweep(lambda d: (1500.0, "I-85"), start="wed 23:50", count=3, interval=10)
    assert [r.departure.strftime("%a %H:%M") for r in s.rows] == ["Wed 23:50", "Thu 00:00", "Thu 00:10"]
    assert s.rows[0].arrival == datetime(2026, 11, 12, 0, 15, tzinfo=ET)
    lines = to_text(s).splitlines()
    assert any("Wed 23:50" in ln and "Thu 00:15" in ln for ln in lines)  # arrival shows its day
    assert any("Thu 00:00" in ln and "Thu 00:25" not in ln and "00:25" in ln for ln in lines)


def test_dst_spacing_is_elapsed_time():
    # 2026-11-01 is fall-back day: 01:30 happens twice, hourly steps stay 3600 s apart.
    s = sweep(lambda d: (60.0, "I-85"), start="2026-11-01T00:30", count=4, interval=60)
    gaps = {(b.departure.timestamp() - a.departure.timestamp()) for a, b in zip(s.rows, s.rows[1:])}
    assert gaps == {3600.0}


def test_earliest_arrival_across_fall_back():
    # Departures 00:30 EDT, 01:30 EDT, 01:30 EST, each driving an hour: arrivals 01:30 EDT,
    # 01:30 EST, 02:30 EST. The first two read the same on the clock but are an hour apart.
    s = sweep(lambda d: (3600.0, "I-85"), start="2026-11-01T00:30", count=3, interval=60)
    assert [r.earliest_arrival for r in s.rows] == [True, False, False]


def test_timezone_and_offset_start():
    s = sweep(lambda d: (600.0, "I-75"), start="2026-11-18T07:00", count=1, tz="America/Los_Angeles")
    assert s.rows[0].departure.tzinfo == ZoneInfo("America/Los_Angeles")
    assert s.rows[0].departure.hour == 7
    s = sweep(lambda d: (600.0, "I-75"), start="2026-11-18T07:00-05:00", count=1, tz="America/Los_Angeles")
    assert s.rows[0].departure.hour == 4  # 07:00 EST shown in Pacific time


def test_route_change_is_flagged():
    roads = {0: "I-75", 15: "I-75", 30: "I-85"}
    s = sweep(lambda d: (900.0, roads[d.minute]), count=3)
    assert [r.route_changed for r in s.rows] == [False, False, True]
    assert to_text(s).count("route changed") == 1


def test_missing_free_flow_is_not_a_delay():
    prov = FakeProvider(lambda d: (900.0, "I-75"))
    prov.free_s = None
    s = run_sweep(prov, "A", "B", "wed 07:00", 1, 15, now=NOW)
    assert s.rows[0].delay_s is None and "n/a" in to_text(s)


def test_resolves_and_loads_engine_once_and_routes_each_departure_independently():
    prov = FakeProvider(lambda d: (900.0, "I-75"))
    run_sweep(prov, "A", "B", "wed 07:00", 4, 15, now=NOW)
    assert prov.resolved == ["A", "B"] and prov.engines == 1
    assert [r.departure.strftime("%H:%M") for r in prov.requests] == ["07:00", "07:15", "07:30", "07:45"]
    assert all(r.alternatives is False for r in prov.requests)


@pytest.mark.parametrize("count", [0, -1, 97, 1000])
def test_invalid_counts(count):
    prov = FakeProvider(lambda d: (900.0, "I-75"))
    with pytest.raises(ValueError, match="count"):
        run_sweep(prov, "A", "B", "wed 07:00", count, 15, now=NOW)
    assert prov.resolved == []  # rejected before any work


def test_count_bounds_accepted():
    assert len(sweep(lambda d: (60.0, "x"), count=1).rows) == 1
    assert len(sweep(lambda d: (60.0, "x"), count=96).rows) == 96


@pytest.mark.parametrize("interval", [0, -5, float("nan"), float("inf")])
def test_invalid_interval(interval):
    with pytest.raises(ValueError, match="interval"):
        sweep(lambda d: (60.0, "x"), interval=interval)


@pytest.mark.parametrize("start", [None, "", "  ", "now", "NOW"])
def test_explicit_start_required(start):
    with pytest.raises(ValueError, match="explicit"):
        sweep(lambda d: (60.0, "x"), start=start)


def test_bad_timezone_and_start():
    with pytest.raises(ValueError, match="timezone"):
        sweep(lambda d: (60.0, "x"), tz="Mars/Olympus")
    with pytest.raises(ValueError):
        sweep(lambda d: (60.0, "x"), start="whenever")


def test_no_route_is_a_provider_error():
    class Empty(FakeProvider):
        def route_points(self, eng, request, o, d):
            return RouteResult(request=request, provider="fake", routes=[])
    with pytest.raises(ProviderError):
        run_sweep(Empty(lambda d: None), "A", "B", "wed 07:00", 1, 15, now=NOW)


# ---------- CLI ----------

def test_cli_json_and_errors(monkeypatch, capsys):
    prov = FakeProvider(lambda d: (900.0, "I-75"))
    monkeypatch.setattr("opennav.providers.OpenNavProvider", lambda *a, **k: prov)
    assert cli.main(["sweep", "A", "B", "--start", "2026-11-18T07:00", "--count", "2",
                     "--interval-min", "30", "--format", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["departure"][11:16] for r in out["rows"]] == ["07:00", "07:30"]
    assert "modeled" in out["note"].lower()

    assert cli.main(["sweep", "A", "B", "--start", "now"]) == 2
    assert cli.main(["sweep", "A", "B", "--start", "wed 07:00", "--count", "97"]) == 2
    assert "error:" in capsys.readouterr().err
    with pytest.raises(SystemExit):  # --start is required
        cli.main(["sweep", "A", "B"])
