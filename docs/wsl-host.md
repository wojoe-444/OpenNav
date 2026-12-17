# WSL2 as the qualifying Linux host (G6 check, G9 preparation)

The owner decided (17 Dec 2026) that a run inside this machine's WSL2 Ubuntu-24.04 VM counts as the qualifying
Linux cgroup v2 host for G9 ([national-tiles.md](national-tiles.md) §12, [measurement.md](measurement.md)). Every
report from it must say **"WSL2 VM on Hyper-V"** and give the disk class by hand (see below). This page records the
host, the setup that worked, the Atlanta G6 check of the meter against the CI numbers, a cold-read check of the
disk, and the commands for the national run.

**Summary.** The cgroup meter works in WSL2: the limits read back as requested, and the real-cgroup meter tests pass.
After one host-specific step, setting `read_ahead_kb=128` on the data disk, Atlanta G6 gives `memory.peak`
307.8-309.8 MB at commit `8d19bb5`. That is a pass, with 0 reclaim at the cap and 0 OOM kills. With the runtime path
check off it is 278.9 MB, in line with CI's 281-282 MB at `6e9c678`. Without that step, WSL2's default readahead
(8 MB) charges about 100 MB of extra library page cache, and G6 fails: 413 MB uncapped, binding at a 350 MB cap.
Cold reads really reach the NVMe; the Windows host is not caching the VHDX. But during the Windows-side national
build the disk was heavily contended, so wall times from this period are not speed evidence.

## Host

| | |
|---|---|
| Machine | walter-b737: AMD Ryzen 7 7700X (8 cores / 16 threads), 31.1 GB visible RAM, Windows 11 Pro 10.0.26300 |
| VM | **WSL2 VM on Hyper-V**, WSL 3.0.5, kernel `6.18.58.1-microsoft-standard-WSL2`, Ubuntu 24.04 (glibc 2.39, systemd 255) |
| `.wslconfig` | `memory=24GB`, `processors=14`, `swap=8GB`, `sparseVhd=true` (the 8 GB guest swap exists; `memory.swap.max=0` reads back in each measured group) |
| Disk | ext4 on `/dev/sdd` (mount options `discard`), inside `ext4.vhdx` on C:, which is an **MSI M461 1 TB NVMe SSD**. The guest sees a "Virtual Disk" with `rotational=1`, so the report's automatic disk class says `hdd`. That is wrong: pass `--disk-label "NVMe SSD (MSI M461) via WSL2 VHDX"` |
| cgroup | v2 (`cgroup2fs`); root controllers `cpuset cpu io memory hugetlb pids rdma` |
| Toolchain | Python 3.12.3 (venv), rustc/cargo 1.100.1 (rustup stable), gcc 13.3; numpy 2.5.5, scipy 1.18.1, pyarrow 26.0.1, shapely 2.2.0, pytest 9.2.0 |

## Setup that worked

```bash
# apt (sudo): compiler, fio, fincore
sudo apt-get install -y build-essential pkg-config fio python3.12-venv python3-dev util-linux-extra
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
git clone https://github.com/wojoe-444/OpenNav ~/code/OpenNav && cd ~/code/OpenNav   # on ext4, not /mnt/c
python3 -m venv ~/venvs/opennav && . ~/venvs/opennav/bin/activate
pip install -e ".[dev]" psutil                    # with Rust on PATH this also builds opennav._native
cargo build --release --lib --manifest-path native/Cargo.toml
export OPENNAV_TILE_LIBRARY=$PWD/native/target/release/libopennav_shortcuts.so
export OPENNAV_DATA_DIR=$HOME/opennav-data
```

Two WSL traps:

* `wsl -- bash -lc '... $VAR ...'` expands `$VAR` in the *outer* login shell before `bash -lc` runs. Run scripts
  (`wsl -- bash /path/script.sh`) instead of inline commands that use variables or `$?`.
* The VM stops when no WSL process is left, and the **cgroup delegation and `read_ahead_kb` are lost** with it.
  Redo the setup below in the same session that measures, and keep that session alive for the whole run.

## Tests

Commit `8d19bb5`, offline, pinned to 6 cores (`taskset -c 0-5`), data dir in a temporary directory:

