"""Offline place and address search over a regional index built from local data.

An optional companion to the address geocoder in ``geocode.py``. It searches two
kinds of record, both from files already on disk:

- **addresses**: Overture address points (``<region>/addresses.parquet``, written by
  ``opennav data build``);
- **places**: named points of interest, Overture places (``<region>/places.parquet``).
  Nothing downloads these automatically; ``python -m opennav.places fetch`` is an
  explicit, opt-in download from Overture's public bucket.

``build_place_index`` normalizes those sources into one compact file,
``<region>/place_index.parquet``. ``PlaceIndex`` loads it and answers queries in
memory with no network access. Results are deterministic: every candidate is
ranked on a total sort key (match tier, distance, confidence, normalized name,
coordinates, id), so neither row order nor region order can change an answer.

Outcomes are explicit. ``PlaceIndex.search`` returns a ``PlaceSearch`` whose
``status`` is ``found`` (one best candidate), ``ambiguous`` (several distinct
candidates tie for best; they are all returned, never averaged), ``not_found`` or
``missing_data`` (the index holds no records of the kind the query needs).
``PlaceIndex.resolve`` turns those into a coordinate or a typed exception.
"""
from __future__ import annotations

import argparse
import bisect
import difflib
import itertools
import json
import math
import re
import sys
import time
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

INDEX_FILE = "place_index.parquet"
INDEX_VERSION = "1"
ADDRESS_SOURCE = "addresses.parquet"
PLACE_SOURCE = "places.parquet"
PLACE_COLUMNS = ["id", "names", "categories", "confidence", "addresses", "geometry", "bbox"]

# Two candidates with the same normalized label closer than this are one place
# (duplicate rows, overlapping sources, a POI drawn twice).
DEDUPE_M = 50.0
FUZZY_CUTOFF = 0.8
TIERS = ("exact", "prefix", "tokens", "fuzzy")

_ABBR = {"st": "street", "ave": "avenue", "av": "avenue", "rd": "road", "dr": "drive", "pkwy": "parkway",
         "ct": "court", "blvd": "boulevard", "ln": "lane", "pl": "place", "hwy": "highway", "cir": "circle",
         "trl": "trail", "ter": "terrace", "sq": "square", "pt": "point", "expy": "expressway", "fwy": "freeway",
         "n": "north", "s": "south", "e": "east", "w": "west", "ne": "northeast", "nw": "northwest",
         "se": "southeast", "sw": "southwest", "mt": "mount", "ft": "fort", "intl": "international",
         "ctr": "center", "centre": "center", "univ": "university", "hosp": "hospital"}
_STATES = {"al", "ak", "az", "ar", "ca", "co", "ct", "de", "dc", "fl", "ga", "hi", "id", "il", "in", "ia", "ks",
           "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc",
           "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv", "wi", "wy",
           "usa", "us", "georgia"}
_UNIT = re.compile(r"(?:\b(?:apt|apartment|unit|suite|ste|fl|floor|rm|room)\.?\s*|#\s*)([a-z0-9-]+)\s*$", re.IGNORECASE)
_ADDRESS = re.compile(r"\s*(\d+[A-Za-z]?)(?:-\d+[A-Za-z]?)?\s+([^,]+?)\s*(?:,(.*))?$")
_ZIP = re.compile(r"\b(\d{5})(?:-\d{4})?\b")


class PlaceDataMissing(FileNotFoundError):
    """The local data a search needs has not been fetched or indexed."""


class PlaceNotFound(LookupError):
    def __init__(self, search: PlaceSearch):
        super().__init__(search.message)
        self.search = search


class AmbiguousPlace(LookupError):
    def __init__(self, search: PlaceSearch):
        super().__init__(search.message)
        self.search = search
        self.candidates = search.matches


# --------------------------------------------------------------------------- normalization

def normalize(text: str | None) -> str:
    """Lowercase, strip accents and punctuation, expand common abbreviations.

    Applied identically to indexed names and to queries, so "Peachtree St NE",
    "peachtree street northeast" and "Peachtree St. N.E." all compare equal.
    """
    if not text:
        return ""
    t = unicodedata.normalize("NFKD", str(text))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = t.replace("&", " and ")
    t = re.sub(r"(?<=\b[a-z])\.(?=[a-z]\.)", "", t)          # "n.e." -> "ne."
    t = re.sub(r"['’`]", "", t)                          # "Mary's" -> "marys"
    toks = re.sub(r"[^a-z0-9]+", " ", t).split()
    return " ".join(_ABBR.get(tok, tok) for tok in toks)


