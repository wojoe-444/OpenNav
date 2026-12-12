"""OpenNav: open source routing and traffic analysis.

    import opennav as nav
    atl = nav.open("atlanta")
    trip = atl.route((33.8976, -84.4945), (33.6392, -84.4430), depart="wed 08:00")

    nav.installed_regions(), nav.inspect("atlanta")   # local inventory, no network

See docs/python.md and docs/regions.md. The routing API is loaded lazily so `import opennav` stays light.
"""

from .models import CongestedSegment, Route, RouteRequest, RouteResult, Step

_API = ("LatLon", "Region", "RegionNotAvailable", "RouteOption", "Trip", "open", "regions")
# Explicit local region data management (opennav.manage); download/update are the only network calls.
_MANAGE = ("RegionDataError", "RegionInfo", "download", "inspect", "installed_regions", "remove", "update")

__all__ = ["CongestedSegment", "Route", "RouteRequest", "RouteResult", "Step", *_API, *_MANAGE]
__version__ = "0.1.0"


def __getattr__(name):
    if name in _API:
        from . import api
        return getattr(api, name)
    if name in _MANAGE:
        from . import manage
        return getattr(manage, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
