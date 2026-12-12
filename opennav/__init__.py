"""OpenNav: open source routing and traffic analysis.

    import opennav as nav
    atl = nav.open("atlanta")
    trip = atl.route((33.8976, -84.4945), (33.6392, -84.4430), depart="wed 08:00")

See docs/python.md. The routing API is loaded lazily so `import opennav` stays light.
"""

from .models import CongestedSegment, Route, RouteRequest, RouteResult, Step

_API = ("LatLon", "Region", "RegionNotAvailable", "RouteOption", "Trip", "open", "regions")

__all__ = ["CongestedSegment", "Route", "RouteRequest", "RouteResult", "Step", *_API]
__version__ = "0.1.0"


def __getattr__(name):
    if name in _API:
        from . import api
        return getattr(api, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
