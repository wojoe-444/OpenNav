"""Isochrone request validation and the `opennav isochrone` command.

The CLI and `POST /api/isochrones` share one request shape and one validator, so the two surfaces
accept and reject the same inputs. Nothing here downloads or builds data: `opennav.isochrones` only
answers from region graphs that are already built.

Request keys (JSON body of the POST; the CLI flags map one to one):
    origins     [[lat, lon], ...]          at least 1
    thresholds  [minutes, ...]             positive, distinct
    departure   ISO 8601 with a UTC offset
    direction   "outbound" (default) or "inbound"
    traffic     true (default) / false
    mode        "individual" (default), "union" or "intersection"
    profile     "car" (default)
    points      optional GeoJSON FeatureCollection of Point features, [lon, lat]
"""
from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

DIRECTIONS = ("outbound", "inbound")
PROFILES = ("car",)
MODES = ("individual", "union", "intersection")
KNOWN_KEYS = ("origins", "thresholds", "departure", "direction", "traffic", "mode", "profile", "points")
MAX_TEXT = 32
MAX_POINTS_FILE_BYTES = 16 * 1024 * 1024


class IsochroneRequestError(ValueError):
    """The request is malformed or over a limit; the message is safe to show to the caller."""


@dataclass(frozen=True)
class Limits:
    origins: int
    thresholds: int
    max_minutes: float
    origin_thresholds: int
    points: int


POST_LIMITS = Limits(origins=10, thresholds=8, max_minutes=180.0, origin_thresholds=40, points=5000)
CLI_LIMITS = Limits(origins=100, thresholds=24, max_minutes=360.0, origin_thresholds=1000, points=100_000)


@dataclass(frozen=True)
class IsochroneRequest:
    origins: list[tuple[float, float]]
    thresholds: list[float | int]
    departure: datetime
    direction: str = "outbound"
    traffic: bool = True
    mode: str = "individual"
    profile: str = "car"
    points: dict | None = None


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise IsochroneRequestError(f"{what} must be a number")
    if not math.isfinite(value):
        raise IsochroneRequestError(f"{what} must be finite")
    return value


def _coordinate(lat: Any, lon: Any, what: str) -> tuple[float, float]:
    lat, lon = _number(lat, f"{what} latitude"), _number(lon, f"{what} longitude")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise IsochroneRequestError(f"{what} is outside latitude -90..90 / longitude -180..180")
    return float(lat), float(lon)