def _zip5(value) -> str:
    m = _ZIP.search(str(value or ""))
    return m.group(1) if m else ""


def _unit_key(unit: str | None) -> str:
    """"Apt 4", "Unit 4", "#4" and "4" all index as "4"."""
    unit = str(unit or "").strip()
    m = _UNIT.match(unit)
    return normalize(m.group(1) if m else unit)


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6_371_008.8 * math.asin(min(1.0, math.sqrt(a)))


# --------------------------------------------------------------------------- index rows

SCHEMA = pa.schema([
    ("kind", pa.string()),        # "address" | "place"
    ("id", pa.string()),
    ("label", pa.string()),       # display text
    ("name", pa.string()),        # normalized POI name, or normalized street for addresses
    ("number", pa.string()),      # house number (addresses only)
    ("unit", pa.string()),
    ("city", pa.string()),        # normalized
    ("postcode", pa.string()),    # 5-digit ZIP or ""
    ("category", pa.string()),
    ("confidence", pa.float64()),
    ("lat", pa.float64()),
    ("lon", pa.float64()),
])


# Row order of an index: addresses first, grouped by house number (see PlaceIndex).
SORT_KEY = ("kind", "number", "name", "unit", "lat", "lon", "id")


def _canonical(table: pa.Table, n_addr: int) -> bool:
    """True if addresses come first and each house number is one contiguous run."""
    kinds = table.column("kind")
    if n_addr and pc.sum(pc.equal(kinds.slice(0, n_addr), "address")).as_py() != n_addr:
        return False
    if not n_addr:
        return True
    nums = table.column("number").slice(0, n_addr).combine_chunks()
    enc = pc.dictionary_encode(nums)
    codes = enc.indices.to_numpy()
    return int(np.count_nonzero(codes[1:] != codes[:-1])) + 1 == len(enc.dictionary)


@dataclass(frozen=True)
class IndexStats:
    addresses: int = 0
    places: int = 0
    skipped: int = 0
    sources: tuple[str, ...] = ()


def _point(bbox) -> tuple[float, float] | None:
    if not bbox:
        return None
    try:
        lat = (float(bbox["ymin"]) + float(bbox["ymax"])) / 2
        lon = (float(bbox["xmin"]) + float(bbox["xmax"])) / 2
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


BATCH_ROWS = 65_536


def _batches(path: Path, wanted: Sequence[str]) -> Iterator[tuple[int, dict[str, list]]]:
    """(first row number, columns) per record batch; absent columns read as None."""
    pf = pq.ParquetFile(path)
    cols = [c for c in wanted if c in pf.schema_arrow.names]
    first = 0
    for rb in pf.iter_batches(batch_size=BATCH_ROWS, columns=cols):
        t = rb.to_pydict()
        yield first, {c: t.get(c) or [None] * rb.num_rows for c in wanted}
        first += rb.num_rows


def address_rows(path: Path) -> Iterator[dict | None]:
    """Overture address points -> index rows (None for a row that cannot be indexed)."""
    for first, t in _batches(path, ["id", "number", "street", "unit", "postcode", "postal_city",
                                    "address_levels", "bbox"]):
        for j, bbox in enumerate(t["bbox"]):
            num = str(t["number"][j] or "").strip()
            street = t["street"][j]
            pt = _point(bbox)
            if not num or not normalize(street) or pt is None:
                yield None
                continue
            city = t["postal_city"][j]
            if not city:
                # Overture orders levels coarse to fine (state, then city); take the finest.
                vals = [lv.get("value") for lv in (t["address_levels"][j] or [])
                        if isinstance(lv, dict) and lv.get("value")]
                city = vals[-1] if len(vals) > 1 else None
            unit = str(t["unit"][j] or "").strip()
            yield {"kind": "address", "id": str(t["id"][j] or f"address:{first + j}"),
                   "label": f"{num} {street}" + (f" {unit}" if unit else "") + (f", {city}" if city else ""),
                   "name": normalize(street), "number": num.lower(), "unit": _unit_key(unit),
                   "city": normalize(city), "postcode": _zip5(t["postcode"][j]), "category": "address",
                   "confidence": 1.0, "lat": pt[0], "lon": pt[1]}


