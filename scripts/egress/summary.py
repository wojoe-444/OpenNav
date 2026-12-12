#!/usr/bin/env python3
"""Markdown summary of an egress run, for $GITHUB_STEP_SUMMARY (#80).

    summary.py RESULTS.json MAIN_REPORT.json [CONTROL_REPORT.json] [BROWSER_REPORT.json]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def load(p):
    return json.loads(Path(p).read_text()) if p and Path(p).is_file() else None


def main(argv: list[str]) -> int:
    results, main_rep = load(argv[0]), load(argv[1])
    control = load(argv[2]) if len(argv) > 2 else None
    browser = load(argv[3]) if len(argv) > 3 else None
    out = []
    if results:
        out += [f"### Installed-wheel workflows, egress blocked (Python {results['python']})", "",
                "| Step | Result | Time | Detail |", "|---|---|---:|---|"]
        for s in results["steps"]:
            detail = (s.get("detail") or s.get("error") or "").replace("|", "\\|").replace("\n", " ")[:220]
            out.append(f"| {s['step']} | {'pass' if s['ok'] else '**FAIL**'} | {s['seconds']:.2f} s | {detail} |")
        out += ["", f"{results['cli_commands']} CLI runs in {results['seconds']} s; "
                f"peak RSS {round(results['peak_rss_mb'] or 0)} MB.", ""]
    for title, rep in (("Workflows", main_rep), ("Viewer in headless Chrome", browser)):
        if not rep:
            continue
        kinds = rep["violation_kinds"] or "none"
        obs = rep["observed"]
        out += [f"**{title} trace:** {obs.get('execve', 0)} processes, {rep['trace_files']} trace files; "
                f"violations: **{kinds}**; loopback connects {obs.get('connect_loopback', 0)}, "
                f"loopback binds {obs.get('bind_loopback', 0)}.", ""]
        if rep is browser:
            out += [f"Chrome recorded {obs.get('browser_blocked_ipv6_probe', 0)} blocked IPv6 route probes "
                    f"and {obs.get('browser_kernel_socket', 0)} local kernel sockets.", ""]
    if control:
        out += [f"**Negative control:** detected {control['violation_kinds']} "
                "(deliberate DNS, IPv4, IPv6 and HTTP attempts plus `opennav region download`).", ""]
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
