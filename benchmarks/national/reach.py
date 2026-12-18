"""Classify failed trips by endpoint: route each endpoint to and from a hub inside the main road network.

    python -m benchmarks.national.reach PKG PAGES TRIPS.csv RESULTS.json OUT.json [--hub LAT,LON] [--max-states N]

RESULTS.json is a `benchmarks.multistate native` result or a list of trip ids (failed ids are taken from it).
An endpoint that cannot reach the hub, or cannot be reached from it, is not in the hub's strongly connected
part of the package at that departure: an island (ferry only), a dead-end or one-way fragment, or a piece cut
off at the package bbox. Each endpoint gets: snap ok/error, out (endpoint -> hub) and in (hub -> endpoint).
"""
from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime
from pathlib import Path


def main(argv=None) -> int:
    from opennav.tiles import SearchLimitError, SnapError, TileStore
    from opennav.tiles.native import NativeTileRouter

    ap = argparse.ArgumentParser()
    ap.add_argument("pkg"); ap.add_argument("pages"); ap.add_argument("trips"); ap.add_argument("results")
    ap.add_argument("out")
    ap.add_argument("--hub", default="39.0997,-94.5786", help="default: Kansas City, MO (central US)")
    ap.add_argument("--max-states", type=int, default=20_000_000)
    ap.add_argument("--cache-bytes", type=int, default=150_000_000)
    a = ap.parse_args(argv)
    res = json.loads(Path(a.results).read_text())
    if isinstance(res, dict):
        ids = [t["id"] for t in res["trips"] if t["status"] != "ok"]
        status = {t["id"]: t["status"] for t in res["trips"]}
    else:
        ids, status = [int(i) for i in res], {}
    trips = {int(r["id"]): r for r in csv.DictReader(open(a.trips, newline=""))}
    store = TileStore(a.pkg)
    router = NativeTileRouter(store, cache_bytes=a.cache_bytes, pages=a.pages, max_states=a.max_states)
    hub = router.snap(*(float(x) for x in a.hub.split(",")))

    def leg(s, d, when):
        try:
            router.search(s, d, when)
            return "ok"
        except SearchLimitError:
            return "limit"
        except Exception as e:                       # noqa: BLE001 - classify, never drop
            return "no_route" if "no route" in str(e) else f"error: {str(e)[:80]}"

    out = []
    for i in ids:
        r = trips[i]
        when = datetime.fromisoformat(r["departure"])
        rec = {"id": i, "status": status.get(i), "class": r.get("class"), "gc_km": float(r.get("gc_km") or 0)}
        for side, lat, lon in (("o", r["origin_lat"], r["origin_lon"]), ("d", r["destination_lat"], r["destination_lon"])):
            e = {"lat": float(lat), "lon": float(lon)}
            try:
                p = router.snap(e["lat"], e["lon"])
            except SnapError as ex:
                e["snap"] = f"error: {str(ex)[:80]}"
                rec[side] = e
                continue
            e["snap"] = "ok"
            e["to_hub"] = leg(p, hub, when)
            e["from_hub"] = leg(hub, p, when)
            rec[side] = e
        try:
            router.search(router.snap(float(r["origin_lat"]), float(r["origin_lon"])),
                          router.snap(float(r["destination_lat"]), float(r["destination_lon"])), when)
            rec["retry_at_max_states"] = "ok"
        except SearchLimitError:
            rec["retry_at_max_states"] = "limit"
        except Exception as e:                       # noqa: BLE001
            rec["retry_at_max_states"] = "no_route" if "no route" in str(e) else f"error: {str(e)[:80]}"
        out.append(rec)
        print(json.dumps(rec), flush=True)
    Path(a.out).write_text(json.dumps({"hub": a.hub, "max_states": a.max_states, "trips": out}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
