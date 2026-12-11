"""Offline diff of two `opennav score` reports.

    opennav score-diff BEFORE.json AFTER.json

A mean over a changing case set can hide regressions, so only case ids present in
both reports are compared. Cases present on one side only are listed separately.
This module reads two JSON files and does arithmetic; it never loads the routing
engine or contacts a provider. Only the ``cases`` mapping of a report is used, so
reports with or without the newer ``eta`` and ``inputs`` sections both work.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

_PLACES = 3  # deltas are rounded so float noise (0.1 + 0.2) cannot break ties


class ReportError(ValueError):
    """A report file is unreadable or malformed, or the two reports cannot be compared."""


def _number(value, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ReportError(f"{where}: expected a finite number, got {value!r}")
    return float(value)


def load_report(path: str | Path) -> dict[str, dict]:
    """Read a report and return ``{case_id: {"total": float, "metrics": {name: float}}}``.

    A metric that is missing (or null) for a case is simply absent from its ``metrics``.
    """
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ReportError(f"{path}: no such file") from None
    except OSError as e:
        raise ReportError(f"{path}: cannot read ({e.strerror or e})") from None
    except ValueError as e:  # JSONDecodeError and UnicodeDecodeError
        raise ReportError(f"{path}: not valid JSON ({e})") from None
    if not isinstance(data, dict) or not isinstance(data.get("cases"), dict):
        raise ReportError(f"{path}: not a score report (expected an object with a 'cases' object)")
    cases: dict[str, dict] = {}
    for cid, entry in data["cases"].items():
        where = f"{path}: case {cid!r}"
        if not isinstance(entry, dict):
            raise ReportError(f"{where}: expected an object")
        if "total" not in entry:
            raise ReportError(f"{where}: missing 'total'")
        metrics = entry.get("metrics")
        if metrics is None:
            metrics = {}
        if not isinstance(metrics, dict):
            raise ReportError(f"{where}: 'metrics' must be an object")
        cases[cid] = {
            "total": _number(entry["total"], f"{where} total"),
            "metrics": {k: _number(v, f"{where} metric {k!r}") for k, v in metrics.items() if v is not None},
        }
    return cases


@dataclass
class CaseDiff:
    id: str
    before: float
    after: float
    delta: float
    metrics: dict[str, float | None]  # signed change per metric; None = absent on either side


@dataclass
class ReportDiff:
    shared: list[CaseDiff]  # worst total regression first, ties by id
    added: list[str]        # only in AFTER
    removed: list[str]      # only in BEFORE
    mean_before: float
    mean_after: float
    metric_means: dict[str, dict]  # name -> {"before", "after", "delta", "count"}; before/after/delta None if unavailable

    @property
    def mean_delta(self) -> float:
        return round(self.mean_after - self.mean_before, _PLACES)

    def to_dict(self) -> dict:
        return {
            "shared_count": len(self.shared),
            "mean_before": self.mean_before,
            "mean_after": self.mean_after,
            "mean_delta": self.mean_delta,
            "metrics": self.metric_means,
            "cases": [{"id": c.id, "before": c.before, "after": c.after, "delta": c.delta, "metrics": c.metrics}
                      for c in self.shared],
            "added": self.added,
            "removed": self.removed,
        }


def diff_reports(before: dict[str, dict], after: dict[str, dict]) -> ReportDiff:
    """Compare two loaded reports over their shared case ids."""
    ids = sorted(set(before) & set(after))
    if not ids:
        raise ReportError("no common case ids between the two reports; nothing to compare")
    shared = []
    for cid in ids:
        b, a = before[cid], after[cid]
        metrics = {m: (round(a["metrics"][m] - b["metrics"][m], _PLACES)
                       if m in a["metrics"] and m in b["metrics"] else None)
                   for m in sorted(set(b["metrics"]) | set(a["metrics"]))}
        shared.append(CaseDiff(cid, b["total"], a["total"], round(a["total"] - b["total"], _PLACES), metrics))
    shared.sort(key=lambda c: (c.delta, c.id))

    metric_means: dict[str, dict] = {}
    for m in sorted({m for c in shared for m in c.metrics}):
        # average only the cases where both sides have the metric, so before and after cover the same cases
        pairs = [(before[c.id]["metrics"][m], after[c.id]["metrics"][m]) for c in shared if c.metrics.get(m) is not None]
        if pairs:
            mb = sum(p[0] for p in pairs) / len(pairs)
            ma = sum(p[1] for p in pairs) / len(pairs)
            metric_means[m] = {"before": mb, "after": ma, "delta": round(ma - mb, _PLACES), "count": len(pairs)}
        else:
            metric_means[m] = {"before": None, "after": None, "delta": None, "count": 0}

    n = len(shared)
    return ReportDiff(shared=shared,
                      added=sorted(set(after) - set(before)),
                      removed=sorted(set(before) - set(after)),
                      mean_before=sum(c.before for c in shared) / n,
                      mean_after=sum(c.after for c in shared) / n,
                      metric_means=metric_means)


def _signed(x: float | None, places: int = 1) -> str:
    return "n/a" if x is None else f"{x:+.{places}f}"


def format_diff(d: ReportDiff, before_name: str = "BEFORE", after_name: str = "AFTER") -> str:
    lines = [f"{before_name} -> {after_name}",
             f"shared cases: {len(d.shared)}",
             f"mean total: {d.mean_before:.1f} -> {d.mean_after:.1f} ({_signed(d.mean_delta)})",
             "",
             "per-metric mean change (cases where both reports have the metric):"]
    width = max((len(m) for m in d.metric_means), default=0)
    for m, v in d.metric_means.items():
        if v["count"]:
            lines.append(f"  {m:<{width}}  {v['before']:.3f} -> {v['after']:.3f} ({_signed(v['delta'], 3)})  n={v['count']}")
        else:
            lines.append(f"  {m:<{width}}  unavailable (not in both reports for any shared case)")
    if not d.metric_means:
        lines.append("  (no metrics)")

    lines += ["", "cases, worst total change first:"]
    idw = max(len(c.id) for c in d.shared)
    for c in d.shared:
        lines.append(f"  {c.id:<{idw}}  {c.before:6.1f} -> {c.after:6.1f}  {_signed(c.delta):>7}")
        changed = [f"{m} {_signed(v, 3)}" if v is not None else f"{m} n/a" for m, v in c.metrics.items()
                   if v is None or v != 0]
        if changed:
            lines.append(f"  {'':<{idw}}  " + ", ".join(changed))

    lines += ["", f"added (only in {after_name}): " + (", ".join(d.added) or "none"),
              f"removed (only in {before_name}): " + (", ".join(d.removed) or "none")]
    return "\n".join(lines)


def diff_files(before_path: str | Path, after_path: str | Path) -> ReportDiff:
    return diff_reports(load_report(before_path), load_report(after_path))
