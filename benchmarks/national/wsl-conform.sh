#!/bin/bash
# Conforming G9 national run in the WSL2 VM, exactly as docs/wsl-host.md: delegated cgroup under
# /sys/fs/cgroup/opennav-measure (memory cpu cpuset io; --meter cgroup), read_ahead_kb=128, a 2-CPU cpuset pin
# (plus cpu.max, as the meter writes both), cold via drop_caches, G8 from the group's io.stat.
# Same commit, sidecar (pages-v3) and settings as the user-scope runs of national-results.md section 11.
# Root (owner-approved root setup inside this distro) comes from the Windows side: `wsl.exe -d Ubuntu-24.04 -u root`,
# called once through WSL interop to run wsl-conform-root.sh; no password is involved.
# Usage: wsl-conform.sh
set -u
WSL=/mnt/c/Windows/System32/wsl.exe
W=${OPENNAV_WIN_DATA:-/mnt/c/Users/walte/opennav-data}
LOG=$W/logs/wsl-conform.log
N=$HOME/opennav-data/national
D=/sys/fs/cgroup/opennav-measure
CTL=$N/.dropctl
PS=/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe
cd ~/code/OpenNav
. ~/venvs/opennav/bin/activate
export OPENNAV_TILE_LIBRARY=$PWD/native/target/release/libopennav_shortcuts.so OPENNAV_DATA_DIR=$HOME/opennav-data
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
log() { echo "$(date '+%F %T') $*" >> $LOG; }
devstat() { log "sdd-stat $(tr -s ' ' < /sys/block/sdd/stat)"; }
hostload() {  # Windows host: CPU %, disk bytes/s, available and standby memory over 20 s; heavy processes
  local h
  h=$($PS -NoProfile -Command '$s=(Get-Counter "\Processor(_Total)\% Processor Time","\PhysicalDisk(_Total)\Disk Bytes/sec","\Memory\Available MBytes","\Memory\Standby Cache Normal Priority Bytes" -SampleInterval 2 -MaxSamples 10).CounterSamples | Group-Object Path | ForEach-Object { [math]::Round(($_.Group | Measure-Object CookedValue -Average).Average, 1) }; $g=@(Get-Process javaw,Minecraft -ErrorAction SilentlyContinue).Count; $t=(Get-Process | Sort-Object CPU -Descending | Select-Object -First 5 | ForEach-Object { $_.Name }) -join ","; "cpu_pct=$($s[0]) disk_Bps=$($s[1]) avail_MB=$($s[2]) standby_normal_B=$($s[3]) game_procs=$g top_cpu_total=$t"' 2>/dev/null | tr -d '\r')
  echo "$h vm_loadavg=$(cut -d' ' -f1-3 /proc/loadavg)"
}
wait_idle() {  # until the game is closed and the host idles (< 12 % CPU, < 30 MB/s disk) on 3 checks in a row
  local ok=0 n=0 h cpu disk game
  if [ -n "${NO_IDLE_WAIT:-}" ]; then log "idle-check $1 skipped (owner: start now), load recorded: $(hostload)"; return 0; fi
  while [ $ok -lt 3 ]; do
    h=$(hostload); n=$((n + 1))
    cpu=$(sed -n 's/.*cpu_pct=\([0-9.]*\).*/\1/p' <<< "$h"); disk=$(sed -n 's/.*disk_Bps=\([0-9.]*\).*/\1/p' <<< "$h")
    game=$(sed -n 's/.*game_procs=\([0-9]*\).*/\1/p' <<< "$h")
    if [ "${game:-1}" = 0 ] && awk -v c="${cpu:-100}" -v d="${disk:-1e12}" 'BEGIN { exit !(c < 12 && d < 30e6) }'; then
      ok=$((ok + 1)); log "idle-check $1 ok $ok/3: $h"; sleep 20
    else
      ok=0; [ $((n % 6)) = 1 ] && log "idle-check $1 busy (waiting): $h"; sleep 300
    fi
    if [ $n -gt 144 ]; then log "idle-check $1: host never idle in about 12 h, giving up"; return 1; fi
  done
}
measure() {  # name, extra args...
  local name=$1; shift
  log "$name-host-before: $(hostload)"
  devstat; log "$name-start $(git log --oneline -1) env=[MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500] disk_rate=$RATE"
  env MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500 python -m opennav tiles measure --meter cgroup --cgroup-parent $D \
    --engine native-tiles --package $N/package --pages $N/pages-v3 --trips $N/us-trips.csv --workers 2 \
    --worker-mode threads --thread-cache shared --cache-bytes 200000000 --chunk 500 --schedule od --cpus 2 \
    --memory-max 1000000000 --target-peak 1000000000 --require-bounds --disk-read-mb-s $RATE --timeout 30000 \
    --disk-label "NVMe SSD (MSI M461) via WSL2 VHDX" --output $N/$name.csv --report $N/$name.json "$@" >> $LOG 2>&1
  log "$name-exit=$?"; devstat
  log "$name-host-after: $(hostload)"
  cp $N/$name.json $N/$name.csv $W/runs/wsl/ 2>/dev/null
}