def place_rows(path: Path) -> Iterator[dict | None]:
    """Overture places (named POIs) -> index rows (None for a row that cannot be indexed)."""
    for first, t in _batches(path, PLACE_COLUMNS):
        for j, bbox in enumerate(t["bbox"]):
            names = t["names"][j] or {}
            name = names.get("primary") if isinstance(names, dict) else None
            pt = _point(bbox)
            if not normalize(name) or pt is None:
                yield None
                continue
            cats = t["categories"][j] or {}
            addrs = t["addresses"][j] or []
            addr = addrs[0] if addrs and isinstance(addrs[0], dict) else {}
            conf = t["confidence"][j]
            conf = float(conf) if conf is not None and math.isfinite(float(conf)) else 0.0
            city = addr.get("locality")
            yield {"kind": "place", "id": str(t["id"][j] or f"place:{first + j}"),
                   "label": str(name) + (f", {city}" if city else ""), "name": normalize(name),
                   "number": "", "unit": "", "city": normalize(city), "postcode": _zip5(addr.get("postcode")),
                   "category": str(cats.get("primary") or "") if isinstance(cats, dict) else "",
                   "confidence": conf, "lat": pt[0], "lon": pt[1]}


def write_index(rows: Iterable[dict | None], out: Path, *, sources: Sequence[str] = ()) -> IndexStats:
    """Write index rows (any order; None counts as skipped) to ``out`` in canonical order.

    Rows are converted to Arrow BATCH_ROWS at a time and sorted by SORT_KEY in
    Arrow, so the build never holds every row as a Python object and the file is
    byte-for-byte reproducible from the same sources.
    """
    tables, pending, skipped = [], [], 0
    for r in rows:
        if r is None:
            skipped += 1
            continue
        pending.append(r)
        if len(pending) >= BATCH_ROWS:
            tables.append(pa.Table.from_pylist(pending, schema=SCHEMA))
            pending = []
    tables.append(pa.Table.from_pylist(pending, schema=SCHEMA))
    table = pa.concat_tables(tables).sort_by([(c, "ascending") for c in SORT_KEY])
    n_addr = pc.sum(pc.equal(table.column("kind"), "address")).as_py() or 0
    stats = IndexStats(addresses=n_addr, places=table.num_rows - n_addr, skipped=skipped, sources=tuple(sources))
    table = table.replace_schema_metadata({
        b"opennav_place_index": INDEX_VERSION.encode(),
        b"opennav_place_sources": ",".join(sources).encode(),
        b"opennav_place_skipped": str(skipped).encode(),
    })
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    # Modest row groups keep the decode buffers small when the index is loaded.
    pq.write_table(table, tmp, compression="zstd", row_group_size=BATCH_ROWS)
    tmp.replace(out)
    return stats


def build_place_index(region: str | None = None, *, directory: Path | None = None,
                      out: Path | None = None) -> tuple[Path, IndexStats]:
    """Build ``place_index.parquet`` from whichever local sources exist.

    Reads ``addresses.parquet`` and/or ``places.parquet`` in the region directory
    (or ``directory``). Raises PlaceDataMissing if neither exists. Never downloads.
    """
    d = _region_path(region, directory)
    readers = [(f, r) for f, r in ((ADDRESS_SOURCE, address_rows), (PLACE_SOURCE, place_rows)) if (d / f).exists()]
    if not readers:
        raise PlaceDataMissing(
            f"no place or address data in {d}: expected {ADDRESS_SOURCE} (from `opennav data build --addresses`) "
            f"and/or {PLACE_SOURCE} (from `python -m opennav.places fetch`)")
    out = out or d / INDEX_FILE
    rows = itertools.chain.from_iterable(reader(d / f) for f, reader in readers)
    return out, write_index(rows, out, sources=[f for f, _ in readers])


def _region_path(region: str | None, directory: Path | None) -> Path:
    if directory is not None:
        return Path(directory)
    if not region:
        raise ValueError("give a region name or a directory")
    from .data.regions import REGIONS, region_dir
    if region not in REGIONS:
        raise ValueError(f"unknown region {region!r}; configured: {', '.join(sorted(REGIONS))}")
    return region_dir(region)


# --------------------------------------------------------------------------- search

@dataclass(frozen=True)
class PlaceMatch:
    id: str
    kind: str
    label: str
    lat: float
    lon: float
    match: str                 # exact | prefix | tokens | fuzzy
    category: str = ""
    city: str = ""
    postcode: str = ""
    confidence: float = 0.0
    distance_m: float | None = None


