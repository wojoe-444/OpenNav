"""Notebook-friendly, offline Python API over the local OpenNav engine.

    import opennav as nav

    atl = nav.open("atlanta")                      # local, prebuilt data only: never downloads
    trip = atl.route((33.8976, -84.4945), "33.6392,-84.4430", depart="wed 08:00")
    trip.minutes, trip.miles, trip.summary
    print(trip)                                    # Maps-style text panel
    trip.steps, trip.alternatives, trip.geojson()

`open()` loads a region's road graph once; the returned `Region` is reused for any number of
routes. Nothing in this module touches the network: a region whose data has not been built
raises `RegionNotAvailable` with the build command.
Address inputs are resolved only against the region's local Overture address points.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Union
from zoneinfo import ZoneInfo

from .models import METERS_PER_MILE, Route, RouteRequest, RouteResult, Step
from .providers.base import ProviderError

if TYPE_CHECKING:
    from .overlay import OverlayResult, TrafficOverlay

__all__ = ["LatLon", "Place", "Region", "RegionNotAvailable", "RouteOption", "Trip", "open", "regions"]

DEFAULT_TIMEZONE = "America/New_York"
# Local wall-clock zone per region; the traffic model reads departures in this zone.
REGION_TIMEZONES: dict[str, str] = {"atlanta": "America/New_York"}


class RegionNotAvailable(RuntimeError):
    """The region's road data is not on this machine."""


class LatLon(NamedTuple):
    """A WGS84 coordinate. Plain `(lat, lon)` tuples are accepted wherever a LatLon is."""
    lat: float
    lon: float

    @classmethod
    def parse(cls, value: Any) -> "LatLon":
        """A validated LatLon from a LatLon, a (lat, lon) pair, a {"lat", "lon"} mapping or a
        "lat,lon" string. Raises ValueError for anything else or an impossible coordinate."""
        if isinstance(value, str):
            parts = value.split(",")
            if len(parts) != 2:
                raise ValueError(f"not a 'lat,lon' coordinate: {value!r}")
            lat, lon = parts
        elif isinstance(value, dict):
            try:
                lat, lon = value["lat"], value.get("lon", value.get("lng"))
            except KeyError:
                raise ValueError(f"coordinate mapping needs 'lat' and 'lon': {value!r}") from None
        else:
            try:
                lat, lon = value
            except (TypeError, ValueError):
                raise ValueError(f"not a (lat, lon) coordinate: {value!r}") from None
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            raise ValueError(f"coordinate values must be numbers: {value!r}") from None
        if not (math.isfinite(lat) and math.isfinite(lon)):
            raise ValueError(f"invalid coordinate {value!r}: latitude and longitude must be finite")
        if not -90.0 <= lat <= 90.0:
            raise ValueError(f"invalid coordinate {value!r}: latitude {lat:g} is outside -90 to 90")
        if not -180.0 <= lon <= 180.0:
            raise ValueError(f"invalid coordinate {value!r}: longitude {lon:g} is outside -180 to 180")
        return cls(lat, lon)

    def __str__(self) -> str:
        return f"{self.lat:.6f},{self.lon:.6f}"


# What `Region.route` accepts for an endpoint: coordinates, or a street address string.
Place = Union[LatLon, "tuple[float, float]", "list[float]", "dict[str, float]", str]


def _looks_numeric_pair(text: str) -> bool:
    parts = text.split(",")
    if len(parts) != 2:
        return False
    try:
        float(parts[0]), float(parts[1])
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class RouteOption:
    """One drivable route (the recommended one or an alternative), in readable units."""
    route: Route
    rank: int  # 0 = recommended

    @property
    def minutes(self) -> float:
        return self.route.duration_s / 60.0

    @property
    def free_flow_minutes(self) -> float | None:
        s = self.route.static_duration_s
        return None if s is None else s / 60.0

    @property
    def delay_minutes(self) -> float | None:
        d = self.route.traffic_delay_s
        return None if d is None else d / 60.0

    @property
    def distance_m(self) -> float:
        return self.route.distance_m

    @property
    def km(self) -> float:
        return self.route.distance_m / 1000.0

    @property
    def miles(self) -> float:
        return self.route.distance_m / METERS_PER_MILE

    @property
    def summary(self) -> str:
        return self.route.summary

    @property
    def warnings(self) -> list[str]:
        return list(self.route.warnings)

    @property
    def steps(self) -> list[Step]:
        return list(self.route.steps)

    @property
    def geometry(self) -> list[tuple[float, float]]:
        """The path as (lat, lon) points."""
        return list(self.route.geometry)

    def geojson(self) -> dict:
        """This route as a GeoJSON Feature (coordinates in [lon, lat] order)."""
        r = self.route
        return {
            "type": "Feature",
            "properties": {
                "rank": self.rank, "role": "best" if self.rank == 0 else "alternate",
                "summary": r.summary, "minutes": round(self.minutes, 2), "duration_s": r.duration_s,
                "static_duration_s": r.static_duration_s, "distance_m": r.distance_m,
                "miles": round(self.miles, 3), "warnings": list(r.warnings), "labels": list(r.labels),
            },
            "geometry": {"type": "LineString", "coordinates": [[lon, lat] for lat, lon in r.geometry]},
        }

    def __str__(self) -> str:
        text = f"{self.minutes:.0f} min ({self.miles:.1f} mi)"
        return f"{text} via {self.summary}" if self.summary else text

    def __repr__(self) -> str:
        return f"<RouteOption #{self.rank}: {self}>"


