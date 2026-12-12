"""Corridor holdout: measure how well a calibration generalizes without touching shipped parameters.

    opennav evaluate --split splits/atlanta-corridor-holdout.json

A split file is versioned JSON with explicit case-id lists:

    {"version": 1, "train": ["a-to-b-wed-0800", ...], "holdout": ["c-to-d-wed-0800", ...]}

Both directions and all departure times of one corridor must sit on the same side: a reversed (or
re-timed) trip over the same two endpoints would leak the holdout road into the fit. The split is
validated before anything is fitted. The fit runs on the training ids only, on a private engine fork
with save=False; the holdout ids are scored with the shipped parameters and again with the fitted
ones, each through its own provider. Nothing is written: not opennav/engine/params.json, not a report.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

from . import bench, calibrate
from .cases import Case, UnusableTruthError, latest_truth, list_cases
from .providers import GoogleRoutesProvider, OpenNavProvider

SPLIT_VERSION = 1
SAME_POINT_M = 100.0  # endpoints closer than this are the same place


class SplitError(ValueError):
    """The split file or its case ids cannot be used for a holdout evaluation."""


@dataclass(frozen=True)
class Split:
    train: tuple[str, ...]
    holdout: tuple[str, ...]
    version: int = SPLIT_VERSION


def _id_list(data: dict, key: str) -> tuple[str, ...]:
    ids = data.get(key)
    if not isinstance(ids, list):
        raise SplitError(f"split {key!r} must be a list of case ids")
    if not ids:
        raise SplitError(f"split {key!r} is empty; an empty selection never means 'all cases'")
    bad = [i for i in ids if not isinstance(i, str) or not i.strip()]
    if bad:
        raise SplitError(f"split {key!r} has entries that are not case id strings: {bad!r}")
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise SplitError(f"split {key!r} lists duplicate case ids: {', '.join(dupes)}")
    return tuple(ids)


def load_split(path: str | Path) -> Split:
    """Parse a split file (structure only; see `validate_split` for the checks against the case catalog)."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SplitError(f"split file not found: {p}") from None
    except (OSError, ValueError) as e:
        raise SplitError(f"cannot read split file {p}: {e}") from None
    if not isinstance(data, dict):
        raise SplitError(f"split file {p} must contain a JSON object")
    version = data.get("version")
    if isinstance(version, bool) or version != SPLIT_VERSION:
        raise SplitError(f"unsupported split version {version!r} (expected {SPLIT_VERSION})")
    return Split(train=_id_list(data, "train"), holdout=_id_list(data, "holdout"))


def _point(text: str | None) -> tuple[float, float] | None:
    try:
        lat, lon = (float(x) for x in (text or "").split(","))
    except ValueError:
        return None
    return (lat, lon) if math.isfinite(lat) and math.isfinite(lon) else None


def _metres(a: tuple[float, float], b: tuple[float, float]) -> float:
    dlat = (a[0] - b[0]) * 111_320.0
    dlon = (a[1] - b[1]) * 111_320.0 * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(dlat, dlon)


def _same_place(a: str, b: str) -> bool:
    pa, pb = _point(a), _point(b)
    if pa is not None and pb is not None:
        return _metres(pa, pb) <= SAME_POINT_M
    return " ".join(a.lower().split()) == " ".join(b.lower().split())


def same_corridor(a: Case, b: Case) -> bool:
    """True when two cases join the same two places, in either direction and at any time."""
    return ((_same_place(a.origin, b.origin) and _same_place(a.destination, b.destination))
            or (_same_place(a.origin, b.destination) and _same_place(a.destination, b.origin)))


def validate_split(split: Split, available: list[str] | None = None) -> dict[str, Case]:
    """Check ids and endpoint leakage. Returns every referenced case, loaded. Raises SplitError."""
    known = set(list_cases() if available is None else available)
    overlap = sorted(set(split.train) & set(split.holdout))
    if overlap:
        raise SplitError(f"case ids in both train and holdout: {', '.join(overlap)}")
    unknown = sorted((set(split.train) | set(split.holdout)) - known)
    if unknown:
        raise SplitError(f"unknown case ids (no cases/<id>.json): {', '.join(unknown)}")
    loaded = {cid: Case.load(cid) for cid in (*split.train, *split.holdout)}
    leaks = [f"{t} (train) and {h} (holdout)"
             for h in split.holdout for t in split.train if same_corridor(loaded[t], loaded[h])]
    if leaks:
        raise SplitError("train and holdout share a corridor (the same endpoints, either direction, any "
                         "time): " + "; ".join(leaks) + ". Put every direction and time of a corridor on one side.")
    return loaded


def usable_truth(case_ids: tuple[str, ...] | list[str], log=print) -> list[str]:
    """The ids with a replayable stored Google response; the rest are logged and left out."""
    usable = []
    for cid in case_ids:
        try:
            found = latest_truth(Case.load(cid), GoogleRoutesProvider())
        except UnusableTruthError as e:
            log(f"skipped {cid}: {e}")
            continue
        if found is None:
            log(f"skipped {cid}: no stored Google response (run `opennav case run {cid}` once)")
            continue
        usable.append(cid)
    return usable


