#!/bin/bash
# Qualifying (cgroup v2) national runs inside the WSL2 VM, without sudo: a systemd user scope with
# MemoryMax=1e9, MemorySwapMax=0, CPUQuota=200%, measured with --meter cgroup-self.
# Usage: wsl-g9.sh copy | prepare | sample | full "ENV=..."  (see docs/national-results.md section 11)
# copy: the Windows package into the VHDX; prepare: a Linux v2 sidecar, tighter bounds, components, v3 copy;
# sample: 2,000-trip A/Bs and the 206 state-limit trips; full: 100,000 trips cold, then warm.
set -u
LOG=${OPENNAV_WIN_DATA:-/mnt/c/Users/walte/opennav-data}/logs/wsl-g9.log
N=$HOME/opennav-data/national
W=${OPENNAV_WIN_DATA:-/mnt/c/Users/walte/opennav-data}   # the Windows-side data directory
cd ~/code/OpenNav
. ~/venvs/opennav/bin/activate
export OPENNAV_TILE_LIBRARY=$PWD/native/target/release/libopennav_shortcuts.so OPENNAV_DATA_DIR=$HOME/opennav-data
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
log() { echo "$(date '+%F %T') $*" >> $LOG; }
devstat() { log "sdd-stat $(cat /sys/block/sdd/stat | tr -s ' ')"; }
drop() {  # cold: drop every data file from the page cache (clean pages; no root needed)
  python - "$N" >> $LOG 2>&1 <<'PY'
import os, sys
n = b = 0
for root, _, files in os.walk(sys.argv[1]):
    for f in files:
        p = os.path.join(root, f); fd = os.open(p, os.O_RDONLY)
        try: os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED); n += 1; b += os.fstat(fd).st_size
        finally: os.close(fd)
