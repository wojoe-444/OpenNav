#!/usr/bin/env bash
# Run a command with egress blocked and every network syscall recorded (#80). Linux only.
#
#   scripts/egress/run-isolated.sh OUT_DIR -- COMMAND [ARGS...]
#
# The command runs in a private network namespace whose only interface is loopback (up), so
# 127.0.0.1 works and nothing else is reachable: no route, no DNS server. It is traced with
# `strace -f -ff -e trace=%network,execve` into OUT_DIR/trace/, and every Python process loads
# hook/sitecustomize.py, which logs audit events into OUT_DIR/audit/. Judge the result with
# check_egress.py.
#
# Name resolution inside the namespace is pinned with private bind mounts: /etc/nsswitch.conf
# says `hosts: files dns` and /etc/resolv.conf points at 127.0.0.1, so any DNS query shows up
# as traffic to port 53 instead of slipping out through a resolver daemon's Unix socket
# (systemd-resolved, nscd, Avahi), which a network namespace alone would not stop.
#
# Nothing on the host changes: the namespace and mounts exist only for this command and vanish
# with it. It needs either unprivileged user namespaces (`unshare -r`) or passwordless sudo
# (GitHub's Ubuntu runners), plus strace, util-linux (unshare, setpriv) and iproute2.
# OPENNAV_EGRESS_NS=userns|sudo forces one; the default tries userns, then sudo.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

if [ "${1:-}" = "--inner" ]; then
  # Running as (namespace) root inside the new network + mount namespaces.
  shift
  out=$1 run_uid=$2 run_gid=$3; shift 3
  ip link set lo up
  mount --bind "$out/etc/resolv.conf" /etc/resolv.conf
  mount --bind "$out/etc/nsswitch.conf" /etc/nsswitch.conf
  links=$(ip -o link show | awk -F': ' '{print $2}' | tr '\n' ' ')
  if [ "$links" != "lo " ]; then
    echo "run-isolated: expected only loopback in the namespace, found: $links" >&2
    exit 97
  fi
  if ip -4 route get 1.1.1.1 >/dev/null 2>&1; then
    echo "run-isolated: the namespace has a route off the machine" >&2
    exit 97
  fi
  printf 'namespace: interfaces=[%s] route-to-internet=none resolver=127.0.0.1 (pinned)\n' "${links% }" >&2
  # sudo may strip PYTHONPATH. Set the hook on the traced command after dropping privileges.
  trace=(strace -f -ff -qq -s 256 -yy -e trace=%network,execve -o "$out/trace/trace"
         -E "PYTHONPATH=$here/hook" -E "OPENNAV_EGRESS_AUDIT_DIR=$out/audit" --)
  if [ "$run_uid" != 0 ] && [ "$(id -u)" = 0 ] && [ "$run_uid" != "$(id -u)" ]; then
    # sudo mode: drop back to the invoking user before running anything under test
    exec setpriv --reuid="$run_uid" --regid="$run_gid" --init-groups -- "${trace[@]}" "$@"
  fi
  exec "${trace[@]}" "$@"
fi

if [ $# -lt 3 ] || [ "$2" != "--" ]; then
  echo "usage: $0 OUT_DIR -- COMMAND [ARGS...]" >&2
  exit 64
fi
out=$(realpath -m "$1"); shift 2
self="$here/$(basename "${BASH_SOURCE[0]}")"
for tool in strace unshare setpriv ip; do
  command -v "$tool" >/dev/null || { echo "run-isolated: $tool is required" >&2; exit 69; }
done
rm -rf "$out/trace" "$out/audit"
mkdir -p "$out/trace" "$out/audit" "$out/etc"
printf 'nameserver 127.0.0.1\noptions timeout:1 attempts:1\n' > "$out/etc/resolv.conf"
cat > "$out/etc/nsswitch.conf" <<'EOF'
passwd:    files
group:     files
shadow:    files
hosts:     files dns
networks:  files
protocols: files
services:  files
ethers:    files
rpc:       files
netgroup:  files
EOF

mode=${OPENNAV_EGRESS_NS:-auto}
if [ "$mode" = auto ]; then
  if unshare --user --map-root-user --net --mount true 2>/dev/null; then mode=userns
  elif sudo -n true 2>/dev/null; then mode=sudo
  else
    echo "run-isolated: needs unprivileged user namespaces or passwordless sudo" >&2
    exit 69
  fi
fi
echo "run-isolated: mode=$mode out=$out" >&2
case $mode in
  userns) exec unshare --user --map-root-user --net --mount -- bash "$self" --inner "$out" 0 0 "$@" ;;
  sudo) exec sudo -n --preserve-env env "PATH=$PATH" unshare --net --mount -- \
          bash "$self" --inner "$out" "$(id -u)" "$(id -g)" "$@" ;;
  *) echo "run-isolated: unknown OPENNAV_EGRESS_NS=$mode" >&2; exit 64 ;;
esac
