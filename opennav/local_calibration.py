"""Local calibration: fit per-road-class speed factors to *your own* observations.

This is deliberately separate from `opennav calibrate`, which fits the shared model to stored
Google Routes responses (developer ground truth under `cases/`). Local calibration reads only the
`SpeedObservation`s you pass in, returns a private copy of the parameters, and never touches
`engine/params.json`, the shared engine or any stored case:

    fit = calibrate_local(engine, my_overlay.entries)
    mine = engine.with_params(fit.params)       # a separate cached engine; the default is untouched
    fit.groups["residential"].ratio_applied      # e.g. 1.18: your residential streets run 18 % slower

Method: for every observation with `observed_at`, the observed edge time (length / speed_kph) is
compared with the shared model's traffic-aware time at that moment. Per road group (motorway ...
service, plus "link" for ramps) the samples-weighted median of log(observed / modeled) gives a
ratio, which scales that group's `time_factor` (and its `delay_s_per_km`, so free-flow time on the
group scales by exactly that ratio). Groups with fewer than `min_samples` samples are left alone
and ratios are clipped to `clip`. Restricted roads and parking aisles are not fitted (their time
also carries penalties or a fixed speed).
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field

import numpy as np

from .engine.graph import CLASSES, F_PARKING, F_RESTRICTED
from .engine.overlay import OverlayIndex
from .overlay import Provenance, SpeedObservation, TrafficOverlay


@dataclass
class GroupFit:
    ratio_raw: float        # median observed / modeled time
    ratio_applied: float    # after clipping (1.0 when too few samples)
    samples: int
    edges: int
    applied: bool


@dataclass
class LocalCalibration:
    params: object                                   # a private Params copy; pass to engine.with_params
    groups: dict[str, GroupFit] = field(default_factory=dict)
    skipped: list[tuple[int, str]] = field(default_factory=list)  # (entry index, reason)
    sources: list[str] = field(default_factory=list)

    @property
    def provenance(self) -> Provenance:
        return Provenance(source="local calibration from: " + ", ".join(self.sources) if self.sources
                          else "local calibration (no sources)", kind="calibration")


def _weighted_median(x: np.ndarray, w: np.ndarray) -> float:
    o = np.argsort(x)
    x, w = x[o], w[o]
    c = np.cumsum(w)
    return float(x[np.searchsorted(c, 0.5 * c[-1])])


def calibrate_local(engine, entries: "TrafficOverlay | list", *, min_samples: int = 3, clip: tuple[float, float] = (0.5, 2.0)) -> LocalCalibration:
    """Fit a private parameter set to `entries` (a `TrafficOverlay` or a list of entries; only
    `SpeedObservation`s with `observed_at` count, the rest are listed in `skipped`)."""
    g, model = engine.graph, engine.model
    fingerprint = None
    if isinstance(entries, TrafficOverlay):
        entries, fingerprint = entries.entries, entries.graph_fingerprint
    obs = [(i, e) for i, e in enumerate(entries) if isinstance(e, SpeedObservation)]
    skipped = [(i, "not a speed observation") for i, e in enumerate(entries) if not isinstance(e, SpeedObservation)]
    timed = [(i, e) for i, e in obs if e.observed_at is not None]
    skipped += [(i, "no observed_at") for i, e in obs if e.observed_at is None]
    overlay = TrafficOverlay(name="calibration", entries=[e for _, e in timed], graph_fingerprint=fingerprint)
    index = OverlayIndex.build(engine, overlay) if timed else None

    group_of = model.edge_group()
    names = CLASSES + ["link", "restricted"]
    logs: dict[str, list[tuple[float, int, np.ndarray]]] = {}
    for k, (i, e) in enumerate(timed):
        edges = index.edges[k]
        ok = ((g.flags[edges] & (F_PARKING | F_RESTRICTED)) == 0)
        if not ok.any():
            skipped.append((i, "restricted road or parking aisle"))
            continue
        edges = edges[ok]
        modeled = model.edge_times(e.observed_at, traffic=True)[edges]
        observed = g.length_m[edges] / (e.speed_kph / 3.6)
        for grp in np.unique(group_of[edges]):
            m = group_of[edges] == grp
            r = float(np.log(observed[m].sum() / modeled[m].sum()))
            logs.setdefault(names[grp], []).append((r, e.samples, edges[m]))

    params = copy.deepcopy(model.p)
    fits: dict[str, GroupFit] = {}
    for name, rows in sorted(logs.items()):
        x = np.array([r for r, _, _ in rows])
        w = np.array([s for _, s, _ in rows], dtype=float)
        n = int(w.sum())
        raw = math.exp(_weighted_median(x, w))
        use = n >= min_samples
        ratio = float(np.clip(raw, *clip)) if use else 1.0
        if use:
            params.time_factor[name] = params.time_factor[name] * ratio
            if name in params.delay_s_per_km:
                params.delay_s_per_km[name] = params.delay_s_per_km[name] * ratio
        fits[name] = GroupFit(ratio_raw=raw, ratio_applied=ratio, samples=n,
                              edges=len(np.unique(np.concatenate([ed for _, _, ed in rows]))), applied=use)
    sources = sorted({e.provenance.source for _, e in timed})
    return LocalCalibration(params=params, groups=fits, skipped=sorted(skipped), sources=sources)