print(f"fadvise DONTNEED on {n} files, {b} bytes")
PY
  fincore -b $N/pages/*.bin $N/pages-v3/*.bin $N/package/manifest.json 2>/dev/null | awk '{s+=$1} END {print "fincore cached bytes (pages + manifest):", s}' >> $LOG
}
measure() {  # name, env settings, extra args...
  local name=$1 envs=$2; shift 2
  devstat; log "$name-start env=[$envs]"
  systemd-run --user --scope -q -p MemoryMax=1000000000 -p MemorySwapMax=0 -p CPUQuota=200% -- \
    env $envs python -m opennav tiles measure --meter cgroup-self --engine native-tiles \
    --package $N/package --pages ${PAGES:-$N/pages-v3} --trips ${TRIPS:-$N/us-trips.csv} --workers 2 --worker-mode threads \
    --thread-cache shared --cache-bytes ${CACHE:-200000000} --chunk 500 --schedule od --cpus 2 --memory-max 1000000000 \
    --target-peak 1000000000 --require-bounds --disk-read-mb-s 544 --timeout 30000 \
    --disk-label "NVMe SSD (MSI M461) via WSL2 VHDX" --output $N/$name.csv --report $N/$name.json "$@" >> $LOG 2>&1
  log "$name-exit=$?"; devstat
  cp $N/$name.json $N/$name.csv $W/runs/wsl/ 2>/dev/null
}
case "${1:-}" in
copy)
  mkdir -p $N/package $W/runs/wsl
  log "copy-start $(git log --oneline -1)"
  t0=$(date +%s)
  cp -r $W/conus-pkg/. $N/package/ && cp $W/runs/us-trips.csv $W/runs/us-limit206.csv $N/
  log "copy-exit=$? $(( $(date +%s) - t0 )) s; $(du -sb $N/package | tr '\n' ' ')"
  ;;
prepare)
  # sidecars are prepared on this OS: a Windows-prepared sidecar is refused here (#135: np.exp differs by 1 ulp).
  # Direct v2 (#132), then the tighter bounds (#137: 0.02 + motorway/trunk groups + traffic deltas), components, snap v2.
  P=$W/logs/wsl-prepare
  log "prepare-start $(git log --oneline -1)"
  t0=$(date +%s)
  python -u -m benchmarks.procmon --out $P-v2.json --watch $N/pages-v2 -- python -u -m benchmarks.multistate prepare $N/package $N/pages-v2 --compact --workers 12 --bounds-cell 0.05 --max-tiles 100000 \
    --max-ghosts 10000000 --max-groups 2000000 --max-arcs 100000000 > $P-v2.log 2>&1; log "prepare-v2-exit=$? $(( $(date +%s) - t0 )) s"
  t0=$(date +%s)
  python -u -m benchmarks.procmon --out $P-bounds.json --watch $N/pages-v2 -- python -u -m benchmarks.multistate bounds $N/package $N/pages-v2 --bounds-cell 0.02 --major-cell 0.001 --workers 12 \
    --max-tiles 100000 --max-ghosts 10000000 --max-groups 2000000 --max-arcs 100000000 > $P-bounds.log 2>&1; log "bounds-exit=$? $(( $(date +%s) - t0 )) s"
  t0=$(date +%s)
  python -u -m benchmarks.multistate components $N/package $N/pages-v2 --workers 12 > $P-components.log 2>&1; log "components-exit=$? $(( $(date +%s) - t0 )) s"
  t0=$(date +%s)
  python -u -m benchmarks.procmon --out $P-snapv2.json --watch $N/pages -- python -u -m benchmarks.snap_v2 sidecar $N/package $N/pages-v2 $N/pages --workers 12 --progress 2000 > $P-snapv2.log 2>&1; log "snapv2-exit=$? $(( $(date +%s) - t0 )) s"
  t0=$(date +%s)
  python -u - $N/package $N/pages $N/pages-v3 > $P-v3.log 2>&1 <<'PY'
import json, sys
from opennav.tiles import TileStore
from opennav.tiles.compact import upgrade_sidecar
print(json.dumps(upgrade_sidecar(TileStore(sys.argv[1]), sys.argv[2], sys.argv[3]), default=str, indent=1))
PY
  log "upgrade-v3-exit=$? $(( $(date +%s) - t0 )) s"
  ls -la $N/pages-v2 $N/pages $N/pages-v3 >> $LOG
  # the v1 snap.bin (about 50 GB) is only in pages-v2; every other file is hard-linked into pages
  if [ -s $N/pages/snap.bin ] && [ -s $N/pages/details.bin ]; then rm -rf $N/pages-v2; fstrim -v / >> $LOG 2>&1; log "removed pages-v2"; fi
  du -sb $N/package $N/pages >> $LOG
  log prepare-done
  ;;
sample)
  NOTE="WSL2 VM on Hyper-V; ext4 in VHDX on NVMe SSD; user scope (no sudo): read_ahead_kb=8192, cold via fadvise DONTNEED; bounds 0.02 + major 0.001 + traffic; one shared cache 2 x ${CACHE:-200000000}"
  M="MALLOC_MMAP_THRESHOLD_=131072"; T="MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500"
  drop; PAGES=$N/pages measure wsl-s-v2-mmap "$M" --limit 2000 --note "national 2,000-trip sample, v2, $NOTE, $M"
  drop; measure wsl-s-v3-mmap "$M" --limit 2000 --note "national 2,000-trip sample, v3, $NOTE, $M"
  drop; measure wsl-s-v3-trim "$T" --limit 2000 --note "national 2,000-trip sample, v3, $NOTE, $T"
  drop; measure wsl-s-v3-mmap-st32 "$M OPENNAV_SUPER_TILES=32" --limit 2000 --note "national 2,000-trip sample, v3, $NOTE, $M, OPENNAV_SUPER_TILES=32"
  TRIPS=$N/us-limit206.csv measure wsl-limit206 "$M" --note "the 206 trips that hit the 5M state limit in Windows run B (old kernel, 0.05 bounds), v3, $NOTE"
  sha256sum $N/wsl-s-*.csv >> $LOG
  log sample-done
  ;;
full)
  ENVS=${2:?allocator env}
  NOTE="WSL2 VM on Hyper-V; ext4 in VHDX on NVMe SSD; user scope (no sudo): read_ahead_kb=8192; $ENVS"
  drop; measure wsl-g9-cold "$ENVS" --note "G9 national 100k cold (fadvise DONTNEED), $NOTE"
  measure wsl-g9-warm "$ENVS" --note "G9 national 100k warm (right after cold), $NOTE"
  sha256sum $N/wsl-g9-*.csv >> $LOG
  log full-done
  ;;
*) echo "usage: $0 copy|prepare|sample|full ENV"; exit 2;;
esac
