"""`opennav sweep`: a fake provider and synthetic data only. No engine, region data or network."""
import json
import math
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import opennav.providers
from opennav.cli import main
from opennav.models import Route
from opennav.sweep import departures, format_sweep, run_sweep

ET = ZoneInfo("America/New_York")


class FakeProvider:
    """Plays back (duration_s, free_flow_s, road) per departure, keyed by local "HH:MM"."""

    def __init__(self, table, default=(1800, 1500, "I-75")):
        self.table, self.default = table, default
        self.resolved, self.engines, self.requests = [], 0, []

    def resolve(self, text):
        self.resolved.append(text)
        return (33.0, -84.0) if text == "A" else (34.0, -84.5)

    def engine(self, points):
        self.engines += 1
        return "ENGINE"

    def route_points(self, eng, request, o, d):
        assert eng == "ENGINE"
        self.requests.append(request)
        dur, free, road = self.table.get(request.departure.strftime("%H:%M"), self.default)
        slower = Route(duration_s=dur + 600, static_duration_s=free, distance_m=1.0, summary="Other Rd")
        best = Route(duration_s=dur, static_duration_s=free, distance_m=1.0, summary=road)
        return SimpleNamespace(best=best, routes=[best, slower])


def sweep(table, start, count, interval=15, **kw):
    prov = FakeProvider(table, **kw)
    return prov, run_sweep(prov, "A", "B", start, count, interval)


def at(h, m, day=18, month=11, zone=ET):
    return datetime(2026, month, day, h, m, tzinfo=zone)


def test_waiting_gives_shorter_drive_but_later_arrival():
    table = {"07:00": (40 * 60, 25 * 60, "I-75"), "07:15": (32 * 60, 25 * 60, "I-75"),
             "07:30": (20 * 60, 18 * 60, "Roswell Rd"), "07:45": (21 * 60, 18 * 60, "Roswell Rd")}
    _, res = sweep(table, at(7, 0), 4)
    s = res.samples
    assert [x.summary for x in s] == ["I-75", "I-75", "Roswell Rd", "Roswell Rd"]  # preferred road changes
    assert [x.shortest_drive for x in s] == [False, False, True, False]
    assert [x.earliest_arrival for x in s] == [True, False, False, False]  # leaving now arrives 07:40 vs 07:50
    assert s[0].arrival == at(7, 40) and s[2].arrival == at(7, 50)
    assert s[0].delay_s == 15 * 60 and s[2].delay_s == 2 * 60


def test_ties_mark_every_tied_sample():
    # Same drive time everywhere: all shortest, but only the first arrives earliest.
    _, res = sweep({}, at(8, 0), 3)
    assert [x.shortest_drive for x in res.samples] == [True, True, True]
    assert [x.earliest_arrival for x in res.samples] == [True, False, False]
    # Leaving 15 min later with a 15 min shorter drive arrives at the same moment: both earliest.
    _, res = sweep({"08:00": (1800, 1800, "I-75"), "08:15": (900, 900, "I-75")}, at(8, 0), 2)
    assert [x.earliest_arrival for x in res.samples] == [True, True]
    assert [x.shortest_drive for x in res.samples] == [False, True]


def test_midnight_rollover_changes_the_date_and_keeps_spacing():
    _, res = sweep({}, at(23, 50), 3, interval=15)
    deps = [s.departure for s in res.samples]
    assert [(d.day, d.strftime("%H:%M")) for d in deps] == [(18, "23:50"), (19, "00:05"), (19, "00:20")]
    assert res.samples[0].arrival == at(0, 20, day=19)  # a 30 min drive crosses midnight
    assert all(d.tzinfo is ET for d in deps)


def test_dst_spring_forward_is_spaced_in_real_minutes():
    deps = departures(at(1, 30, day=8, month=3), 3, 30)  # 02:00-03:00 does not exist on 2026-03-08
    assert [d.strftime("%H:%M %Z") for d in deps] == ["01:30 EST", "03:00 EDT", "03:30 EDT"]


def test_timezone_is_respected():
    la = ZoneInfo("America/Los_Angeles")
    _, res = sweep({"05:00": (3600, 3600, "I-5")}, at(5, 0, zone=la), 2)
    assert res.samples[0].departure.tzinfo is la
    assert res.samples[0].arrival == at(6, 0, zone=la)


