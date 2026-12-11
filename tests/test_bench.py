"""Benchmark report: ETA error summary and recorded inputs. Synthetic data only, no network."""
import json

import pytest

from opennav import bench
from opennav.cases import Case
from opennav.models import Route, RouteRequest, RouteResult
from opennav.scoring import Score

OFFICIAL_S = {"plus": 1800.0, "minus": 1800.0}
MODELED_S = {"plus": 1920.4, "minus": 1740.0}  # +120.4 s and -60 s (unrounded)


DETAILS = {"duration_min": [30, 30], "static_min": [25, 25], "distance_mi": [6, 6],
           "summary": ["I-75 S", "I-75 S"], "steps": [3, 3], "routes": [1, 1]}


def _result(duration_s: float, provider: str) -> RouteResult:
    route = Route(duration_s=duration_s, distance_m=10000.0, summary="I-75 S")
    return RouteResult(request=RouteRequest(origin="a", destination="b"), provider=provider, routes=[route])


@pytest.fixture
def stubbed(tmp_path, monkeypatch):
    """Two scored cases, one case with no stored response, reports in a temp data dir."""
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path))
    truth = tmp_path / "ground_truth"
    for cid in ("plus", "minus"):
        (truth / cid).mkdir(parents=True)
        (truth / cid / "google__20261111T185500Z.json").write_text("{}")
        (truth / cid / "google__20261001T000000Z.json").write_text("{}")  # older: not the newest

    monkeypatch.setattr(bench.Case, "load", classmethod(lambda cls, cid: Case(id=cid, origin="a", destination="b")))

    def fake_run_case(case, provider=None, own_geocoder=False):
        if case.id == "missing":
            return None
        return (_result(MODELED_S[case.id], "opennav"), _result(OFFICIAL_S[case.id], "google"),
                Score(total=80.0, metrics={}, details=DETAILS))

    monkeypatch.setattr(bench, "run_case", fake_run_case)
    return tmp_path


def _reports(data_dir):
    return sorted((data_dir / "reports").glob("score__*.json"))


def test_eta_error_and_inputs_recorded(stubbed):
    lines = []
    res = bench.run_all(["plus", "minus", "missing"], out=lines.append)
    assert [c for c, _ in res] == ["plus", "minus"]

    (rep,) = _reports(stubbed)
    data = json.loads(rep.read_text())
    eta = data["eta"]
    assert eta["count"] == 2
    assert eta["mae_min"] == pytest.approx((120.4 + 60) / 2 / 60)  # unrounded durations
    assert eta["bias_min"] == pytest.approx((120.4 - 60) / 2 / 60)
    assert eta["per_case_error_s"] == {"plus": 120.4, "minus": -60.0}

    text = "\n".join(lines)
    assert "ETA error over 2 case(s)" in text and "bias +0.50 min" in text and "mean absolute 1.50 min" in text

    # existing readers keep working
    assert data["mean"] == 80.0 and set(data["cases"]) == {"plus", "minus"}

    inputs = data["inputs"]
    assert inputs["selected_ids"] == ["plus", "minus", "missing"]
    assert inputs["skipped_ids"] == ["missing"]
    assert inputs["traffic"] == "model" and inputs["geocoder"] == "google_resolved_points"
    assert inputs["responses"] == {"plus": "google__20261111T185500Z.json",
                                   "minus": "google__20261111T185500Z.json"}
    blob = rep.read_text()
    assert str(stubbed) not in blob and "\\\\" not in blob  # no absolute paths


def test_modes_recorded(stubbed):
    class Prov:
        traffic_model = False

    bench.run_all(["plus"], own_geocoder=True, provider=Prov(), out=lambda _: None)
    inputs = json.loads(_reports(stubbed)[0].read_text())["inputs"]
    assert inputs["traffic"] == "off" and inputs["geocoder"] == "own"


def test_exact_minute_values(stubbed, monkeypatch):
    monkeypatch.setitem(MODELED_S, "plus", 1920.0)
    bench.run_all(["plus", "minus", "missing"], out=lambda _: None)
    eta = json.loads(_reports(stubbed)[0].read_text())["eta"]
    assert eta["mae_min"] == 1.5 and eta["bias_min"] == 0.5


def test_all_skipped(stubbed):
    lines = []
    assert bench.run_all(["missing"], out=lines.append) == []
    assert "skipped" in lines[0]
    assert _reports(stubbed) == []  # nothing to report, nothing written


def test_same_second_reports_not_overwritten(stubbed, monkeypatch):
    class Frozen:
        @staticmethod
        def now(tz=None):
            from datetime import datetime
            return datetime(2026, 12, 1, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(bench, "datetime", Frozen)
    for _ in range(3):
        bench.run_all(["plus"], out=lambda _: None)
    names = [p.name for p in _reports(stubbed)]
    assert names == ["score__20261201T120000Z-2.json", "score__20261201T120000Z-3.json",
                     "score__20261201T120000Z.json"]
