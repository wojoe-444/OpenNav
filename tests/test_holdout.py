"""Corridor holdout (`opennav evaluate --split`): validation, fit isolation and reporting.

Synthetic cases in a temp dir, a three-node synthetic graph and spies: no network, no region
download, no provider data, nothing written outside tmp_path.
"""
from __future__ import annotations

import json

import numpy as np
import pytest

import opennav.engine as engine_mod
from opennav import bench, calibrate, cases, holdout
from opennav.cli import main
from opennav.engine import Engine
from opennav.engine.profile import PARAMS_PATH, Params
from opennav.holdout import Split, SplitError, evaluate, load_split, validate_split
from opennav.scoring import Score
from test_engine_isolation import WHEN, tiny_graph  # same synthetic graph as the isolation tests

# corridor -> (forward endpoints, reverse endpoints are the swap)
CORRIDORS = {"a": ("33.700,-84.400", "33.710,-84.390"),
             "b": ("33.800,-84.300", "33.810,-84.290"),
             "c": ("33.900,-84.200", "33.910,-84.190")}


@pytest.fixture()
def catalog(tmp_path, monkeypatch):
    """A temp cases dir: 3 corridors x 2 directions x 2 times, plus a stored-truth data dir."""
    folder = tmp_path / "cases"
    folder.mkdir()
    for name, (p, q) in CORRIDORS.items():
        for tag in ("0800", "1730"):
            for cid, o, d in ((f"{name}-fwd-{tag}", p, q), (f"{name}-rev-{tag}", q, p)):
                (folder / f"{cid}.json").write_text(json.dumps({"id": cid, "origin": o, "destination": d}))
    monkeypatch.setattr(cases, "CASES_DIR", folder)
    monkeypatch.setenv("OPENNAV_DATA_DIR", str(tmp_path / "data"))
    return folder


def corridor(name: str) -> list[str]:
    return [f"{name}-{d}-{t}" for d in ("fwd", "rev") for t in ("0800", "1730")]


def write_split(tmp_path, **data) -> str:
    data = {"version": 1, **data}
    path = tmp_path / "split.json"
    path.write_text(json.dumps(data))
    return str(path)


@pytest.fixture()
def tiny(monkeypatch):
    eng = Engine(tiny_graph(), Params())
    monkeypatch.setitem(engine_mod._LOADED, "tiny", eng)
    monkeypatch.setattr(Params, "load", classmethod(lambda cls, *a, **k: Params()))
    return eng


# ---- the committed example


def test_example_split_is_valid_and_groups_every_corridor_on_one_side():
    from pathlib import Path
    path = Path(cases.ROOT) / "splits" / "atlanta-corridor-holdout.json"
    raw = json.loads(path.read_text())
    assert raw["version"] == 1
    split = load_split(path)
    loaded = validate_split(split)  # unknown ids, overlap and reversed-endpoint leakage all raise
    assert set(split.train) | set(split.holdout) <= set(cases.list_cases())
    # the held-out cases are one corridor: both directions and both times
    assert all(holdout.same_corridor(loaded[split.holdout[0]], loaded[h]) for h in split.holdout)
    # and no other catalog case on that corridor was left out of the holdout
    for cid in cases.list_cases():
        if holdout.same_corridor(loaded[split.holdout[0]], cases.Case.load(cid)):
            assert cid in split.holdout
    holdout_dirs = {(loaded[h].origin, loaded[h].destination) for h in split.holdout}
    assert len(holdout_dirs) == 2 and {(d, o) for o, d in holdout_dirs} == holdout_dirs  # both directions
    assert {loaded[h].departure for h in split.holdout} == {"wed 08:00", "wed 17:30"}


# ---- structure of the file