log "conform-start $(git log --oneline -1) shell=$$ cgroup=$(cat /proc/self/cgroup)"
$WSL -d Ubuntu-24.04 -u root -- bash $(dirname "$0")/wsl-conform-root.sh "$(id -u)" "$(id -g)" $$ $N $CTL >> $LOG 2>&1
log "root-setup-exit=$? my cgroup now: $(cat /proc/self/cgroup)"
grep -q '/opennav-measure/launcher' /proc/self/cgroup || { log "launcher not in $D/launcher: stop"; exit 1; }
[ "$(cat /sys/block/sdd/queue/read_ahead_kb)" = 128 ] || { log "read_ahead_kb is not 128: stop"; exit 1; }
for f in cgroup.subtree_control cgroup.controllers; do log "$D/$f: $(cat $D/$f)"; done
rm -f $CTL/stop $CTL/drop
$WSL -d Ubuntu-24.04 -u root -- bash $(dirname "$0")/wsl-dropctl.sh $CTL >> $LOG 2>&1 &
trap 'touch $CTL/stop' EXIT
sleep 5; rm -f $CTL/dropped; touch $CTL/drop; for i in $(seq 30); do [ -e $CTL/dropped ] && break; sleep 2; done
[ -e $CTL/dropped ] || { log "drop_caches helper did not answer the test request: stop"; exit 1; }
log "drop_caches helper answers (test at $(cat $CTL/dropped))"

wait_idle diskread || exit 1
for s in 52 53; do
  python -m benchmarks.multistate diskread $N/pages-v3/snap.bin --block 262144 --n 2000 --seed $s > $N/conform-diskread-$s.json 2>> $LOG
  log "diskread 256 KiB seed $s: $(python -c 'import json,sys; print(round(json.load(open(sys.argv[1]))["mb_per_s"], 1))' $N/conform-diskread-$s.json) MB/s"
done
RATE=$(python -c 'import json,sys; print(round(sum(json.load(open(f))["mb_per_s"] for f in sys.argv[1:]) / 2))' $N/conform-diskread-52.json $N/conform-diskread-53.json)
cp $N/conform-diskread-*.json $W/runs/wsl/
log "disk rate for G8: $RATE MB/s (mean of the two 256 KiB runs)"

NOTE="WSL2 VM on Hyper-V; ext4 in VHDX on NVMe SSD; wsl-host.md recipe: delegated cgroup (+io), cpuset pin 2 CPUs, read_ahead_kb=128; MALLOC_ARENA_MAX=2 OPENNAV_MALLOC_TRIM=500; v3 sidecar, bounds 0.02 + major 0.001 + traffic"
wait_idle cold || exit 1
rm -f $CTL/dropped; touch $CTL/drop
for i in $(seq 60); do [ -e $CTL/dropped ] && break; sleep 2; done
[ -e $CTL/dropped ] || { log "drop_caches helper did not answer: stop"; exit 1; }
log "drop_caches done at $(cat $CTL/dropped); $(grep -E '^(Cached|MemFree):' /proc/meminfo | tr -s ' ' | tr '\n' ' ')"
log "fincore after drop: $(fincore -b $N/pages-v3/*.bin $N/package/manifest.json 2>/dev/null | awk '{s+=$1} END {print s}') bytes cached"
measure conform-g9-cold --note "G9 national 100k cold (drop_caches), $NOTE"
wait_idle warm || exit 1
measure conform-g9-warm --note "G9 national 100k warm (after cold, no drop), $NOTE"
sha256sum $N/conform-g9-*.csv $N/wsl-g9-*.csv >> $LOG
log conform-done
