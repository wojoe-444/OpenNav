#!/bin/bash
# Root part of the conforming G9 run (docs/wsl-host.md), run once through `sudo -S`:
# delegate /sys/fs/cgroup/opennav-measure (memory cpu cpuset io) to the user, move the launcher shell into
# its launcher group, set read_ahead_kb=128 on the data disk, and start a helper that does one thing only:
# `sync; echo 3 > /proc/sys/vm/drop_caches` when the user's script asks for it (a request file), until told to stop.
# Usage: wsl-conform-root.sh UID GID LAUNCHER_PID DATA_DIR CTL_DIR
set -u
uid=$1 gid=$2 pid=$3 data=$4 ctl=$5
D=/sys/fs/cgroup/opennav-measure
echo "root controllers: $(cat /sys/fs/cgroup/cgroup.controllers)"
mkdir -p $D/launcher
for c in memory cpu cpuset io; do echo +$c > /sys/fs/cgroup/cgroup.subtree_control; done
for c in memory cpu cpuset io; do echo +$c > $D/cgroup.subtree_control; done
chown -R "$uid:$gid" $D
echo "$pid" > $D/launcher/cgroup.procs
echo "root subtree_control: $(cat /sys/fs/cgroup/cgroup.subtree_control)"
echo "$D subtree_control: $(cat $D/cgroup.subtree_control); launcher procs: $(tr '\n' ' ' < $D/launcher/cgroup.procs)"
dev=$(basename "$(findmnt -no SOURCE -T "$data")")
echo 128 > /sys/block/$dev/queue/read_ahead_kb
echo "data device $dev read_ahead_kb=$(cat /sys/block/$dev/queue/read_ahead_kb)"
mkdir -p "$ctl"; chown "$uid:$gid" "$ctl"
# the drop_caches helper is wsl-dropctl.sh, in its own `wsl.exe -u root` session (a detached child dies with this one)