@dataclass(frozen=True)
class PlaceSearch:
    query: str
    status: str                # found | ambiguous | not_found | missing_data
    matches: tuple[PlaceMatch, ...]
    message: str = ""

    @property
    def best(self) -> PlaceMatch | None:
        return self.matches[0] if self.status == "found" else None

    def to_dict(self) -> dict:
        return {"query": self.query, "status": self.status, "message": self.message,
                "matches": [asdict(m) for m in self.matches]}


@dataclass(frozen=True)
class _Query:
    kind: str                  # "address" | "place"
    tokens: tuple[str, ...]
    number: str = ""
    unit: str = ""
    city: str = ""
    postcode: str = ""


def parse_query(text: str, kind: str = "auto") -> _Query:
    """Split free text into a structured query. ``kind`` forces address or place parsing."""
    if not text or not text.strip():
        raise ValueError("empty place query")
    m = _ADDRESS.match(text) if kind in ("auto", "address") else None
    if m and normalize(m.group(2)):
        street, rest = m.group(2), m.group(3) or ""
        unit = ""
        um = _UNIT.search(street)
        if um and um.start() > 0:
            unit, street = um.group(0), street[:um.start()]
        city, postcode = _qualifiers(rest)
        return _Query("address", tuple(normalize(street).split()), number=m.group(1).lower(),
                      unit=_unit_key(unit), city=city, postcode=postcode)
    if kind == "address":
        raise ValueError(f"not an address (expected 'NUMBER STREET[, CITY STATE ZIP]'): {text!r}")
    head, _, rest = text.partition(",")
    city, postcode = _qualifiers(rest)
    toks = tuple(normalize(head).split())
    if not toks:
        raise ValueError(f"no searchable words in {text!r}")
    return _Query("place", toks, city=city, postcode=postcode)


def _qualifiers(rest: str) -> tuple[str, str]:
    postcode = _zip5(rest)
    words = [w for w in normalize(_ZIP.sub(" ", rest)).split() if w not in _STATES]
    return " ".join(words), postcode


