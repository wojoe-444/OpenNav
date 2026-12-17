"""Portable, versioned `.opennav` region packs around a #57 tile package (issue #70; docs/tile-packs.md).

One `.opennav` file carries a whole tile package directory (`manifest.json`, `tiles/*.otile` and any
sidecar such as `snap-order/`) so a region can be copied as a single file, checked offline, unpacked
safely, or routed on directly without unpacking.

Layout (all integers little-endian):

    0   8   magic  b"ONAVPACK"
    8   4   pack_version (u32)            refused before anything else is parsed if unknown
    12  4   header_len (u32)              bounded by MAX_HEADER_BYTES
    16  32  SHA-256 of the header bytes
    48  n   header: UTF-8 JSON (sorted keys, no whitespace)
    ... zero padding to a multiple of ALIGN
    payloads: each file's bytes at its own ALIGN-aligned offset, in header order, zero padded between

The header lists every file as `{path, offset, size, sha256}` plus a summary of the inner tile manifest
(`content`) and the exact `pack_bytes`, so truncation and appended bytes are both errors. Packing is
deterministic: no timestamps, files sorted by path, so the same package always gives the same bytes.

Safety rules: no pickle anywhere (JSON and raw bytes only); every path is a short relative POSIX path of
plain components (no `..`, no absolute or drive paths, no backslashes, no Windows device names, no
case-insensitive duplicates, no file/directory clashes); reads are chunked (CHUNK bytes) or one tile at a
time, never the whole pack; unpacking writes into a fresh staging directory beside the destination,
verifies every hash and then the tile package itself, and only then renames it into place.

Integrity is SHA-256 (detects corruption and accidental mixing); like the tile manifest hash chain, it is
not a signature.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .manifest import MANIFEST, manifest_hash
from .fileio import BoundedReader
from .format import SCHEMA_VERSION
from .keys import TileError, TileIntegrityError
from .store import TileStore

PACK_MAGIC = b"ONAVPACK"
PACK_VERSION = 1
PACK_FORMAT = "opennav-pack"
PACK_SUFFIX = ".opennav"
ALIGN = 4096
CHUNK = 1 << 20
PREAMBLE = struct.Struct("<8sII32s")          # magic, version, header_len, header sha256
MAX_HEADER_BYTES = 32 << 20
MAX_FILES = 250_000
MAX_PATH_CHARS = 240
MAX_DEPTH = 8
MAX_MANIFEST_BYTES = 64 << 20

_PART = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_WIN_DEVICES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


class PackError(TileError):
    """Base class for `.opennav` pack problems."""


class PackIntegrityError(PackError, TileIntegrityError):
    """The pack is truncated, corrupt, inconsistent, or its contents do not match their hashes."""


class PackVersionError(PackError):
    """The pack (or the tile package inside it) uses a version this reader does not understand."""


class UnsafePathError(PackIntegrityError):
    """A member path could escape the destination or is not portable."""


# ----------------------------------------------------------------------------- paths
def check_member_path(path: str) -> str:
    """Return `path` if it is a safe, portable relative member path, else raise `UnsafePathError`."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_CHARS:
        raise UnsafePathError(f"member path {path!r}: empty, not a string, or longer than {MAX_PATH_CHARS}")
    parts = path.split("/")
    if len(parts) > MAX_DEPTH:
        raise UnsafePathError(f"member path {path!r}: deeper than {MAX_DEPTH} levels")
    for part in parts:
        if not _PART.match(part) or part.endswith("."):
            raise UnsafePathError(f"member path {path!r}: component {part!r} is not a plain portable name")
        if part.split(".")[0].lower() in _WIN_DEVICES:
            raise UnsafePathError(f"member path {path!r}: {part!r} is a reserved device name")
    return path


