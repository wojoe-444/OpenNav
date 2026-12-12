#!/usr/bin/env python3
"""Drive every user-facing OpenNav workflow from an installed wheel, on synthetic data (#80).

    python scripts/egress/workflows.py WORK_DIR [--results results.json]

Run it with the Python of a venv that has the opennav wheel installed, from outside the
checkout, normally inside scripts/egress/run-isolated.sh (egress blocked, everything traced).
It refuses to run against a source checkout. Every step asserts the workflow's real result, so
"no network attempt" can't pass just because a step quietly failed. The steps, in order:

  import        import every opennav module; `opennav --help` and every subcommand's --help
  missing-maps  with an empty data dir: route, address route, sweep, batch, isochrone, nav.open
                and the region commands stop with setup instructions and never download
  online-opt-in `--provider google` without a key refuses before making any request
  build         write a generated region (roads + address points) and let the first route
                build its graph from the local files
  route         CLI route (text and JSON, --json/--geojson/--map outputs), Python API route
  geocode       local address lookups through the CLI and the Python API
  batch         a CSV of coordinate pairs, streaming and with --group-window, same answers
  maps          the standalone HTML map and Trip.map() reference no remote URL
  sweep         departure sweep
  isochrone     drive-time bands to a GeoJSON file
  region        `region list/inspect` see the generated region (offline)
  viewer        `opennav serve` on 127.0.0.1: the bundled app, its assets, /api/health,
                /api/cases and an isochrone request, all over loopback
  native        the bundled Rust extension (#97), including a real routing call
  remove        `region remove --yes` deletes it and routing is back to "missing maps"

The roads are a generated 6 x 4.5 km street grid ("Synthetic ..." names) placed inside the
configured `atlanta` bounding box, because the CLI picks a region by coordinates. Nothing in
it comes from a map source. Results (pass/fail, timing, sizes) go to --results as JSON.
"""
from __future__ import annotations

import argparse
import csv
import importlib
import json
import os
import pkgutil
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REGION = "atlanta"  # the only configured region; the CLI routes by bbox
# Grid origin and size, inside atlanta's bbox (-84.75, 33.50, -84.20, 34.05).
LAT0, LON0 = 33.60, -84.60
KM_LAT, KM_LON = 1 / 110.92, 1 / 92.80  # degrees per km at ~33.6 N
NX, NY, BLOCK_KM = 13, 10, 0.5
ARTERIALS_X = {2: ("Synthetic Parkway", "primary", 45), 8: ("Synthetic Boulevard", "secondary", 40)}
ARTERIALS_Y = {4: ("Synthetic Avenue", "primary", 45)}
TZ = "America/New_York"
DEPART = "2026-12-16T08:00"
DEPART_ISO = "2026-12-16T08:00:00-05:00"
POSTCODE = "30399"  # not issued to any real place in the box; part of the fiction


def ll(x_km: float, y_km: float) -> tuple[float, float]:
    return round(LAT0 + y_km * KM_LAT, 7), round(LON0 + x_km * KM_LON, 7)


def pt(x_km: float, y_km: float) -> str:
    lat, lon = ll(x_km, y_km)
    return f"{lat},{lon}"


ORIGIN, DEST = pt(0.4, 0.3), pt(5.6, 4.2)
ADDR_A, ADDR_B = f"150 Synthetic Lane 1, Atlanta, GA {POSTCODE}", f"650 Synthetic Lane 8, Atlanta, GA {POSTCODE}"
ADDR_A_AT, ADDR_B_AT = (0.5, 0.5), (5.5, 4.0)


# ------------------------------------------------------------------ synthetic data

def _wkb(points_km):
    coords = [ll(x, y)[::-1] for x, y in points_km]
    return struct.pack("<BII", 1, 2, len(coords)) + b"".join(struct.pack("<dd", lo, la) for lo, la in coords)