@dataclass(frozen=True)
class Trip:
    """The answer to one `Region.route` call. Readable fields describe the recommended route;
    `alternatives` holds the others, fastest first. `result` is the full `RouteResult`."""
    result: RouteResult
    origin: LatLon
    destination: LatLon
    departure: datetime  # the departure actually modeled (timezone-aware)
    overlay: OverlayResult | None = None

    @property
    def best(self) -> RouteOption:
        return RouteOption(self.result.best, 0)

    @property
    def options(self) -> list[RouteOption]:
        """Every route, recommended first."""
        return [RouteOption(r, i) for i, r in enumerate(self.result.routes)]

    @property
    def alternatives(self) -> list[RouteOption]:
        return self.options[1:]

    minutes = property(lambda self: self.best.minutes, doc="Modeled drive time of the recommended route.")
    free_flow_minutes = property(lambda self: self.best.free_flow_minutes)
    delay_minutes = property(lambda self: self.best.delay_minutes)
    distance_m = property(lambda self: self.best.distance_m)
    km = property(lambda self: self.best.km)
    miles = property(lambda self: self.best.miles)
    summary = property(lambda self: self.best.summary)
    warnings = property(lambda self: self.best.warnings)
    steps = property(lambda self: self.best.steps)
    geometry = property(lambda self: self.best.geometry)

    @property
    def traffic_note(self) -> str | None:
        return self.result.best.traffic_note

    def geojson(self) -> dict:
        """All routes as a GeoJSON FeatureCollection (recommended route first)."""
        return {"type": "FeatureCollection", "features": [o.geojson() for o in self.options]}

    def to_dict(self, include_geometry: bool = True) -> dict[str, Any]:
        return self.result.to_dict(include_geometry=include_geometry)

    def text(self, steps: bool = True) -> str:
        from .render import to_text
        return to_text(self.result, show_steps=steps)

    def map(self, *, height: int = 560, title: str | None = None, attribution: str | None = None):
        """An offline, interactive map of every route (recommended + alternatives).

        As the last expression in a notebook cell it renders inline; `.save(path)` writes a
        standalone HTML page; `.html` is that page. Thin wrapper over `opennav.render.show_map`.
        `attribution` overrides the road-data credit (for example, for your own data)."""
        from .render import show_map
        return show_map(self.result, height=height, title=title, attribution=attribution)

    def __str__(self) -> str:
        return self.text()

    def __repr__(self) -> str:
        alts = len(self.result.routes) - 1
        return (f"<Trip {self.origin} -> {self.destination} at {self.departure.isoformat(timespec='minutes')}: "
                f"{self.best}, {alts} alternative{'s' if alts != 1 else ''}>")

    def _repr_html_(self) -> str:  # Jupyter
        import html
        return f"<pre>{html.escape(self.text())}</pre>"