class PlaceIndex:
    """In-memory search over index rows. Build with ``load``, ``for_region`` or ``from_rows``."""

    def __init__(self, table: pa.Table, sources: Sequence[str] = ()):
        # Text stays in Arrow and is read only for rows that become candidates.
        # Addresses come first, grouped by house number, so a number maps to a
        # row range; only place names are tokenized into Python postings.
        self.sources = tuple(sources)
        n_addr = pc.sum(pc.equal(table.column("kind"), "address")).as_py() or 0
        if not _canonical(table, n_addr):
            table = table.sort_by([(c, "ascending") for c in SORT_KEY])
        self._cols = {c: table.column(c)
                      for c in ("id", "label", "name", "number", "unit", "city", "postcode", "category")}
        self._n_addr = n_addr
        self._len = table.num_rows
        self._confidence = table.column("confidence").to_numpy()
        self._lat = table.column("lat").to_numpy()
        self._lon = table.column("lon").to_numpy()
        self._by_number: dict[str, range] = {}
        if n_addr:
            enc = pc.dictionary_encode(self._cols["number"].slice(0, n_addr).combine_chunks())
            codes, values = enc.indices.to_numpy(), enc.dictionary.to_pylist()
            starts = np.flatnonzero(np.r_[True, codes[1:] != codes[:-1]])
            ends = np.r_[starts[1:], n_addr]
            self._by_number = {values[codes[a]]: range(int(a), int(b)) for a, b in zip(starts, ends)}
        self._postings: dict[str, list[int]] = {}
        for j, name in enumerate(self._cols["name"].slice(n_addr).to_pylist()):
            for tok in set(name.split()):
                self._postings.setdefault(tok, []).append(n_addr + j)
        self._vocab = sorted(self._postings)
        self.counts = {"address": n_addr, "place": self._len - n_addr}

    def _str(self, col: str, i: int) -> str:
        return self._cols[col][i].as_py() or ""

    # ---- construction
    @classmethod
    def from_rows(cls, rows: Iterable[dict], sources: Sequence[str] = ()) -> PlaceIndex:
        """Index rows already in SCHEMA shape (missing text fields default to "")."""
        defaults = {f.name: ("" if f.type == pa.string() else 0.0) for f in SCHEMA}
        return cls(pa.Table.from_pylist([{**defaults, **r} for r in rows], schema=SCHEMA), sources)

    @classmethod
    def load(cls, path: Path) -> PlaceIndex:
        path = Path(path)
        if not path.exists():
            raise PlaceDataMissing(f"no place index at {path}; build it with "
                                   f"`python -m opennav.places build`")
        md = pq.read_schema(path).metadata or {}
        version = md.get(b"opennav_place_index", b"").decode()
        if version != INDEX_VERSION:
            raise PlaceDataMissing(f"{path} is place index version {version or 'unknown'}, expected "
                                   f"{INDEX_VERSION}; rebuild it with `python -m opennav.places build`")
        sources = [s for s in md.get(b"opennav_place_sources", b"").decode().split(",") if s]
        return cls(pq.read_table(path), sources)

    @classmethod
    def for_region(cls, region: str) -> PlaceIndex:
        directory = _region_path(region, None)
        index = directory / INDEX_FILE
        rebuild = f"python -m opennav.places build --region {region}"
        if not index.is_file():
            raise PlaceDataMissing(f"no place index at {index}; build it with `{rebuild}`")
        metadata = pq.read_schema(index).metadata or {}
        sources = metadata.get(b"opennav_place_sources", b"").decode().split(",")
        stamp = index.stat().st_mtime_ns
        for name in (ADDRESS_SOURCE, PLACE_SOURCE):
            source = directory / name
            present = source.is_file()
            if present != (name in sources) or (present and source.stat().st_mtime_ns > stamp):
                raise PlaceDataMissing(f"{name} changed; rebuild the place index with `{rebuild}`")
        return cls.load(index)

    def __len__(self) -> int:
        return self._len

    # ---- queries
    def search(self, text: str, *, kind: str = "auto", near: tuple[float, float] | None = None,
               radius_km: float | None = None, city: str | None = None, postcode: str | None = None,
               category: str | None = None, limit: int = 10) -> PlaceSearch:
        """Ranked candidates for ``text``. See the module docstring for the statuses.

        ``city``/``postcode`` add to what the text says; ``near`` ranks by distance
        and, with ``radius_km``, drops candidates farther away. ``category`` keeps
        only POIs whose category contains it. Ambiguity is decided before ``limit``.
        """
        if kind not in ("auto", "address", "place"):
            raise ValueError(f"kind must be auto, address or place, not {kind!r}")
        if radius_km is not None and near is None:
            raise ValueError("radius_km needs near=(lat, lon)")
        q = parse_query(text, kind)
        if city:
            q = _Query(q.kind, q.tokens, q.number, q.unit, normalize(city), q.postcode)
        if postcode:
            q = _Query(q.kind, q.tokens, q.number, q.unit, q.city, _zip5(postcode) or str(postcode))
        if not self.counts[q.kind] and not (kind == "auto" and self.counts["place"]):
            have = ", ".join(self.sources) or "nothing"
            need = ADDRESS_SOURCE if q.kind == "address" else PLACE_SOURCE
            return PlaceSearch(text, "missing_data", (),
                               f"the place index has no {q.kind} records (built from {have}); "
                               f"add {need} to the region and rebuild")
        tiers = self._address_tiers(q) if q.kind == "address" else self._place_tiers(q)
        cat = normalize(category) if category else ""
        ranked: list[tuple[tuple, PlaceMatch]] = []
        for tier, rows in enumerate(tiers):
            for i in rows:
                if not self._keep(i, q, cat):
                    continue
                lat, lon, conf = float(self._lat[i]), float(self._lon[i]), float(self._confidence[i])
                dist = _haversine_m(near[0], near[1], lat, lon) if near else None
                if radius_km is not None and dist > radius_km * 1000:
                    continue
                kind_i = "address" if i < self._n_addr else "place"
                number = self._str("number", i)
                m = PlaceMatch(self._str("id", i), kind_i, self._str("label", i), lat, lon, TIERS[tier],
                               self._str("category", i), self._str("city", i), self._str("postcode", i), conf,
                               None if dist is None else round(dist, 1))
                key = (tier, round(dist, 1) if dist is not None else 0.0, -conf, self._str("name", i), number,
                       self._str("unit", i), round(lat, 7), round(lon, 7), m.id)
                ranked.append((key, m))
            if ranked:
                break                    # a better tier hides every worse one
        ranked.sort(key=lambda km: km[0])
        matches = _dedupe(ranked)
        if not matches and kind == "auto" and q.kind == "address" and self.counts["place"]:
            # "1600 Club" or "7 Stars Diner" look like addresses; try them as names too.
            alt = self.search(text, kind="place", near=near, radius_km=radius_km, city=city,
                              postcode=postcode, category=category, limit=limit)
            if alt.status in ("found", "ambiguous"):
                return alt
        if not matches:
            return PlaceSearch(text, "not_found", (), f"no {q.kind} matches {text!r} in the local index")
        if len(matches) > 1:
            return PlaceSearch(text, "ambiguous", tuple(matches[:limit]),
                               f"{len(matches)} distinct {q.kind}s match {text!r}; add a city, ZIP, "
                               f"category or near/radius to narrow it")
        return PlaceSearch(text, "found", tuple(matches), "")

    def resolve(self, text: str, **kwargs) -> tuple[float, float]:
        """One (lat, lon) for ``text``, or PlaceNotFound / AmbiguousPlace / PlaceDataMissing."""
        res = self.search(text, **kwargs)
        if res.status == "found":
            return res.best.lat, res.best.lon
        if res.status == "ambiguous":
            raise AmbiguousPlace(res)
        if res.status == "missing_data":
            raise PlaceDataMissing(res.message)
        raise PlaceNotFound(res)

    # ---- internals
    def _keep(self, i: int, q: _Query, cat: str) -> bool:
        # A requested ZIP is strict (as in geocode.py); a requested city only
        # rejects rows that name a different city, since many rows carry none.
        if q.postcode and self._str("postcode", i) != q.postcode:
            return False
        if q.city and self._str("city", i) and self._str("city", i) != q.city:
            return False
        if q.unit and self._str("unit", i) != q.unit:
            return False
        if cat and cat not in normalize(self._str("category", i)):
            return False
        return True

    def _address_tiers(self, q: _Query) -> list[list[int]]:
        street = " ".join(q.tokens)
        exact, prefix, fuzzy = [], [], []
        rows = self._by_number.get(q.number, [])
        for i in rows:
            s = self._str("name", i)
            if s == street:
                exact.append(i)
            elif _is_prefix(q.tokens, s.split()):
                prefix.append(i)
        if not exact and not prefix:
            for i in rows:
                if _fuzzy_tokens(q.tokens, self._str("name", i).split()):
                    fuzzy.append(i)
        return [exact, prefix, [], fuzzy]

    def _prefix_rows(self, prefix: str) -> set[int]:
        out: set[int] = set()
        j = bisect.bisect_left(self._vocab, prefix)
        while j < len(self._vocab) and self._vocab[j].startswith(prefix):
            out.update(self._postings[self._vocab[j]])
            j += 1
        return out

    def _place_tiers(self, q: _Query) -> list[list[int]]:
        toks = q.tokens
        cand: set[int] | None = None
        for tok in toks[:-1]:
            post = set(self._postings.get(tok, ()))
            cand = post if cand is None else cand & post
        last = self._prefix_rows(toks[-1])
        cand = last if cand is None else cand & last
        phrase = " ".join(toks)
        exact, prefix, tokens = [], [], []
        for i in cand:
            name = self._str("name", i)
            if name == phrase:
                exact.append(i)
            elif _is_prefix(toks, name.split()):
                prefix.append(i)
            else:
                tokens.append(i)            # every word present, any order
        if exact or prefix or tokens:
            return [exact, prefix, tokens, []]
        return [[], [], [], self._fuzzy_place_rows(toks)]

    def _fuzzy_place_rows(self, toks: Sequence[str]) -> list[int]:
        cand: set[int] | None = None
        for tok in toks:
            post: set[int] = set()
            for v in {tok, *_close(tok, self._vocab)}:
                post.update(self._postings.get(v, ()))
            cand = post if cand is None else cand & post
            if not cand:
                return []
        return sorted(cand or ())


