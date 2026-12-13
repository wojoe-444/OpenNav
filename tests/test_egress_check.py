"""The egress verdict logic of scripts/egress/check_egress.py (#80), on recorded trace lines.

The isolated, traced run itself is Linux-only and lives in .github/workflows/offline-egress.yml.
These tests pin what the checker calls an attempt, so a parser change can't silently turn a
real DNS query or outbound connect into a pass. Pure text processing: no network, any OS.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "egress" / "check_egress.py"
spec = importlib.util.spec_from_file_location("check_egress", SCRIPT)
ce = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ce)

LOOP_CONNECT = 'connect(5<TCP:[2032]>, {sa_family=AF_INET, sin_port=htons(51859), sin_addr=inet_addr("127.0.0.1")}, 16) = -1 EINPROGRESS (Operation now in progress)'
LOOP_BIND6 = 'bind(4<TCPv6:[9979]>, {sa_family=AF_INET6, sin6_port=htons(0), sin6_flowinfo=htonl(0), inet_pton(AF_INET6, "::1", &sin6_addr), sin6_scope_id=0}, 28) = 0'
DNS_LOOPBACK = 'connect(4<UDP:[22035]>, {sa_family=AF_INET, sin_port=htons(53), sin_addr=inet_addr("127.0.0.1")}, 16) = 0'
OUT4 = 'connect(4<TCP:[22036]>, {sa_family=AF_INET, sin_port=htons(9), sin_addr=inet_addr("192.0.2.1")}, 16) = -1 ENETUNREACH (Network is unreachable)'
OUT6_SEND = 'sendto(4<UDPv6:[22037]>, "x", 1, 0, {sa_family=AF_INET6, sin6_port=htons(9), sin6_flowinfo=htonl(0), inet_pton(AF_INET6, "2001:db8::1", &sin6_addr), sin6_scope_id=0}, 28) = -1 ENETUNREACH (Network is unreachable)'
MAPPED_OUT = 'connect(3, {sa_family=AF_INET6, sin6_port=htons(443), sin6_flowinfo=htonl(0), inet_pton(AF_INET6, "::ffff:93.184.216.34", &sin6_addr), sin6_scope_id=0}, 28) = -1 ENETUNREACH (Network is unreachable)'
MAPPED_LOOP = 'connect(3, {sa_family=AF_INET6, sin6_port=htons(80), sin6_flowinfo=htonl(0), inet_pton(AF_INET6, "::ffff:127.0.0.1", &sin6_addr), sin6_scope_id=0}, 28) = 0'
BIND_ANY = 'bind(3<TCP:[1]>, {sa_family=AF_INET, sin_port=htons(8765), sin_addr=inet_addr("0.0.0.0")}, 16) = 0'
RESOLVED = 'connect(3, {sa_family=AF_UNIX, sun_path="/run/systemd/resolve/io.systemd.Resolve"}, 42) = 0'
NSCD_MISSING = 'connect(5<UNIX-STREAM:[18518]>, {sa_family=AF_UNIX, sun_path="/var/run/nscd/socket"}, 110) = -1 ENOENT (No such file or directory)'
NSCD_UP = 'connect(5<UNIX-STREAM:[18518]>, {sa_family=AF_UNIX, sun_path="/var/run/nscd/socket"}, 110) = 0'
RAW = "socket(AF_PACKET, SOCK_RAW, htons(ETH_P_ALL)) = 3"
NETLINK = "sendto(3<NETLINK:[1]>, [{nlmsg_len=20, nlmsg_type=RTM_GETADDR}], 20, 0, {sa_family=AF_NETLINK, nl_pid=0, nl_groups=00000000}, 12) = 20"


def kinds(*lines):
    rep = ce.Report()
    for line in lines:
        ce.check_trace_line(line, "test", rep)
    return sorted(v["kind"] for v in rep.violations), rep


def test_browser_probe_classification_is_narrow_and_opt_in():
    probe = ('connect(18<UDPv6:[18423]>, {sa_family=AF_INET6, sin6_port=htons(443), '
             'sin6_flowinfo=htonl(0), inet_pton(AF_INET6, "2001:4860:4860::8888", &sin6_addr), '
             'sin6_scope_id=0}, 28) = -1 ENETUNREACH (Network is unreachable)')
    route = "socket(AF_NETLINK, SOCK_RAW, NETLINK_ROUTE) = 36<NETLINK:[19115]>"
    device = "socket(AF_NETLINK, SOCK_RAW|SOCK_CLOEXEC|SOCK_NONBLOCK, NETLINK_KOBJECT_UEVENT) = 45"
    assert kinds(probe, route, device)[0] == ["inet", "raw", "raw"]
    rep = ce.Report()
    for line in (probe, route, device):
        ce.check_trace_line(line, "chrome", rep, browser=True)
    assert not rep.violations
    assert rep.observed["browser_blocked_ipv6_probe"] == 1
    assert rep.observed["browser_kernel_socket"] == 2
    for line in (probe.split(" = ")[0] + " = 0", probe.replace("ENETUNREACH", "EPERM"),
                 probe.replace("UDPv6", "TCPv6"), probe.replace("8888", "8889"),
                 probe.replace("443", "53"), probe.replace("connect(", "sendto("),
                 RAW, route.replace("NETLINK_ROUTE", "NETLINK_GENERIC")):
        rep = ce.Report()
        ce.check_trace_line(line, "chrome", rep, browser=True)
        assert rep.violations, line


def test_loopback_traffic_is_allowed_and_counted():
    found, rep = kinds(LOOP_CONNECT, LOOP_BIND6, MAPPED_LOOP, NSCD_MISSING, NETLINK)
    assert found == []
    assert rep.observed["connect_loopback"] == 2 and rep.observed["bind_loopback"] == 1


@pytest.mark.parametrize("line,kind", [
    (DNS_LOOPBACK, "dns"),   # the pinned resolver is on loopback: port 53 is still a DNS attempt
    (OUT4, "inet"),          # failed attempts count
    (OUT6_SEND, "inet"),
    (MAPPED_OUT, "inet"),
    (BIND_ANY, "listen"),
    (RESOLVED, "dns"),       # a resolver daemon would carry the lookup out of the namespace
    (NSCD_UP, "dns"),
    (RAW, "raw"),
])
def test_attempts_are_violations(line, kind):
    assert kinds(line)[0] == [kind]


@pytest.mark.parametrize("event,args,kind", [
    ("socket.getaddrinfo", ["egress-control.invalid", 443, 0, 0, 0], "dns"),
    ("socket.getaddrinfo", ["192.0.2.1", 9, 0, 0, 0], "inet"),
    ("socket.gethostbyname", ["example.org"], "dns"),
    ("socket.connect", [{"socket": True}, ["203.0.113.5", 443]], "inet"),
    ("socket.sendto", [{"socket": True}, ["127.0.0.1", 53]], "dns"),
    ("socket.bind", [{"socket": True}, ["0.0.0.0", 8765]], "listen"),
    ("urllib.Request", ["https://tile.openstreetmap.org/1/1/1.png", None, {}, "GET"], "http"),
    ("http.client.connect", [{}, "api.example.com", 443], "http"),
    ("webbrowser.open", ["https://example.org/"], "http"),
])
def test_python_audit_attempts(event, args, kind):
    rep = ce.Report()
    ce.check_audit_event({"pid": 1, "event": event, "args": args, "argv": ["x"]}, rep)
    assert [v["kind"] for v in rep.violations] == [kind]


@pytest.mark.parametrize("event,args", [
    ("socket.getaddrinfo", ["127.0.0.1", 8765, 0, 0, 0]),
    ("socket.getaddrinfo", ["localhost", 8765, 0, 0, 0]),
    ("socket.getaddrinfo", [None, 0, 0, 0, 0]),
    ("socket.gethostbyaddr", ["127.0.0.1"]),
    ("socket.connect", [{"socket": True}, ["::1", 8765, 0, 0]]),
    ("socket.connect", [{"socket": True}, "/run/user/1000/bus"]),
    ("socket.bind", [{"socket": True}, ["127.0.0.1", 0]]),
    ("urllib.Request", ["http://127.0.0.1:8765/api/health", None, {}, "GET"]),
    ("http.client.connect", [{}, "127.0.0.1", 8765]),
])
def test_python_audit_loopback_is_allowed(event, args):
    rep = ce.Report()
    ce.check_audit_event({"pid": 1, "event": event, "args": args, "argv": ["x"]}, rep)
    assert rep.violations == []


def _trace_dir(tmp_path, lines, argv='"/venv/bin/opennav", "route"'):
    d = tmp_path / "trace"
    d.mkdir(parents=True)
    (d / "trace.101").write_text(f'execve("/venv/bin/opennav", [{argv}], 0x7ffd /* 20 vars */) = 0\n'
                                 + "\n".join(lines) + "\n")
    return d


def test_main_passes_clean_trace_and_fails_dirty_one(tmp_path, capsys):
    clean = _trace_dir(tmp_path / "a", [LOOP_CONNECT, 'bind(3, {sa_family=AF_INET, sin_port=htons(0), sin_addr=inet_addr("127.0.0.1")}, 16) = 0'])
    assert ce.main([str(clean), "--require-loopback"]) == 0
    dirty = _trace_dir(tmp_path / "b", [DNS_LOOPBACK, OUT4])
    report = tmp_path / "r.json"
    assert ce.main([str(dirty), "--report", str(report)]) == 1
    data = json.loads(report.read_text())
    assert data["violation_kinds"] == {"dns": 1, "inet": 1}
    assert "opennav route" in data["violations"][0]["where"]  # attributed to the command
    assert "VIOLATION [dns]" in capsys.readouterr().out


def test_control_mode_fails_when_the_detector_is_blind(tmp_path):
    blind = _trace_dir(tmp_path / "a", [LOOP_CONNECT])
    assert ce.main([str(blind), "--expect", "dns,inet"]) == 1
    seen = _trace_dir(tmp_path / "b", [DNS_LOOPBACK, OUT4])
    assert ce.main([str(seen), "--expect", "dns,inet"]) == 0


def test_empty_trace_or_missing_hook_fails(tmp_path):
    (tmp_path / "trace").mkdir()
    assert ce.main([str(tmp_path / "trace")]) == 1
    ok = _trace_dir(tmp_path / "x", [LOOP_CONNECT])
    (tmp_path / "audit").mkdir()
    assert ce.main([str(ok), "--audit-dir", str(tmp_path / "audit")]) == 1  # no audit records
    assert ce.main([str(ok), "--require-loopback"]) == 1  # connect seen, no bind


def test_audit_hook_records_events(tmp_path):
    """hook/sitecustomize.py writes one JSON line per network event and never blocks."""
    import subprocess
    import sys
    hook = SCRIPT.parent / "hook"
    env = {"PYTHONPATH": str(hook), "OPENNAV_EGRESS_AUDIT_DIR": str(tmp_path), "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")}
    code = "import socket\ntry:\n    socket.getaddrinfo('127.0.0.1', 1)\nexcept OSError:\n    pass\n"
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=60)
    records = [json.loads(line) for p in tmp_path.glob("audit-*.jsonl") for line in p.read_text().splitlines()]
    assert any(r["event"] == "socket.getaddrinfo" and r["args"][0] == "127.0.0.1" for r in records)
