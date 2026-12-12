#!/usr/bin/env python3
"""Stand-in for `opennav batch INPUT OUTPUT` used to smoke-test the harness. Not a router.

Streams the input CSV and writes id,distance_m,duration_s,error using haversine * 1.3 at 22 m/s.
Rows with out-of-range or unparseable coordinates get an error row. --fault injects defects the
harness validator must catch.
"""
from __future__ import annotations

import argparse
import csv
import math
import sys

R = 6_371_008.8


def haversine_m(la1: float, lo1: float, la2: float, lo2: float) -> float:
    p1, p2 = math.radians(la1), math.radians(la2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lo2 - lo1) / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--fault", choices=["none", "nan", "swap", "drop", "silent-invalid"], default="none")
    args = ap.parse_args(argv)
    with open(args.input, newline="", encoding="utf-8") as fi, \
            open(args.output, "w", newline="", encoding="utf-8") as fo:
        rd, w = csv.reader(fi), csv.writer(fo)
        next(rd)
        w.writerow(["id", "distance_m", "duration_s", "error"])
        for n, row in enumerate(rd, 1):
            rid = row[0]
            if args.fault == "drop" and n == 3:
                continue
            if args.fault == "swap" and n == 4:
                rid = "t-wrong"
            try:
                la1, lo1, la2, lo2 = (float(x) for x in row[1:5])
                if not all(-90 <= x <= 90 for x in (la1, la2)) or not all(-180 <= x <= 180 for x in (lo1, lo2)):
                    raise ValueError("coordinate out of range")
            except ValueError as exc:
                if args.fault == "silent-invalid":
                    w.writerow([rid, "0.0", "0.0", ""])
                else:
                    w.writerow([rid, "", "", f"invalid_input: {exc}"])
                continue
            d = haversine_m(la1, lo1, la2, lo2) * 1.3
            if args.fault == "nan" and n == 2:
                w.writerow([rid, "nan", "inf", ""])
            else:
                w.writerow([rid, f"{d:.1f}", f"{d / 22.0:.1f}", ""])
    return 0


if __name__ == "__main__":
    sys.exit(main())
