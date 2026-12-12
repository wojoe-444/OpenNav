"""In-process bindings for OpenNav's native Rust line-graph search (#64).

    from opennav_native import Graph, Router, NoRouteError
    g = Graph(node_lat, node_lon, tail, head, length_m, arc_in, arc_out)
    r = Router(g, edge_time, arc_cost, arc_real)            # exact search
    route = r.route([(edge, frac)], [(edge, frac)])         # -> Route
    routes = r.route_many([(src, dst), ...])                # Route or None per pair

See bindings/README.md for build steps, the data contract and limitations.
Opt-in passenger routing on a real RoadGraph (#81): `opennav_native.passenger.native_engine`.
"""
from ._native import (FRACTION_SLACK, Graph, NoRouteError, PassengerGraph, PassengerPath, PassengerRouter, Route,
                      Router, __version__)

__all__ = ["FRACTION_SLACK", "Graph", "NoRouteError", "PassengerGraph", "PassengerPath", "PassengerRouter", "Route",
           "Router", "__version__"]
