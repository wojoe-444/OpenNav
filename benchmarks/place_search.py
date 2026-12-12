#!/usr/bin/env python3
"""Offline benchmark for opennav.places (#75) on synthetic, Overture-shaped data.

Generates N address points and M named places (seeded, no real or private data),
builds the place index, then times index load and a fixed mix of queries
(exact, prefix, token, typo, ambiguous, not-found). Reports wall times, index size,
and the peak RSS of the index build and of load-and-query, each measured in its
own process (Linux, macOS and Windows).

    python benchmarks/place_search.py --addresses 1000000 --places 100000 --out DIR

Nothing is downloaded. Synthetic names are a stand-in: real Overture data has a
different vocabulary and duplicate structure, so treat these numbers as scale
evidence, not accuracy evidence.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from opennav.places import PlaceIndex, build_place_index

STREET_WORDS = ["Peachtree", "Ponce", "Piedmont", "Spring", "Juniper", "Monroe", "Highland", "Briarcliff",
                "Moreland", "Memorial", "Boulevard", "Edgewood", "Dekalb", "Howell Mill", "Northside",
                "Roswell", "Cheshire Bridge", "Lenox", "Clairmont", "Lavista", "Glenwood", "Euclid", "Oak",
                "Maple", "Pine", "Cedar", "Elm", "Magnolia", "Dogwood", "Willow"]
SUFFIX = ["St", "Ave", "Rd", "Dr", "Way", "Ln", "Pkwy", "Blvd", "Ct", "Cir"]
DIRS = ["", " NE", " NW", " SE", " SW"]
CITIES = [("Atlanta", "303"), ("Decatur", "300"), ("Marietta", "300"), ("Smyrna", "300"), ("Sandy Springs", "303")]
BRANDS = ["Waffle Spot", "Corner Coffee", "Green Grocer", "Quick Fuel", "Book Nook", "Pizza Place",
          "Taco Stand", "Bike Works", "Pet Supply", "Hardware Hub"]
NOUNS = ["Park", "Library", "Church", "School", "Market", "Gallery", "Clinic", "Theater", "Diner", "Bakery"]
CATS = ["restaurant", "cafe", "park", "school", "grocery", "gas_station", "library", "clinic"]


def _bbox(lat, lon):
    return {"xmin": lon, "xmax": lon, "ymin": lat, "ymax": lat}


def synth(directory: Path, n_addr: int, n_places: int, seed: int = 75) -> list[str]:
    rng = random.Random(seed)
    streets = sorted({f"{rng.choice(STREET_WORDS)} {w} {rng.choice(SUFFIX)}{rng.choice(DIRS)}"
                      for w in range(4000)} | {f"{s} {x}" for s in STREET_WORDS for x in SUFFIX})
    rows = []
    for i in range(n_addr):
        city, z = rng.choice(CITIES)
        rows.append({"id": f"a{i}", "number": str(rng.randint(1, 9999)), "street": rng.choice(streets),
                     "unit": None, "postcode": f"{z}{rng.randint(0, 99):02d}", "postal_city": city,
                     "address_levels": [{"value": "GA"}, {"value": city}], "country": "US",
                     "bbox": _bbox(33.5 + rng.random() * 0.55, -84.75 + rng.random() * 0.55)})
    pq.write_table(pa.Table.from_pylist(rows), directory / "addresses.parquet")
    addr_sample = [f"{r['number']} {r['street']}" for r in rows[: min(len(rows), 2000): 7]]
    rows = []
    for i in range(n_places):
        city, z = rng.choice(CITIES)
        name = (rng.choice(BRANDS) if rng.random() < 0.2
                else f"{rng.choice(STREET_WORDS)} {rng.choice(NOUNS)} {rng.randint(1, n_places // 10 + 1)}")
        rows.append({"id": f"p{i}", "names": {"primary": name}, "categories": {"primary": rng.choice(CATS)},
                     "confidence": round(rng.random(), 3),
                     "addresses": [{"freeform": None, "locality": city, "postcode": f"{z}01", "region": "GA",
                                    "country": "US"}],
                     "bbox": _bbox(33.5 + rng.random() * 0.55, -84.75 + rng.random() * 0.55)})
    pq.write_table(pa.Table.from_pylist(rows), directory / "places.parquet")
    place_sample = [r["names"]["primary"] for r in rows[: min(len(rows), 2000): 11]]
    return addr_sample + place_sample


def _peak_rss() -> int | None:
    try:
        import resource
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return r if sys.platform == "darwin" else r * 1024
    except ImportError:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]
        c = PMC()
        c.cb = ctypes.sizeof(PMC)
        k32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
            return None
        return int(c.PeakWorkingSetSize)
    except Exception:
        return None


def query_phase(index: Path, queries: list[str]) -> dict:
    """Load the index and run the queries; run in a fresh process so its peak RSS is its own."""
    t = time.perf_counter()
    idx = PlaceIndex.load(index)
    t_load = time.perf_counter() - t
    statuses: dict[str, int] = {}
    lat, first = [], []
    for q in queries:
        t = time.perf_counter()
        r = idx.search(q)
        lat.append((time.perf_counter() - t) * 1000)
        statuses[r.status] = statuses.get(r.status, 0) + 1
        first.append(r.to_dict())
    # Determinism: a second pass must return identical results.
    deterministic = [idx.search(q).to_dict() for q in queries] == first
    lat.sort()
    return {"load_s": round(t_load, 2), "queries": len(queries), "statuses": statuses,
            "deterministic_repeat": deterministic,
            "query_ms": {"p50": round(statistics.median(lat), 3),
                         "p95": round(lat[max(0, int(len(lat) * 0.95) - 1)], 3), "max": round(lat[-1], 3)},
            "load_and_query_peak_rss_bytes": _peak_rss()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--addresses", type=int, default=200_000)
    ap.add_argument("--places", type=int, default=50_000)
    ap.add_argument("--out", type=Path, help="work directory (default: a temporary one)")
    ap.add_argument("--query-phase", type=Path, metavar="WORKDIR", help=argparse.SUPPRESS)
    ap.add_argument("--build-phase", type=Path, metavar="WORKDIR", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.build_phase:
        t = time.perf_counter()
        _, stats = build_place_index(directory=args.build_phase)
        print(json.dumps({"addresses": stats.addresses, "places": stats.places, "skipped": stats.skipped,
                          "build_s": round(time.perf_counter() - t, 2), "build_peak_rss_bytes": _peak_rss()}))
        return 0
    if args.query_phase:
        queries = json.loads((args.query_phase / "queries.json").read_text(encoding="utf-8"))
        print(json.dumps(query_phase(args.query_phase / "place_index.parquet", queries)))
        return 0
    work = args.out or Path(tempfile.mkdtemp(prefix="opennav-places-"))
    work.mkdir(parents=True, exist_ok=True)

    t = time.perf_counter()
    sample = synth(work, args.addresses, args.places)
    t_synth = time.perf_counter() - t
    extra = ["Quick Fuel", "quick fu", "fuel quick", "Corner Cofee", "Zzyzx Diner", "1 Nowhere Ln"]
    (work / "queries.json").write_text(json.dumps(sample + extra), encoding="utf-8")

    def phase(flag: str) -> dict:
        proc = subprocess.run([sys.executable, __file__, flag, str(work)], capture_output=True, text=True, check=True)
        return json.loads(proc.stdout)

    built = phase("--build-phase")
    queried = phase("--query-phase")
    report = {
        **built, "synth_s": round(t_synth, 2),
        "index_bytes": (work / "place_index.parquet").stat().st_size,
        "source_bytes": sum((work / f).stat().st_size for f in ("addresses.parquet", "places.parquet")),
        **queried,
        "python": platform.python_version(), "platform": platform.platform(), "cpus": os.cpu_count(),
    }
    print(json.dumps(report, indent=2))
    return 0 if report["deterministic_repeat"] else 1


if __name__ == "__main__":
    sys.exit(main())
