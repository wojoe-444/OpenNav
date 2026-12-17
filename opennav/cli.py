"""Command line entry point.

  opennav route "ORIGIN" "DESTINATION" --depart "wed 08:00"   OpenNav, offline (developer tools: --provider google|osrm)
  opennav sweep "ORIGIN" "DESTINATION" --start "wed 07:00" --count 5 --interval-min 15 [--tz ZONE]
  opennav batch INPUT OUTPUT [--group-window N]   stream a coordinate CSV to distance/ETA rows (offline, prebuilt regions)
  opennav isochrone --origin LAT,LON --minutes 15 30 --departure ISO [--output PATH]   drive-time bands (offline)
  opennav case run smyrna-to-atl [--refresh] [--json out.json] [--geojson out.geojson] [--map out.html]
  opennav case list
  opennav score [CASE ...] [-v]          compare our engine with stored Google responses
  opennav score-diff BEFORE AFTER        compare two score reports, worst regressions first
  opennav evaluate --split PATH          fit on the split's train ids, score its held-out ids (nothing saved)
  opennav data build [--region atlanta]  download OSM road data (Overture) and build the graph
  opennav region list|inspect NAME|download NAME|update NAME|remove NAME --yes   manage local region data
  opennav serve [--port 8765]            local web app: official vs modeled routes, for visual review
  opennav tiles build|verify|measure ... tile packages; `measure` runs routes under a memory meter (docs/measurement.md)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import render
from .cases import Case, compare_to_observed, latest_truth, list_cases, run_case
from .models import RouteRequest, RouteResult
from .providers import PROVIDERS, ProviderError, get_provider
from .timeparse import parse_departure


def _provider_kwargs(args) -> dict:
    return {"base_url": args.osrm_url} if args.provider == "osrm" and args.osrm_url else {}


def _emit(result: RouteResult, args) -> None:
    if args.format == "json":
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(render.to_text(result, show_steps=not args.no_steps))
    if args.json:
        Path(args.json).write_text(json.dumps(result.to_dict(), indent=2))
    if args.geojson:
        Path(args.geojson).write_text(json.dumps(render.to_geojson(result)))
    if args.map:
        Path(args.map).write_text(render.to_html(result))


def _add_output_args(p: argparse.ArgumentParser, default_provider: str | None) -> None:
    p.add_argument("--provider", default=default_provider, choices=sorted(PROVIDERS),
                   help=f"default {default_provider or 'stored Google response only'}. opennav is local and offline; google (paid API) and "
                        "osrm (HTTP server) are developer tools that send the origin and destination out")
    p.add_argument("--osrm-url", help="OSRM server base URL (default $OSRM_URL or http://localhost:5000)")
    p.add_argument("--format", choices=["text", "json"], default="text")
    p.add_argument("--no-steps", action="store_true")
    p.add_argument("--json", metavar="PATH", help="also write the normalized result as JSON")
    p.add_argument("--geojson", metavar="PATH", help="write route geometries as GeoJSON")
    p.add_argument("--map", metavar="PATH", help="write a standalone HTML map")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="opennav", description="Route lookup with pluggable providers.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("route", help="ad-hoc route lookup (OpenNav, offline, unless --provider says otherwise)")
    r.add_argument("origin")
    r.add_argument("destination")
    r.add_argument("--depart", default="now", help='"now", "wed 08:00", "2026-11-18T08:00", ...')
    r.add_argument("--tz", default="America/New_York")
    r.add_argument("--no-alternatives", action="store_true")
    _add_output_args(r, "opennav")

    sw = sub.add_parser("sweep", help="compare departure times with OpenNav's local model (modeled, no API calls)")
    sw.add_argument("origin")
    sw.add_argument("destination")
    sw.add_argument("--start", required=True, help='first departure, e.g. "wed 07:00" ("now" is not accepted)')
    sw.add_argument("--count", type=int, default=5, help="number of departures, 1-96 (default 5)")
    sw.add_argument("--interval-min", type=float, default=15, help="minutes between departures, > 0 (default 15)")
    sw.add_argument("--tz", default="America/New_York")
    sw.add_argument("--format", choices=["text", "json"], default="text")

    bt = sub.add_parser("batch", help="route a CSV of coordinate pairs offline (modeled, no API calls)")
    bt.add_argument("input", metavar="INPUT", help="CSV: id,origin_lat,origin_lon,destination_lat,destination_lon,departure ('-' = stdin)")
    bt.add_argument("output", metavar="OUTPUT", help="new CSV: id,distance_m,duration_s,error ('-' = stdout); never overwritten")
    bt.add_argument("--group-window", type=int, default=0, metavar="ROWS",
                    help="opt in: buffer up to ROWS rows (max 100000) and share one search among rows with the same "
                         "origin and departure minute when that gives the identical result; output order is unchanged. "
                         "Default 0: route and write one row at a time")

    from .isochrone_cli import add_arguments as add_isochrone_arguments
    add_isochrone_arguments(sub)

    c = sub.add_parser("case", help="named test cases with stored ground truth")
    csub = c.add_subparsers(dest="case_cmd", required=True)
    csub.add_parser("list")
    cr = csub.add_parser("run")
    cr.add_argument("case_id")
    cr.add_argument("--refresh", action="store_true", help="call the provider even if a stored response exists")
    _add_output_args(cr, None)

    sc = sub.add_parser("score", help="score our engine against stored ground truth")
    sc.add_argument("cases", nargs="*", help="case ids (default: all)")
    sc.add_argument("-v", "--verbose", action="store_true", help="print steps side by side")
    sc.add_argument("--own-geocoder", action="store_true", help="geocode with our geocoder instead of Google's points")
    sc.add_argument("--no-traffic", action="store_true", help="disable the traffic model")

    sd = sub.add_parser("score-diff", help="compare two saved score reports (offline; shared case ids only)")
    sd.add_argument("before", help="older report, e.g. <data dir>/reports/score__<stamp>.json")
    sd.add_argument("after", help="newer report")
    sd.add_argument("--format", choices=["text", "json"], default="text")

    cal = sub.add_parser("calibrate", help="fit speeds, delays and traffic to stored ground truth")
    cal.add_argument("cases", nargs="*")
    cal.add_argument("--dry-run", action="store_true", help="do not write opennav/engine/params.json")

    ev = sub.add_parser("evaluate", help="corridor holdout: fit on train ids, measure on held-out ids (never saves)")
    ev.add_argument("--split", required=True, metavar="PATH", help="versioned JSON with explicit train and holdout case ids")
    ev.add_argument("--region", default="atlanta")
    ev.add_argument("--format", choices=["text", "json"], default="text")

    dt = sub.add_parser("data", help="road data management")
    dsub = dt.add_subparsers(dest="data_cmd", required=True)
    db = dsub.add_parser("build", help="download (if needed) and build a region's road graph")
    db.add_argument("--region", default="atlanta")
    db.add_argument("--refresh", action="store_true", help="re-download the road data")
    db.add_argument("--addresses", action="store_true", help="also download address points for geocoding")

    from .manage import add_arguments as add_region_arguments
    add_region_arguments(sub)

    tl = sub.add_parser("tiles", add_help=False, help="tile packages: build, verify, measure (see docs/measurement.md)")
    tl.add_argument("tiles_args", nargs=argparse.REMAINDER)

    sv = sub.add_parser("serve", help="local web viewer: official vs modeled routes")
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--host", default="127.0.0.1", help="interface to bind (default: this machine only)")
    sv.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    sv.add_argument("--warm", metavar="CASE", help="run the model for this case at startup")

    args = ap.parse_args(argv)
    if args.cmd == "tiles":
        if args.tiles_args[:1] == ["measure"]:  # standard-library launcher: no numpy outside the meter
            from .measure.cli import main as measure_main
            return measure_main(args.tiles_args[1:])
        from .tiles.__main__ import main as tiles_main
        return tiles_main(args.tiles_args)
    try:
        if args.cmd == "serve":
            from .viewer.server import serve
            serve(args.host, args.port, open_browser=not args.no_browser, warm=args.warm)
            return 0

        if args.cmd == "sweep":
            from .providers import OpenNavProvider
            from .sweep import run_sweep, to_text
            sw = run_sweep(OpenNavProvider(), args.origin, args.destination, args.start,
                           args.count, args.interval_min, args.tz)
            print(json.dumps(sw.to_dict(), indent=2) if args.format == "json" else to_text(sw))
            return 0

        if args.cmd == "batch":
            from .batch import run_batch_files
            st = run_batch_files(args.input, args.output, window=args.group_window)
            extra = f" ({st.shared} from shared-origin searches)" if args.group_window else ""
            print(f"batch: {st.rows} rows, {st.routed} routed, {st.failed} failed{extra}", file=sys.stderr)
            return 0

        if args.cmd == "region":
            from .manage import run as run_region
            return run_region(args)

        if args.cmd == "isochrone":
            from .isochrone_cli import run as run_isochrone
            return run_isochrone(args)

        if args.cmd == "score":
            from .bench import run_all
            from .providers import OpenNavProvider
            res = run_all(args.cases or None, verbose=args.verbose, own_geocoder=args.own_geocoder,
                          provider=OpenNavProvider(traffic_model=not args.no_traffic))
            return 0 if res else 1

        if args.cmd == "score-diff":
            from .report_diff import diff_files, format_diff
            d = diff_files(args.before, args.after)
            print(json.dumps(d.to_dict(), indent=2) if args.format == "json"
                  else format_diff(d, Path(args.before).name, Path(args.after).name))
            return 0

        if args.cmd == "calibrate":
            from .calibrate import calibrate
            calibrate(args.cases or None, save=not args.dry_run)
            return 0

        if args.cmd == "evaluate":
            from .holdout import evaluate, format_evaluation, load_split
            # With --format json, stdout carries only the JSON document; fit progress goes to stderr.
            log = (lambda *a: print(*a, file=sys.stderr)) if args.format == "json" else print
            ev = evaluate(load_split(args.split), region=args.region, log=log)
            print(json.dumps(ev.to_dict(), indent=2) if args.format == "json" else format_evaluation(ev))
            return 0

        if args.cmd == "data":
            from .data import overture
            from .data.regions import REGIONS, region_dir
            from .engine import ensure_region
            if args.refresh:
                from . import manage
                try:
                    change = manage.update if manage.inspect(args.region).installed else manage.download
                    info = change(args.region, addresses=args.addresses)
                except (manage.RegionDataError, OSError) as exc:
                    print(f"error: {exc}", file=sys.stderr)
                    return 2
                print(f"graph ready: {info.path / 'graph.pkl'}")
                return 0
            print(f"graph ready: {ensure_region(args.region, download=True)}")
            if args.addresses:
                overture.fetch_addresses(REGIONS[args.region], region_dir(args.region) / "addresses.parquet")
            return 0

        if args.cmd == "route":
            req = RouteRequest(
                origin=args.origin,
                destination=args.destination,
                departure=parse_departure(args.depart, args.tz),
                alternatives=not args.no_alternatives,
            )
            provider = get_provider(args.provider, **_provider_kwargs(args))
            if provider.online:
                print(f"[{provider.name}: sending origin and destination to {provider.network_target()}]",
                      file=sys.stderr)
            _emit(provider.route(req), args)
            return 0

        if args.case_cmd == "list":
            print("\n".join(list_cases()))
            return 0

        case = Case.load(args.case_id)
        if args.provider is None:
            if args.refresh:
                raise ValueError("choose a provider explicitly to refresh, e.g. --provider google (paid)")
            stored = latest_truth(case, get_provider("google"))
            if stored is None:
                raise ValueError("no stored response. Use --provider google for a paid request "
                                 "or --provider opennav for local routing")
            result, _, path = stored
            fetched = False
        else:
            provider = get_provider(args.provider, **_provider_kwargs(args))
            if provider.online:
                print(f"[{provider.name}: new requests send endpoints to {provider.network_target()}]",
                      file=sys.stderr)
            result, path, fetched = run_case(case, provider, refresh=args.refresh)
        if path is not None:
            print(f"[{'fetched and stored' if fetched else 'using stored'} response: {path}]", file=sys.stderr)
        _emit(result, args)
        if case.observed and args.format == "text":
            print("\nCheck against reference:")
            for name, exp, act, ok in compare_to_observed(result, case.observed):
                print(f"  [{'ok' if ok else 'DIFF'}] {name}: expected {exp!r}, got {act!r}")
        return 0
    except (ProviderError, ValueError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