class Region:
    """A loaded region: its road graph, cost model and local geocoder, reused across routes.

    Build one with `opennav.open(name)`. `Region(engine, ...)` wraps an engine you already have
    (for example one built from your own Overture extract).
    """

    def __init__(self, engine, name: str = "custom", *, timezone: str = DEFAULT_TIMEZONE,
                 bbox: tuple[float, float, float, float] | None = None, geocoder=None,
                 alternatives: int = 2, traffic: bool = True):
        from .providers.opennav_local import OpenNavProvider
        self.name = name
        self.engine = engine
        self._native_engine = None
        self.timezone = timezone
        self.bbox = bbox  # (west, south, east, north), or None for "whatever the graph covers"
        self._geocoder = geocoder
        self._provider = OpenNavProvider(region=name, alternatives=alternatives, traffic_model=traffic)

    def __repr__(self) -> str:
        g = self.engine.graph
        return f"<Region {self.name!r}: {g.n_nodes:,} nodes, {g.n_edges:,} edges, tz {self.timezone}>"

    # ---- inputs
    def contains(self, point: Place) -> bool:
        p = LatLon.parse(point)
        if self.bbox is None:
            return True
        w, s, e, n = self.bbox
        return w <= p.lon <= e and s <= p.lat <= n

    def geocode(self, address: str) -> LatLon:
        """Resolve a street address with this region's local address points (no network)."""
        if self._geocoder is None:
            from .geocode import OvertureGeocoder
            self._geocoder = OvertureGeocoder([self.name])
        hit = self._geocoder.geocode(address)
        if hit is None:
            raise LookupError(f"address not found (or ambiguous) in local {self.name!r} address data: "
                              f"{address!r}; pass a (lat, lon) coordinate instead")
        return LatLon(float(hit[0]), float(hit[1]))

    def resolve(self, place: Place) -> LatLon:
        """A coordinate for any accepted endpoint form; addresses go through `geocode`."""
        if isinstance(place, str) and not _looks_numeric_pair(place):
            p = self.geocode(place)
        else:
            p = LatLon.parse(place)
        if not self.contains(p):
            raise ValueError(f"{p} is outside region {self.name!r} (bbox {self.bbox})")
        return p

    def departure(self, depart: datetime | str | None = None) -> datetime:
        """The timezone-aware departure for `depart`: None/"now" = the current local time, a naive
        datetime is local to the region, strings use `opennav.timeparse` ("wed 08:00", ISO, "5pm")."""
        zone = ZoneInfo(self.timezone)
        if depart is None or (isinstance(depart, str) and depart.strip().lower() == "now"):
            return datetime.now(zone)
        if isinstance(depart, str):
            from .timeparse import parse_departure
            return parse_departure(depart, tz=self.timezone).astimezone(zone)
        if isinstance(depart, datetime):
            return depart.astimezone(zone) if depart.tzinfo else depart.replace(tzinfo=zone)
        raise TypeError(f"depart must be a datetime, a string or None, not {type(depart).__name__}")

    # ---- routing
    def route(self, origin: Place, destination: Place, depart: datetime | str | None = None, *,
              alternatives: bool = True, overlay: TrafficOverlay | None = None, native: bool = False) -> Trip:
        """Route at region-local time. Set native=True for Rust snapping and path search."""
        if native and overlay is not None:
            raise ValueError("private overlays require Python routing; omit native=True")
        o, d = self.resolve(origin), self.resolve(destination)
        when = self.departure(depart)
        request = RouteRequest(origin=origin if isinstance(origin, str) else str(o),
                               destination=destination if isinstance(destination, str) else str(d),
                               departure=when, alternatives=alternatives)
        details = None
        try:
            if overlay is None:
                engine = self.engine
                if native:
                    if self._native_engine is None:
                        from .passenger import native_engine
                        self._native_engine = native_engine(engine)
                    engine = self._native_engine
                result = self._provider.route_points(engine, request, o, d)
            else:
                from .overlay import _route_points
                details = _route_points(self.engine, request, overlay, self._provider, o, d)
                result = details.result
        except ProviderError as e:
            raise ValueError(str(e)) from None
        return Trip(result=result, origin=o, destination=d, departure=when, overlay=details)

    # ---- reachability
    def isochrone(self, place: Place, minutes, *, depart: datetime | str | None = None,
                  arrive: datetime | str | None = None, direction: str | None = None,
                  traffic: bool | None = None):
        """Drive-time bands around `place`: an `opennav.region_isochrone.Isochrone`.

        `minutes` is one number or a list. Give `depart` (default: now) or `arrive`, parsed like
        `route`'s `depart`. `direction` defaults to "outbound" (drive away from `place`) with `depart`
        and "inbound" (drive to `place`) with `arrive`. With `arrive`, band m uses the traffic
        snapshot at arrive - m. See docs/isochrone-api.md.
        """
        from .region_isochrone import isochrone
        return isochrone(self, place, minutes, depart=depart, arrive=arrive, direction=direction, traffic=traffic)

    # ---- many-to-many (see opennav/matrix.py and docs/matrix.md)
    def _matrix_inputs(self, origins, destinations, depart):
        def points(name, places):
            if isinstance(places, (str, bytes)) or not hasattr(places, "__iter__"):
                raise TypeError(f"{name} must be a list of places, not {type(places).__name__}")
            out = []
            for k, p in enumerate(places):
                try:
                    out.append(self.resolve(p))
                except (ValueError, LookupError) as e:
                    raise type(e)(f"{name}[{k}]: {e}") from None
            return out
        o = points("origins", origins)
        d = o if destinations is None else points("destinations", destinations)
        return o, d, self.departure(depart)

    def _matrix_chunks(self, o, d, when, chunk_rows, alternatives):
        from .matrix import iter_matrix_chunks

        def recommended(origin, destination):
            best = self.route(origin, destination, depart=when, alternatives=True).result.best
            return best.distance_m, best.duration_s

        return iter_matrix_chunks(self.engine, o, d, when, chunk_rows=chunk_rows,
                                  traffic=self._provider.traffic_model,
                                  route_one=recommended if alternatives else None)

    def iter_matrix(self, origins, destinations=None, depart: datetime | str | None = None, *,
                    chunk_rows: int = 64, alternatives: bool = False):
        """Stream the origin x destination matrix as `MatrixChunk`s of whole origin rows, in order.

        Every input is resolved (and validated) before any routing; `destinations=None` means
        `origins`. One departure (default: now, region-local) applies to every cell.
        Set alternatives=True to match the recommended route, at higher cost."""
        from .matrix import check_chunk_rows
        check_chunk_rows(chunk_rows)
        o, d, when = self._matrix_inputs(origins, destinations, depart)
        return self._matrix_chunks(o, d, when, chunk_rows, alternatives)

    def matrix(self, origins, destinations=None, depart: datetime | str | None = None, *,
               chunk_rows: int = 64, alternatives: bool = False):
        """Travel time and distance for every origin x destination pair, as one dense `Matrix`.

        Cell (i, j) matches `route(origins[i], destinations[j], depart, alternatives=alternatives)`,
        in meters and seconds; cells with no route are NaN with a `status`. Refuses more than
        `opennav.matrix.MAX_MATRIX_CELLS` cells: use `iter_matrix` for those."""
        from .matrix import MAX_MATRIX_CELLS, Matrix, check_chunk_rows
        check_chunk_rows(chunk_rows)
        o, d, when = self._matrix_inputs(origins, destinations, depart)
        if len(o) * len(d) > MAX_MATRIX_CELLS:
            raise ValueError(f"{len(o)} x {len(d)} = {len(o) * len(d):,} cells is more than "
                             f"{MAX_MATRIX_CELLS:,}; stream it with Region.iter_matrix instead")
        chunks = self._matrix_chunks(o, d, when, chunk_rows, alternatives)
        return Matrix.from_chunks(o, d, when, chunks)


