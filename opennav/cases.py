"""Test cases: a named origin/destination/departure plus stored provider responses.

Layout:
  cases/<case_id>.json                       case definition (+ optional observed values)
  <data dir>/ground_truth/<case_id>/<provider>__<UTC timestamp>.json   raw provider payloads

Raw provider responses (e.g. Google) stay local and are never committed: they live
in the user's app data dir (see data_dir()), overridable with $OPENNAV_DATA_DIR.

Running a case reuses the newest stored payload for that provider unless
refresh=True, so a paid API is called once per case, not once per run.

Replay time. A stored payload is always replayed at the departure it was
requested for, never at the clock of whoever replays it:
  1. an explicit departure (the payload's "departure", or for legacy records
     without that key, request_body.departureTime) wins;
  2. otherwise the trip was requested for "now", i.e. the provider fetch time,
     so the payload's "fetched_at" (UTC ISO 8601, e.g.
     "2026-11-11T18:55:00.123456+00:00") is converted to the case timezone;
  3. a record with neither usable value cannot be replayed deterministically and
     raises UnusableTruthError. latest_truth skips such records (falling back to
     the next-newest usable one) and raises only if none is usable. Stored files
     are never rewritten.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .models import RouteRequest, RouteResult
from .providers import RoutingProvider
from .timeparse import parse_departure

ROOT = Path(__file__).resolve().parent.parent
CASES_DIR = ROOT / "cases"


def data_dir() -> Path:
    """Local, per-user storage outside the repo.

    $OPENNAV_DATA_DIR, else %APPDATA%\\opennav (Windows),
    ~/Library/Application Support/opennav (macOS), $XDG_DATA_HOME/opennav or
    ~/.local/share/opennav (Linux).
    """
    if os.environ.get("OPENNAV_DATA_DIR"):
        return Path(os.environ["OPENNAV_DATA_DIR"]).expanduser()
    if sys.platform == "win32" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "opennav"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "opennav"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "opennav"


def truth_dir() -> Path:
    return data_dir() / "ground_truth"


@dataclass
class Case:
    id: str
    origin: str
    destination: str
    departure: str = "now"
    timezone: str = "America/New_York"
    notes: str = ""
    # Optional "lat,lon" for each end, used when no ground truth gives resolved
    # endpoints (our geocoder does not cover every address yet).
    origin_point: str | None = None
    destination_point: str | None = None
    observed: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, case_id_or_path: str) -> "Case":
        p = Path(case_id_or_path)
        if not p.suffix:
            p = CASES_DIR / f"{case_id_or_path}.json"
        data = json.loads(p.read_text())
        return cls(**data)

    def request(self, now: datetime | None = None) -> RouteRequest:
        return RouteRequest(
            origin=self.origin,
            destination=self.destination,
            departure=parse_departure(self.departure, self.timezone, now=now),
        )


def list_cases() -> list[str]:
    return sorted(p.stem for p in CASES_DIR.glob("*.json"))


def stored_payloads(case_id: str, provider: str) -> list[Path]:
    return sorted((truth_dir() / case_id).glob(f"{provider}__*.json"))


class UnusableTruthError(ValueError):
    """A stored payload has no departure and no usable fetch timestamp to replay it at."""


def _load_usable(case: Case, provider: RoutingProvider) -> tuple[dict[str, Any], RouteRequest, Path] | None:
    """Newest stored payload that can be replayed deterministically, or None if there are none stored.

    Unusable (legacy) records are skipped, newest first. If records exist but none is
    usable, raises UnusableTruthError naming each file and why.
    """
    existing = stored_payloads(case.id, provider.name)
    problems: list[str] = []
    for path in reversed(existing):
        try:
            raw = json.loads(path.read_text())
            return raw, _request_from_payload(case, raw), path
        except (ValueError, TypeError) as e:  # JSONDecodeError and UnusableTruthError are ValueErrors
            problems.append(f"{path.name}: {e}")
    if problems:
        raise UnusableTruthError(
            f"No replayable stored {provider.name} response for case {case.id!r} "
            f"(re-run with --refresh to fetch a new one): " + "; ".join(problems))
    return None


def latest_truth(case: Case, provider: RoutingProvider) -> tuple[RouteResult, dict[str, Any], Path] | None:
    """Newest replayable stored ground-truth response for a case, parsed, or None if nothing is stored.

    Raises UnusableTruthError if responses are stored but none can be replayed.
    """
    found = _load_usable(case, provider)
    if found is None:
        return None
    raw, req, path = found
    return provider.parse(req, raw), raw, path


def _parse_stamp(value: Any, what: str, naive_tz: ZoneInfo | None) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise UnusableTruthError(f"{what} is not an ISO 8601 string: {value!r}")
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise UnusableTruthError(f"{what} is not ISO 8601: {value!r}") from None
    if dt.tzinfo is None:
        if naive_tz is None:
            raise UnusableTruthError(f"{what} has no UTC offset, so it is ambiguous: {value!r}")
        dt = dt.replace(tzinfo=naive_tz)
    return dt


def request_time(case: Case, raw: dict[str, Any]) -> datetime:
    """The moment a stored payload was requested for, in the case timezone (see module docstring)."""
    zone = ZoneInfo(case.timezone)
    explicit = raw.get("departure")
    if explicit is None and "departure" not in raw:
        explicit = (raw.get("request_body") or {}).get("departureTime")  # legacy records
    if explicit is not None:
        # A naive explicit departure is local to the case, like a case's own departure spec.
        return _parse_stamp(explicit, "departure", zone).astimezone(zone)
    if raw.get("fetched_at") is None:
        raise UnusableTruthError("no departure and no fetched_at, so the requested time is unknown")
    return _parse_stamp(raw["fetched_at"], "fetched_at", None).astimezone(zone)


def _request_from_payload(case: Case, raw: dict[str, Any]) -> RouteRequest:
    """Rebuild the request actually sent, so a cached answer is labelled with its real departure time.

    A "now" trip has no departure; it is replayed at its fetch time in the case timezone, so the
    result does not depend on when it is replayed. Raises UnusableTruthError if that is unknowable.
    """
    return RouteRequest(origin=case.origin, destination=case.destination, departure=request_time(case, raw))


def run_case(case: Case, provider: RoutingProvider, refresh: bool = False) -> tuple[RouteResult, Path, bool]:
    """Returns (result, payload_path, fetched_now).

    Our own engine is not ground truth: it always runs live and nothing is stored.
    """
    if not getattr(provider, "stores_responses", True):
        return provider.route(case.request()), None, True
    if not refresh:
        found = _load_usable(case, provider)
        if found is not None:
            raw, req, path = found
            return provider.parse(req, raw), path, False

    req = case.request()
    raw = provider.fetch_raw(req)
    raw["case_id"] = case.id
    raw["departure"] = req.departure.isoformat() if req.departure else None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = truth_dir() / case.id / f"{provider.name}__{stamp}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, indent=2))
    return provider.parse(req, raw), path, True


def compare_to_observed(result: RouteResult, observed: dict[str, Any]) -> list[tuple[str, Any, Any, bool]]:
    """Check a result against values read off a reference (e.g. a Maps screenshot).

    Returns rows of (field, expected, actual, ok). Tolerances are loose on purpose:
    traffic differs between when the screenshot was taken and when we query.
    """
    rows: list[tuple[str, Any, Any, bool]] = []
    best = result.best
    if "distance_mi" in observed:
        exp, act = observed["distance_mi"], round(best.distance_mi, 1)
        rows.append(("distance_mi", exp, act, abs(exp - act) <= max(0.5, 0.05 * exp)))
    if "duration_min" in observed:
        exp, act = observed["duration_min"], round(best.duration_s / 60)
        rows.append(("duration_min", exp, act, abs(exp - act) <= max(5, 0.25 * exp)))
    if "summary" in observed:
        exp, act = observed["summary"], best.summary
        rows.append(("summary", exp, act, exp.lower() in act.lower() or act.lower() in exp.lower()))
    if "summary" in observed:
        exp = observed["summary"].lower()
        match = next((i for i, r in enumerate(result.routes) if r.summary.lower() == exp), None)
        rows.append(("reference route returned", observed["summary"],
                     "missing" if match is None else ("best" if match == 0 else f"alternate {match}"), match is not None))
    for w in observed.get("warnings", []):
        act = any(w.lower().rstrip(".") in x.lower() for x in best.warnings)
        rows.append(("warning", w, best.warnings, act))
    if "min_alternates" in observed:
        exp, act = observed["min_alternates"], len(result.alternates)
        rows.append(("alternates", f">= {exp}", act, act >= exp))
    return rows
