# Batch routing acceptance harness (#54, part of #52)

Target (an acceptance target, **not** a current capability): `opennav batch INPUT OUTPUT` turns
100,000 valid coordinate pairs into road distance and modeled ETA in ≤ 3,600 s on 2 vCPUs, offline,
from prebuilt data, with the whole runtime (workers and charged file cache) ≤ 1,000,000,000 bytes
and swap disabled. Graph construction is out of scope; report its disk use separately.

`opennav batch` exists (#53) and `python -m opennav.engine.native` is an opt-in Atlanta-only kernel; this
harness times either through a command template. **No 100,000-route run has been certified.** Short
Atlanta runs elsewhere in this repo (`native/metro.md`) are metro evidence only; nothing here has been
run on Linux with the cgroup limits enforced.

## Files

| File | Purpose |
| --- | --- |
| `batch_benchmark.py` | Generates input, times the command, validates output by streaming, reports hardware, throughput and cgroup enforcement. Standard library only. |
| `synthetic_batch.py` | Stand-in for `opennav batch` (haversine × 1.3 at 22 m/s) with `--fault` injection. Tests the harness only; can never certify (see below). |
| `native_atlanta.py` | Separate in-process Python-vs-native comparison (`native/metro.md`). Not this acceptance harness: no cgroup, no 100,000 rows. |
| `../tests/test_batch_benchmark.py` | Focused tests, portable (Windows, macOS, Linux). |

## Formats

Input CSV: `id,origin_lat,origin_lon,destination_lat,destination_lon,departure`.
Output CSV: `id,distance_m,duration_s,error`, one row per input row, same order.

## What counts as a successful route

Only an output row that passes **all** of these is a success. Input rows, rows written and rows
the command *says* it routed are never the count.

- `error` empty, `distance_m` and `duration_s` finite and ≥ 0, id equal to the input row's id (in order).
- The input row was valid under the CLI's own rules: coordinates finite and in range, `departure`
  ISO 8601 **with a UTC offset**, right field count. Invalid input must come back as an error row;
  a result for it is a defect, not a success.
- Plausible as a road route: not shorter than the straight line between the endpoints (allowing
  max(2 km, 2 %) for snapping), not zero time for a non-zero distance, not faster than 90 m/s. This
  catches an all-zeros or random-number stand-in that is structurally perfect. Such rows are
  `implausible`, are not successes, and fail the output.
- Counted once per distinct (origin, destination, departure): `distinct_successes` is what must reach
  100,000, so repeating one trip 100,000 times does not certify (tracked up to 500,000 trips, then a
  lower bound).
- A row with an `error` is an error, never a route, and must leave distance/duration empty. A valid
  trip that errors is `unexpected_errors` and blocks certification. `error_kinds` groups failure
  messages (digits normalised, at most 30 kinds) for the separate failure report required by #60.
- Blank input lines and a UTF-8 BOM are skipped exactly as `opennav batch` skips them; the header must
  be the exact six names, in order.

Also checked: output has exactly as many rows as input; the command's own `routed=` / `routed`
count (stderr of `opennav batch` and the native CLI) must equal the harness's count; a command that
exceeds `--timeout` (default 3,660 s) is killed with its process tree and fails.

Reported: wall time, rows/hour, successes/hour, CPU seconds, SHA-256 of input and output, output size,
hardware (CPU model, usable CPUs, RAM, swap), `--data-dir` disk use, largest child RSS (Linux/macOS; not
summed across workers), BLAS thread env. stdout/stderr go to files; only the tail is kept, so a chatty
command cannot grow the harness (which runs inside the memory-limited cgroup).

Exit status 0 means *the output was valid*, not that the target was met; `--require-certified` exits 3
for valid but uncertified output. Read `runs[].verdict` and the top-level `certified`.

## Which command can be certified

`classify_command` reads the argv (no shell is involved) and reports `command_kind`:

| Kind | Matches | Can certify? |
| --- | --- | --- |
| `opennav-cli` | `opennav batch {input} {output} ...` or `{python} -m opennav batch {input} {output} ...` (also `-m opennav.cli`) | yes |
| `opennav-native-metro` | `{python} -m opennav.engine.native {input} {output} ...` (Atlanta only) | numbers only; scope is metro |
| `synthetic` | `--synthetic`, or anything naming `synthetic_batch` | never |
| `unrecognized` | anything else: a renamed stand-in, a wrapper script, `{output} {input}` swapped | never |

`{python}` is this harness's interpreter, so the harness and the command use the same environment.
A stand-in that writes perfect, plausible output is still `unrecognized` or `synthetic`: output validity
cannot prove which program produced it. This is a guard against accident and mislabelling, not against
a deliberately forged `opennav` executable; for a claim others will rely on, also record the commit,
`pip show opennav`, and the report's `input_sha256` / `output_sha256`.

## Metro versus national evidence

Scope comes from where the endpoints of the **successful** routes are, not from the input:

| `scope` | Successful endpoints | Meaning |
| --- | --- | --- |
| `none` | no successes | nothing |
| `metro` | within 1.5° × 1.5° | one city region. Atlanta's registered region is 0.55° × 0.55° |
| `regional` | wider, but short of national | several metros or a state/region |
| `national` | ≥ 10° latitude, ≥ 20° longitude, ≥ 50 distinct 1° cells | the Lower 48 claim |

`certified` requires every numeric condition **and** `national`. A run with all numbers met but a
smaller scope reports `numbers_met: true`, `certified: false` and a reason; describe it as
"100,000 routes in a metro in N s", never as the #52 acceptance. Failed far-away rows do not widen
scope: a scattered input that only succeeds near Atlanta is `metro`.

Today `opennav/data/regions.py` registers only Atlanta, so `opennav batch` on a scattered national
input routes only trips inside that box and reports the rest as errors, and the native CLI is
Atlanta-only by construction. Neither can reach `certified` until national tiles (#57) exist. The
synthetic input generator (`--rows`) is scattered across the Lower 48 on purpose; the Atlanta-only
corpus in `native_atlanta.py` is metro evidence.

## Portable smoke test

```
python benchmarks/batch_benchmark.py --synthetic --rows 2000 --invalid-fraction 0.02
python -m pytest tests/test_batch_benchmark.py
```

A synthetic run validates the harness only. It is never certified: synthetic command, small row
count, and on a machine without the enforced cgroup the verdict lists exactly what was not measured.

## Real invocations

From the repository root, with the environment `opennav` is installed in (so `-m opennav` resolves and
`OPENNAV_DATA_DIR` points at the prebuilt data; the harness never builds or downloads anything).

```
# the shipped CLI (streams row by row; add --group-window N to benchmark the opt-in grouped mode)
python benchmarks/batch_benchmark.py --command "{python} -m opennav batch {input} {output}" \
    --input trips.csv --data-dir "$OPENNAV_DATA_DIR" --report report.json --require-certified

# the opt-in native Atlanta kernel: needs `cargo build --release --manifest-path native/Cargo.toml`
# and BLAS threads limited BEFORE python starts (native/metro.md)
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \
python benchmarks/batch_benchmark.py --command "{python} -m opennav.engine.native {input} {output}" \
    --input atlanta_trips.csv --report report-native.json
```

`opennav batch` creates OUTPUT exclusively and refuses an existing file; the harness deletes it before
every run, so `--repeat` works. Both commands print their routed/failed counts to stderr, which the
harness cross-checks. The native CLI exits 2 on a missing library or graph (startup error), which
shows as `command exited 2`; it does not fall back to the Python path.

The input must be representative: geographically scattered, regional and long-distance, with some
invalid rows; do not extrapolate from Atlanta-only data. A real input needs the exact header
`id,origin_lat,origin_lon,destination_lat,destination_lon,departure`. Without `--input` the harness
generates one. Run `--repeat 2` or more for warm results; every run must certify for the top-level
`certified`. Cold means the page cache was dropped *before* the run (see below); the harness cannot
tell, so record that yourself. Report failures separately from successes (#60): `error_kinds`,
`unexpected_errors` and `reported_counts` are in each run.

## Linux enforcement recipe (cgroup v2: 2 CPUs, memory.max 1,000,000,000, no swap)

Not yet run by the author of this file (developed on Windows). Verify each step on your machine.
Requires root and a cgroup v2 host (`stat -fc %T /sys/fs/cgroup` prints `cgroup2fs`); `memory.peak`
needs Linux ≥ 5.19.

```
# 1. fresh cgroup, limits set before any process joins
sudo mkdir /sys/fs/cgroup/opennav-bench
echo "+cpu +memory +cpuset" | sudo tee /sys/fs/cgroup/cgroup.subtree_control
cd /sys/fs/cgroup/opennav-bench
echo 1000000000 | sudo tee memory.max          # hard cap; charges anon memory AND page cache
echo 0          | sudo tee memory.swap.max     # no swap
echo "200000 100000" | sudo tee cpu.max        # 2 CPUs of quota
echo 0-1        | sudo tee cpuset.cpus         # optional: pin to two cores

# 2. optional cold start: flush the page cache first
sync; echo 3 | sudo tee /proc/sys/vm/drop_caches

# 3. run the harness *inside* the cgroup, so workers and file cache are charged to it
sudo sh -c 'echo $$ > /sys/fs/cgroup/opennav-bench/cgroup.procs && \
  exec setpriv --reuid "$SUDO_UID" --regid "$SUDO_GID" --clear-groups \
  python benchmarks/batch_benchmark.py --command "opennav batch {input} {output}" \
    --input trips.csv --data-dir DATA --report report.json'
```

Alternative with systemd: `sudo systemd-run --wait --pty --collect -p MemoryMax=1000000000
-p MemorySwapMax=0 -p CPUQuota=200% -p AllowedCPUs=0-1 --uid=$USER python benchmarks/batch_benchmark.py ...`.

The harness reads `memory.max`, `memory.swap.max`, `cpu.max`, `cpuset.cpus.effective`, `memory.peak`,
`memory.swap.current`, `cpu.stat` and `memory.events` of the cgroup it runs in, and `enforcement.enforced`
is true only if **all** hold:

- `memory.max` is a byte count ≤ 1,000,000,000 (`max`, or `1G` = 1,073,741,824, fails), `memory.swap.max`
  is `0`, and either `cpu.max` is a quota ≤ 2 CPUs or `cpuset.cpus.effective` lists ≤ 2 CPUs.
- `memory.peak` was readable and ≤ 1,000,000,000; no swap in use; no `oom_kill`/`oom_group_kill`
  during the run (a before/after delta, so earlier kills in a reused cgroup do not count).
- The cgroup path did not change during the run.
- **The limit was binding on the workload**: average CPU use (`cpu.stat usage_usec` delta ÷ wall) is
  ≤ 2.1; the largest single child RSS is ≤ 1,000,000,000 and ≤ `memory.peak`. A child whose RSS exceeds
  the cgroup's peak ran outside the cgroup, or its file cache was charged to a different cgroup (a
  warm cache from an earlier run elsewhere), so the peak understates real use: drop caches and rerun
  inside the cgroup.

Anything unreadable is reported as unmeasured and fails; nothing is assumed. The limits must be set on
the cgroup the harness runs in: a limit on a parent while the leaf shows `max` is reported as not
enforced. Not measured at all: memory outside the cgroup (page cache charged elsewhere, tmpfs
elsewhere), I/O limits, and anything on a host without cgroup v2 (Windows, macOS, v1).

### Prove the cap is real before trusting a pass

In a fresh cgroup with the same limits (`memory.events` counters are cumulative), run a canary
that must be killed:

```
python -c "b = bytearray(1_200_000_000); b[::4096] = bytes(len(b[::4096]))"   # expect: Killed
grep oom_kill /sys/fs/cgroup/opennav-bench/memory.events                       # expect: oom_kill >= 1
```

and a file-cache canary: read a file larger than 1 GB (`cat big.bin > /dev/null`) and confirm
`memory.current` stays ≤ `memory.max` (cache is reclaimed, not an OOM). Without these, state
"limits configured", not "enforced".

## Certification wording

"Certified" (the #52 acceptance) requires, in every run: a recognised real OpenNav command (never the
stand-in); exit 0 within the timeout; ≥ 100,000 **distinct successful** routes (failed, implausible
and duplicated rows excluded); clean validation with no unexpected errors and matching self-reported
counts; wall ≤ 3,600 s; the cgroup limits and peak measured and met on the cgroup the run was in; and
`national` scope. Otherwise the report lists reasons and nothing should be claimed. When only the
scope is missing, say "metro evidence: N routes in S s on this hardware", state the limits were or were
not enforced, and do not say "certified".
