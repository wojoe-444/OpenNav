#!/usr/bin/env python3
"""Judge an egress trace: did anything try to reach beyond loopback or resolve a name? (#80)

    check_egress.py TRACE_DIR [--audit-dir DIR] [--report out.json] [--require-loopback]
    check_egress.py TRACE_DIR --expect dns,inet     # a control run: these attempts MUST be seen

TRACE_DIR holds `strace -ff -o TRACE_DIR/trace` output (one file per process, traced with
`-e trace=%network,execve -yy`). The audit dir holds the JSON lines written by
`hook/sitecustomize.py`. Both are read; neither run is repeated here.

An attempt counts whether or not it succeeded: in the isolated namespace every non-loopback
connect fails, so success would only hide what we are looking for.

Violations (exit 1 unless they were expected):
  inet     connect/sendto/sendmsg to an IPv4/IPv6 address outside loopback
  dns      anything addressed to port 53 (even on loopback, where the resolver points), a
           connect to the systemd-resolved or Avahi sockets, a successful connect to nscd, or
           a Python name lookup for anything but a loopback name or literal
  listen   a bind to a non-loopback address (e.g. 0.0.0.0): the viewer must stay on 127.0.0.1
  raw      a raw or packet socket
  http     a Python HTTP request or browser launch for a non-loopback URL or host
Everything else (loopback traffic, Unix sockets, netlink, subprocesses) is counted in the
report so a reviewer can see what was observed.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

KINDS = ("inet", "dns", "listen", "raw", "http")
LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
# Unix sockets that resolve names for the caller (they would carry a lookup out of the namespace).
RESOLVER_SOCKETS = ("/run/systemd/resolve/", "/var/run/systemd/resolve/", "/run/avahi-daemon/",
                    "/var/run/avahi-daemon/")
NSCD_SOCKETS = ("/var/run/nscd/socket", "/run/nscd/socket")

_CALL = re.compile(r"^(?P<name>\w+)\((?P<rest>.*)$")
_RESULT = re.compile(r"\)\s+=\s+(?P<ret>-?\d+|\?)(?:\s+(?P<err>E[A-Z0-9]+))?")
_INET4 = re.compile(r'sa_family=AF_INET, sin_port=htons\((?P<port>\d+)\), sin_addr=inet_addr\("(?P<addr>[^"]+)"\)')
_INET6 = re.compile(r'sa_family=AF_INET6, sin6_port=htons\((?P<port>\d+)\).*?inet_pton\(AF_INET6, "(?P<addr>[^"]+)"')
_UNIX = re.compile(r'sa_family=AF_UNIX, sun_path=(?P<abstract>@?)"(?P<path>[^"]*)"')
_FAMILY = re.compile(r"sa_family=(?P<fam>AF_\w+)")
_EXECVE = re.compile(r'^execve\("(?P<path>[^"]*)", \[(?P<argv>.*?)\](?:, | \.\.\.)')
_ADDRESSED = {"connect", "sendto", "sendmsg", "sendmmsg", "bind"}


def is_loopback(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _is_ip(host) -> bool:
    try:
        ipaddress.ip_address(str(host).strip("[]").split("%")[0])
        return True
    except ValueError:
        return False


def _loopback_host(host) -> bool:
    if host is None or host == "" or host == b"":
        return True
    if isinstance(host, bytes):
        host = host.decode("latin-1")
    host = str(host).strip("[]").rstrip(".").lower()
    return host in LOOPBACK_NAMES or is_loopback(host)


class Report:
    def __init__(self):
        self.violations: list[dict] = []
        self.observed: Counter = Counter()
        self.processes: dict[str, str] = {}
        self.unix_paths: Counter = Counter()
        self.lookups: Counter = Counter()
        self.trace_files = 0
        self.audit_files = 0

    def bad(self, kind: str, where: str, detail: str) -> None:
        self.violations.append({"kind": kind, "where": where, "detail": detail[:400]})

    def to_dict(self) -> dict:
        kinds = Counter(v["kind"] for v in self.violations)
        return {"trace_files": self.trace_files, "audit_files": self.audit_files,
                "violations": self.violations, "violation_kinds": dict(kinds),
                "observed": dict(self.observed), "unix_socket_paths": dict(self.unix_paths),
                "python_lookups": dict(self.lookups), "processes": self.processes}


# ------------------------------------------------------------------ strace

def check_trace_line(line: str, where: str, rep: Report, *, browser=False) -> None:
    m = _CALL.match(line)
    if not m:
        return
    name, rest = m.group("name"), m.group("rest")
    res = _RESULT.search(rest)
    ok = bool(res and res.group("ret") not in ("?",) and not res.group("ret").startswith("-"))
    if name == "socket":
        rep.observed["socket"] += 1
        if browser and re.match(r"AF_NETLINK, SOCK_RAW(?:\|SOCK_\w+)*, NETLINK_(?:ROUTE|KOBJECT_UEVENT)\)", rest):
            rep.observed["browser_kernel_socket"] += 1
        elif "SOCK_RAW" in rest or "AF_PACKET" in rest:
            rep.bad("raw", where, line)
        return
    if name not in _ADDRESSED:
        return
    call = "bind" if name == "bind" else "send" if name.startswith("send") else "connect"
    for rx, fam in ((_INET4, "inet4"), (_INET6, "inet6")):
        for a in rx.finditer(rest):
            addr, port = a.group("addr"), int(a.group("port"))
            loop = is_loopback(addr)
            if port == 53 and call != "bind":
                rep.bad("dns", where, line)
            elif call == "bind":
                if loop:
                    rep.observed["bind_loopback"] += 1
                else:
                    rep.bad("listen", where, line)
            elif loop:
                rep.observed[f"{call}_loopback"] += 1
            elif (browser and name == "connect" and re.match(r"\d+<UDPv6:", rest)
                  and (addr, port) == ("2001:4860:4860::8888", 443)
                  and res and res["ret"] == "-1" and res["err"] == "ENETUNREACH"):
                # Chrome checks IPv6 reachability with a UDP connect (no datagram).
                # Count only the failed route check. Any send or successful connect fails.
                rep.observed["browser_blocked_ipv6_probe"] += 1
            elif addr in ("0.0.0.0", "::") and call == "connect":
                rep.observed[f"{call}_unspecified"] += 1  # the local host; never leaves the machine
            else:
                rep.bad("inet", where, line)
            rep.observed[f"{call}_{fam}"] += 1
    for u in _UNIX.finditer(rest):
        path = ("@" if u.group("abstract") else "") + u.group("path")
        rep.unix_paths[path] += 1
        rep.observed[f"{call}_unix"] += 1
        if path.startswith(RESOLVER_SOCKETS):
            rep.bad("dns", where, line)
        elif path in NSCD_SOCKETS and ok and call == "connect":
            rep.bad("dns", where, line + "  (nscd answered: lookups may leave the namespace)")
    for f in _FAMILY.finditer(rest):
        if f.group("fam") not in ("AF_INET", "AF_INET6", "AF_UNIX", "AF_UNSPEC"):
            rep.observed[f"{call}_{f.group('fam')}"] += 1


def read_traces(trace_dir: Path, rep: Report, *, browser=False) -> None:
    for p in sorted(trace_dir.glob("trace*")):
        rep.trace_files += 1
        pid = p.suffix.lstrip(".") or p.name
        label = pid
        for line in p.read_text(errors="replace").splitlines():
            e = _EXECVE.match(line)
            if e and line.rstrip().endswith("= 0"):
                argv = re.findall(r'"((?:[^"\\]|\\.)*)"', e.group("argv"))
                label = f"{pid} {' '.join(argv)[:160]}"
                rep.processes[pid] = label
                rep.observed["execve"] += 1
                continue
            check_trace_line(line, label, rep, browser=browser)


# ------------------------------------------------------------------ Python audit events

def _addr_host(addr):
    if isinstance(addr, (list, tuple)) and addr:
        return addr[0], (addr[1] if len(addr) > 1 else None)
    return addr, None


def check_audit_event(rec: dict, rep: Report) -> None:
    ev, args = rec.get("event"), rec.get("args") or []
    where = f"{rec.get('pid')} {' '.join(map(str, rec.get('argv') or []))[:160]} [{ev}]"
    rep.observed[f"audit:{ev}"] += 1
    if ev in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        host = args[0] if args else None
        rep.lookups[str(host)] += 1
        if not _loopback_host(host):
            # an address literal needs no DNS query, but it names a non-loopback target
            rep.bad("inet" if _is_ip(host) else "dns", where, f"{ev}({host!r})")
    elif ev == "socket.getnameinfo":
        host, _ = _addr_host(args[0] if args else None)
        if not _loopback_host(host):
            rep.bad("dns", where, f"{ev}({args!r})")
    elif ev in ("socket.connect", "socket.sendto", "socket.sendmsg", "socket.bind"):
        addr = args[1] if len(args) > 1 else None
        if isinstance(addr, str):  # AF_UNIX path
            rep.unix_paths[addr] += 1
            return
        host, port = _addr_host(addr)
        if isinstance(host, str) and host.startswith("/"):
            return
        if ev == "socket.bind":
            if not _loopback_host(host):
                rep.bad("listen", where, f"bind({addr!r})")
        elif port == 53:
            rep.bad("dns", where, f"{ev}({addr!r})")
        elif not _loopback_host(host):
            rep.bad("inet", where, f"{ev}({addr!r})")
    elif ev in ("urllib.Request", "webbrowser.open"):
        url = str(args[0]) if args else ""
        if not _loopback_host(urlsplit(url).hostname):
            rep.bad("http", where, f"{ev}({url!r})")
    elif ev == "http.client.connect":
        host = args[1] if len(args) > 1 else None
        if not _loopback_host(host):
            rep.bad("http", where, f"{ev}({host!r})")


def read_audit(audit_dir: Path, rep: Report) -> None:
    for p in sorted(audit_dir.glob("audit-*.jsonl")):
        rep.audit_files += 1
        for line in p.read_text(errors="replace").splitlines():
            try:
                check_audit_event(json.loads(line), rep)
            except (ValueError, TypeError):
                rep.observed["audit:unreadable"] += 1


# ------------------------------------------------------------------ main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("trace_dir", type=Path)
    ap.add_argument("--audit-dir", type=Path)
    ap.add_argument("--browser", action="store_true", help="count Chrome kernel sockets and blocked IPv6 probes separately")
    ap.add_argument("--report", type=Path, help="write the full report as JSON")
    ap.add_argument("--expect", default="", help="control run: comma-separated kinds that must be detected")
    ap.add_argument("--require-loopback", action="store_true",
                    help="fail unless loopback traffic was observed (proves the trace saw the viewer)")
    ap.add_argument("--min-processes", type=int, default=1, help="fail if fewer traced processes ran")
    a = ap.parse_args(argv)

    rep = Report()
    read_traces(a.trace_dir, rep, browser=a.browser)
    if a.audit_dir:
        read_audit(a.audit_dir, rep)
    if a.report:
        a.report.write_text(json.dumps(rep.to_dict(), indent=2))

    kinds = Counter(v["kind"] for v in rep.violations)
    print(f"trace files (one per process or thread): {rep.trace_files}, "
          f"processes started: {rep.observed['execve']}, audited Python processes: {rep.audit_files}")
    print("observed: " + ", ".join(f"{k}={v}" for k, v in sorted(rep.observed.items())))
    if rep.lookups:
        print("python name lookups: " + ", ".join(f"{k}={v}" for k, v in sorted(rep.lookups.items())))
    problems: list[str] = []
    if rep.trace_files < a.min_processes or rep.observed["execve"] < 1:
        problems.append(f"the trace is empty or incomplete ({rep.trace_files} files): strace did not observe the run")
    if a.audit_dir and rep.audit_files == 0:
        problems.append("no Python audit records: the audit hook was not loaded")
    if a.require_loopback and not (rep.observed["connect_loopback"] and rep.observed["bind_loopback"]):
        problems.append("no loopback connect/bind observed: the viewer traffic was not traced")
    expected = {k for k in a.expect.split(",") if k}
    unknown = expected - set(KINDS)
    if unknown:
        problems.append(f"unknown --expect kinds: {sorted(unknown)}")
    if expected:
        for k in sorted(expected):
            print(f"control: {k} attempts detected: {kinds.get(k, 0)}")
            if not kinds.get(k):
                problems.append(f"control: expected {k} attempts were NOT detected (the detector is blind)")
    else:
        for v in rep.violations[:50]:
            print(f"VIOLATION [{v['kind']}] {v['where']}: {v['detail']}")
        if rep.violations:
            problems.append(f"{len(rep.violations)} outbound or DNS attempts: {dict(kinds)}")
    for p in problems:
        print(f"FAIL: {p}", file=sys.stderr)
    if not problems:
        print("PASS: " + ("every expected attempt was detected" if expected
                          else "no browser violations beyond separately counted local probes" if a.browser
                          else "no outbound connection or DNS attempt"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
