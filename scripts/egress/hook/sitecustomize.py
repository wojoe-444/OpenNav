"""Records network-related Python audit events for the egress check (#80). Observes only.

Put this directory on PYTHONPATH and set OPENNAV_EGRESS_AUDIT_DIR. Every Python process then
appends one JSON line per event to `<dir>/audit-<pid>.jsonl`: socket creation, connects, binds,
sends with an address, name lookups, `urllib`/`http.client` requests, `webbrowser.open` and
subprocess launches. `scripts/egress/check_egress.py` judges the records; this hook never
blocks or changes anything, so the code under test behaves as it would for a user. The OS-level
trace (strace) is the primary detector; these records add the host names Python asked for.
"""
import os
import sys

_DIR = os.environ.get("OPENNAV_EGRESS_AUDIT_DIR")

_EVENTS = {
    "socket.__new__", "socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg",
    "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo",
    "socket.gethostname", "urllib.Request", "http.client.connect", "webbrowser.open",
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
}


def _plain(value, depth=0):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, bytes):
        return value[:200].decode("latin-1")
    if isinstance(value, (tuple, list)) and depth < 3:
        return [_plain(v, depth + 1) for v in list(value)[:20]]
    if isinstance(value, dict) and depth < 3:
        return {str(k): _plain(v, depth + 1) for k, v in list(value.items())[:20]}
    try:  # a socket object: family/type are what matter
        fam, typ = getattr(value, "family", None), getattr(value, "type", None)
        if fam is not None:
            return {"socket": True, "family": int(fam), "type": int(typ)}
    except Exception:
        pass
    return repr(value)[:200]


if _DIR:
    import json

    _path = os.path.join(_DIR, f"audit-{os.getpid()}.jsonl")
    _busy = False

    def _hook(event, args):
        global _busy
        if _busy or event not in _EVENTS:
            return
        _busy = True  # the write below raises its own (ignored) audit events
        try:
            line = json.dumps({"pid": os.getpid(), "event": event, "args": _plain(args),
                               "argv": sys.argv[:6]})
            fd = os.open(_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                os.write(fd, (line + "\n").encode())
            finally:
                os.close(fd)
        except Exception:
            pass
        finally:
            _busy = False

    sys.addaudithook(_hook)
