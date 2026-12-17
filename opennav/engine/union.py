"""Union graph: one build that keeps every edge any profile may use, laid out primary-profile first.

Design: docs/national-tiles.md 3.2 stage 5 (union retention) and 3.4 (memory-neutral for the car runtime).
This is the monolithic reference for what a tile builder must emit, and the "package" of parity test P7
(car vs hgv from the same files, each equal to its own monolithic oracle `build_graph(profile=...)`).

Layout. Edges are ordered `[A | B]`: group A = edges the primary profile (`profiles[0]`, car@1) allows, in
build order; group B = edges only other profiles allow, in build order. Every edge column is stored
contiguously in that order, so the primary view is the prefix `[0, n_active)` of each column: a zero-copy
slice that is bit-identical to `build_graph(profile=primary)`. With a memory-mapped package
(`UnionGraph.load(path, mmap=True)`) the suffix is never read for a car load.

Per-profile data (design 3.5) is stored per profile and never shared: which edges it may use (implicit
prefix for the primary, a bitmap for the others), its access flags (stored as the few entries that differ
from the primary's), and its turn bans. Node arrays are shared: `build_graph` creates a node for every
piece end whatever access says, so every profile has the same nodes. `b_build_pos` (the build position of
each group-B edge) lets a non-primary view list its edges in build order, the order its oracle uses.

Package files (`save`/`load`):

    union.json             profiles (key + content hash), counts, strings, signs, meta, SHA-256 per column
    cols/<name>.npy        one plain .npy per column (no pickle), memory-mappable

Limits: monolithic (whole graph in one set of columns, not tiles); hgv@1 uses the car speeds and cost
model; snapping and routing tie-breaks follow build order, as in the oracle.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import access as A
from .graph import RoadGraph, _build

FORMAT = "opennav-union"
FORMAT_VERSION = 3   # 3: graph build 2 node coordinates (engine.graph.GRAPH_BUILD); v2 packages fail closed
EDGE_COLS = ("src", "dst", "length_m", "cls", "flags", "speed_limit_kph", "name_idx", "ref_idx", "seg_idx",
             "piece_idx", "forward", "bearing_start", "bearing_end")


@dataclass
class UnionGraph:
    profiles: tuple                 # Profile objects; profiles[0] is the primary (group A)
    n_active: int                   # |A|
    cols: dict                      # node_lat, node_lon, EDGE_COLS, geom_off, geom (union, [A | B])
    allow_bits: dict                # profile key -> np.packbits of "may use" over union edges (not primary)
    flag_diff: dict                 # profile key -> (union ids int64, flags int32) where != cols["flags"]
    b_build_pos: np.ndarray         # int64 build position of each group-B edge (ascending)
    banned: dict                    # profile key -> int64 (k, 2) union edge pairs
    names: list
    refs: list
    seg_ids: list
    signs: dict                     # (union from, union to) -> text
    meta: dict = field(default_factory=dict)

    @property
    def n_edges(self) -> int:
        return len(self.cols["src"])

    @property
    def keys(self) -> list:
        return [p.key for p in self.profiles]

    def profile(self, key: str) -> A.Profile:
        for p in self.profiles:
            if p.key == key:
                return p
        raise KeyError(f"profile {key!r} is not in this union (has {self.keys})")

    def edges_of(self, key: str) -> np.ndarray:
        """Union edge ids the profile may use, in build order."""
        self.profile(key)
        if key == self.profiles[0].key:
            return np.arange(self.n_active, dtype=np.int64)
        n = self.n_edges
        ids = np.nonzero(np.unpackbits(np.asarray(self.allow_bits[key]), count=n))[0].astype(np.int64)
        bpos = np.asarray(self.b_build_pos, dtype=np.int64)
        build = np.empty(n, dtype=np.int64)
        keep = np.ones(n, dtype=bool)
        keep[bpos] = False
        build[:self.n_active] = np.nonzero(keep)[0]   # A edges fill the build positions B does not use
        build[self.n_active:] = bpos
        return ids[np.argsort(build[ids], kind="stable")]

    def flags_of(self, key: str) -> np.ndarray:
        """int32 access+base flags of every union edge under a profile."""
        if key == self.profiles[0].key:
            return np.asarray(self.cols["flags"])
        f = np.array(self.cols["flags"], dtype=np.int32)
        idx, val = self.flag_diff[key]
        f[np.asarray(idx)] = np.asarray(val)
        return f

    def counts(self) -> dict:
        out = {"union_edges": self.n_edges, "group_a": self.n_active, "group_b": self.n_edges - self.n_active}
        for k in self.keys:
            out[f"edges[{k}]"] = int(len(self.edges_of(k)))
            out[f"bans[{k}]"] = int(len(self.banned[k]))
        return out

    # ------------------------------------------------------------------------------------ views
    def view(self, key: str) -> RoadGraph:
        """The RoadGraph a profile routes on. For the primary profile every edge column is a slice of the
        union column (no copy); for others the profile's edges are gathered in build order. Either way the
        result equals `build_graph(parquet, profile=...)` array for array (tested, and P7 on Atlanta)."""
        p = self.profile(key)
        c = self.cols
        primary = key == self.profiles[0].key
        if primary:
            n = self.n_active
            cols = {k: c[k][:n] for k in EDGE_COLS}
            goff = c["geom_off"][:n + 1]
            geom = c["geom"][:int(goff[-1])]
            remap = None
            flags = cols["flags"]
        else:
            idx = self.edges_of(key)
            cols = {k: c[k][idx] for k in EDGE_COLS}
            gofs = np.asarray(c["geom_off"])
            lens = gofs[idx + 1] - gofs[idx]
            goff = np.zeros(len(idx) + 1, dtype=np.int64)
            goff[1:] = np.cumsum(lens)
            geom = np.asarray(c["geom"])[np.repeat(gofs[idx] - goff[:-1], lens) + np.arange(goff[-1])]
            remap = np.full(self.n_edges, -1, dtype=np.int64)
            remap[idx] = np.arange(len(idx))
            flags = self.flags_of(key)[idx]

        def rm(e: int) -> int:
            return int(e) if remap is None else int(remap[e])

        lim = self.n_active if primary else None
        signs = {}
        for (f, t), txt in self.signs.items():
            a, b = rm(f), rm(t)
            if a >= 0 and b >= 0 and (lim is None or (a < lim and b < lim)):
                signs[(a, b)] = txt
        banned = {(rm(f), rm(t)) for f, t in np.asarray(self.banned[key]).tolist()}
        meta = dict(self.meta)
        if p != A.CAR1:
            meta["access_profile"] = p.key
        return RoadGraph(node_lat=c["node_lat"], node_lon=c["node_lon"], src=cols["src"], dst=cols["dst"],
                         length_m=cols["length_m"], cls=cols["cls"], flags=flags,
                         speed_limit_kph=cols["speed_limit_kph"], name_idx=cols["name_idx"], ref_idx=cols["ref_idx"],
                         seg_idx=cols["seg_idx"], piece_idx=cols["piece_idx"], forward=cols["forward"],
                         geom_off=goff, geom=geom, bearing_start=cols["bearing_start"],
                         bearing_end=cols["bearing_end"], names=self.names, refs=self.refs, seg_ids=self.seg_ids,
                         signs=signs, banned=banned, meta=meta)

    # ------------------------------------------------------------------------------------ files
    def save(self, root: Path) -> dict:
        root = Path(root)
        (root / "cols").mkdir(parents=True, exist_ok=True)
        arrays = dict(self.cols)
        arrays["b_build_pos"] = np.asarray(self.b_build_pos, dtype=np.int64)
        for k in self.keys[1:]:
            arrays[f"allow.{k}"] = np.asarray(self.allow_bits[k], dtype=np.uint8)
            arrays[f"flagdiff_idx.{k}"] = np.asarray(self.flag_diff[k][0], dtype=np.int64)
            arrays[f"flagdiff_val.{k}"] = np.asarray(self.flag_diff[k][1], dtype=np.int32)
        for k in self.keys:
            arrays[f"banned.{k}"] = np.asarray(self.banned[k], dtype=np.int64).reshape(-1, 2)
        files = {}
        for name, arr in sorted(arrays.items()):
            fn = root / "cols" / f"{name}.npy"
            np.save(fn, np.ascontiguousarray(arr), allow_pickle=False)
            files[name] = {"bytes": fn.stat().st_size, "sha256": _sha256(fn)}
        body = {
            "format": FORMAT, "format_version": FORMAT_VERSION,
            "profiles": [{"key": p.key, "content_hash": p.content_hash, "definition": p.canonical()}
                         for p in self.profiles],
            "primary": self.keys[0], "n_active": self.n_active, "counts": self.counts(),
            "names": self.names, "refs": self.refs, "seg_ids": self.seg_ids,
            "signs": sorted([int(a), int(b), t] for (a, b), t in self.signs.items()),
            "meta": self.meta, "files": files,
        }
        tmp = root / "union.json.tmp"
        tmp.write_text(json.dumps(body, ensure_ascii=False))
        os.replace(tmp, root / "union.json")
        return body

    @staticmethod
    def load(root: Path, mmap: bool = True, verify: bool = False) -> "UnionGraph":
        """Open a package. `mmap=True` maps the columns read-only (a primary view then reads only the
        A-prefix pages). Profiles are resolved by key and their content hash must match this code's
        definition, otherwise ValueError (fail closed: semantics changed since the build)."""
        root = Path(root)
        body = json.loads((root / "union.json").read_text())
        if body.get("format") != FORMAT or body.get("format_version") != FORMAT_VERSION:
            raise ValueError(f"{root} is not an {FORMAT} v{FORMAT_VERSION} package")
        profiles = []
        for rec in body["profiles"]:
            p = A.get_profile(rec["key"])
            if p.content_hash != rec["content_hash"]:
                raise ValueError(f"profile {rec['key']} in {root} was built with another definition")
            profiles.append(p)
        arrs = {}
        for name, info in body["files"].items():
            fn = root / "cols" / f"{name}.npy"
            if verify and _sha256(fn) != info["sha256"]:
                raise ValueError(f"column {name} of {root} fails its SHA-256")
            arrs[name] = np.load(fn, mmap_mode="r" if mmap else None, allow_pickle=False)
        keys = [p.key for p in profiles]
        cols = {k: arrs[k] for k in ("node_lat", "node_lon", "geom_off", "geom", *EDGE_COLS)}
        return UnionGraph(profiles=tuple(profiles), n_active=int(body["n_active"]), cols=cols,
                          allow_bits={k: arrs[f"allow.{k}"] for k in keys[1:]},
                          flag_diff={k: (arrs[f"flagdiff_idx.{k}"], arrs[f"flagdiff_val.{k}"]) for k in keys[1:]},
                          b_build_pos=arrs["b_build_pos"],
                          banned={k: arrs[f"banned.{k}"] for k in keys},
                          names=body["names"], refs=body["refs"], seg_ids=body["seg_ids"],
                          signs={(a, b): t for a, b, t in body["signs"]}, meta=body["meta"])


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_union(segments_parquet: Path, profiles=(A.CAR1, A.HGV1), log=print) -> UnionGraph:
    """One pass over the parquet; keeps each directed piece any profile allows (design 3.2 stage 5)."""
    profiles = tuple(profiles)
    if len({p.key for p in profiles}) != len(profiles):
        raise ValueError("duplicate profile")
    b = _build(Path(segments_parquet), profiles, log)
    allow = b.allow
    in_a = allow[0]
    order = np.concatenate([np.nonzero(in_a)[0], np.nonzero(~in_a)[0]]).astype(np.int64)
    n_a = int(in_a.sum())
    pos = np.empty(len(order), dtype=np.int64)
    pos[order] = np.arange(len(order))
    a = b.arrays
    cols = {k: a[k][order] for k in EDGE_COLS}
    cols["flags"] = (a["flags"] | b.aflags[0])[order].astype(np.int32)
    goff = a["geom_off"]
    lens = goff[order + 1] - goff[order]
    noff = np.zeros(len(order) + 1, dtype=np.int64)
    noff[1:] = np.cumsum(lens)
    cols["geom"] = a["geom"][np.repeat(goff[order] - noff[:-1], lens) + np.arange(noff[-1])]
    cols["geom_off"] = noff
    cols["node_lat"], cols["node_lon"] = a["node_lat"], a["node_lon"]
    allow_bits, flag_diff, banned = {}, {}, {}
    for k, p in enumerate(profiles):
        pairs = sorted(b.banned[k])
        banned[p.key] = (pos[np.array(pairs, dtype=np.int64)] if pairs else np.zeros((0, 2), np.int64)).reshape(-1, 2)
        if k:
            allow_bits[p.key] = np.packbits(allow[k][order])
            fk = (a["flags"] | b.aflags[k])[order].astype(np.int32)
            diff = np.nonzero(fk != cols["flags"])[0].astype(np.int64)
            flag_diff[p.key] = (diff, fk[diff])
    signs = {(int(pos[f]), int(pos[t])): txt for (f, t), txt in b.signs.items()}
    u = UnionGraph(profiles=profiles, n_active=n_a, cols=cols, allow_bits=allow_bits, flag_diff=flag_diff,
                   b_build_pos=order[n_a:].copy(), banned=banned,
                   names=b.names, refs=b.refs, seg_ids=b.seg_ids, signs=signs, meta=dict(b.meta))
    log("union: " + ", ".join(f"{k} {v}" for k, v in u.counts().items()))
    return u