* `python -m pytest -q`: **1278 passed, 28 skipped, 0 failed** (1306 collected; 5 min 20 s). No Linux-only failures.
* `cargo test` native: 38 passed; bindings: 13 passed.
* Real-cgroup meter tests, as in the CI `cgroup` job (`OPENNAV_CGROUP_TEST=1 OPENNAV_CGROUP_PARENT=$D pytest
  tests/test_measure.py`): **33 passed, 2 skipped** (the two Windows Job Object tests).

## Atlanta G6 check

**Data.** `opennav data build --region atlanta` has no release option and takes the latest Overture release
(2026-12-16.0 on this day). To match the project, `opennav.data.overture.latest_release` was patched in-process to
`2026-11-18.0`:

```bash
python -c 'import sys, opennav.data.overture as o; o.latest_release = lambda: "2026-11-18.0"
from opennav.cli import main; sys.argv = ["opennav", "data", "build", "--region", "atlanta"]; sys.exit(main())'
```

470 MB downloaded, 357,000 segments, **435,503 nodes, 1,010,903 directed edges**, in 1 min 28 s. That is the same
graph as the Windows build in measurement.md, not the CI one (1,014,785 edges). Then the same 64-tile package, seed 52
trips and prepared pages as the `Measure` workflow (`benchmarks.native_tiles_atlanta build --rows 100 --seed 52`,
`prepare --fine-bounds --snap-index --transit-core`): 224 MB of tiles, 314 MB of pages.

**Cgroup delegation**, as in measurement.md, under `D=/sys/fs/cgroup/opennav-measure`, plus the readahead step:

```bash
D=/sys/fs/cgroup/opennav-measure
sudo mkdir -p $D/launcher
for c in memory cpu cpuset; do echo +$c | sudo tee /sys/fs/cgroup/cgroup.subtree_control; done
sudo chown -R "$(id -u):$(id -g)" $D
for c in memory cpu cpuset; do echo +$c > $D/cgroup.subtree_control; done
echo $$ | sudo tee $D/launcher/cgroup.procs
echo 128 | sudo tee /sys/block/sdd/queue/read_ahead_kb   # WSL2 default is 8192; see below
sync; echo 3 | sudo tee /proc/sys/vm/drop_caches          # before every run
python -m opennav tiles measure --meter cgroup --cgroup-parent $D --engine native-tiles \
  --package ~/measure/atl64 --pages ~/measure/atl64-pages --trips ~/measure/atl64/trips.csv \
  --workers 2 --chunk 10 --cache-bytes 32000000 --memory-max 350000000 --target-peak 350000000 --report g6.json
```

Read back in every run: `memory.max` as requested, `memory.swap.max 0`, `cpu.max 200000 100000`, `cpuset 0-1`.

**Results** (commit `8d19bb5`, 100 trips, 2 workers; page cache dropped before each run):

| | `read_ahead_kb=128`, 350 MB cap, 3 runs | 128, 1 GB cap | 128, 350 MB, `OPENNAV_PATH_CHECK=off` | default 8192, 350 MB cap, 3 runs | default 8192, 1 GB cap | CI (`6e9c678`), 350 MB, 3 runs |
|---|---:|---:|---:|---:|---:|---:|
| routed / trips | 98 / 100 each (2 `SnapError`) | 98 / 100 | 98 / 100 | 98 / 100 | 98 / 100 | 99 / 100 |
| `memory.peak` | **307.8 / 309.2 / 309.8 MB** | 307.3 MB | **278.9 MB** | 350.0 MB = cap | **413.1 MB** | 280.9 / 282.2 / 282.1 MB |
| at the highest sample: anon / file (file_mapped) | 227.7 / 76.1 (38.1); 229.3 / 73.6 (38.3); 229.3 / 75.4 (38.3) | 227.3 / 74.8 (37.8) | 200.5 / 73.1 (38.5) | 217-228 / 117-129 (43) | 229.0 / 178.2 (42.8) | 200-203 / 74-75 (39) |
| reclaim at the cap / binding | 0 / no | 0 / no | 0 / no | 290-308 / **yes** | 0 / no | 0 / no |
| `oom_kill`, swap | 0, 0 | 0, 0 | 0, 0 | 0, 0 | 0, 0 | 0, 0 |
| ledger vs anon after warm-up | -2.9 / -3.9 / -3.9 % | -2.6 % | -3.8 % | -2.4 / -3.7 / -2.7 % | -3.8 % | -3.4 / -4.5 / -4.8 % |
| `pgmajfault` | 820 / 730 / 798 | 862 | 716 | 164-166 | 168 | 662-667 |
| CPU per route mean / route-phase wall | 15 ms / 7.2-7.7 s | 7.6 s | 7.8 s | 14 ms / 1.06-1.13 s | 0.97 s | - / 1.44-1.46 s |
| gate evidence | **pass** | pass | pass | FAIL `limit_not_binding` | FAIL `peak_within_target` | pass |

