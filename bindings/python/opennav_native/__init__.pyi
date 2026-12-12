from collections.abc import Sequence

Snap = Sequence[tuple[int, float]]

__version__: str
FRACTION_SLACK: float

class NoRouteError(LookupError): ...

class Graph:
    def __init__(
        self,
        node_lat: Sequence[float],
        node_lon: Sequence[float],
        tail: Sequence[int],
        head: Sequence[int],
        length_m: Sequence[float],
        arc_in: Sequence[int],
        arc_out: Sequence[int],
        *,
        data_version: str = "",
    ) -> None: ...
    @property
    def n_nodes(self) -> int: ...
    @property
    def n_edges(self) -> int: ...
    @property
    def n_arcs(self) -> int: ...
    @property
    def data_version(self) -> str: ...

class Route:
    cost: float
    edges: list[int]
    start_frac: float
    end_frac: float
    distance_m: float
    duration_s: float
    method: str
    fallback: str
    shortcuts_used: int
    settled: int

class Router:
    def __init__(
        self,
        graph: Graph,
        edge_time: Sequence[float],
        arc_cost: Sequence[float],
        arc_real: Sequence[float],
        *,
        tiles: Sequence[int] | None = None,
        profile: str = "",
        profile_hash: str = "",
        time_key: str = "",
        params_key: str = "",
    ) -> None: ...
    def route(self, src: Snap, dst: Snap) -> Route: ...
    def route_many(self, pairs: Sequence[tuple[Snap, Snap]]) -> list[Route | None]: ...
    def path_cost(self, src: Snap, dst: Snap, edges: Sequence[int]) -> float | None: ...
    @property
    def has_overlay(self) -> bool: ...
    @property
    def n_shortcuts(self) -> int: ...

# ---- #81: passenger routing on a real RoadGraph (see opennav_native.passenger)

class PassengerGraph:
    def __init__(
        self,
        graph: Graph,
        geom_off: Sequence[int],
        geom_lat: Sequence[float],
        geom_lon: Sequence[float],
        highway: Sequence[bool],
        seg: Sequence[int],
        piece: Sequence[int],
        k_lat: float,
        k_lon: float,
    ) -> None: ...
    def snap(
        self, lat: float, lon: float, allow_highway: bool = False, k: int = 64
    ) -> tuple[float, float, float, list[tuple[int, float]]] | None: ...

class PassengerPath:
    edges: list[int]
    cost: float
    start_frac: float
    end_frac: float
    times: list[float]
    turns: list[float]
    distance_m: float
    duration_s: float
    method: str

class PassengerRouter:
    def __init__(
        self,
        graph: PassengerGraph,
        edge_time: Sequence[float],
        arc_cost: Sequence[float],
        arc_real: Sequence[float],
        *,
        tiles: Sequence[int] | None = None,
        profile: str = "",
        profile_hash: str = "",
        time_key: str = "",
        params_key: str = "",
    ) -> None: ...
    def search(
        self,
        src: Snap,
        dst: Snap,
        alternatives: int = 2,
        max_stretch: float = 0.3,
        max_share: float = 0.7,
    ) -> list[PassengerPath]: ...
    @property
    def has_overlay(self) -> bool: ...