def test_resolves_and_loads_engine_once_and_evaluates_each_departure():
    prov, res = sweep({}, at(7, 0), 6, interval=10)
    assert prov.resolved == ["A", "B"] and prov.engines == 1
    assert [r.departure for r in prov.requests] == [s.departure for s in res.samples]
    assert len({r.departure for r in prov.requests}) == 6
    assert all(r.alternatives for r in prov.requests)


def test_single_sample_is_allowed_and_marked():
    _, res = sweep({}, at(9, 0), 1)
    assert res.samples[0].shortest_drive and res.samples[0].earliest_arrival


def test_missing_free_flow_time_is_not_reported_as_zero_delay():
    class NoStatic(FakeProvider):
        def route_points(self, eng, request, o, d):
            return SimpleNamespace(best=Route(duration_s=600, distance_m=1.0, summary="X"))
    res = run_sweep(NoStatic({}), "A", "B", at(9, 0), 1, 15)
    assert res.samples[0].delay_s is None
    assert res.to_dict()["samples"][0]["delay_s"] is None
    assert "n/a" in format_sweep(res)


@pytest.mark.parametrize("count", [0, -1, 97, 2.5, "5", True, None])
def test_invalid_counts_are_rejected_before_any_work(count):
    prov = FakeProvider({})
    with pytest.raises(ValueError, match="count"):
        run_sweep(prov, "A", "B", at(7, 0), count, 15)
    assert prov.resolved == [] and prov.engines == 0


@pytest.mark.parametrize("count", [1, 96])
def test_count_bounds_are_inclusive(count):
    assert len(sweep({}, at(0, 0), count)[1].samples) == count


@pytest.mark.parametrize("interval", [0, -15, math.nan, math.inf, True])
def test_invalid_spacing_is_rejected(interval):
    prov = FakeProvider({})
    with pytest.raises(ValueError, match="interval"):
        run_sweep(prov, "A", "B", at(7, 0), 3, interval)
    assert prov.resolved == []


def test_explicit_timezone_aware_start_is_required():
    for bad in (None, datetime(2026, 11, 18, 7, 0)):
        with pytest.raises(ValueError, match="start"):
            run_sweep(FakeProvider({}), "A", "B", bad, 3, 15)


def test_text_output_marks_both_winners_and_states_predictions_are_modeled():
    table = {"07:00": (40 * 60, 25 * 60, "I-75"), "07:30": (20 * 60, 18 * 60, "Roswell Rd")}
    text = format_sweep(sweep(table, at(7, 0), 3)[1])
    lines = text.splitlines()
    assert any("Wed 07:00" in ln and "earliest arrival" in ln and "shortest" not in ln for ln in lines)
    assert any("Wed 07:30" in ln and "shortest drive" in ln and "earliest" not in ln for ln in lines)
    assert "Modeled predictions" in text and "EST" in text


# ---------- CLI ----------

@pytest.fixture
def fake_cli(monkeypatch):
    made = []

    def factory(*a, **kw):
        made.append(FakeProvider({"07:30": (20 * 60, 18 * 60, "Roswell Rd")}))
        return made[-1]
    monkeypatch.setattr(opennav.providers, "OpenNavProvider", factory)
    return made


def test_cli_text_and_json(fake_cli, capsys):
    assert main(["sweep", "A", "B", "--start", "2026-11-18T07:00", "--count", "3", "--interval-min", "15"]) == 0
    assert "Modeled predictions" in capsys.readouterr().out
    assert main(["sweep", "A", "B", "--start", "2026-11-18T07:00", "--count", "3", "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["modeled"] is True and len(data["samples"]) == 3
    assert data["samples"][0]["departure"].startswith("2026-11-18T07:00")
    assert len(fake_cli) == 2 and all(p.engines == 1 for p in fake_cli)


def test_cli_tz_option(fake_cli, capsys):
    assert main(["sweep", "A", "B", "--start", "2026-11-18T07:00", "--tz", "America/Chicago", "--count", "1"]) == 0
    assert "CST" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [["--count", "0"], ["--count", "97"], ["--interval-min", "0"],
                                   ["--interval-min", "-5"], ["--start", "now"]])
def test_cli_rejects_bad_arguments_with_exit_2(fake_cli, capsys, extra):
    argv = ["sweep", "A", "B", "--start", "2026-11-18T07:00"] + extra
    # later --start overrides the first
    assert main(argv) == 2
    assert "error:" in capsys.readouterr().err
    assert all(p.resolved == [] for p in fake_cli)


def test_cli_requires_an_explicit_start(fake_cli):
    with pytest.raises(SystemExit) as e:
        main(["sweep", "A", "B"])
    assert e.value.code == 2
