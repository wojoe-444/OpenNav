#!/usr/bin/env python3
"""Negative control for the egress check (#80): deliberately try to go online.

    run-isolated.sh OUT -- python scripts/egress/control.py WORK_DIR
    check_egress.py OUT/trace --audit-dir OUT/audit --expect dns,inet,http

If check_egress.py does not flag these attempts, a clean result from workflows.py would mean
nothing. Every attempt targets reserved names and documentation addresses (RFC 2606 `.invalid`,
RFC 5737 192.0.2.0/24, RFC 3849 2001:db8::/32) and runs in the isolated namespace, so nothing
can leave the machine either way. It also runs the one OpenNav command that is meant to use the
network, `opennav region download`, to show the documented exception is seen too and fails
cleanly offline without touching the data dir.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path


def attempt(what, fn):
    try:
        fn()
        print(f"control: {what}: no error (unexpected in the isolated namespace)")
    except OSError as e:
        print(f"control: {what}: {type(e).__name__}: {e}")


def main() -> int:
    work = Path(sys.argv[1]).resolve()
    work.mkdir(parents=True, exist_ok=True)

    attempt("DNS lookup of egress-control.invalid", lambda: socket.getaddrinfo("egress-control.invalid", 443))

    def tcp4():
        with socket.create_connection(("192.0.2.1", 9), timeout=2):
            pass
    attempt("TCP connect to 192.0.2.1:9", tcp4)

    def udp6():
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.sendto(b"x", ("2001:db8::1", 9))
    attempt("UDP send to [2001:db8::1]:9", udp6)

    attempt("HTTP GET http://egress-control.invalid/",
            lambda: urllib.request.urlopen("http://egress-control.invalid/", timeout=2))

    # The documented exception: the explicit download command. Offline it must fail cleanly.
    data = work / "data"
    env = dict(os.environ, OPENNAV_DATA_DIR=str(data))
    opennav = str(Path(sys.executable).parent / "opennav")
    p = subprocess.run([opennav, "region", "download", "atlanta"], capture_output=True, text=True,
                       env=env, cwd=work, timeout=300)
    print(f"control: opennav region download atlanta -> exit {p.returncode}: {p.stderr.strip()[-300:]}")
    leftovers = [str(x.relative_to(data)) for x in data.rglob("*")] if data.exists() else []
    ok = p.returncode != 0 and "Traceback" not in p.stderr and not any(
        x.endswith((".parquet", ".pkl")) for x in leftovers)
    print(f"control: download left {leftovers or 'nothing'} in the data dir")
    if not ok:
        print("control: FAIL: the offline download did not fail cleanly", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
