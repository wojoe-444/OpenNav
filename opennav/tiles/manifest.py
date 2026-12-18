"""Package manifest constants and its hash chain, importable without the build stack (standard library only).

The batch runtime (`TileStore`, `QueryPages`, `opennav.measure.workload`) needs the manifest's file name and
hash but never builds a package, so it imports them from here rather than from `build.py`, whose imports
reach `pyarrow` and the monolithic engine (design 8: no pyarrow in the batch runtime)."""
from __future__ import annotations

import hashlib
import json

MANIFEST = "manifest.json"
TRAFFIC_GEO_FIELDS = ("urban_radius_m", "urban_gamma")  # Params fields baked into stored traffic columns


def manifest_hash(body: dict) -> str:
    """SHA-256 (hex) of the canonical JSON of `body` without its own `manifest_hash` field."""
    b = {k: v for k, v in body.items() if k != "manifest_hash"}
    return hashlib.sha256(json.dumps(b, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def profile_fields(profile_key: str) -> dict:
    """Manifest fields that bind a non-car package to its profile definition (car@1 manifests are unchanged:
    car@1 is pinned by G1). The router refuses a package whose stored hash differs from the code's."""
    if profile_key == "car@1":
        return {}
    from ..engine.access import get_profile
    return {"profile_content_hash": get_profile(profile_key).content_hash}