@pytest.mark.parametrize("data,msg", [
    ({"version": 2, "train": ["x"], "holdout": ["y"]}, "unsupported split version"),
    ({"version": True, "train": ["x"], "holdout": ["y"]}, "unsupported split version"),
    ({"train": ["x"], "holdout": ["y"]}, "unsupported split version"),
    ({"version": 1, "train": [], "holdout": ["y"]}, "'train' is empty"),
    ({"version": 1, "train": ["x"], "holdout": []}, "'holdout' is empty"),
    ({"version": 1, "train": ["x"]}, "'holdout' must be a list"),
    ({"version": 1, "train": "x", "holdout": ["y"]}, "'train' must be a list"),
    ({"version": 1, "train": ["x", "x"], "holdout": ["y"]}, "duplicate case ids: x"),
    ({"version": 1, "train": ["x"], "holdout": ["y", 3]}, "not case id strings"),
    ({"version": 1, "train": ["x", ""], "holdout": ["y"]}, "not case id strings"),
])
def test_malformed_split_files_are_rejected(tmp_path, data, msg):
    path = tmp_path / "s.json"
    path.write_text(json.dumps(data))
    with pytest.raises(SplitError, match=msg):
        load_split(path)


def test_unreadable_split_files_are_rejected(tmp_path):
    with pytest.raises(SplitError, match="not found"):
        load_split(tmp_path / "nope.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(SplitError, match="cannot read"):
        load_split(bad)
    bad.write_text("[1, 2]")
    with pytest.raises(SplitError, match="JSON object"):
        load_split(bad)


# ---- checks against the catalog


def test_valid_split_passes(catalog):
    loaded = validate_split(Split(tuple(corridor("a") + corridor("b")), tuple(corridor("c"))))
    assert len(loaded) == 12


def test_overlapping_ids_are_rejected(catalog):
    with pytest.raises(SplitError, match="both train and holdout: b-fwd-0800"):
        validate_split(Split(tuple(corridor("a")) + ("b-fwd-0800",), tuple(corridor("c")) + ("b-fwd-0800",)))


def test_unknown_ids_are_rejected(catalog):
    with pytest.raises(SplitError, match="unknown case ids.*ghost"):
        validate_split(Split(tuple(corridor("a")), ("ghost",)))
    with pytest.raises(SplitError, match="unknown case ids.*ghost"):
        validate_split(Split(("ghost",), tuple(corridor("c"))))


@pytest.mark.parametrize("train,hold", [
    (["a-rev-0800"], ["a-fwd-0800"]),   # same time, reversed endpoints
    (["a-rev-1730"], ["a-fwd-0800"]),   # reversed endpoints at another time
    (["a-fwd-1730"], ["a-fwd-0800"]),   # same direction, another time
])
def test_reversed_endpoint_leakage_is_rejected(catalog, train, hold):
    with pytest.raises(SplitError, match="share a corridor"):
        validate_split(Split(tuple(train), tuple(hold)))


def test_leakage_tolerates_small_coordinate_differences(catalog):
    (catalog / "near.json").write_text(json.dumps(
        {"id": "near", "origin": "33.71005,-84.39005", "destination": "33.70002,-84.40001"}))  # ~7 m off a-rev
    with pytest.raises(SplitError, match="near.*a-fwd-0800|a-fwd-0800.*near"):
        validate_split(Split(("near",), ("a-fwd-0800",)))


def test_text_endpoints_are_compared_by_normalized_string(catalog):
    for cid, o, d in (("t1", "1 Main St,  Atlanta", "2 Oak Ave, Atlanta"), ("t2", "2 oak ave, atlanta", "1 main st, atlanta")):
        (catalog / f"{cid}.json").write_text(json.dumps({"id": cid, "origin": o, "destination": d}))
    with pytest.raises(SplitError, match="share a corridor"):
        validate_split(Split(("t1",), ("t2",)))


# ---- usable truth


def test_no_usable_truth_fails_clearly_before_any_fitting(catalog, monkeypatch):
    fit = []
    monkeypatch.setattr(calibrate, "calibrate", lambda *a, **k: fit.append(a))
    train, hold = tuple(corridor("a") + corridor("b")), tuple(corridor("c"))

    # nothing stored anywhere
    with pytest.raises(SplitError, match="no training case has usable ground truth"):
        evaluate(Split(train, hold), log=lambda *_: None)

    # train has truth, holdout has none
    monkeypatch.setattr(holdout, "latest_truth", lambda case, prov: ("t",) if case.id in train else None)
    with pytest.raises(SplitError, match="no held-out case has usable ground truth"):
        evaluate(Split(train, hold), log=lambda *_: None)

    # holdout truth exists but every record is unusable (legacy record without a time)
    def unusable(case, prov):
        if case.id in train:
            return ("t",)
        raise cases.UnusableTruthError("no departure")

    monkeypatch.setattr(holdout, "latest_truth", unusable)
    with pytest.raises(SplitError, match="no held-out case has usable ground truth"):
        evaluate(Split(train, hold), log=lambda *_: None)
    assert fit == []


def test_invalid_split_is_rejected_before_truth_is_even_looked_up(catalog, monkeypatch):
    monkeypatch.setattr(holdout, "latest_truth", lambda *a: pytest.fail("looked up truth for an invalid split"))
    monkeypatch.setattr(calibrate, "calibrate", lambda *a, **k: pytest.fail("fit ran for an invalid split"))
    with pytest.raises(SplitError, match="share a corridor"):
        evaluate(Split(("a-rev-0800", "b-fwd-0800"), ("a-fwd-0800",)))


# ---- empty selections never widen to all cases


def test_empty_selection_never_falls_back_to_all_cases(catalog, tiny, monkeypatch):
    monkeypatch.setattr(calibrate, "latest_truth", lambda *a: pytest.fail("an empty selection touched a case"))
    assert calibrate.collect(tiny, [], log=lambda *_: None) == []
    monkeypatch.setattr(bench.Case, "load", classmethod(lambda cls, cid: pytest.fail("an empty selection loaded a case")))
    assert bench.run_all([], out=lambda *_: None) == []
    with pytest.raises(ValueError, match="no ground truth to calibrate"):
        calibrate.calibrate([], region="tiny", save=False, log=lambda *_: None)


def test_default_selection_is_still_every_case(catalog, tiny, monkeypatch):
    asked = []
    monkeypatch.setattr(calibrate, "latest_truth", lambda case, prov: asked.append(case.id))
    calibrate.collect(tiny, None, log=lambda *_: None)
    assert asked == cases.list_cases() and len(asked) == 12


# ---- the evaluation itself


def test_evaluate_fits_on_train_only_never_saves_and_scores_the_same_holdout_ids(catalog, tiny, monkeypatch, tmp_path):
    train, hold = corridor("a") + corridor("b"), corridor("c")
    stored = {c for c in train + hold if c != "c-rev-1730"}          # one holdout case has no truth
    monkeypatch.setattr(holdout, "latest_truth", lambda case, prov: ("t",) if case.id in stored else None)

    saved, collected, fitted_seen = [], [], []
    monkeypatch.setattr(Params, "save", lambda self, *a, **k: saved.append(self))
    params_before = PARAMS_PATH.read_bytes() if PARAMS_PATH.exists() else None
    route = calibrate.MatchedRoute("a-fwd-0800", 0, np.array([0, 2]), 0.1, 0.9, np.array([0, 0]),
                                   np.array([100.0]), 200.0, 100.0, WHEN)

    def spy_collect(engine, case_ids=None, log=print):
        collected.append(case_ids)
        return [route]

    def fake_free_flow(engine, routes, ridge=1.0, log=print):
        engine.model.p.signal_delay_s = 55.0
        engine.model.recompute()
        fitted_seen.append(engine)

    monkeypatch.setattr(calibrate, "collect", spy_collect)
    monkeypatch.setattr(calibrate, "fit_free_flow", fake_free_flow)
    monkeypatch.setattr(calibrate, "fit_traffic", lambda engine, routes, log=print: None)

    scored = []  # (case id, params the provider was built with)

    def fake_run_case(case, provider=None, own_geocoder=False):
        scored.append((case.id, provider.params))
        fitted = provider.params is not None
        err = 30.0 if fitted else 120.0                  # fitted is closer to the official ETA
        return (_res(1800.0 + err), _res(1800.0), Score(total=90.0 if fitted else 80.0, metrics={}, details={}))

    monkeypatch.setattr(bench, "run_case", fake_run_case)
    lines = []
    ev = evaluate(Split(tuple(train), tuple(hold)), region="tiny", log=lines.append)

    # no holdout id ever reached the fit, and the fit got exactly the usable training ids
    assert len(collected) == 1 and collected[0] == train
    assert not set(collected[0]) & set(hold)
    assert ev.train_ids == train and ev.skipped_train == []
    # the held-out id without truth was dropped from BOTH sides; the same ids were scored before and after
    usable_hold = [c for c in hold if c != "c-rev-1730"]
    assert ev.holdout_ids == usable_hold and ev.skipped_holdout == ["c-rev-1730"]
    before = [c for c, p in scored if p is None]
    after = [c for c, p in scored if p is not None]
    assert before == after == usable_hold
    assert not set(scored_ids(scored)) & set(train)       # training cases are never scored as holdout
    # each side used its own provider: shipped (no params) vs the fitted private params
    fitted_params = next(p for _, p in scored if p is not None)
    assert fitted_params.signal_delay_s == 55.0 and fitted_params is fitted_seen[0].model.p
    assert fitted_params is not tiny.model.p
    # nothing saved anywhere; the shared engine and params.json are untouched
    assert saved == []
    assert (PARAMS_PATH.read_bytes() if PARAMS_PATH.exists() else None) == params_before
    assert tiny.model.p.signal_delay_s == Params().signal_delay_s and engine_mod._LOADED["tiny"] is tiny
    assert list(tmp_path.glob("**/params.json")) == [] and not (tmp_path / "data" / "reports").exists()

    # counts and deltas
    d = ev.to_dict()
    assert d["counts"] == {"train": 8, "holdout": 3, "skipped_train": 0, "skipped_holdout": 1}
    assert d["delta"]["mean_score"] == pytest.approx(10.0)
    assert ev.before.eta["mae_min"] == pytest.approx(2.0) and ev.after.eta["mae_min"] == pytest.approx(0.5)
    assert d["delta"]["eta_mae_min"] == pytest.approx(-1.5)
    assert d["delta"]["eta_bias_min"] == pytest.approx(-1.5)
    text = holdout.format_evaluation(ev)
    assert "fitted on 8 training case(s), scored 3 held-out case(s)" in text
    assert "+10.0" in text and "-1.50" in text and "nothing was saved" in text
    json.dumps(d)  # serializable


def scored_ids(scored):
    return [c for c, _ in scored]


def _res(duration_s):
    from opennav.models import Route, RouteRequest, RouteResult
    return RouteResult(request=RouteRequest(origin="a", destination="b"), provider="x",
                       routes=[Route(duration_s=duration_s, distance_m=1000.0, summary="s")])


def test_real_calibrate_entry_never_saves_even_when_the_fit_fails(catalog, tiny, monkeypatch):
    monkeypatch.setattr(holdout, "latest_truth", lambda case, prov: ("t",))
    saved = []
    monkeypatch.setattr(Params, "save", lambda self, *a, **k: saved.append(self))
    monkeypatch.setattr(calibrate, "collect", lambda engine, case_ids=None, log=print: [])  # nothing matched
    with pytest.raises(ValueError, match="no ground truth to calibrate"):
        evaluate(Split(tuple(corridor("a") + corridor("b")), tuple(corridor("c"))), region="tiny",
                 log=lambda *_: None)
    assert saved == []


# ---- CLI


def test_cli_evaluate_reports_split_errors_with_exit_2(catalog, tmp_path, capsys):
    path = write_split(tmp_path, train=["a-rev-0800"], holdout=["a-fwd-0800"])
    assert main(["evaluate", "--split", path]) == 2
    assert "share a corridor" in capsys.readouterr().err
    assert main(["evaluate", "--split", str(tmp_path / "missing.json")]) == 2
    assert "not found" in capsys.readouterr().err


def test_cli_evaluate_requires_split_and_passes_region(catalog, tmp_path, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        main(["evaluate"])
    capsys.readouterr()
    seen = {}

    def fake_evaluate(split, region="atlanta", log=print):
        seen.update(split=split, region=region)
        log("progress")
        side = holdout.Side(80.0, {"c": 80.0}, {"c": 60.0})
        return holdout.Evaluation(region, ["a"], ["c"], [], [], side, side)

    monkeypatch.setattr(holdout, "evaluate", fake_evaluate)
    path = write_split(tmp_path, train=["a-fwd-0800"], holdout=["c-fwd-0800"])
    assert main(["evaluate", "--split", path, "--format", "json", "--region", "denver"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["counts"]["holdout"] == 1 and "progress" in err
    assert seen["region"] == "denver" and seen["split"].holdout == ("c-fwd-0800",)
    assert main(["evaluate", "--split", path]) == 0
    assert "holdout evaluation (atlanta)" in capsys.readouterr().out