def _close(tok: str, vocab: Sequence[str]) -> list[str]:
    """Vocabulary words within FUZZY_CUTOFF of ``tok`` (same first letter, similar length)."""
    if len(tok) < 4:
        return []                       # short words are too easy to confuse
    lo = bisect.bisect_left(vocab, tok[0])
    hi = bisect.bisect_left(vocab, chr(ord(tok[0]) + 1))
    pool = [v for v in vocab[lo:hi] if abs(len(v) - len(tok)) <= 2]
    return difflib.get_close_matches(tok, pool, n=8, cutoff=FUZZY_CUTOFF)


def _is_prefix(query: Sequence[str], name: Sequence[str]) -> bool:
    """Name starts with the query words; the last query word may be cut short.

    "main" -> "main street east", "home dep" -> "home depot", "krog" -> "kroger".
    """
    k = len(query)
    return 0 < k <= len(name) and list(name[:k - 1]) == list(query[:-1]) and name[k - 1].startswith(query[-1])


def _fuzzy_tokens(query: Sequence[str], name: Sequence[str]) -> bool:
    """Each query word equals, or is a near-typo of, the name word in the same position."""
    if not query or len(query) > len(name):
        return False
    return all(a == b or (len(a) >= 4 and a[0] == b[0]
                          and difflib.SequenceMatcher(None, a, b).ratio() >= FUZZY_CUTOFF)
               for a, b in zip(query, name))