* **Determinism.** The output SHA-256 is `d3bf1a39…10ce` in every G6 run here (all caps, both readahead settings, path check on or off, and `6e9c678`). It differs from CI's `45b706df…`
  because the graph and trips differ (the Windows-equal build above, 98 routed). Compare within a host.
* **Readahead.** WSL2 sets `read_ahead_kb=8192` on its virtual disks. Package files are not affected: they are
  read with `pread` + `fadvise(RANDOM/DONTNEED)`, and fincore shows 0 bytes of them cached after a run. Shared
  libraries and Python modules are faulted in through mmap, though, and each fault then reads up to 8 MB ahead
  (pyarrow's `libarrow` and two OpenBLAS copies were almost fully resident). That charges about 100 MB of extra
  unmapped file cache to the group (file 178 MB vs 75 MB). At 128 KB, the usual value on a Linux host, file cache
  matches CI (74-76 MB, of which 38 MB mapped). The same 413 MB vs 383 MB pattern appears with the CI-era commit
  `6e9c678` on this host (382.7 MB at 8192), so it is the host, not a code change. **Set 128 before qualifying
  runs** and state it in the report's `--note`.
* **Runtime path check (#116) costs about 29 MB anon at G6.** The default `sample:1000` checks the first route of
  each worker through its own 16 MB tile cache: ledger line `path_check` 28.5 MB (2 workers), anon 228 vs 200 MB.
  That fully explains HEAD's 308 MB vs CI's 282 MB (path check off here: 278.9 MB). G6 still passes, with less
  margin. CI's G6 numbers predate #116 and were not re-run at `8d19bb5`.
* **Wall time is not speed evidence here.** With 128 KB readahead the route phase took 7.2-7.8 s (average 0.16 of
  the 2 allowed CPUs) vs about 1 s at 8 MB, with the same CPU per route (13-15 ms). Likely cause, not verified: a
  `pread` with `FADV_RANDOM` is split into readahead-sized (128 KB) synchronous reads, and the NVMe was busy with
  the Windows-side national build (3-8 ms average host read latency, see below). G8/G9 timing needs a quiet disk.
* **G0** on the same host (`read_ahead_kb=128`, 2 GB cap): `memory.peak` 1,227.8 MB (CI 1,235.1), anon after warm-up
  842.7 MB, ledger -35.1 % (CI -34.9 %; the monolith ledger counts numpy arrays only, as expected). Load 7.7 s,
  98/100 routed, route p50 157 ms.

## Cold-read check: does Windows cache the VHDX?

fio 3.36 on a 4 GB file on the guest ext4, **O_DIRECT only** (the host had under 1 GB of commit free, so buffered
reads that grow the VM were avoided). Guest cache dropped before each test. At the same time `Get-Counter` sampled
`PhysicalDisk(_Total)` on the Windows host every second. Two passes over the same file:

| test (O_DIRECT) | pass 1 | pass 2 |
|---|---:|---:|
| write 1 MB QD8 | 34.2 MB/s (p50 171 ms) | |
| seq 1 MB QD8 | 413 MB/s | 437 MB/s |
| seq 1 MB QD1 | 676 MB/s (p50 0.9 ms) | 183 MB/s (p50 2.8 ms) |
| rand 4 KB QD1 | 2,127 IOPS, p50 216 µs, p99 5.3 ms | 512 IOPS, p50 322 µs, p99 33 ms |
| rand 4 KB QD32 | 32,682 IOPS (134 MB/s), p50 537 µs | 14,993 IOPS, p50 668 µs |
| rand 64 KB QD1 | 34.7 MB/s, p50 668 µs | 51.9 MB/s, p50 510 µs |

Evidence that the reads reach the NVMe and are not served from host RAM:

* Host `Disk Reads/sec` tracked the guest. During 4 KB QD32 the host averaged 37,662 reads/s against a background of
  5-12 k/s, with the guest doing 32,682 IOPS. Host-cached reads would not appear as physical disk reads.
* The latencies are those of a busy NVMe (p50 0.2-0.7 ms at 4 KB), not of RAM (tens of µs). The second pass over the
  same file was **not** faster.
* The host had no memory to cache with: 0.35-3 GB available and the standby cache at 0.2-0.3 GB, while the national
  build's python held about 10.8 GB private and the VM 3.9 GB.

So "cold" (guest `drop_caches`) runs are really cold on this host today. That can change when the host is idle with
free RAM. For G9's cold run, check the host's `Memory\Standby Cache*` counters, or repeat this two-pass test, before
trusting it. The disk was heavily contended (34 MB/s direct writes, 3-8 ms host read latency, 176-1,200 MB/s
background reads), so these are not the disk's sustained rates for G8. Re-measure on a quiet host.

## National G9 run (prepared, not run)

**Disk first.** The VHDX (`%LOCALAPPDATA%\wsl\{d121c63f-…}\ext4.vhdx`) is 42.65 GB; C: had **109.6 GB free** on 17
Dec 2026 while the Windows build was writing. A ~100 GB package inside the VHDX needs about 100 GB more on C:
(sparse VHDX: it grows as written and shrinks after `fstrim`). The owner is freeing about 110 GB; wait for ≥ 130 GB
free before copying.

```bash
# in one long-lived WSL session (the cgroup and readahead settings die with the VM)
cd ~/code/OpenNav && git pull && . ~/venvs/opennav/bin/activate && export PATH=$HOME/.cargo/bin:$PATH
cargo build --release --lib --manifest-path native/Cargo.toml
export OPENNAV_TILE_LIBRARY=$PWD/native/target/release/libopennav_shortcuts.so OPENNAV_DATA_DIR=$HOME/opennav-data
N=$HOME/opennav-data/national            # package/ and pages/ copied or built here, on ext4
D=/sys/fs/cgroup/opennav-measure
sudo mkdir -p $D/launcher
for c in memory cpu cpuset; do echo +$c | sudo tee /sys/fs/cgroup/cgroup.subtree_control; done
sudo chown -R "$(id -u):$(id -g)" $D
for c in memory cpu cpuset; do echo +$c > $D/cgroup.subtree_control; done
echo $$ | sudo tee $D/launcher/cgroup.procs
echo 128 | sudo tee /sys/block/sdd/queue/read_ahead_kb
G9=(--meter cgroup --cgroup-parent $D --engine native-tiles --package $N/package --pages $N/pages
    --trips $N/trips-100k.csv --workers 2 --memory-max 1000000000 --target-peak 1000000000 --timeout 7200
    --disk-label "NVMe SSD (MSI M461) via WSL2 VHDX")
# cold: guest cache dropped (confirm the host is not caching, see above)
sync; echo 3 | sudo tee /proc/sys/vm/drop_caches
python -m opennav tiles measure "${G9[@]}" --output $N/g9-cold.csv --report $N/g9-cold.json \
  --note "G9 cold, WSL2 VM on Hyper-V, ext4 in VHDX on NVMe SSD, read_ahead_kb=128"
# warm: the same command again without dropping
python -m opennav tiles measure "${G9[@]}" --output $N/g9-warm.csv --report $N/g9-warm.json \
  --note "G9 warm, WSL2 VM on Hyper-V, ext4 in VHDX on NVMe SSD, read_ahead_kb=128"
sha256sum $N/g9-*.csv
```

`--timeout` kills the workload (default 3,660 s), so it is set above the 3,600 s gate: a slow run still finishes
and reports its time, and the gate is judged from the reported wall time. The 100,000-trip corpus (scattered / regional / long-distance mix) and the `--chunk` and `--cache-bytes` values come
from the national work, not from here. Before starting, stop other load on the Windows side: the G9 wall-time limit
(≤ 3,600 s) is meaningless on a contended disk, and the VM's 24 GB is not actually available while the host has
under 1 GB of commit free.
