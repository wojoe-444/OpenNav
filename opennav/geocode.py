"""Minimal open geocoder over Overture address points (OpenAddresses and other open sources).

Coverage is uneven: e.g. the City of Atlanta has address points, most of Cobb
County does not yet. When an address is not found, pass "lat,lon" instead.

Private by construction: lookups read only `<data dir>/regions/<name>/addresses.parquet`
and never contact a service, so the text you look up never leaves the machine. The file is
downloaded only by the explicit `opennav data build --region NAME --addresses` command; a
missing file means no matches (see `missing_address_data`), never a fetch.
"""
from __future__ import annotations

import re
from functools import lru_cache

import pyarrow.parquet as pq

from .data.regions import REGIONS, region_dir

_ABBR = {"st": "street", "ave": "avenue", "rd": "road", "dr": "drive", "pkwy": "parkway", "ct": "court",
         "blvd": "boulevard", "ln": "lane", "pl": "place", "hwy": "highway", "cir": "circle", "trl": "trail",
         "n": "north", "s": "south", "e": "east", "w": "west", "ne": "northeast", "nw": "northwest",
         "se": "southeast", "sw": "southwest"}


def _norm(street: str) -> str:
    toks = re.sub(r"[^a-z0-9 ]", " ", street.lower()).split()
    return " ".join(_ABBR.get(t, t) for t in toks)


class OvertureGeocoder:
    def __init__(self, regions: list[str] | None = None):
        self.regions = regions or list(REGIONS)

    @lru_cache(maxsize=4)
    def _table(self, region: str):
        p = region_dir(region) / "addresses.parquet"
        if not p.exists():
            return None
        t = pq.read_table(p, columns=["number", "street", "postcode", "bbox"]).to_pydict()
        index: dict[tuple[str, str], list[tuple[float, float, str | None]]] = {}
        for num, st, pc, bb in zip(t["number"], t["street"], t["postcode"], t["bbox"]):
            if num and st:
                index.setdefault((num.strip(), _norm(st)), []).append((bb["ymin"], bb["xmin"], pc))
        return index

    def missing_address_data(self) -> list[str]:
        """Regions searched by this geocoder that have no local address file."""
        return [r for r in self.regions if self._table(r) is None]

    def geocode(self, text: str) -> tuple[float, float] | None:
        m = re.match(r"\s*(\d+[A-Za-z]?)\s+([^,]+)(?:,(.*))?", text)
        if not m:
            return None
        num, street, rest = m.group(1), _norm(m.group(2)), m.group(3) or ""
        pc = re.search(r"\b(\d{5})\b", rest)
        zip5 = pc.group(1) if pc else None
        exact: dict[tuple[float, float], tuple[float, float]] = {}
        prefix: dict[tuple[float, float], tuple[float, float]] = {}
        for region in self.regions:
            idx = self._table(region)
            if not idx:
                continue
            for (n, s), v in idx.items():
                if n != num:
                    continue
                if s == street:
                    bucket = exact
                elif s.startswith(street + " "):
                    bucket = prefix
                else:
                    continue
                for lat, lon, h_pc in v:
                    # ZIP filtering happens before ranking, so an exact match in the
                    # wrong ZIP can never shadow a prefix match in the requested one.
                    if zip5 and (h_pc or "").strip()[:5] != zip5:
                        continue
                    # Round away float noise so identical points from duplicate rows
                    # or overlapping regions collapse to one candidate.
                    bucket.setdefault((round(float(lat), 7), round(float(lon), 7)), (float(lat), float(lon)))
        # Exact street names beat longer prefix matches ("main" vs "main street east").
        best = exact or prefix
        # Several distinct candidates is ambiguous: never invent a midpoint.
        if len(best) != 1:
            return None
        return next(iter(best.values()))