def _check_path_set(paths: list[str]) -> None:
    folded: set[str] = set()
    for p in paths:
        f = p.casefold()
        if f in folded:
            raise UnsafePathError(f"duplicate member path (ignoring case): {p!r}")
        folded.add(f)
    dirs = {"/".join(p.casefold().split("/")[:i]) for p in paths for i in range(1, p.count("/") + 1)}
    clash = folded & dirs
    if clash:
        raise UnsafePathError(f"member path is both a file and a directory: {sorted(clash)[0]!r}")


def _align(n: int) -> int:
    return n + (-n) % ALIGN


# ----------------------------------------------------------------------------- header
@dataclass
class PackEntry:
    path: str
    offset: int
    size: int
    sha256: str


@dataclass
class PackHeader:
    pack_version: int
    header: dict
    entries: list[PackEntry]
    pack_bytes: int
    content: dict
    by_path: dict = field(default_factory=dict)

    def __post_init__(self):
        self.by_path = {e.path: e for e in self.entries}


def _hash_file(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
            n += len(b)
    return n, h.hexdigest()


def _content_summary(manifest: dict) -> dict:
    return {"format": manifest.get("format"), "schema_version": manifest.get("schema_version"),
            "data_version": manifest.get("data_version"), "manifest_hash": manifest.get("manifest_hash"),
            "profile": manifest.get("profile"), "tiles": len(manifest.get("tiles", []))}


def _check_manifest(m: dict, where: str) -> None:
    """The same checks `TileStore` makes on a manifest, with version problems reported as `PackVersionError`."""
    if not isinstance(m, dict) or m.get("format") != "opennav-tiles":
        raise PackIntegrityError(f"{where}: not an opennav tile manifest")
    if m.get("schema_version") != SCHEMA_VERSION:
        raise PackVersionError(f"{where}: tile schema_version {m.get('schema_version')!r} is not supported "
                               f"by this reader ({SCHEMA_VERSION}); use a matching opennav or rebuild the tiles")
    if m.get("manifest_hash") != manifest_hash(m):
        raise PackIntegrityError(f"{where}: manifest hash does not verify (manifest edited or corrupt)")
    if not isinstance(m.get("tiles"), list):
        raise PackIntegrityError(f"{where}: manifest has no tile list")


def read_header(path: Path) -> PackHeader:
    """Parse and structurally validate a pack's header (bounded read; payloads are not hashed here)."""
    path = Path(path)
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            pre = f.read(PREAMBLE.size)
            if len(pre) < PREAMBLE.size or pre[:8] != PACK_MAGIC:
                raise PackIntegrityError(f"{path}: not an .opennav pack (bad magic or too short)")
            _, version, hlen, hsha = PREAMBLE.unpack(pre)
            if version != PACK_VERSION:
                newer = "newer than" if version > PACK_VERSION else "older than"
                raise PackVersionError(f"{path}: pack_version {version} is {newer} this reader "
                                       f"(supports {PACK_VERSION}); use a matching opennav")
            if hlen == 0 or hlen > MAX_HEADER_BYTES or PREAMBLE.size + hlen > size:
                raise PackIntegrityError(f"{path}: header length {hlen} is out of bounds")
            raw = f.read(hlen)
    except OSError as e:
        raise PackIntegrityError(f"{path}: cannot read pack: {e}") from None
    if len(raw) != hlen or hashlib.sha256(raw).digest() != hsha:
        raise PackIntegrityError(f"{path}: header checksum does not match (truncated or corrupt)")
    try:
        h = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise PackIntegrityError(f"{path}: header is not valid JSON: {e}") from None
    if not isinstance(h, dict) or h.get("format") != PACK_FORMAT or h.get("pack_version") != PACK_VERSION:
        raise PackIntegrityError(f"{path}: header does not describe an {PACK_FORMAT} v{PACK_VERSION}")
    files, pack_bytes, content = h.get("files"), h.get("pack_bytes"), h.get("content")
    if not isinstance(files, list) or not isinstance(pack_bytes, int) or not isinstance(content, dict):
        raise PackIntegrityError(f"{path}: header is missing files, pack_bytes or content")
    if len(files) > MAX_FILES:
        raise PackIntegrityError(f"{path}: {len(files)} files listed (limit {MAX_FILES})")
    if pack_bytes != size:
        raise PackIntegrityError(f"{path}: file is {size} bytes, header says {pack_bytes} (truncated or appended)")
    if content.get("schema_version") != SCHEMA_VERSION:
        raise PackVersionError(f"{path}: contains tile schema_version {content.get('schema_version')!r}; "
                               f"this reader supports {SCHEMA_VERSION}")
    entries = []
    pos = _align(PREAMBLE.size + hlen)
    for i, fe in enumerate(files):
        if not isinstance(fe, dict):
            raise PackIntegrityError(f"{path}: file entry {i} is not an object")
        p, off, n, sha = fe.get("path"), fe.get("offset"), fe.get("size"), fe.get("sha256")
        check_member_path(p)
        if not (isinstance(off, int) and isinstance(n, int) and isinstance(sha, str) and _HEX64.match(sha)):
            raise PackIntegrityError(f"{path}: file entry {p!r} has a bad offset, size or sha256")
        if off != pos or n < 0 or off + n > size:
            raise PackIntegrityError(f"{path}: file entry {p!r} is not where the layout puts it")
        entries.append(PackEntry(p, off, n, sha))
        pos = _align(off + n) if i + 1 < len(files) else off + n
    if pos != size:
        raise PackIntegrityError(f"{path}: payloads end at {pos}, file is {size} bytes")
    _check_path_set([e.path for e in entries])
    if MANIFEST not in {e.path for e in entries}:
        raise PackIntegrityError(f"{path}: no {MANIFEST} inside the pack")
    return PackHeader(version, h, entries, pack_bytes, content)


def _read_member(f, entry: PackEntry, limit: int) -> bytes:
    if entry.size > limit:
        raise PackIntegrityError(f"{entry.path}: {entry.size} bytes exceeds the {limit}-byte read limit")
    f.seek(entry.offset)
    b = f.read(entry.size)
    if len(b) != entry.size or hashlib.sha256(b).hexdigest() != entry.sha256:
        raise PackIntegrityError(f"{entry.path}: contents do not match the pack's SHA-256")
    return b


def _manifest_from_pack(f, hdr: PackHeader, where: str) -> dict:
    raw = _read_member(f, hdr.by_path[MANIFEST], MAX_MANIFEST_BYTES)
    try:
        m = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise PackIntegrityError(f"{where}: {MANIFEST} is not valid JSON: {e}") from None
    _check_manifest(m, f"{where}:{MANIFEST}")
    if _content_summary(m) != hdr.content:
        raise PackIntegrityError(f"{where}: header content summary does not match the manifest inside")
    return m


def _check_tiles_listed(m: dict, hdr: PackHeader, where: str) -> None:
    """Every manifest tile is in the pack with the same size and SHA-256; no unlisted tile files."""
    listed = set()
    for t in m["tiles"]:
        name = check_member_path(t.get("file"))
        listed.add(name)
        e = hdr.by_path.get(name)
        if e is None:
            raise PackIntegrityError(f"{where}: tile file {name} is listed in the manifest but not packed")
        if e.size != t.get("bytes") or e.sha256 != t.get("sha256"):
            raise PackIntegrityError(f"{where}: {name} size/SHA-256 in the pack disagree with the manifest")
    extra = sorted(p for p in hdr.by_path if p.startswith("tiles/") and p.endswith(".otile") and p not in listed)
    if extra:
        raise PackIntegrityError(f"{where}: tile files not listed in the manifest: {extra}")


# ----------------------------------------------------------------------------- pack
def _package_files(src: Path) -> list[tuple[str, Path]]:
    out = []
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        d = Path(dirpath)
        for name in list(dirnames):
            if (d / name).is_symlink():
                raise UnsafePathError(f"{d / name}: symbolic links are not packed")
        dirnames.sort()
        for name in sorted(filenames):
            p = d / name
            if name.endswith(".tmp"):
                continue  # an interrupted write; never part of a package
            if p.is_symlink() or not p.is_file():
                raise UnsafePathError(f"{p}: only regular files are packed")
            out.append((check_member_path(p.relative_to(src).as_posix()), p))
    out.sort(key=lambda x: (x[0] != MANIFEST, x[0]))  # manifest first, then by path
    return out


def pack(src: Path, out: Path, *, overwrite: bool = False, verify: str = "full") -> dict:
    """Write tile package directory `src` to the single file `out` (normally `*.opennav`).

    The package is opened with `TileStore(src, verify=verify)` first, so a broken package is never
    packed. Memory is bounded by CHUNK (files are hashed, then copied, in chunks; a file that changes
    between the two passes is an error). The pack is written to a temporary sibling and renamed."""
    src, out = Path(src), Path(out)
    store = TileStore(src, verify=verify)
    if out.resolve().is_relative_to(src.resolve()):
        raise PackError(f"{out}: the pack cannot be written inside the package it packs")
    if out.exists() and not overwrite:
        raise PackError(f"{out}: already exists (pass overwrite=True to replace it)")
    files = _package_files(src)
    if len(files) > MAX_FILES:
        raise PackError(f"{src}: {len(files)} files (limit {MAX_FILES})")
    _check_path_set([p for p, _ in files])
    sizes = [_hash_file(p) for _, p in files]
    entries_wo_offset = [(rel, n, sha) for (rel, _), (n, sha) in zip(files, sizes)]
    content = _content_summary(store.manifest)

    def header_bytes(first_offset: int) -> tuple[bytes, list[dict], int]:
        pos, fl = first_offset, []
        for i, (rel, n, sha) in enumerate(entries_wo_offset):
            fl.append({"path": rel, "offset": pos, "size": n, "sha256": sha})
            pos = _align(pos + n) if i + 1 < len(entries_wo_offset) else pos + n
        if not fl:
            pos = first_offset
        body = {"format": PACK_FORMAT, "pack_version": PACK_VERSION, "content": content, "files": fl,
                "pack_bytes": pos, "align": ALIGN}
        return json.dumps(body, sort_keys=True, separators=(",", ":")).encode(), fl, pos

    first = ALIGN
    for _ in range(16):  # offsets depend on the header length, which depends on the offsets
        raw, fl, total = header_bytes(first)
        need = _align(PREAMBLE.size + len(raw))
        if need == first:
            break
        first = need
    else:  # pragma: no cover - converges in two or three passes
        raise PackError("pack header layout did not converge")
    if len(raw) > MAX_HEADER_BYTES:
        raise PackError(f"pack header would be {len(raw)} bytes (limit {MAX_HEADER_BYTES})")

    tmp = out.with_name(f".{out.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "xb") as w:
            w.write(PREAMBLE.pack(PACK_MAGIC, PACK_VERSION, len(raw), hashlib.sha256(raw).digest()))
            w.write(raw)
            for (rel, p), e in zip(files, fl):
                w.write(b"\0" * (e["offset"] - w.tell()))
                h = hashlib.sha256()
                n = 0
                with open(p, "rb") as r:
                    while True:
                        b = r.read(CHUNK)
                        if not b:
                            break
                        h.update(b)
                        n += len(b)
                        w.write(b)
                if n != e["size"] or h.hexdigest() != e["sha256"]:
                    raise PackError(f"{p}: changed while it was being packed")
            if w.tell() != total:  # pragma: no cover - layout arithmetic guard
                raise PackError(f"internal: wrote {w.tell()} bytes, layout says {total}")
            w.flush()
            os.fsync(w.fileno())
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {"path": str(out), "pack_bytes": total, "files": len(fl), **content}


# ----------------------------------------------------------------------------- validate
def validate(path: Path, *, deep: bool = True) -> dict:
    """Check a pack offline. Always: preamble, version, header checksum and layout, safe paths, the inner
    manifest (hash chain, schema) and that every tile it lists is packed with the matching size/SHA-256.
    `deep=True` (default) also streams every payload through SHA-256 in CHUNK-sized reads, and checks
    each tile's own header (tile id, data_version) one tile at a time. Raises on the first problem; returns
    a summary on success."""
    path = Path(path)
    hdr = read_header(path)
    with open(path, "rb") as f:
        m = _manifest_from_pack(f, hdr, str(path))
        _check_tiles_listed(m, hdr, str(path))
        if deep:
            for e in hdr.entries:
                f.seek(e.offset)
                h, left = hashlib.sha256(), e.size
                while left:
                    b = f.read(min(CHUNK, left))
                    if not b:
                        raise PackIntegrityError(f"{path}: {e.path} is truncated")
                    h.update(b)
                    left -= len(b)
                if h.hexdigest() != e.sha256:
                    raise PackIntegrityError(f"{path}: {e.path} does not match its SHA-256")
    if deep:
        with PackedTileStore(path, verify="manifest") as st:
            for t in range(st.n_tiles):
                st.load(t)  # tile structure and header (data_version, tile_id) vs the manifest
    return {"path": str(path), "pack_version": hdr.pack_version, "pack_bytes": hdr.pack_bytes,
            "files": len(hdr.entries), "deep": deep, **hdr.content}


# ----------------------------------------------------------------------------- unpack
def unpack(path: Path, dest: Path) -> Path:
    """Extract a pack into the directory `dest`, which must not exist (or be an empty directory).

    Every member is streamed into a fresh staging directory next to `dest` with its SHA-256 checked as it
    is written; then the staged package must open with `TileStore(verify="full")`; only then is it renamed
    to `dest`. On any failure the staging directory is removed and `dest` is left untouched."""
    path, dest = Path(path), Path(dest)
    hdr = read_header(path)
    if dest.exists():
        if not dest.is_dir() or any(dest.iterdir()):
            raise PackError(f"{dest}: destination exists and is not an empty directory")
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage = dest.parent / f".{dest.name}.unpack-{os.getpid()}-{secrets.token_hex(4)}"
    stage.mkdir()
    try:
        root = stage.resolve()
        with open(path, "rb") as f:
            _manifest_from_pack(f, hdr, str(path))
            for e in hdr.entries:
                target = (root / e.path).resolve()
                if not target.is_relative_to(root) or target == root:  # belt and braces after check_member_path
                    raise UnsafePathError(f"member path {e.path!r} resolves outside the destination")
                target.parent.mkdir(parents=True, exist_ok=True)
                f.seek(e.offset)
                h, left = hashlib.sha256(), e.size
                with open(target, "xb") as w:
                    while left:
                        b = f.read(min(CHUNK, left))
                        if not b:
                            raise PackIntegrityError(f"{path}: {e.path} is truncated")
                        h.update(b)
                        w.write(b)
                        left -= len(b)
                if h.hexdigest() != e.sha256:
                    raise PackIntegrityError(f"{path}: {e.path} does not match its SHA-256")
        TileStore(stage, verify="full")
        if dest.exists():
            dest.rmdir()
        os.replace(stage, dest)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return dest


# ----------------------------------------------------------------------------- local reader
class PackedTileStore(TileStore):
    """A `TileStore` that reads tiles straight out of a `.opennav` file, one tile per read (seek + read of
    exactly that tile's bytes), so it can back `TileRouter` without unpacking. Same manifest checks as
    `TileStore`; every tile read re-checks the tile's SHA-256 unless `check_tiles=False`.

    Sidecars (e.g. `snap-order/`) are not served from the pack: `root` is the pack file itself, so
    `SnapOrder.exists(store)` is False and the router uses stable edge keys for snap ties. Unpack the
    pack to use a sidecar. Thread-safe reads; call `close()` (or use `with`) to release the file."""

    def __init__(self, path: Path, verify: str = "manifest", check_tiles: bool = True):
        self.path = Path(path)
        self.root = self.path  # a file, so no directory sidecar is ever found under it
        self._hdr = read_header(self.path)
        self._f = BoundedReader(self.path)  # page cache dropped after each read (8.3)
        self._lock = threading.Lock()
        t0 = time.perf_counter()
        try:
            m = _manifest_from_pack(self._f, self._hdr, str(self.path))
            _check_tiles_listed(m, self._hdr, str(self.path))
            self.manifest = m
            self.check_tiles = check_tiles
            self.data_version = m["data_version"]
            self._set_tiles(m)
            self.boundaries = np.array([int(b, 16) for b in m["boundaries"]], dtype=np.uint64)
            self.proj_lat0 = float(m["proj_lat0"])
            self._init_projection(m)
            self._entries = [self._hdr.by_path[self.tiles.file(t)] for t in range(len(self.tiles))]
            if verify == "full":
                for t in range(len(self.tiles)):
                    self.read_bytes(t, check=True)
            self.open_s = time.perf_counter() - t0
        except BaseException:
            self._f.close()
            raise

    def read_bytes(self, tile_id: int, check: bool | None = None) -> bytes:
        e = self._entries[tile_id]
        with self._lock:
            if self._f.closed:
                raise PackError(f"{self.path}: store is closed")
            self._f.seek(e.offset)
            buf = self._f.read(e.size)
        if len(buf) != e.size:
            raise PackIntegrityError(f"{self.path}: {e.path} is truncated")
        if (self.check_tiles if check is None else check) and hashlib.sha256(buf).digest() != self.tiles.digest(tile_id):
            raise PackIntegrityError(f"{e.path}: SHA-256 does not match the manifest")
        return buf

    def close(self) -> None:
        with self._lock:
            self._f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open_pack(path: Path, verify: str = "manifest", check_tiles: bool = True) -> PackedTileStore:
    """Open a `.opennav` pack for routing in place: `TileRouter(open_pack("region.opennav"))`."""
    return PackedTileStore(path, verify=verify, check_tiles=check_tiles)


# ----------------------------------------------------------------------------- CLI
def main(argv=None) -> int:
    """python -m opennav.tiles.pack pack PKG_DIR OUT.opennav [--overwrite] | validate PACK [--quick]
    | unpack PACK DEST_DIR | info PACK"""
    import argparse

    ap = argparse.ArgumentParser(prog="python -m opennav.tiles.pack", description="Portable .opennav region packs "
                                 "(offline; no network, no pickle).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pack", help="pack a verified tile package directory into one .opennav file")
    p.add_argument("package")
    p.add_argument("out")
    p.add_argument("--overwrite", action="store_true")
    v = sub.add_parser("validate", help="check a pack's header, manifest and every payload hash")
    v.add_argument("pack")
    v.add_argument("--quick", action="store_true", help="header, manifest and listing only; skip payload hashing")
    u = sub.add_parser("unpack", help="verify and extract a pack into a new directory")
    u.add_argument("pack")
    u.add_argument("dest")
    i = sub.add_parser("info", help="print the pack header summary as JSON (no payload hashing)")
    i.add_argument("pack")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "pack":
            r = pack(a.package, a.out, overwrite=a.overwrite)
            print(f"packed {r['files']} files ({r['pack_bytes']} bytes), data_version {r['data_version']} -> {a.out}")
        elif a.cmd == "validate":
            r = validate(a.pack, deep=not a.quick)
            print(f"ok: {r['tiles']} tiles, {r['files']} files, data_version {r['data_version']}"
                  f"{'' if r['deep'] else ' (quick: payloads not hashed)'}")
        elif a.cmd == "unpack":
            d = unpack(a.pack, a.dest)
            print(f"unpacked to {d}")
        else:
            h = read_header(a.pack)
            print(json.dumps({"pack_version": h.pack_version, "pack_bytes": h.pack_bytes,
                              "files": len(h.entries), "content": h.content}, indent=1, sort_keys=True))
    except (TileError, OSError) as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