def _seg(id_, a, b, pts, cls, name, mph=None):
    return {
        "id": id_, "names": {"primary": name}, "class": cls, "subclass": None,
        "connectors": [{"connector_id": a, "at": 0.0}, {"connector_id": b, "at": 1.0}],
        "road_flags": None, "access_restrictions": None,
        "speed_limits": [{"max_speed": {"value": mph, "unit": "mph"}, "when": None, "between": None}] if mph else None,
        "prohibited_transitions": None, "routes": None, "destinations": None, "geometry": _wkb(pts),
    }


def segments() -> list[dict]:
    node = lambda i, j: f"syn{i:02d}_{j:02d}"  # noqa: E731
    rows = []
    for j in range(NY):
        name, cls, mph = ARTERIALS_Y.get(j, (f"Synthetic Lane {j}", "residential", None))
        for i in range(NX - 1):
            rows.append(_seg(f"e{j}_{i}", node(i, j), node(i + 1, j),
                             [(i * BLOCK_KM, j * BLOCK_KM), ((i + 1) * BLOCK_KM, j * BLOCK_KM)], cls, name, mph))
    for i in range(NX):
        name, cls, mph = ARTERIALS_X.get(i, (f"Synthetic Way {i}", "residential", None))
        for j in range(NY - 1):
            rows.append(_seg(f"n{i}_{j}", node(i, j), node(i, j + 1),
                             [(i * BLOCK_KM, j * BLOCK_KM), (i * BLOCK_KM, (j + 1) * BLOCK_KM)], cls, name, mph))
    return rows


def addresses() -> list[dict]:
    """One address point per intersection on the east-west lanes: number = 100 + 50 * column."""
    rows = []
    for j in range(NY):
        if j in ARTERIALS_Y:
            continue
        for i in range(NX):
            x, y = i * BLOCK_KM, j * BLOCK_KM
            lat, lon = ll(x, y)
            rows.append({"id": f"addr{j}_{i}", "number": str(100 + 50 * i),
                         "street": f"Synthetic Lane {j}", "postcode": POSTCODE,
                         "bbox": {"xmin": lon, "xmax": lon, "ymin": lat, "ymax": lat}})
    return rows


def write_region(data_dir: Path) -> Path:
    import pyarrow as pa
    import pyarrow.parquet as pq
    d = data_dir / "regions" / REGION
    d.mkdir(parents=True, exist_ok=True)
    meta = {"opennav_synthetic": "egress-check"}
    pq.write_table(pa.Table.from_pylist(segments()).replace_schema_metadata(meta), d / "segments.parquet")
    pq.write_table(pa.Table.from_pylist(addresses()).replace_schema_metadata(meta), d / "addresses.parquet")
    return d


# ------------------------------------------------------------------ harness

class StepFailed(AssertionError):
    pass


def check(cond, msg):
    if not cond:
        raise StepFailed(msg)