def regions() -> dict[str, bool]:
    """Configured regions and whether each one's prebuilt road data is on this machine."""
    from .data.regions import REGIONS
    return {name: _status(name)[0] for name in REGIONS}


def _status(name: str) -> tuple[bool, Path]:
    """(usable offline, region dir). Usable = a current graph exists, or the downloaded road segments
    exist so a stale or missing graph can be rebuilt locally without the network."""
    from .data.regions import region_dir
    d = region_dir(name)
    from .engine import graph
    cached = d / "graph.pkl"
    current = cached.is_file() and cached.stat().st_mtime >= Path(graph.__file__).stat().st_mtime
    return current or (d / "segments.parquet").is_file(), d


def open(name: str = "atlanta", *, alternatives: int = 2,
         traffic: bool = True, log=None) -> Region:  # noqa: A001 - `nav.open` is the public name
    """Load a configured region for routing.

    Only local data is used. Run `opennav data build --region NAME` to prepare it.
    The loaded engine is shared per process.
    """
    from .data.regions import REGIONS
    if name not in REGIONS:
        raise KeyError(f"unknown region {name!r}; configured regions: {sorted(REGIONS)}")
    ok, d = _status(name)
    if not ok:
        raise RegionNotAvailable(
            f"region {name!r} has no usable local road data in {d}. Build it with "
            f"`opennav data build --region {name}` (downloads road data from Overture Maps).")
    from .engine import Engine
    engine = Engine.load(name, log=log or (lambda *_: None))
    return Region(engine, name, timezone=REGION_TIMEZONES.get(name, DEFAULT_TIMEZONE), bbox=REGIONS[name],
                  alternatives=alternatives, traffic=traffic)
