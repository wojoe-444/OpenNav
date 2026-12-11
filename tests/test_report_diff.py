"""`opennav score-diff`: synthetic report files only, no engine, no network."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from opennav import report_diff
from opennav.cli import main
from opennav.report_diff import ReportError, diff_files, diff_reports, format_diff, load_report


def write(tmp_path, name, cases, **extra):
    p = tmp_path / name
    p.write_text(json.dumps({"mean": 0, "cases": {cid: c for cid, c in cases.items()}, **extra}))
    return p


def case(total, **metrics):
    return {"total": total, "metrics": metrics, "details": {}, "matches": []}


@pytest.fixture
def pair(tmp_path):
    before = write(tmp_path, "before.json", {
        "a-worse": case(90.0, duration=1.0, distance=0.9),
        "b-better": case(70.0, duration=0.5, distance=0.5),
        "c-tie": case(80.0, duration=0.8),
        "d-tie": case(60.0, duration=0.6),
        "e-flat": case(50.0, duration=0.5),
        "gone": case(10.0, duration=0.1),
    })
    after = write(tmp_path, "after.json", {
        "a-worse": case(75.0, duration=0.7, distance=0.9),
        "b-better": case(85.0, duration=0.9, distance=0.4),
        "c-tie": case(70.0, duration=0.8),
        "d-tie": case(50.0, duration=0.7),
        "e-flat": case(50.0, duration=0.5),
        "new": case(99.0, duration=1.0),
    })
    return before, after


def test_mixed_changes_sorted_worst_first_with_id_tiebreak(pair):
    d = diff_files(*pair)
    assert [c.id for c in d.shared] == ["a-worse", "c-tie", "d-tie", "e-flat", "b-better"]
    assert [c.delta for c in d.shared] == [-15.0, -10.0, -10.0, 0.0, 15.0]  # c-tie before d-tie by id
    assert d.added == ["new"] and d.removed == ["gone"]  # separate from the shared comparison
    assert len(d.shared) == 5
    assert d.mean_before == pytest.approx(70.0) and d.mean_after == pytest.approx(66.0)
    assert d.mean_delta == pytest.approx(-4.0)  # added/removed cases do not move the means


def test_float_noise_does_not_break_ties(tmp_path):
    # 80.3 - 80.1 and 0.5 - 0.3 differ in the last float bits but are the same +0.2 change
    b = write(tmp_path, "b.json", {"y": case(80.1), "x": case(0.3)})
    a = write(tmp_path, "a.json", {"y": case(80.3), "x": case(0.5)})
    assert 80.3 - 80.1 != 0.5 - 0.3
    assert [c.id for c in diff_files(b, a).shared] == ["x", "y"]


def test_metric_changes_and_means(pair):
    d = diff_files(*pair)
    by = {c.id: c for c in d.shared}
    assert by["a-worse"].metrics == {"distance": 0.0, "duration": -0.3}
    assert by["b-better"].metrics["distance"] == -0.1
    # distance exists in only two cases on both sides; absent in the others, so n=2, not diluted by zeros
    m = d.metric_means["distance"]
    assert m["count"] == 2
    assert m["before"] == pytest.approx(0.7) and m["after"] == pytest.approx(0.65) and m["delta"] == pytest.approx(-0.05)
    assert d.metric_means["duration"]["count"] == 5


def test_missing_metric_is_unavailable_not_zero(tmp_path):
    b = write(tmp_path, "b.json", {"x": case(80.0, duration=0.8, warnings=0.0), "y": case(70.0, duration=0.7),
                                   "z": {"total": 60.0}})  # no metrics key at all
    a = write(tmp_path, "a.json", {"x": case(80.0, duration=0.8), "y": case(70.0, duration=0.7, warnings=0.5),
                                   "z": {"total": 60.0, "metrics": {"duration": None}}})
    d = diff_files(b, a)
    by = {c.id: c for c in d.shared}
    assert by["x"].metrics["warnings"] is None  # present before (0.0), absent after
    assert by["y"].metrics["warnings"] is None  # absent before, present after
    assert by["z"].metrics == {}
    assert d.metric_means["warnings"] == {"before": None, "after": None, "delta": None, "count": 0}
    text = format_diff(d)
    assert "warnings  unavailable" in text
    assert "warnings n/a" in text
    assert "warnings +0.000" not in text and "warnings -0.500" not in text


def test_disjoint_ids_is_an_error(tmp_path, capsys):
    b = write(tmp_path, "b.json", {"x": case(1.0)})
    a = write(tmp_path, "a.json", {"y": case(2.0)})
    with pytest.raises(ReportError, match="no common case"):
        diff_files(b, a)
    assert main(["score-diff", str(b), str(a)]) == 2
    assert "no common case" in capsys.readouterr().err


@pytest.mark.parametrize("content, msg", [
    ("not json", "not valid JSON"),
    ("[]", "not a score report"),
    ('{"cases": []}', "not a score report"),
    ('{"cases": {"x": 5}}', "expected an object"),
    ('{"cases": {"x": {"metrics": {}}}}', "missing 'total'"),
    ('{"cases": {"x": {"total": "high"}}}', "finite number"),
    ('{"cases": {"x": {"total": true}}}', "finite number"),
    ('{"cases": {"x": {"total": NaN}}}', "finite number"),
    ('{"cases": {"x": {"total": 1, "metrics": [1]}}}', "'metrics' must be an object"),
    ('{"cases": {"x": {"total": 1, "metrics": {"m": "bad"}}}}', "metric 'm'"),
])
def test_malformed_input_errors_cleanly(tmp_path, capsys, content, msg):
    bad = tmp_path / "bad.json"
    bad.write_text(content)
    good = write(tmp_path, "good.json", {"x": case(1.0)})
    with pytest.raises(ReportError, match=msg):
        load_report(bad)
    for argv in (["score-diff", str(bad), str(good)], ["score-diff", str(good), str(bad)]):
        assert main(argv) == 2
        assert "error:" in capsys.readouterr().err


def test_missing_file_and_directory_are_errors(tmp_path, capsys):
    good = write(tmp_path, "good.json", {"x": case(1.0)})
    assert main(["score-diff", str(tmp_path / "nope.json"), str(good)]) == 2
    assert "no such file" in capsys.readouterr().err
    assert main(["score-diff", str(tmp_path), str(good)]) == 2  # a directory
    assert "error:" in capsys.readouterr().err


def test_old_and_new_report_shapes_both_read(tmp_path):
    old = write(tmp_path, "old.json", {"x": case(80.0, duration=0.5)})
    new = write(tmp_path, "new.json", {"x": case(85.0, duration=0.6)},
                eta={"count": 1, "mae_min": 1.0, "bias_min": 0.5, "per_case_error_s": {"x": 30.0}},
                inputs={"selected_ids": ["x"], "skipped_ids": [], "traffic": "model",
                        "geocoder": "google_resolved_points", "responses": {"x": "google__1.json"}})
    for b, a in ((old, new), (new, old), (new, new), (old, old)):
        assert len(diff_files(b, a).shared) == 1
    assert diff_files(old, new).shared[0].delta == 5.0


def test_cli_text_and_json_output(pair, capsys):
    assert main(["score-diff", str(pair[0]), str(pair[1])]) == 0
    out = capsys.readouterr().out
    assert "shared cases: 5" in out
    assert "mean total: 70.0 -> 66.0 (-4.0)" in out
    assert out.index("a-worse") < out.index("c-tie") < out.index("d-tie") < out.index("b-better")
    assert "added (only in after.json): new" in out
    assert "removed (only in before.json): gone" in out

    assert main(["score-diff", str(pair[0]), str(pair[1]), "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["shared_count"] == 5 and data["added"] == ["new"] and data["removed"] == ["gone"]
    assert data["cases"][0]["id"] == "a-worse" and data["cases"][0]["delta"] == -15.0


def test_diff_does_not_load_the_engine_or_contact_providers(pair):
    code = ("import sys\n"
            "from opennav.cli import main\n"
            f"rc = main(['score-diff', {str(pair[0])!r}, {str(pair[1])!r}])\n"
            "bad = [m for m in ('opennav.engine', 'opennav.bench', 'opennav.calibrate') if m in sys.modules]\n"
            "print('LOADED', bad)\n"
            "sys.exit(rc)\n")
    root = Path(report_diff.__file__).resolve().parent.parent
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=root)
    assert r.returncode == 0, r.stderr
    assert "LOADED []" in r.stdout