class Runner:
    def __init__(self, work: Path):
        self.work = work
        self.data = work / "data"
        self.bin = Path(sys.executable).parent
        self.opennav = str(self.bin / ("opennav.exe" if os.name == "nt" else "opennav"))
        self.env = dict(os.environ, OPENNAV_DATA_DIR=str(self.data), PYTHONUNBUFFERED="1")
        for k in ("GOOGLE_MAPS_API_KEY", "OSRM_URL", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            self.env.pop(k, None)
        os.environ.update(OPENNAV_DATA_DIR=str(self.data))
        for k in ("GOOGLE_MAPS_API_KEY", "OSRM_URL"):
            os.environ.pop(k, None)
        self.steps: list[dict] = []
        self.commands = 0

    def cli(self, *args, ok=True, timeout=300, stdin=None) -> subprocess.CompletedProcess:
        self.commands += 1
        p = subprocess.run([self.opennav, *args], capture_output=True, text=True, env=self.env,
                           cwd=self.work, timeout=timeout, input=stdin)
        if "Traceback (most recent call last)" in p.stderr:
            raise StepFailed(f"opennav {' '.join(args)} crashed:\n{p.stderr[-2000:]}")
        if ok is True and p.returncode != 0:
            raise StepFailed(f"opennav {' '.join(args)} exited {p.returncode}:\n{p.stdout[-800:]}\n{p.stderr[-1500:]}")
        if ok is False and p.returncode == 0:
            raise StepFailed(f"opennav {' '.join(args)} should have failed:\n{p.stdout[-800:]}")
        return p

    def step(self, name):
        def deco(fn):
            t0 = time.perf_counter()
            rec = {"step": name}
            try:
                rec["detail"] = fn() or ""
                rec["ok"] = True
            except Exception as e:  # report every step, then fail at the end
                rec["ok"], rec["error"] = False, f"{type(e).__name__}: {e}"[:3000]
            rec["seconds"] = round(time.perf_counter() - t0, 3)
            self.steps.append(rec)
            print(f"{'ok  ' if rec['ok'] else 'FAIL'} {name:<14} {rec['seconds']:>7.2f}s  "
                  f"{rec.get('detail') or rec.get('error', '')}", flush=True)
            return fn
        return deco


def loopback_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def no_remote_urls(text: str, what: str) -> None:
    """Strict: no remote URL anywhere in the text (the generated map pages)."""
    urls = set(re.findall(r"""(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s"'<>)]*""", text))
    remote = {u for u in urls if "www.w3.org/" not in u}  # XML namespace names, never fetched
    check(not remote, f"{what} references remote URLs: {sorted(remote)[:5]}")


_LOADS = re.compile(r"""(?:\bsrc\s*=\s*["']?|<link\b[^>]*\bhref\s*=\s*["']?|url\(\s*["']?|@import\s+["']?)"""
                    r"""((?:https?:)?//[^\s"'<>)]+)""", re.I)


def no_remote_loads(text: str, what: str) -> None:
    """Nothing a browser fetches by itself (src=, <link href>, CSS url()/@import) is remote.
    Bundled CSS keeps licence comments with project URLs; those are text, not requests. The JS
    bundle is checked by tests/test_viewer_offline.py and the browser run of check-offline.mjs."""
    remote = sorted(set(_LOADS.findall(text)))
    check(not remote, f"{what} loads remote resources: {remote[:5]}")


def strict_csp(html: str, what: str) -> None:
    m = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html)
    check(m and "default-src 'none'" in m.group(1) and "connect-src" not in m.group(1)
          and "http" not in m.group(1), f"{what}: CSP does not forbid network loads: {m and m.group(1)}")


