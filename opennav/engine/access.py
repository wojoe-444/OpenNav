"""Overture access rules and turn bans, compiled once and evaluated per versioned profile.

Design: docs/national-tiles.md section 3. This module is the single place where access semantics live;
`engine.graph.build_graph` (the monolithic oracle) and tile builders both call it.

Builder API (everything a builder needs; all pure functions, no I/O, no numpy):

    rules = compile_rules(seg["access_restrictions"])   # tuple[Rule], stored order, profile-neutral
    app = applicable(rules, frac, direction)            # stage 3: `between` covers frac, `heading` matches
    allowed, flags = evaluate(profile, app)             # stage 4: the one evaluator (flags: F_RESTRICTED/F_TIMED)
    evaluate_raw(profile, raw_rules, frac, direction)   # the three calls above in one

    b = compile_ban(prohibited_transition)              # Ban
    ban_applies(profile, b)                             # keep this ban for this profile?

    needs_residue(app)                                  # some rule depends on run-time context
    RuleTable().intern(app) -> id; .records             # interned rule records for a tile header

    CAR1, HGV1, PROFILES, get_profile("hgv@1"); profile.key, profile.content_hash

`frac` is the piece midpoint as a fraction of the segment, `direction` is "forward" or "backward"
(along / against the segment's digitised direction), exactly as `build_graph` evaluates them.

Profiles
--------
`car@1` is today's `car_access` bit for bit (golden tests in tests/test_access_golden.py): rules naming
only non-car modes are skipped; every rule with `when.vehicle` is skipped ("a passenger car passes");
a deny with `when.during` sets F_TIMED and leaves the edge allowed; rule order matters (a later rule
overwrites an earlier one); a mode-less, unconditional `allowed` does not re-allow. Turn bans: single hop
only, `during` dropped, non-car modes dropped, and `when.vehicle` is NOT checked, so a truck-only ban is
applied to cars (inherited quirk, design 3.3 / R7, kept on purpose and versioned).

`hgv@1` uses the same rule-order skeleton with the mode set {motor_vehicle, vehicle, hgv, truck} and
evaluates `when.vehicle` against fixed dimensions (height 4.0 m and weight 20,000 kg from the design; also
width 2.55 m, length 12.0 m, 3 axles, because Atlanta's rules use length and axle_count). A predicate
list applies when every predicate holds. A predicate that cannot be evaluated (unknown dimension or unit)
is resolved pessimistically: a deny or a ban applies, an allow does not. `during` follows the `flag`
policy (as car@1: timed denies only flag, timed bans are dropped); time-dependent evaluation is not
implemented. hgv@1 is a test/preservation profile: speeds and costs are the car's.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Iterable, NamedTuple

# Edge flags set by access evaluation (same values as engine.graph)
F_RESTRICTED = 2
F_TIMED = 8

FORWARD, BACKWARD = "forward", "backward"

# ---------------------------------------------------------------------------------------- units
_LENGTH_M = {"m": 1.0, "cm": 0.01, "km": 1000.0, "ft": 0.3048, "in": 0.0254, "yd": 0.9144, "mi": 1609.344}
_WEIGHT_KG = {"kg": 1.0, "g": 0.001, "t": 1000.0, "lb": 0.45359237, "oz": 0.028349523125,
              "st": 907.18474, "lt": 1016.0469088}  # st = US short ton, lt = long ton (Overture units)
_DIM_UNITS = {"height": _LENGTH_M, "width": _LENGTH_M, "length": _LENGTH_M, "weight": _WEIGHT_KG}
_CMP = {
    "greater_than": lambda a, b: a > b, "greater_than_equal": lambda a, b: a >= b,
    "less_than": lambda a, b: a < b, "less_than_equal": lambda a, b: a <= b,
    "equal": lambda a, b: a == b,
}


def vehicle_value_si(dim, value, unit) -> float | None:
    """Metres, kilograms or a count; None when the dimension/unit is not understood."""
    try:
        if dim == "axle_count":
            return float(value)
        if dim in _DIM_UNITS and unit in _DIM_UNITS[dim] and not isinstance(value, (list, tuple)):
            return float(value) * _DIM_UNITS[dim][unit]
    except (TypeError, ValueError):
        pass
    return None


def normalize_vehicle(preds) -> list[dict]:
    """Overture `when.vehicle` predicates -> [{dimension, comparison, value, unit, value_si}].
    The raw value/unit are always kept; `value_si` is None when not understood."""
    out = []
    for p in preds or []:
        dim, val, unit = p.get("dimension"), p.get("value"), p.get("unit")
        out.append({"dimension": dim, "comparison": p.get("comparison"),
                    "value": val if isinstance(val, (int, float, str, type(None))) else list(val),
                    "unit": unit, "value_si": vehicle_value_si(dim, val, unit)})
    return out


class VehiclePred(NamedTuple):
    dimension: str | None
    comparison: str | None
    value_si: float | None


@dataclass(frozen=True)
class VehicleDims:
    height_m: float
    weight_kg: float
    width_m: float
    length_m: float
    axle_count: int

    def get(self, dim: str | None) -> float | None:
        return {"height": self.height_m, "weight": self.weight_kg, "width": self.width_m,
                "length": self.length_m, "axle_count": float(self.axle_count)}.get(dim)


def vehicle_match(dims: VehicleDims, preds: Iterable[VehiclePred]) -> bool | None:
    """True if every predicate holds for `dims`, False if one fails, None if one cannot be evaluated
    (and none fails)."""
    unknown = False
    for p in preds:
        have, cmp = dims.get(p.dimension), _CMP.get(p.comparison)
        if have is None or cmp is None or p.value_si is None:
            unknown = True
            continue
        if not cmp(have, p.value_si):
            return False
    return None if unknown else True


# ---------------------------------------------------------------------------------------- rules
@dataclass(frozen=True)
class Rule:
    """One Overture access rule, profile-neutral. Falsy raw values compile to None / empty, which is how
    `car_access` treats them (`if not modes`, `if when.get(...)`)."""
    kind: str | None                      # denied | allowed | designated (raw access_type)
    between: tuple | None                 # (lo, hi) fraction of the segment, None = whole segment
    heading: str | None                   # raw when.heading; None = both directions
    modes: frozenset | None               # None = rule names no mode
    using: frozenset
    recognized: frozenset
    during: str | None                    # raw opening-hours string, not evaluated
    vehicle: tuple | None                 # tuple[VehiclePred]; None = no vehicle predicate
    raw: dict = field(compare=False, hash=False, repr=False)

    def covers(self, frac: float) -> bool:
        b = self.between
        return b is None or (b[0] - 1e-9 <= frac <= b[1] + 1e-9)

    def heading_ok(self, direction: str) -> bool:
        return self.heading is None or self.heading == direction

    @property
    def conditional(self) -> bool:
        return bool(self.using or self.recognized)

    def record(self) -> dict:
        """JSON-able record (the format tiles store): access_type, normalised vehicle, and the `when`
        fields that are set, plus `between`."""
        when = self.raw.get("when") or {}
        rec = {"access_type": self.kind, "vehicle": normalize_vehicle(when.get("vehicle"))}
        for k in ("mode", "heading", "using", "recognized", "during"):
            if when.get(k):
                rec[k] = list(when[k]) if isinstance(when[k], (list, tuple)) else when[k]
        if self.raw.get("between"):
            rec["between"] = [float(x) for x in self.raw["between"]]
        return rec


def _preds(raw) -> tuple | None:
    if not raw:
        return None
    return tuple(VehiclePred(p.get("dimension"), p.get("comparison"),
                             vehicle_value_si(p.get("dimension"), p.get("value"), p.get("unit"))) for p in raw)


def compile_rule(r: dict) -> Rule:
    when = r.get("when") or {}
    b = r.get("between")
    modes = when.get("mode")
    return Rule(kind=r.get("access_type"), between=(float(b[0]), float(b[1])) if b else None,
                heading=when.get("heading"), modes=frozenset(modes) if modes else None,
                using=frozenset(when.get("using") or ()), recognized=frozenset(when.get("recognized") or ()),
                during=when.get("during") or None, vehicle=_preds(when.get("vehicle")), raw=r)


def compile_rules(raw_rules) -> tuple:
    """Overture `access_restrictions` (list or None) -> tuple[Rule] in stored order."""
    return tuple(compile_rule(r) for r in raw_rules or ())


def applicable(rules: tuple, frac: float, direction: str) -> tuple:
    """Rules whose `between` covers `frac` and whose `heading` matches `direction`, order kept."""
    return tuple(r for r in rules if r.covers(frac) and r.heading_ok(direction))


# ---------------------------------------------------------------------------------------- profiles
@dataclass(frozen=True)
class Profile:
    """A versioned access profile. Its content hash covers every field, so a changed rule makes a new
    version (overlay/tile validity keys must include `key` and `content_hash`, design 7.5)."""
    name: str
    version: int
    modes: frozenset
    restricting_using: frozenset
    restricting_recognized: frozenset
    vehicle: VehicleDims | None = None    # None = vehicle predicates ignored (rule skipped)
    ban_vehicle: str = "apply"            # apply: vehicle-conditioned bans apply regardless | evaluate
    timed_policy: str = "flag"            # flag: timed denies set F_TIMED, timed bans dropped
    unknown_vehicle: str = "restrict"     # unevaluable predicate: deny/ban applies, allow does not

    def __post_init__(self):
        if self.timed_policy != "flag":
            raise ValueError("only timed_policy='flag' is implemented")
        if self.ban_vehicle not in ("apply", "evaluate") or self.unknown_vehicle != "restrict":
            raise ValueError("unsupported ban_vehicle / unknown_vehicle policy")
        if self.ban_vehicle == "evaluate" and self.vehicle is None:
            raise ValueError("ban_vehicle='evaluate' needs vehicle dimensions")

    @property
    def key(self) -> str:
        return f"{self.name}@{self.version}"

    def canonical(self) -> dict:
        d = asdict(self)
        for k in ("modes", "restricting_using", "restricting_recognized"):
            d[k] = sorted(d[k])
        d["semantics"] = SEMANTICS_VERSION
        return d

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.canonical(), sort_keys=True).encode()).hexdigest()


SEMANTICS_VERSION = 1  # bump when evaluate()/ban_applies() change meaning for any profile

_RESTRICTING_USING = frozenset({"at_destination", "as_customer", "to_deliver", "to_farm"})
_RESTRICTING_RECOGNIZED = frozenset({"as_private", "as_permitted", "as_employee", "as_customer"})

CAR1 = Profile("car", 1, modes=frozenset({"motor_vehicle", "car", "vehicle"}),
               restricting_using=_RESTRICTING_USING, restricting_recognized=_RESTRICTING_RECOGNIZED)
HGV1 = Profile("hgv", 1, modes=frozenset({"motor_vehicle", "vehicle", "hgv", "truck"}),
               restricting_using=_RESTRICTING_USING, restricting_recognized=_RESTRICTING_RECOGNIZED,
               vehicle=VehicleDims(height_m=4.0, weight_kg=20000.0, width_m=2.55, length_m=12.0, axle_count=3),
               ban_vehicle="evaluate")
PROFILES = {p.key: p for p in (CAR1, HGV1)}


def get_profile(key: str) -> Profile:
    try:
        return PROFILES[key]
    except KeyError:
        raise KeyError(f"unknown access profile {key!r}; known: {sorted(PROFILES)}") from None


def _vehicle_applies(profile: Profile, preds: tuple, restricting: bool) -> bool:
    m = vehicle_match(profile.vehicle, preds)
    return restricting if m is None else m


def evaluate(profile: Profile, app: tuple) -> tuple[bool, int]:
    """(allowed, flags) for one directed piece, from its `applicable` rules in stored order."""
    allowed, flags = True, 0
    for r in app:
        if r.modes is not None and not (r.modes & profile.modes):
            continue
        if r.vehicle is not None:
            if profile.vehicle is None or not _vehicle_applies(profile, r.vehicle, r.kind == "denied"):
                continue
        if r.kind == "denied":
            if r.during:
                flags |= F_TIMED
                continue
            if not r.conditional:
                allowed = False
        else:  # allowed / designated
            if r.conditional:
                if r.using & profile.restricting_using or r.recognized & profile.restricting_recognized:
                    flags |= F_RESTRICTED
                    allowed = True
            elif r.modes is not None:
                allowed = True
    return allowed, flags


def evaluate_raw(profile: Profile, raw_rules, frac: float, direction: str) -> tuple[bool, int]:
    if not raw_rules:
        return True, 0
    return evaluate(profile, applicable(compile_rules(raw_rules), frac, direction))


# ---------------------------------------------------------------------------------------- bans
@dataclass(frozen=True)
class Ban:
    """One Overture prohibited transition, profile-neutral."""
    hops: tuple            # ((connector_id, segment_id), ...)
    heading: str | None    # direction of travel on the from-segment
    final_heading: str | None
    modes: frozenset | None
    during: str | None
    vehicle: tuple | None
    raw: dict = field(compare=False, hash=False, repr=False)


def compile_ban(pt: dict) -> Ban:
    when = pt.get("when") or {}
    modes = when.get("mode")
    return Ban(hops=tuple((h.get("connector_id"), h.get("segment_id")) for h in pt.get("sequence") or ()),
               heading=when.get("heading"), final_heading=pt.get("final_heading"),
               modes=frozenset(modes) if modes else None, during=when.get("during") or None,
               vehicle=_preds(when.get("vehicle")), raw=pt)


def ban_applies(profile: Profile, b: Ban) -> bool:
    """Whether a profile keeps this ban. Single-hop only (multi-hop is a recorded coverage gap)."""
    if len(b.hops) != 1 or b.during:
        return False
    if b.modes is not None and not (b.modes & profile.modes):
        return False
    if b.vehicle is not None and profile.ban_vehicle == "evaluate":
        return _vehicle_applies(profile, b.vehicle, True)
    return True


# ---------------------------------------------------------------------------------------- residue
def needs_residue(app: tuple, built: Iterable[Profile] = (CAR1, HGV1)) -> bool:
    """True if a rule depends on run-time context (vehicle dimensions, a time window) or names only
    modes that no built profile uses, so its raw form must be kept with the edge (design 3.2 stage 6)."""
    modes = frozenset().union(*(p.modes for p in built))
    return any(r.vehicle is not None or r.during or (r.modes is not None and not r.modes & modes) for r in app)


class RuleTable:
    """Intern rule lists as JSON records; `intern` returns -1 for an empty list."""

    def __init__(self):
        self.records: list[list[dict]] = []
        self._ix: dict[str, int] = {}

    def intern(self, rules: Iterable[Rule]) -> int:
        recs = [r.record() for r in rules]
        if not recs:
            return -1
        s = json.dumps(recs, sort_keys=True, separators=(",", ":"))
        if s not in self._ix:
            self._ix[s] = len(self.records)
            self.records.append(recs)
        return self._ix[s]