def _dedupe(ranked: list[tuple[tuple, PlaceMatch]]) -> list[PlaceMatch]:
    """Collapse same-label candidates within DEDUPE_M of a better-ranked one.

    Kept candidates are bucketed on a ~110 m grid, so each one is compared only
    with same-label candidates in its own and the 8 neighbouring cells.
    """
    cell = 0.001                        # degrees; > DEDUPE_M in latitude and (below 60 deg) longitude
    grid: dict[tuple, list[PlaceMatch]] = {}
    out: list[PlaceMatch] = []
    for key, m in ranked:
        ident = key[3:6]                # (name, number, unit)
        cy, cx = math.floor(m.lat / cell), math.floor(m.lon / cell)
        if any(_haversine_m(k.lat, k.lon, m.lat, m.lon) < DEDUPE_M
               for dy in (-1, 0, 1) for dx in (-1, 0, 1) for k in grid.get((ident, cy + dy, cx + dx), ())):
            continue
        grid.setdefault((ident, cy, cx), []).append(m)
        out.append(m)
    return out


# --------------------------------------------------------------------------- command line

def fetch_places(region: str, release: str | None = None, log=print) -> Path:
    """Opt-in download of Overture places for a configured region (public bucket, no key)."""
    from .data import overture
    from .data.regions import REGIONS
    out = _region_path(region, None) / PLACE_SOURCE
    return overture.fetch("places", "place", PLACE_COLUMNS, REGIONS[region], out, release, log)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m opennav.places", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="download Overture places for a region (network, opt-in)")
    f.add_argument("--region", required=True)
    b = sub.add_parser("build", help="build place_index.parquet from local sources (offline)")
    b.add_argument("--region")
    b.add_argument("--dir", type=Path, help="directory holding addresses.parquet / places.parquet")
    s = sub.add_parser("search", help="search a built index (offline)")
    s.add_argument("query")
    s.add_argument("--region")
    s.add_argument("--index", type=Path, help="path to a place_index.parquet")
    s.add_argument("--kind", choices=["auto", "address", "place"], default="auto")
    s.add_argument("--near", help="LAT,LON to rank by distance")
    s.add_argument("--radius-km", type=float)
    s.add_argument("--city")
    s.add_argument("--postcode")
    s.add_argument("--category")
    s.add_argument("--limit", type=int, default=10)
    args = ap.parse_args(argv)
    try:
        if args.cmd == "fetch":
            fetch_places(args.region)
        elif args.cmd == "build":
            t0 = time.perf_counter()
            out, st = build_place_index(args.region, directory=args.dir)
            print(f"wrote {out}: {st.addresses} addresses, {st.places} places, {st.skipped} rows skipped "
                  f"(from {', '.join(st.sources)}) in {time.perf_counter() - t0:.1f}s")
        else:
            if args.index is None and not args.region:
                ap.error("search needs --region or --index")
            idx = PlaceIndex.load(args.index) if args.index else PlaceIndex.for_region(args.region)
            near = tuple(float(x) for x in args.near.split(",")) if args.near else None
            res = idx.search(args.query, kind=args.kind, near=near, radius_km=args.radius_km,
                             city=args.city, postcode=args.postcode, category=args.category, limit=args.limit)
            print(json.dumps(res.to_dict(), indent=2))
            return {"found": 0, "missing_data": 2}.get(res.status, 1)
    except (PlaceDataMissing, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
