#!/bin/bash
# Root helper for wsl-conform.sh, run in the foreground of its own `wsl.exe -u root` session (a detached helper
# dies with the session that started it). It does one thing: `sync; echo 3 > /proc/sys/vm/drop_caches` when a
# request file appears in CTL, until CTL/stop exists or 48 h pass.
ctl=${1:?ctl dir}; end=$(( $(date +%s) + 172800 ))
mkdir -p "$ctl"
echo "drop_caches helper pid $$ watching $ctl"
while [ ! -e "$ctl/stop" ] && [ $(date +%s) -lt $end ]; do
  if [ -e "$ctl/drop" ]; then rm -f "$ctl/drop"; sync; echo 3 > /proc/sys/vm/drop_caches; date "+%F %T" > "$ctl/dropped"; fi
  sleep 2
done
echo "drop_caches helper exits"