def run(work: Path) -> Runner:
    work.mkdir(parents=True, exist_ok=True)
    r = Runner(work)
    import opennav  # noqa: F401  (after OPENNAV_DATA_DIR is set)

    @r.step("import")
    def _():
        root = Path(opennav.__file__).resolve().parent
        check("site-packages" in root.parts or "dist-packages" in root.parts,
              f"opennav imported from {root}, not an installed wheel")
        names = [m.name for m in pkgutil.walk_packages(opennav.__path__, "opennav.")
                 if not m.name.endswith("__main__")]
        for n in names:
            importlib.import_module(n)
        check(r.cli("--help").stdout.startswith("usage: opennav"), "opennav --help")
        subs = ["route", "sweep", "batch", "isochrone", "case", "score", "score-diff", "calibrate",
                "evaluate", "data", "region", "serve"]
        for s in subs:
            r.cli(s, "--help")
        static = root / "viewer" / "static" / "index.html"
        check(static.is_file(), "the wheel has no built viewer")
        return f"{len(names)} modules from {root}; {len(subs)} subcommand --help"

    # ---------------------------------------------------- empty data dir
    @r.step("missing-maps")
    def _():
        check(not r.data.exists() or not any(r.data.rglob("*")), "data dir should start empty")
        p = r.cli("route", ORIGIN, DEST, "--depart", DEPART, "--tz", TZ, ok=False)
        check("opennav data build --region atlanta" in p.stderr and "never downloads" in p.stderr, p.stderr)
        r.cli("route", ADDR_A, ADDR_B, "--depart", DEPART, ok=False)
        p = r.cli("sweep", ORIGIN, DEST, "--start", "wed 07:00", "--count", "2", ok=False)
        check("opennav data build" in p.stderr, p.stderr)
        src = r.work / "missing.csv"
        src.write_text("id,origin_lat,origin_lon,destination_lat,destination_lon,departure\n"
                       f"m1,{ORIGIN},{DEST},{DEPART_ISO}\n")
        out = r.work / "missing-out.csv"
        r.cli("batch", str(src), str(out), ok=None)
        rows = list(csv.DictReader(out.open()))
        check(len(rows) == 1 and rows[0]["error"] and not rows[0]["distance_m"], f"batch rows {rows}")
        p = r.cli("isochrone", "--origin", ORIGIN, "--minutes", "5", "--departure", DEPART_ISO, ok=False)
        check("never download" in p.stderr, p.stderr)
        listing = json.loads(r.cli("region", "list", "--format", "json").stdout)
        check(listing == [], f"region list: {listing}")
        r.cli("region", "inspect", REGION)
        import opennav as nav
        try:
            nav.open(REGION)
        except nav.RegionNotAvailable as e:
            check("opennav data build" in str(e), str(e))
        else:
            raise StepFailed("nav.open succeeded with no data")
        check(nav.installed_regions() == [], "installed_regions not empty")
        check(not (r.data / "regions" / REGION / "segments.parquet").exists(), "something downloaded segments")
        return "route/address/sweep/batch/isochrone/nav.open all stop with setup instructions"

    @r.step("online-opt-in")
    def _():
        p = r.cli("route", ORIGIN, DEST, "--provider", "google", ok=False)
        check("GOOGLE_MAPS_API_KEY" in p.stderr, p.stderr)
        p = r.cli("case", "list")
        return "google provider refuses without a key before any request"

    # ---------------------------------------------------- with the generated region
    @r.step("build")
    def _():
        d = write_region(r.data)
        p = r.cli("route", ORIGIN, DEST, "--depart", DEPART, "--tz", TZ, "--format", "json")
        check((d / "graph.pkl").is_file(), "the first route did not build graph.pkl from local segments")
        check(json.loads(p.stdout[p.stdout.index("{"):])["provider"] == "opennav", "provider")
        sizes = {f.name: f.stat().st_size for f in d.iterdir() if f.is_file()}
        return f"{len(segments())} segments, {len(addresses())} addresses; files {sizes}"

    @r.step("route")
    def _():
        j, gj, html = r.work / "route.json", r.work / "route.geojson", r.work / "route.html"
        p = r.cli("route", ORIGIN, DEST, "--depart", DEPART, "--tz", TZ, "--format", "json",
                  "--json", str(j), "--geojson", str(gj), "--map", str(html))
        res = json.loads(p.stdout)
        best = res["routes"][0]
        check(best["distance_m"] > 5000 and best["duration_s"] > 0, f"route {best['distance_m']} m")
        check(json.loads(j.read_text())["routes"][0]["distance_m"] == best["distance_m"], "--json differs")
        check(json.loads(gj.read_text())["type"] == "FeatureCollection", "--geojson")
        text = r.cli("route", ORIGIN, DEST, "--depart", DEPART, "--tz", TZ).stdout
        check("Synthetic" in text, "text output names no synthetic road")
        import opennav as nav
        region = nav.open(REGION)
        trip = region.route(ORIGIN, DEST, DEPART)
        check(abs(trip.best.distance_m - best["distance_m"]) < 1.0,
              f"API {trip.best.distance_m} vs CLI {best['distance_m']}")
        r.trip = trip
        return f"{best['distance_m']:.0f} m, {best['duration_s']:.0f} s, {len(res['routes'])} route(s); API agrees"

    @r.step("geocode")
    def _():
        import opennav as nav
        region = nav.open(REGION)
        for addr, (x, y) in ((ADDR_A, ADDR_A_AT), (ADDR_B, ADDR_B_AT)):
            hit = region.geocode(addr)
            lat, lon = ll(x, y)
            check(abs(hit.lat - lat) < 1e-6 and abs(hit.lon - lon) < 1e-6, f"{addr} -> {hit}")
        try:
            region.geocode("999 Nowhere Road, Atlanta, GA 30399")
        except LookupError:
            pass
        else:
            raise StepFailed("an unknown address resolved")
        p = r.cli("route", ADDR_A, ADDR_B, "--depart", DEPART, "--tz", TZ, "--format", "json")
        check(json.loads(p.stdout)["routes"][0]["distance_m"] > 4000, "address route")
        trip = region.route(ADDR_A, ADDR_B, DEPART)
        return f"2 addresses resolved exactly; address route {trip.best.distance_m:.0f} m"

    @r.step("batch")
    def _():
        src = r.work / "pairs.csv"
        pts = [(x * 0.5 + 0.1, y * 0.5 + 0.2) for x in range(0, 12, 3) for y in range(0, 9, 2)]
        with src.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "origin_lat", "origin_lon", "destination_lat", "destination_lon", "departure"])
            n = 0
            for a in pts[:4]:
                for b in pts:
                    if a != b:
                        n += 1
                        w.writerow([f"t{n}", *ll(*a), *ll(*b), DEPART_ISO])
        outs = []
        for extra in ([], ["--group-window", "100"]):
            out = r.work / f"batch{len(outs)}.csv"
            t0 = time.perf_counter()
            r.cli("batch", str(src), str(out), *extra)
            dt = time.perf_counter() - t0
            rows = list(csv.DictReader(out.open()))
            check(len(rows) == n and all(not x["error"] and float(x["distance_m"]) > 0 for x in rows),
                  f"batch {extra}: {[x for x in rows if x['error']][:3]}")
            outs.append((rows, dt))
        check([x["distance_m"] for x in outs[0][0]] == [x["distance_m"] for x in outs[1][0]], "grouping changed answers")
        return f"{n} rows routed, streaming {outs[0][1]:.2f}s, --group-window {outs[1][1]:.2f}s, identical"

    @r.step("maps")
    def _():
        html = (r.work / "route.html").read_text(encoding="utf-8")
        check("<svg" in html or "<html" in html.lower(), "map HTML")
        no_remote_urls(html, "opennav route --map")
        strict_csp(html, "opennav route --map")
        m = r.trip.map()
        page = m.html if isinstance(getattr(m, "html", None), str) else m._repr_html_()
        no_remote_urls(page, "Trip.map()")
        saved = r.work / "trip-map.html"
        if hasattr(m, "save"):
            m.save(saved)
            no_remote_urls(saved.read_text(encoding="utf-8"), "Trip.map().save()")
        return f"CLI map {len(html):,} B and Trip.map() {len(page):,} B, no remote URL"

    @r.step("sweep")
    def _():
        p = r.cli("sweep", ORIGIN, DEST, "--start", "wed 07:00", "--count", "4", "--interval-min", "30",
                  "--tz", TZ, "--format", "json")
        rows = json.loads(p.stdout)["rows"]
        check(len(rows) == 4, f"{len(rows)} rows")
        return "4 departures"

    @r.step("isochrone")
    def _():
        out = r.work / "bands.geojson"
        r.cli("isochrone", "--origin", pt(3.0, 2.0), "--minutes", "3", "6", "--departure", DEPART_ISO,
              "--output", str(out))
        fc = json.loads(out.read_text())
        check(fc["type"] == "FeatureCollection" and len(fc["features"]) >= 2, "bands")
        return f"{len(fc['features'])} features"

    @r.step("region")
    def _():
        infos = json.loads(r.cli("region", "list", "--format", "json").stdout)
        check([i["name"] for i in infos] == [REGION], f"region list {infos}")
        r.cli("region", "inspect", REGION, "--format", "json")
        return "list and inspect see the generated region"

    @r.step("viewer")
    def _():
        port = loopback_port()
        proc = subprocess.Popen([r.opennav, "serve", "--no-browser", "--port", str(port)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=r.env, cwd=r.work)
        try:
            line = proc.stdout.readline()
            m = re.search(r"http://\S+?:(\d+)/", line)
            check(m, f"serve printed {line!r}")
            base = f"http://127.0.0.1:{m.group(1)}"
            get = lambda path: urllib.request.urlopen(base + path, timeout=30).read()  # noqa: E731
            health = json.loads(get("/api/health"))
            check(health["ok"] and health["data_dir"] == str(r.data), f"health {health}")
            index = get("/").decode()
            no_remote_loads(index, "viewer index.html")
            assets = re.findall(r'(?:src|href)="\.?/?([^"]+)"', index)
            total = 0
            for a in assets:
                body = get("/" + a)
                total += len(body)
                if a.endswith((".css", ".html")):
                    no_remote_loads(body.decode("utf-8", "replace"), a)
            cases = json.loads(get("/api/cases"))
            req = urllib.request.Request(base + "/api/isochrones", method="POST",
                                         headers={"Content-Type": "application/json"},
                                         data=json.dumps({"origins": [list(ll(3.0, 2.0))], "thresholds": [3, 6],
                                                          "departure": DEPART_ISO}).encode())
            fc = json.loads(urllib.request.urlopen(req, timeout=120).read())
            check(fc["type"] == "FeatureCollection" and fc["features"], "viewer isochrones")
        finally:
            proc.terminate()
            proc.wait(10)
        return f"port {m.group(1)}: index + {len(assets)} assets ({total:,} B), {len(cases)} cases, isochrones"

    @r.step("native")
    def _():
        from opennav import accel
        check(accel.available(), "wheel is missing its Rust extension")
        name, origin = accel.origin()
        check(name == "opennav._native" and Path(origin).resolve().parent == Path(opennav.__file__).resolve().parent,
              f"extension loaded from {origin}")
        graph = accel.Graph([0, 0, 0], [0, 0.001, 0.002], [0, 1], [1, 2], [100., 100.], [0], [1])
        router = accel.Router(graph, [10., 10.], [11.], [1.])
        route = router.route([(0, 0.)], [(1, 1.)])
        check(list(route.edges) == [0, 1] and route.cost == 21., "incorrect native route")
        return f"bundled extension routed two edges from {origin}"

    @r.step("remove")
    def _():
        r.cli("region", "remove", REGION, "--yes")
        p = r.cli("route", ORIGIN, DEST, "--depart", DEPART, "--tz", TZ, ok=False)
        check("opennav data build" in p.stderr, p.stderr)
        return "removed; routing asks for data again"

    return r


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--results", type=Path)
    a = ap.parse_args(argv)
    t0 = time.perf_counter()
    r = run(a.work.resolve())
    total = time.perf_counter() - t0
    try:
        import resource
        rss_mb = max(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                     resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss) / 1024
    except ImportError:
        rss_mb = None
    import opennav
    out = {"python": sys.version.split()[0], "opennav": str(Path(opennav.__file__).parent),
           "steps": r.steps, "cli_commands": r.commands, "seconds": round(total, 2), "peak_rss_mb": rss_mb}
    if a.results:
        a.results.write_text(json.dumps(out, indent=2))
    failed = [s["step"] for s in r.steps if not s["ok"]]
    print(f"{len(r.steps) - len(failed)}/{len(r.steps)} workflow steps passed, {r.commands} CLI runs, "
          f"{total:.1f}s, peak RSS {rss_mb and round(rss_mb)} MB")
    if failed:
        print(f"FAILED: {failed}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