@dataclass
class Side:
    """Holdout metrics under one parameter set. Errors are modeled minus official best duration, in seconds."""
    mean_score: float
    scores: dict[str, float]
    errors_s: dict[str, float]

    @property
    def eta(self) -> dict:
        n = len(self.errors_s)
        return {"mae_min": sum(abs(e) for e in self.errors_s.values()) / n / 60,
                "bias_min": sum(self.errors_s.values()) / n / 60}


@dataclass
class Evaluation:
    region: str
    train_ids: list[str]
    holdout_ids: list[str]
    skipped_train: list[str]
    skipped_holdout: list[str]
    before: Side
    after: Side

    @property
    def score_delta(self) -> float:
        return self.after.mean_score - self.before.mean_score

    @property
    def mae_delta_min(self) -> float:
        return self.after.eta["mae_min"] - self.before.eta["mae_min"]

    def to_dict(self) -> dict:
        return {
            "region": self.region,
            "counts": {"train": len(self.train_ids), "holdout": len(self.holdout_ids),
                       "skipped_train": len(self.skipped_train), "skipped_holdout": len(self.skipped_holdout)},
            "train_ids": self.train_ids, "holdout_ids": self.holdout_ids,
            "skipped_train_ids": self.skipped_train, "skipped_holdout_ids": self.skipped_holdout,
            "before": {"mean_score": self.before.mean_score, **self.before.eta, "scores": self.before.scores,
                       "per_case_error_s": self.before.errors_s},
            "after": {"mean_score": self.after.mean_score, **self.after.eta, "scores": self.after.scores,
                      "per_case_error_s": self.after.errors_s},
            "delta": {"mean_score": self.score_delta, "eta_mae_min": self.mae_delta_min,
                      "eta_bias_min": self.after.eta["bias_min"] - self.before.eta["bias_min"]},
        }


def format_evaluation(ev: Evaluation) -> str:
    b, a = ev.before, ev.after
    lines = [
        f"holdout evaluation ({ev.region}): fitted on {len(ev.train_ids)} training case(s), "
        f"scored {len(ev.holdout_ids)} held-out case(s)",
    ]
    if ev.skipped_train or ev.skipped_holdout:
        lines.append(f"  skipped (no usable truth): {len(ev.skipped_train)} train, {len(ev.skipped_holdout)} holdout")
    lines += [
        f"  {'':18}{'shipped':>10}{'fitted':>10}{'delta':>10}",
        f"  {'mean score':18}{b.mean_score:>10.1f}{a.mean_score:>10.1f}{ev.score_delta:>+10.1f}",
        f"  {'ETA MAE (min)':18}{b.eta['mae_min']:>10.2f}{a.eta['mae_min']:>10.2f}{ev.mae_delta_min:>+10.2f}",
        f"  {'ETA bias (min)':18}{b.eta['bias_min']:>+10.2f}{a.eta['bias_min']:>+10.2f}"
        f"{a.eta['bias_min'] - b.eta['bias_min']:>+10.2f}",
        "  per held-out case (score, ETA error min; shipped -> fitted):",
    ]
    for cid in ev.holdout_ids:
        lines.append(f"    {cid:36} {b.scores[cid]:5.1f} -> {a.scores[cid]:5.1f}   "
                     f"{b.errors_s[cid] / 60:+6.2f} -> {a.errors_s[cid] / 60:+6.2f}")
    lines.append("negative ETA MAE delta = the fit generalizes; nothing was saved (params.json untouched).")
    return "\n".join(lines)


def _score(ids: list[str], provider: OpenNavProvider) -> Side:
    scores, errors = {}, {}
    for cid in ids:
        r = bench.run_case(Case.load(cid), provider)
        if r is None:
            raise SplitError(f"holdout case {cid!r} lost its stored ground truth during evaluation")
        ours, truth, s = r
        scores[cid] = s.total
        errors[cid] = ours.best.duration_s - truth.best.duration_s
    return Side(sum(scores.values()) / len(scores), scores, errors)


def evaluate(split: Split, region: str = "atlanta", log=print) -> Evaluation:
    """Validate, fit on `split.train` only (save=False), and compare the held-out cases before and after."""
    validate_split(split)
    train = usable_truth(split.train, log=log)
    holdout = usable_truth(split.holdout, log=log)
    if not train:
        raise SplitError("no training case has usable ground truth; cannot fit")
    if not holdout:
        raise SplitError("no held-out case has usable ground truth; nothing to measure")
    skipped_train = [c for c in split.train if c not in train]
    skipped_holdout = [c for c in split.holdout if c not in holdout]

    # Fit on a private fork of the engine with the training ids only; never saved.
    fitted = calibrate.calibrate(train, region=region, save=False, log=log)

    # Same held-out ids, each side through its own provider: shipped parameters, then the fitted ones.
    before = _score(holdout, OpenNavProvider(region=region))
    after = _score(holdout, OpenNavProvider(region=region, params=fitted))
    return Evaluation(region, list(train), list(holdout), skipped_train, skipped_holdout, before, after)
