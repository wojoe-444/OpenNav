"""Batch benchmark harness: synthetic data and the synthetic command only; no engine, network or data."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parents[1] / "benchmarks"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, BENCH / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bb = _load("batch_benchmark")


def _write(path: Path, header, rows):
    path.write_text("\n".join([",".join(header)] + [",".join(r) for r in rows]) + "\n", encoding="utf-8")


DEP = "2026-11-18T08:00:00-05:00"
IN = [["a", "33", "-84", "34", "-85", DEP], ["b", "33", "-84", "95", "-85", DEP]]
GOOD = ["150000", "9000"]  # plausible for a ~145 km straight line


def _check(tmp_path, out_rows, in_rows=IN):
    i, o = tmp_path / "in.csv", tmp_path / "out.csv"
    _write(i, bb.INPUT_HEADER, in_rows)
    _write(o, bb.OUTPUT_HEADER, out_rows)
    return bb.validate_output(i, o)


def test_generate_is_deterministic_and_scattered(tmp_path):
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    bb.generate_input(a, 300, seed=7, invalid_fraction=0.1)
    bb.generate_input(b, 300, seed=7, invalid_fraction=0.1)
    assert a.read_bytes() == b.read_bytes()
    lines = a.read_text().splitlines()
    assert lines[0] == ",".join(bb.INPUT_HEADER) and len(lines) == 301
    lons = {float(x.split(",")[2]) for x in lines[1:]}
    assert max(lons) - min(lons) > 40  # spans the country, not one city


def test_valid_output_counts_successes_and_expected_errors(tmp_path):
    v = _check(tmp_path, [["a", *GOOD, ""], ["b", "", "", "invalid_input"]])
    assert v.structurally_ok and v.successes == 1 and v.errors == 1
    assert v.expected_errors == 1 and v.unexpected_errors == 0 and v.distinct_successes == 1


@pytest.mark.parametrize("rows,fragment", [
    ([["b", "1", "1", ""], ["a", "", "", "x"]], "does not match input id"),
    ([["a", "nan", "5", ""], ["b", "", "", "x"]], "non-finite"),
    ([["a", "inf", "5", ""], ["b", "", "", "x"]], "non-finite"),
    ([["a", "-1", "5", ""], ["b", "", "", "x"]], "non-finite"),
    ([["a", "", "", ""], ["b", "", "", "x"]], "non-finite"),
    ([["a", *GOOD, ""], ["b", "0", "0", ""]], "invalid input returned a result"),
    ([["a", *GOOD, ""]], "missing rows"),
    ([["a", *GOOD, ""], ["b", "", "", "x"], ["c", "1", "1", ""]], "extra rows"),
    ([["a", *GOOD, "boom"], ["b", "", "", "x"]], "error row also carries"),
])
def test_validator_catches_defects(tmp_path, rows, fragment):
    v = _check(tmp_path, rows)
    assert not v.structurally_ok
    assert any(fragment in p for p in v.problems), v.problems


@pytest.mark.parametrize("dist,dur,fragment", [
    ("100.5", "9", "shorter than"),           # 145 km trip answered with 100 m
    ("0", "0", "shorter than"),               # the all-zeros stand-in
    ("150000", "0", "in 0 s"),                # distance without time
    ("150000", "100", "exceeds"),             # 1500 m/s
])
def test_implausible_results_are_not_routes(tmp_path, dist, dur, fragment):
    v = _check(tmp_path, [["a", dist, dur, ""], ["b", "", "", "x"]])
    assert v.successes == 0 and v.distinct_successes == 0 and v.implausible == 1
    assert not v.structurally_ok and any(fragment in p for p in v.problems), v.problems


def test_snapping_allowance_does_not_reject_real_routes(tmp_path):
    # ~145 km straight line; a real route a little under it (endpoint snapping) is fine
    v = _check(tmp_path, [["a", "144500", "9000", ""], ["b", "", "", "x"]])
    assert v.successes == 1 and v.structurally_ok


def test_failures_on_valid_input_are_not_routes(tmp_path):
    v = _check(tmp_path, [["a", "", "", "no_route"], ["b", "", "", "x"]])
    assert v.successes == 0 and v.unexpected_errors == 1
    assert v.error_kinds == {"no_route": 1, "x": 1}


@pytest.mark.parametrize("departure", ["2026-11-18T08:00:00", "yesterday", ""])
def test_departure_without_offset_is_invalid_input(tmp_path, departure):
    rows = [["a", "33", "-84", "34", "-85", departure]]
    assert bb._input_is_valid(rows[0]) is False
    assert _check(tmp_path, [["a", "", "", "departure is empty"]], rows).expected_errors == 1
    assert not _check(tmp_path, [["a", *GOOD, ""]], rows).structurally_ok
    assert bb._input_is_valid(["a", "33", "-84", "34", "-85", "2026-11-18T08:00:00Z"])


def test_duplicate_trips_do_not_inflate_distinct_successes(tmp_path):
    dup = [["a", "33", "-84", "34", "-85", DEP]] * 3 + [["b", "33", "-84", "34", "-85", DEP.replace("08", "09")]]
    dup = [[f"r{k}", *r[1:]] for k, r in enumerate(dup)]
    v = _check(tmp_path, [[r[0], *GOOD, ""] for r in dup], dup)
    assert v.successes == 4 and v.distinct_successes == 2


def test_input_bom_and_blank_lines_match_the_real_cli(tmp_path):
    i, o = tmp_path / "in.csv", tmp_path / "out.csv"
    i.write_bytes(("\ufeff" + ",".join(bb.INPUT_HEADER) + f"\n\na,33,-84,34,-85,{DEP}\n\n").encode("utf-8"))
    _write(o, bb.OUTPUT_HEADER, [["a", *GOOD, ""]])
    v = bb.validate_output(i, o)
    assert v.structurally_ok and v.input_rows == 1 and v.successes == 1


def test_wrong_header_rejected(tmp_path):
    i, o = tmp_path / "in.csv", tmp_path / "out.csv"
    _write(i, bb.INPUT_HEADER, IN)
    _write(o, ["id", "distance", "duration_s", "error"], [])
    assert not bb.validate_output(i, o).structurally_ok


def test_validation_streams(tmp_path):
    """Validator holds no per-row state: problems are capped however many rows are bad."""
    i, o = tmp_path / "in.csv", tmp_path / "out.csv"
    n = 5000
    _write(i, bb.INPUT_HEADER, [[f"r{k}", "33", "-84", "34", "-85", DEP] for k in range(n)])
    _write(o, bb.OUTPUT_HEADER, [[f"x{k}", "1", "1", ""] for k in range(n)])
    v = bb.validate_output(i, o)
    assert v.problem_count == n and len(v.problems) == bb.MAX_PROBLEMS


def test_error_kinds_are_capped(tmp_path):
    n = bb.MAX_ERROR_KINDS + 10
    rows = [[f"r{k}", "33", "-84", "34", "-85", DEP] for k in range(n)]
    v = _check(tmp_path, [[r[0], "", "", f"boom{'x' * k}"] for k, r in enumerate(rows)], rows)
    assert len(v.error_kinds) <= bb.MAX_ERROR_KINDS + 1 and "(other)" in v.error_kinds


# ---- evidence scope: where the SUCCESSFUL routes are

def test_scope_classification():
    assert bb.classify_scope(None, 0) == "none"
    assert bb.classify_scope([33.5, 34.05, -84.75, -84.2], 4) == "metro"      # the Atlanta region box
    assert bb.classify_scope([30.0, 38.0, -90.0, -78.0], 30) == "regional"
    assert bb.classify_scope([25.0, 48.0, -123.0, -70.0], 49) == "regional"   # wide but too few cells
    assert bb.classify_scope([25.0, 48.0, -123.0, -70.0], 50) == "national"
    assert bb.classify_scope([25.0, 48.0, -85.0, -75.0], 80) == "regional"    # north-south strip only


def test_atlanta_only_successes_are_metro_scope(tmp_path):
    rows = [[f"r{k}", "33.7", f"-84.{30 + k}", "33.9", "-84.4", DEP] for k in range(5)]
    v = _check(tmp_path, [[r[0], "30000", "2400", ""] for r in rows], rows)
    assert v.successes == 5 and v.scope == "metro" and v.success_cells <= 4


def test_scope_counts_successes_only(tmp_path):
    """Scattered input whose far-away rows all FAILED is metro evidence, however national the input."""
    rows = [["a", "33.7", "-84.5", "33.9", "-84.4", DEP], ["b", "47.6", "-122.3", "25.7", "-80.2", DEP]]
    v = _check(tmp_path, [["a", "30000", "2400", ""], ["b", "", "", "no_route"]], rows)
    assert v.scope == "metro" and v.unexpected_errors == 1


# ---- cgroup enforcement

def _cg(**kw):
    base = {"available": True, "path": "/opennav-bench", "memory_max": "1000000000", "memory_swap_max": "0",
            "cpu_max": "200000 100000", "cpuset_cpus": None, "memory_peak": 800_000_000,
            "memory_swap_current": 0, "cpu_usage_usec": 0, "events": {"oom_kill": 0}}
    return {**base, **kw}


def _enf(before=None, after=None, **kw):
    kw.setdefault("wall_seconds", 100.0)
    kw.setdefault("children_peak_rss", 700_000_000)
    after = _cg(**{"cpu_usage_usec": 150_000_000, **(after or {})})  # 1.5 CPUs over 100 s
    return bb.enforcement_report(before or _cg(), after, **kw)


def test_cpu_limit_parsing():
    assert bb._cpu_limit("200000 100000") == 2.0
    assert bb._cpu_limit("max 100000") is None and bb._cpu_limit(None) is None
    assert bb._cpu_limit("200000 0") is None and bb._cpu_limit("garbage") is None


def test_cpuset_count():
    assert bb._cpuset_count("0-1") == 2 and bb._cpuset_count("0-1,4") == 3
    assert bb._cpuset_count("") is None and bb._cpuset_count("x") is None


def test_enforcement_requires_every_limit_measured():
    assert _enf()["enforced"]
    assert not bb.enforcement_report({"available": False}, {"available": False})["enforced"]
    assert not bb.enforcement_report({"available": False}, _cg())["enforced"]
    for bad in ({"memory_max": "max"}, {"memory_max": "1073741824"}, {"memory_swap_max": "max"},
                {"cpu_max": "max 100000"}, {"cpu_max": "300000 100000"}, {"memory_peak": None},
                {"memory_peak": 1_000_000_001}, {"memory_swap_current": 4096},
                {"cpu_usage_usec": None}, {"events": {"oom_kill": 1}}, {"events": {"oom_group_kill": 1}},
                {"path": "/elsewhere"}):
        assert not _enf(after=bad)["enforced"], bad


def test_tighter_memory_cap_and_cpuset_pin_are_accepted():
    assert _enf(after={"memory_max": "900000000"})["enforced"]
    assert _enf(after={"cpu_max": "max 100000", "cpuset_cpus": "0-1"})["enforced"]
    assert not _enf(after={"cpu_max": "max 100000", "cpuset_cpus": "0-3"})["enforced"]


def test_oom_kills_are_a_delta():
    stale = {"events": {"oom_kill": 3}}
    assert _enf(before=_cg(**stale), after=stale)["enforced"]  # kills from an earlier run in the same cgroup
    assert not _enf(before=_cg(**stale), after={"events": {"oom_kill": 4}})["enforced"]


def test_cpu_limit_must_be_binding_on_the_workload():
    r = _enf(after={"cpu_usage_usec": 400_000_000})  # 4 CPUs of work in 100 s despite cpu.max 2
    assert not r["enforced"] and any("not binding" in n for n in r["notes"])
    assert _enf()["average_cpus"] == pytest.approx(1.5)


def test_workload_outside_the_measured_cgroup_is_caught():
    r = _enf(children_peak_rss=900_000_000, after={"memory_peak": 50_000_000})  # harness cgroup saw almost nothing
    assert not r["enforced"] and any("charged elsewhere" in n for n in r["notes"])
    assert not _enf(children_peak_rss=1_200_000_000, after={"memory_peak": 1_300_000_000})["enforced"]
    assert _enf(children_peak_rss=None)["enforced"]  # platform without RUSAGE_CHILDREN: other checks still apply


def test_cgroup_snapshot_reads_the_files(tmp_path):
    for name, text in {"memory.max": "1000000000", "memory.swap.max": "0", "cpu.max": "200000 100000",
                       "memory.peak": "123", "memory.swap.current": "0", "cpuset.cpus.effective": "0-1",
                       "cpu.stat": "usage_usec 5000000\nnr_throttled 7\n",
                       "memory.events": "low 0\noom 1\noom_kill 1\n"}.items():
        (tmp_path / name).write_text(text + "\n")
    snap = bb.cgroup_snapshot(tmp_path)
    assert snap["memory_max"] == "1000000000" and snap["memory_peak"] == 123
    assert snap["cpu_usage_usec"] == 5_000_000 and snap["cpu_throttled"] == 7
    assert snap["events"]["oom_kill"] == 1 and snap["cpuset_cpus"] == "0-1"
    assert bb.cgroup_snapshot(tmp_path / "missing")["memory_max"] is None


# ---- verdict: the full acceptance, and every way to miss it

def _good_run(**kw):
    run = {"exit_code": 0, "timed_out": False, "wall_seconds": 10.0, "command_kind": "opennav-cli",
           "reported_counts": {"rows": 100000, "routed": 100000, "failed": 0},
           "validation": {"problem_count": 0, "input_rows": 100000, "output_rows": 100000,
                          "unexpected_errors": 0, "successes": 100000, "distinct_successes": 100000,
                          "implausible": 0, "scope": "national"},
           "enforcement": {"enforced": True, "notes": []}}
    for k, val in kw.items():
        if k in run["validation"]:
            run["validation"][k] = val
        else:
            run[k] = val
    return run


def test_a_complete_real_national_run_is_certified():
    v = bb.verdict(_good_run())
    assert v["certified"] and v["numbers_met"] and v["scope"] == "national" and v["reasons"] == []
    assert bb.verdict(_good_run(command_kind="opennav-native-metro", scope="metro"))["certified"] is False


def test_metro_numbers_are_not_a_national_certification():
    v = bb.verdict(_good_run(scope="metro"))
    assert v["numbers_met"] is True and v["certified"] is False and v["scope"] == "metro"
    assert any("not national" in r for r in v["reasons"])
    v = bb.verdict(_good_run(scope="regional", successes=99999))
    assert not v["numbers_met"] and not v["certified"]


@pytest.mark.parametrize("kind", ["synthetic", "unrecognized", "anything-else"])
def test_stand_in_or_unknown_command_is_never_certified(kind):
    v = bb.verdict(_good_run(command_kind=kind))
    assert not v["certified"] and not v["numbers_met"]
    assert bb.verdict(_good_run(command_kind=None))["certified"] is False
    run = _good_run()
    del run["command_kind"]
    assert not bb.verdict(run)["certified"]
    assert not bb.verdict(_good_run(), synthetic=True)["certified"]


@pytest.mark.parametrize("change,fragment", [
    ({"successes": 99_999}, "only 99999 successful routes"),
    ({"successes": 100_000, "distinct_successes": 60_000}, "distinct successful trips"),
    ({"unexpected_errors": 1}, "valid trips returned errors"),
    ({"implausible": 1}, "not plausible road routes"),
    ({"problem_count": 1}, "validation"),
    ({"output_rows": 99_999}, "validation"),
    ({"wall_seconds": 3601}, "exceeds"),
    ({"exit_code": 3}, "exited 3"),
    ({"exit_code": None, "timed_out": True}, "timed out"),
    ({"validation": None}, "no output"),
    ({"reported_counts": {"routed": 100_001, "failed": 0}}, "command reported 100001 routed"),
    ({"enforcement": {"enforced": False, "notes": ["memory.max is 'max'"]}}, "memory.max is 'max'"),
])
def test_every_acceptance_condition_blocks_certification(change, fragment):
    v = bb.verdict(_good_run(**change))
    assert not v["certified"], v
    assert any(fragment in r for r in v["reasons"]), v["reasons"]


def test_failed_rows_do_not_count_toward_100k():
    """100,000 input rows, 99,990 routes, 10 failures: not acceptance, however fast."""
    v = bb.verdict(_good_run(successes=99_990, distinct_successes=99_990))
    assert not v["certified"] and any("99990" in r and "failed rows" in r for r in v["reasons"])


def test_exactly_100k_at_exactly_3600s_is_the_boundary():
    assert bb.verdict(_good_run(wall_seconds=3600.0))["certified"]
    assert not bb.verdict(_good_run(wall_seconds=3600.001))["certified"]


# ---- recognising the real command

@pytest.mark.parametrize("text,kind", [
    ("opennav batch {input} {output}", "opennav-cli"),
    ("opennav.exe batch {input} {output} --group-window 1000", "opennav-cli"),
    ("/usr/local/bin/opennav batch {input} {output}", "opennav-cli"),
    ("python -m opennav batch {input} {output}", "opennav-cli"),
    ("python3.12 -I -m opennav.cli batch {input} {output}", "opennav-cli"),
    ("{python} -m opennav batch {input} {output}", "opennav-cli"),
    ("python -m opennav.engine.native {input} {output}", "opennav-native-metro"),
    ("python -m opennav.engine.native {input} {output} --no-landmarks", "opennav-native-metro"),
    ("python benchmarks/synthetic_batch.py {input} {output}", "synthetic"),
    ("opennav batch {input} {output} # synthetic_batch", "synthetic"),
    ("python fast_router.py {input} {output}", "unrecognized"),
    ("python -m opennav batch {output} {input}", "unrecognized"),
    ("python -m opennav route {input} {output}", "unrecognized"),
    ("python -m opennav.engine.native {output} {input}", "unrecognized"),
    ("python -m other batch {input} {output}", "unrecognized"),
    ("python -c print(1) opennav batch {input} {output}", "unrecognized"),
    ("myopennav batch {input} {output}", "unrecognized"),
    ("echo hi {input} {output}", "unrecognized"),
])
def test_classify_command(text, kind):
    assert bb.classify_command(bb.split_command(text)) == kind


def test_reported_counts_parse_both_real_commands():
    assert bb.reported_counts("noise\nbatch: 10 rows, 8 routed, 2 failed\n") == {"rows": 10, "routed": 8, "failed": 2}
    assert bb.reported_counts("batch: 10 rows, 8 routed, 2 failed (3 from shared-origin searches)") ["routed"] == 8
    assert bb.reported_counts("routed=2024 failed=24 fallbacks=1\n") == {"routed": 2024, "failed": 24}
    assert bb.reported_counts("nothing here") is None


def _run(*args):
    return subprocess.run([sys.executable, str(BENCH / "batch_benchmark.py"), *args],
                          capture_output=True, text=True)


def test_synthetic_smoke_command(tmp_path):
    report_path = tmp_path / "report.json"
    p = _run("--synthetic", "--rows", "600", "--invalid-fraction", "0.05", "--report", str(report_path))
    assert p.returncode == 0, p.stderr
    report = json.loads(report_path.read_text())
    run = report["runs"][0]
    v = run["validation"]
    assert v["input_rows"] == v["output_rows"] == 600 and v["problem_count"] == 0
    assert v["successes"] + v["errors"] == 600 and v["errors"] == v["expected_errors"] > 0
    assert v["implausible"] == 0 and v["distinct_successes"] == v["successes"] and v["scope"] == "national"
    assert run["rows_per_hour"] > 0 and report["synthetic"] and "hardware" in report
    assert report["command_kind"] == "synthetic" and len(report["input_sha256"]) == 64
    assert len(run["output_sha256"]) == 64 and report["input_generated"] is True
    # small synthetic run on an arbitrary machine must never claim certification
    assert run["verdict"]["certified"] is False and report["certified"] is False


def test_require_certified_exits_3_for_valid_but_uncertified_output():
    p = _run("--synthetic", "--rows", "50", "--require-certified")
    assert p.returncode == 3


@pytest.mark.parametrize("fault", ["nan", "swap", "drop", "silent-invalid"])
def test_synthetic_faults_fail_validation(tmp_path, fault):
    inp = tmp_path / "in.csv"
    bb.generate_input(inp, 50, invalid_fraction=0.2)
    cmd = f'"{sys.executable}" "{BENCH / "synthetic_batch.py"}" {{input}} {{output}} --fault {fault}'
    p = _run("--command", cmd, "--input", str(inp))
    assert p.returncode == 1
    assert json.loads(p.stdout)["runs"][0]["validation"]["problem_count"] > 0


def test_renamed_stand_in_is_not_certifiable(tmp_path):
    """The stand-in under another name, or any non-OpenNav script, is reported unrecognised."""
    disguised = tmp_path / "fast_router.py"
    disguised.write_text((BENCH / "synthetic_batch.py").read_text(encoding="utf-8"), encoding="utf-8")
    p = _run("--command", f'"{sys.executable}" "{disguised}" {{input}} {{output}}', "--rows", "200")
    report = json.loads(p.stdout)
    run = report["runs"][0]
    assert p.returncode == 0 and report["command_kind"] == "unrecognized"
    assert run["validation"]["problem_count"] == 0  # the output itself is perfectly valid ...
    assert run["verdict"]["certified"] is False and run["verdict"]["numbers_met"] is False  # ... and still worthless
    assert any("recognised OpenNav entry point" in r for r in run["verdict"]["reasons"])


def test_failed_command_reported(tmp_path):
    p = _run("--command", f'"{sys.executable}" -c "import sys; sys.exit(3)" {{input}} {{output}}', "--rows", "5")
    assert p.returncode == 1 and json.loads(p.stdout)["runs"][0]["exit_code"] == 3


def test_timeout_kills_a_hung_command(tmp_path):
    p = _run("--command", f'"{sys.executable}" -c "import time; time.sleep(60)" {{input}} {{output}}',
             "--rows", "5", "--timeout", "1")
    run = json.loads(p.stdout)["runs"][0]
    assert p.returncode == 1 and run["timed_out"] and run["exit_code"] is None
    assert run["wall_seconds"] < 30 and any("timed out" in r for r in run["verdict"]["reasons"])


def test_chatty_command_output_is_not_buffered_in_the_harness(tmp_path):
    code = "import sys; sys.stderr.write('x' * 3_000_000 + chr(10) + 'batch: 0 rows, 0 routed, 0 failed')"
    p = _run("--command", f'"{sys.executable}" -c "{code}" {{input}} {{output}}', "--rows", "5")
    run = json.loads(p.stdout)["runs"][0]
    assert len(run["stderr_tail"]) <= 2000 and run["reported_counts"]["routed"] == 0


def test_requires_command_placeholders():
    assert _run("--command", "echo hi").returncode == 2
    assert _run().returncode == 2
    assert _run("--synthetic", "--timeout", "-1").returncode == 2