def _text(value: Any, what: str, default: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT or not value.isprintable():
        raise IsochroneRequestError(f"{what} must be a short non-empty string")
    return value.strip().lower()


def _choice(value: Any, what: str, default: str, allowed: tuple[str, ...]) -> str:
    text = _text(value, what, default)
    if text not in allowed:
        raise IsochroneRequestError(f"{what} must be one of {', '.join(allowed)}")
    return text


def parse_origins(raw: Any, limits: Limits) -> list[tuple[float, float]]:
    if not isinstance(raw, list) or not raw:
        raise IsochroneRequestError("origins must be a non-empty list of [lat, lon]")
    if len(raw) > limits.origins:
        raise IsochroneRequestError(f"at most {limits.origins} origins per request")
    out = []
    for i, item in enumerate(raw, 1):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise IsochroneRequestError(f"origin {i} must be [lat, lon]")
        out.append(_coordinate(item[0], item[1], f"origin {i}"))
    return out


def parse_thresholds(raw: Any, limits: Limits) -> list[float | int]:
    if not isinstance(raw, list) or not raw:
        raise IsochroneRequestError("thresholds must be a non-empty list of minutes")
    if len(raw) > limits.thresholds:
        raise IsochroneRequestError(f"at most {limits.thresholds} thresholds per request")
    out = []
    for item in raw:
        minutes = _number(item, "a threshold")
        if not 0 < minutes <= limits.max_minutes:
            raise IsochroneRequestError(f"thresholds must be above 0 and at most {limits.max_minutes:g} minutes")
        out.append(minutes)
    if len(set(out)) != len(out):
        raise IsochroneRequestError("thresholds must be distinct")
    return out


def parse_departure(raw: Any) -> datetime:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 64:
        raise IsochroneRequestError("departure must be an ISO 8601 string with a UTC offset")
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        raise IsochroneRequestError(f"departure {raw!r} is not ISO 8601") from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise IsochroneRequestError("departure needs a UTC offset, e.g. 2026-11-18T08:00:00-05:00 or ...Z")
    return dt


def parse_points(raw: Any, limits: Limits) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("type") != "FeatureCollection" or not isinstance(raw.get("features"), list):
        raise IsochroneRequestError("points must be a GeoJSON FeatureCollection")
    features = raw["features"]
    if len(features) > limits.points:
        raise IsochroneRequestError(f"at most {limits.points} points per request")
    for i, f in enumerate(features, 1):
        geom = f.get("geometry") if isinstance(f, dict) else None
        coords = geom.get("coordinates") if isinstance(geom, dict) else None
        if not isinstance(geom, dict) or geom.get("type") != "Point" or not isinstance(coords, (list, tuple)) or len(coords) < 2:
            raise IsochroneRequestError(f"point {i} must be a GeoJSON Point feature")
        _coordinate(coords[1], coords[0], f"point {i}")
    return raw


def parse_request(body: Any, limits: Limits = POST_LIMITS) -> IsochroneRequest:
    if not isinstance(body, dict):
        raise IsochroneRequestError("request body must be a JSON object")
    unknown = sorted(set(body) - set(KNOWN_KEYS))
    if unknown:
        raise IsochroneRequestError(f"unknown field(s): {', '.join(str(k)[:40] for k in unknown)}")
    for key in ("origins", "thresholds", "departure"):
        if key not in body:
            raise IsochroneRequestError(f"{key} is required")
    origins = parse_origins(body["origins"], limits)
    thresholds = parse_thresholds(body["thresholds"], limits)
    if len(origins) * len(thresholds) > limits.origin_thresholds:
        raise IsochroneRequestError(f"origins x thresholds must be at most {limits.origin_thresholds}")
    traffic = body.get("traffic", True)
    if not isinstance(traffic, bool):
        raise IsochroneRequestError("traffic must be true or false")
    mode = _choice(body.get("mode"), "mode", "individual", MODES)
    return IsochroneRequest(
        origins=origins, thresholds=thresholds, departure=parse_departure(body["departure"]),
        direction=_choice(body.get("direction"), "direction", "outbound", DIRECTIONS), traffic=traffic, mode=mode,
        profile=_choice(body.get("profile"), "profile", "car", PROFILES), points=parse_points(body.get("points"), limits),
    )


def _isochrones(*args: Any, **kwargs: Any) -> dict:
    from .isochrones import isochrones
    return isochrones(*args, **kwargs)


def compute(req: IsochroneRequest) -> dict:
    return _isochrones(
        req.origins, req.thresholds, req.departure, direction=req.direction, traffic=req.traffic,
        mode=req.mode, profile=req.profile, points=req.points,
    )


def _origin_arg(text: str) -> tuple[float, float]:
    parts = text.split(",")
    if len(parts) != 2:
        raise IsochroneRequestError(f"--origin {text!r} must be LAT,LON")
    try:
        lat, lon = float(parts[0]), float(parts[1])
    except ValueError:
        raise IsochroneRequestError(f"--origin {text!r} must be LAT,LON") from None
    return _coordinate(lat, lon, f"--origin {text!r}")


def _read_points(path: str) -> Any:
    p = Path(path)
    try:
        if p.stat().st_size > MAX_POINTS_FILE_BYTES:
            raise IsochroneRequestError(f"--points file is larger than {MAX_POINTS_FILE_BYTES // (1024 * 1024)} MiB")
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        raise IsochroneRequestError(f"cannot read --points file: {e.strerror or type(e).__name__}") from None
    except UnicodeDecodeError:
        raise IsochroneRequestError("--points file is not UTF-8 text") from None
    try:
        return json.loads(text)
    except ValueError:
        raise IsochroneRequestError("--points file is not valid JSON") from None


def add_arguments(sub: Any) -> None:
    p = sub.add_parser("isochrone", help="drive-time bands around origins from prebuilt road data (modeled, offline)")
    p.add_argument("--origin", action="append", required=True, metavar="LAT,LON", help="repeat for several origins")
    p.add_argument("--minutes", type=float, nargs="+", required=True, metavar="MIN", help="band thresholds, e.g. 15 30")
    p.add_argument("--departure", required=True, metavar="ISO", help="ISO 8601 with a UTC offset, e.g. 2026-11-18T08:00:00-05:00")
    p.add_argument("--direction", choices=DIRECTIONS, default="outbound", help="outbound: travel away from the origins (default); inbound: toward them")
    p.add_argument("--mode", choices=MODES, default="individual", help="how origins combine (default individual)")
    p.add_argument("--profile", choices=PROFILES, default="car")
    p.add_argument("--no-traffic", action="store_true", help="free-flow speeds instead of the weekday traffic profile")
    p.add_argument("--points", metavar="GEOJSON", help="GeoJSON Point FeatureCollection to assign to bands")
    p.add_argument("--output", metavar="PATH", help="write the GeoJSON here (new file, never overwritten); default stdout")


def run(args: Any) -> int:
    if args.output and Path(args.output).exists():
        raise IsochroneRequestError(f"{args.output} already exists; not overwriting")
    minutes = [int(m) if float(m).is_integer() else m for m in args.minutes]
    body: dict[str, Any] = {
        "origins": [list(_origin_arg(o)) for o in args.origin], "thresholds": minutes,
        "departure": args.departure, "direction": args.direction, "traffic": not args.no_traffic,
        "mode": args.mode, "profile": args.profile,
    }
    if args.points:
        body["points"] = _read_points(args.points)
    result = compute(parse_request(body, CLI_LIMITS))
    text = json.dumps(result, indent=2)
    for w in result.get("warnings") or []:
        print(f"warning: {w}", file=sys.stderr)
    if args.output:
        try:
            with open(args.output, "x", encoding="utf-8") as f:
                f.write(text + "\n")
        except FileExistsError:
            raise IsochroneRequestError(f"{args.output} already exists; not overwriting") from None
        except OSError as e:
            raise IsochroneRequestError(f"cannot write {args.output}: {e.strerror or type(e).__name__}") from None
    else:
        print(text)
    return 0
