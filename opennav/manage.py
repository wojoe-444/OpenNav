"""Explicit, offline-first management of local region data (#69).

    import opennav as nav

    nav.installed_regions()                 # what is on this machine (no network)
    nav.inspect("atlanta")                  # coverage, source, release, sizes, status (no network)
    nav.download("atlanta", addresses=True) # the explicit network step
    nav.update("atlanta")                   # re-download into a staging dir, then swap in
    nav.remove("atlanta")                   # delete the local data (or addresses_only=True)

A region's data lives in `<data dir>/regions/<name>/`:

    segments.parquet   Overture road segments (the downloaded source of the graph)
    graph.pkl          the road graph built locally from the segments
    addresses.parquet  optional Overture address points for local geocoding
    region.json        manifest written here: bbox, source, release and size of each component

Only `download` and `update` touch the network, and only through `opennav.data.overture`.
Inventory and inspection read file sizes and Parquet footers, never the graph itself, so they
are cheap. Every change is staged in a sibling directory on the same filesystem and swapped in
with two renames; a failed download, build or check deletes the staging directory and leaves
the existing installation exactly as it was. An interrupted swap is rolled back by the next
management call for that region. After a change the process-wide engine and address caches
for the region are dropped, so the next `nav.open` reads the new data.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

__all__ = ["ComponentInfo", "RegionDataError", "RegionInfo", "download", "inspect",
           "installed_regions", "remove", "update"]

MANIFEST = "region.json"
MANIFEST_FORMAT = 1
SOURCE = "Overture Maps (OpenStreetMap-derived, ODbL)"
# component -> (file name, what it is)
COMPONENTS: dict[str, tuple[str, str]] = {
    "segments": ("segments.parquet", "road segments (Overture transportation/segment)"),
    "graph": ("graph.pkl", "road graph, built locally from the segments"),
    "addresses": ("addresses.parquet", "address points (Overture addresses/address)"),
    "places": ("places.parquet", "named places (Overture places/place)"),
    "place_index": ("place_index.parquet", "local place and address search index"),
}
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_RELEASE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,63}$")
_STAGING, _BACKUP = ".staging-", ".old-"


class RegionDataError(RuntimeError):
    """A region data operation was refused or failed; the existing installation is unchanged."""


# ------------------------------------------------------------------ inventory

@dataclass(frozen=True)
class ComponentInfo:
    name: str
    file: str
    present: bool
    bytes: int = 0
    release: str | None = None      # Overture release the file came from (Parquet metadata or manifest)
    rows: int | None = None         # Parquet row count, from the footer
    problem: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in ("name", "file", "present", "bytes", "release", "rows", "problem")}


@dataclass(frozen=True)
class RegionInfo:
    """What is installed for one region. Built from file metadata only; nothing is loaded."""
    name: str
    path: Path
    configured: bool                           # listed in opennav/data/regions.py
    bbox: tuple[float, float, float, float] | None      # configured coverage (west, south, east, north)
    data_bbox: tuple[float, float, float, float] | None  # coverage recorded in the downloaded data
    components: dict[str, ComponentInfo]
    graph_current: bool                        # graph.pkl is at least as new as the graph builder
    managed: bool                              # has a region.json manifest
    installed_at: str | None = None
    opennav_version: str | None = None
    source: str = SOURCE
    problems: list[str] = field(default_factory=list)

    @property
    def installed(self) -> bool:
        return any(c.present for c in self.components.values())

    @property
    def usable(self) -> bool:
        """Routable offline: a current graph, or segments to rebuild it from without the network."""
        return self.graph_current or self.components["segments"].present

    @property
    def has_addresses(self) -> bool:
        return self.components["addresses"].present

    @property
    def size_bytes(self) -> int:
        return sum(c.bytes for c in self.components.values() if c.present)

    @property
    def release(self) -> str | None:
        """The road data's Overture release (the version of what is routed on)."""
        return self.components["segments"].release or self.components["graph"].release

    @property
    def status(self) -> str:
        if not self.installed:
            return "not installed"
        if self.problems:
            return "damaged"
        if self.graph_current:
            return "ready"
        if self.components["segments"].present:
            return "graph rebuilds locally on first open"
        if not self.components["graph"].present:
            return "no road data"
        return "graph outdated; run update"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "path": str(self.path), "configured": self.configured,
            "installed": self.installed, "usable": self.usable, "status": self.status,
            "bbox": list(self.bbox) if self.bbox else None,
            "data_bbox": list(self.data_bbox) if self.data_bbox else None,
            "source": self.source, "release": self.release, "size_bytes": self.size_bytes,
            "has_addresses": self.has_addresses, "graph_current": self.graph_current,
            "managed": self.managed, "installed_at": self.installed_at,
            "opennav_version": self.opennav_version, "problems": list(self.problems),
            "components": {k: c.to_dict() for k, c in self.components.items()},
        }

    def __str__(self) -> str:
        def bb(b):
            return "-" if not b else ", ".join(f"{v:g}" for v in b)
        lines = [f"{self.name}: {self.status}",
                 f"  path       {self.path}",
                 f"  coverage   {bb(self.bbox)} (west, south, east, north)"
                 + ("" if self.configured else " [not a configured region]")]
        if self.data_bbox and self.data_bbox != self.bbox:
            lines.append(f"  data bbox  {bb(self.data_bbox)}")
        lines += [f"  source     {self.source}",
                  f"  release    {self.release or 'unknown'}",
                  f"  size       {human_bytes(self.size_bytes)}"]
        if self.installed_at:
            lines.append(f"  installed  {self.installed_at} (opennav {self.opennav_version or '?'})")
        for c in self.components.values():
            if c.present:
                extra = [x for x in (c.release and f"release {c.release}", c.rows is not None and f"{c.rows:,} rows") if x]
                lines.append(f"  {c.name:<10} {c.file:<18} {human_bytes(c.bytes):>9}"
                             + (f"  ({', '.join(extra)})" if extra else ""))
            else:
                lines.append(f"  {c.name:<10} {c.file:<18} {'missing':>9}")
        lines += [f"  problem    {p}" for p in self.problems]
        return "\n".join(lines)

    def __repr__(self) -> str:
        return f"<RegionInfo {self.name!r}: {self.status}, {human_bytes(self.size_bytes)}>"


def human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} GB"  # pragma: no cover


def _root() -> Path:
    from .data.regions import region_dir
    return region_dir("x").parent


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.match(name):
        raise RegionDataError(f"invalid region name {name!r}: use lowercase letters, digits, '-' and '_'")
    return name


def _configured(name: str) -> tuple[float, float, float, float]:
    from .data.regions import REGIONS
    _check_name(name)
    if name not in REGIONS:
        raise RegionDataError(f"unknown region {name!r}; configured regions: {sorted(REGIONS)} "
                              "(add one to opennav/data/regions.py)")
    return REGIONS[name]


def _region_path(name: str) -> Path:
    """The region's directory, refusing anything that would resolve outside the data dir."""
    _check_name(name)
    root = _root()
    d = root / name
    if d.is_symlink() or (d.exists() and d.resolve().parent != root.resolve()):
        raise RegionDataError(f"{d} is a link or points outside {root}; refusing to manage it")
    return d


def _graph_code_mtime() -> float:
    from .engine import graph
    return Path(graph.__file__).stat().st_mtime


def _read_manifest(d: Path) -> dict[str, Any] | None:
    p = d / MANIFEST
    if not p.is_file():
        return None
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
        return m if isinstance(m, dict) else None
    except (OSError, ValueError):
        return None


def _parquet_meta(path: Path) -> tuple[int | None, dict[str, str], str | None]:
    """(rows, opennav metadata, problem) from the Parquet footer only."""
    import pyarrow.parquet as pq
    try:
        md = pq.read_metadata(path)
    except Exception as e:  # noqa: BLE001 - any unreadable footer is reported, not raised
        return None, {}, f"{path.name} is not a readable Parquet file ({type(e).__name__})"
    meta = {k.decode(errors="replace"): v.decode(errors="replace")
            for k, v in (md.metadata or {}).items() if k.startswith(b"opennav_")}
    return md.num_rows, meta, None


def _parse_bbox(text: str | None) -> tuple[float, float, float, float] | None:
    try:
        vals = tuple(float(v) for v in text.split(","))  # type: ignore[union-attr]
        return vals if len(vals) == 4 else None  # type: ignore[return-value]
    except (AttributeError, ValueError):
        return None


def _info(name: str, d: Path) -> RegionInfo:
    from .data.regions import REGIONS
    manifest = _read_manifest(d) or {}
    mcomp = manifest.get("components") if isinstance(manifest.get("components"), dict) else {}
    comps: dict[str, ComponentInfo] = {}
    problems: list[str] = []
    data_bbox = None
    graph_current = False
    for key, (fname, _) in COMPONENTS.items():
        p = d / fname
        if p.is_symlink() or (p.exists() and not p.is_file()):
            comps[key] = ComponentInfo(key, fname, False, problem=f"{fname} is not a regular file")
            problems.append(comps[key].problem)
            continue
        if not p.is_file():
            comps[key] = ComponentInfo(key, fname, False)
            continue
        size = p.stat().st_size
        release = (mcomp.get(key) or {}).get("release") if isinstance(mcomp.get(key), dict) else None
        rows, problem = None, None
        if fname.endswith(".parquet"):
            rows, meta, problem = _parquet_meta(p)
            release = meta.get("opennav_release") or release
            if key == "segments":
                data_bbox = _parse_bbox(meta.get("opennav_bbox"))
        else:
            graph_current = p.stat().st_mtime >= _graph_code_mtime()
            if size == 0:
                problem = f"{fname} is empty"
        if problem:
            problems.append(problem)
        comps[key] = ComponentInfo(key, fname, True, size, release, rows, problem)
    if data_bbox is None:
        data_bbox = _parse_bbox(",".join(map(str, manifest["bbox"]))) if isinstance(manifest.get("bbox"), list) else None
    if graph_current and comps["graph"].problem:
        graph_current = False
    return RegionInfo(name=name, path=d, configured=name in REGIONS, bbox=REGIONS.get(name), data_bbox=data_bbox,
                      components=comps, graph_current=graph_current, managed=bool(manifest),
                      installed_at=manifest.get("installed_at"), opennav_version=manifest.get("opennav_version"),
                      problems=problems)


def inspect(name: str) -> RegionInfo:
    """Coverage, source, release, sizes and status of one region's local data. Never downloads,
    never loads the graph; works for regions that are configured but not installed."""
    d = _region_path(name)
    from .data.regions import REGIONS
    if name not in REGIONS and not d.is_dir():
        raise RegionDataError(f"unknown region {name!r}: not configured and not installed")
    return _info(name, d)


def installed_regions() -> list[RegionInfo]:
    """Every region with data on this machine, sorted by name (configured or not). No network."""
    root = _root()
    if not root.is_dir():
        return []
    out = []
    for d in sorted(root.iterdir()):
        if not _NAME.match(d.name) or d.is_symlink() or not d.is_dir():
            continue  # staging/backup dirs, locks and anything we did not create
        info = _info(d.name, d)
        if info.installed:
            out.append(info)
    return out


# ------------------------------------------------------------------ changes

def _invalidate(name: str) -> None:
    """Drop the process-wide caches that hold this region's data."""
    import opennav.engine as engine_mod
    engine_mod._LOADED.pop(name, None)
    from .geocode import OvertureGeocoder
    OvertureGeocoder._table.cache_clear()


@contextmanager
def _locked(name: str) -> Iterator[Path]:
    """Exclusive per-region lock (a lock file created with O_EXCL), plus crash recovery."""
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    lock = root / f".{name}.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise RegionDataError(f"another opennav process is changing region {name!r} ({lock} exists); "
                              "if none is running, delete that file and retry") from None
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        d = _region_path(name)
        _recover(name, root, d)
        yield d
    finally:
        lock.unlink(missing_ok=True)


def _recover(name: str, root: Path, d: Path) -> None:
    """Finish or undo an interrupted swap, and delete leftovers of earlier attempts."""
    def mine(prefix: str) -> list[Path]:  # exact match, so region "a" never touches "a-b"'s dirs
        pat = re.compile(re.escape(prefix + name) + r"-[0-9a-f]{8}")
        return [p for p in root.iterdir() if pat.fullmatch(p.name)]

    backups = sorted(mine(_BACKUP), key=lambda p: p.stat().st_mtime)
    if not d.exists() and backups:
        os.replace(backups.pop(), d)  # the swap stopped after moving the old install aside
    for leftover in [*backups, *mine(_STAGING)]:
        shutil.rmtree(leftover, ignore_errors=True)


def _keep(src: Path, dst: Path) -> None:
    """Carry an unchanged component into the staging dir (hard link when possible: no copy)."""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _check_space(root: Path, need: int) -> None:
    if need <= 0:
        return
    free = shutil.disk_usage(root).free
    if free < need:
        raise RegionDataError(f"not enough disk space in {root}: about {human_bytes(need)} needed "
                              f"for the new copy, {human_bytes(free)} free")


def _verify(stage: Path, fetched: set[str]) -> None:
    for key in fetched:
        fname = COMPONENTS[key][0]
        p = stage / fname
        if not p.is_file() or p.stat().st_size == 0:
            raise RegionDataError(f"{key} were not written ({fname} missing or empty)")
        if fname.endswith(".parquet"):
            rows, _, problem = _parquet_meta(p)
            if problem:
                raise RegionDataError(problem)
            if key == "segments" and not rows:
                raise RegionDataError("the download returned no road segments for this bbox")


def _transaction(name: str, decide: Callable[[RegionInfo], set[str]], *, release: str | None,
                 log: Callable[..., Any]) -> RegionInfo:
    """Under the region lock, ask `decide` which components to download, build a complete new
    region dir with those downloaded and everything else carried over, then swap it in.
    Any failure leaves the current installation untouched."""
    from . import __version__
    from .data import overture
    import opennav.engine as engine_mod

    bbox = _configured(name)
    if release is not None and not _RELEASE.match(release):
        raise RegionDataError(f"invalid Overture release {release!r}")
    with _locked(name) as d:
        root = d.parent
        before = _info(name, d)
        fetch = decide(before)
        if not fetch:
            return before
        _check_managed_files(d)
        build = "segments" in fetch
        replaced = {"graph"} | fetch if build else set(fetch)
        if "addresses" in fetch:
            # Never carry old searchable addresses into a replacement installation.
            replaced.add("place_index")
        _check_space(root, sum(c.bytes for k, c in before.components.items() if k in replaced and c.present))
        stage = root / f"{_STAGING}{name}-{secrets.token_hex(4)}"
        stage.mkdir()
        try:
            old_manifest = _read_manifest(d) or {}
            comps = dict(old_manifest.get("components") or {})
            for key, (fname, _) in COMPONENTS.items():
                if key not in replaced and before.components[key].present:
                    _keep(d / fname, stage / fname)
            rel = release
            if fetch:
                rel = release or overture.latest_release()
                if not _RELEASE.match(str(rel)):
                    raise RegionDataError(f"unexpected Overture release name {rel!r}")
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if build:
                overture.fetch_segments(bbox, stage / "segments.parquet", release=rel, log=log)
            if "addresses" in fetch:
                overture.fetch_addresses(bbox, stage / "addresses.parquet", release=rel, log=log)
            _verify(stage, fetch)
            for key in fetch:
                comps[key] = {"release": rel, "fetched_at": now}
            if build:
                log(f"building the {name} road graph")
                engine_mod.build_graph(stage / "segments.parquet", log=log).save(stage / "graph.pkl")
                _verify(stage, {"graph"})
                comps["graph"] = {"release": rel, "built_at": now}
            for key, (fname, _) in COMPONENTS.items():
                if (stage / fname).is_file():
                    comps.setdefault(key, {})["bytes"] = (stage / fname).stat().st_size
                else:
                    comps.pop(key, None)
            manifest = {"format": MANIFEST_FORMAT, "region": name, "bbox": list(bbox), "source": SOURCE,
                        "installed_at": now, "opennav_version": __version__, "components": comps}
            (stage / MANIFEST).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            _swap(stage, d)
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        _invalidate(name)
        return _info(name, d)


def _check_managed_files(d: Path) -> None:
    """Never discard unrelated files alongside a region."""
    if d.exists():
        managed = {MANIFEST, *(fname for fname, _ in COMPONENTS.values())}
        for child in d.iterdir():
            if child.name not in managed or child.is_symlink() or not child.is_file():
                raise RegionDataError(f"refusing to replace or remove {d}: unmanaged entry {child.name!r}")


def _swap(stage: Path, d: Path) -> None:
    """Replace `d` with `stage`: move the old dir aside, move the new one in, delete the old one.
    If the second rename fails the old dir is moved back; a crash in between is undone by `_recover`."""
    backup = d.parent / f"{_BACKUP}{d.name}-{secrets.token_hex(4)}"
    had_old = d.exists()
    if had_old:
        _check_managed_files(d)
        try:
            os.replace(d, backup)
        except OSError as e:
            raise RegionDataError(f"could not replace {d} ({e}); is a file in it open in another program? "
                                  "The existing data is unchanged") from None
    try:
        os.replace(stage, d)
    except BaseException:
        if had_old:
            os.replace(backup, d)
        raise
    if had_old:
        shutil.rmtree(backup, ignore_errors=True)


def download(name: str, *, addresses: bool = False, release: str | None = None,
             log: Callable[..., Any] = print) -> RegionInfo:
    """Install a configured region's road data (and, with `addresses=True`, its address points)
    from Overture Maps over HTTPS. This and `update` are the only functions that use the network.

    Components already installed are kept as they are (use `update` to refresh them); if
    nothing is missing, nothing is downloaded. `release` pins an Overture release
    (default: the latest one)."""
    def decide(info: RegionInfo) -> set[str]:
        fetch = set()
        if not info.components["segments"].present and not info.graph_current:
            fetch.add("segments")
        if addresses and not info.has_addresses:
            fetch.add("addresses")
        if not fetch:
            log(f"{name}: already installed, nothing to download (use update to refresh)")
        return fetch
    return _transaction(name, decide, release=release, log=log)


def update(name: str, *, addresses: bool | None = None, release: str | None = None,
           log: Callable[..., Any] = print) -> RegionInfo:
    """Re-download an installed region's road data and rebuild its graph, atomically.

    `addresses=None` refreshes the address points too if they are installed; `True` also
    installs them if they are not; `False` keeps the current address file unchanged.
    The old data stays in use until the new copy is complete and verified."""
    def decide(info: RegionInfo) -> set[str]:
        if not info.installed:
            raise RegionDataError(f"region {name!r} is not installed; use download first "
                                  f"(`opennav region download {name}`)")
        fetch = {"segments"}
        if addresses or (addresses is None and info.has_addresses):
            fetch.add("addresses")
        return fetch
    return _transaction(name, decide, release=release, log=log)


def remove(name: str, *, addresses_only: bool = False, log: Callable[..., Any] = print) -> RegionInfo:
    """Delete a region's local data (or just its address points). No network. Works for
    regions that are installed but no longer configured."""
    _check_name(name)
    with _locked(name) as d:
        if not d.is_dir():
            raise RegionDataError(f"region {name!r} is not installed ({d})")
        before = _info(name, d)
        if addresses_only:
            if not before.has_addresses:
                raise RegionDataError(f"region {name!r} has no address data installed")
            (d / COMPONENTS["place_index"][0]).unlink(missing_ok=True)
            (d / COMPONENTS["addresses"][0]).unlink()
            m = _read_manifest(d)
            if m and isinstance(m.get("components"), dict):
                m["components"].pop("addresses", None)
                m["components"].pop("place_index", None)
                tmp = d / f"{MANIFEST}.tmp"
                tmp.write_text(json.dumps(m, indent=2), encoding="utf-8")
                os.replace(tmp, d / MANIFEST)
            log(f"{name}: removed address points ({human_bytes(before.components['addresses'].bytes)})")
        else:
            _check_managed_files(d)
            trash = d.parent / f"{_STAGING}{name}-{secrets.token_hex(4)}"
            try:
                os.replace(d, trash)  # one rename: the region disappears atomically
            except OSError as e:
                raise RegionDataError(f"could not remove {d} ({e}); is a file in it open in another program?") from None
            shutil.rmtree(trash, ignore_errors=True)
            log(f"{name}: removed {human_bytes(before.size_bytes)} from {d}")
        _invalidate(name)
        return _info(name, d)


# ------------------------------------------------------------------ CLI

def add_arguments(sub) -> None:
    r = sub.add_parser("region", help="list, inspect, download, update or remove local region data")
    rs = r.add_subparsers(dest="region_cmd", required=True)
    ls = rs.add_parser("list", help="installed regions with coverage, release and size (offline)")
    ls.add_argument("--all", action="store_true", help="also list configured regions that are not installed")
    ins = rs.add_parser("inspect", help="one region's coverage, source, release, files and status (offline)")
    ins.add_argument("name")
    dl = rs.add_parser("download", help="install a region from Overture Maps (uses the network)")
    dl.add_argument("name")
    dl.add_argument("--addresses", action="store_true", help="also install address points for local geocoding")
    dl.add_argument("--release", help="Overture release to use (default: latest)")
    up = rs.add_parser("update", help="re-download a region atomically (uses the network)")
    up.add_argument("name")
    grp = up.add_mutually_exclusive_group()
    grp.add_argument("--addresses", dest="addresses", action="store_const", const=True,
                     help="also install address points if missing")
    grp.add_argument("--no-addresses", dest="addresses", action="store_const", const=False,
                     help="leave the address file as it is")
    up.add_argument("--release", help="Overture release to use (default: latest)")
    rm = rs.add_parser("remove", help="delete a region's local data (offline)")
    rm.add_argument("name")
    rm.add_argument("--addresses-only", action="store_true", help="delete address points and the derived search index")
    rm.add_argument("--yes", action="store_true", help="required: confirm the deletion")
    for p in (ls, ins, dl, up, rm):
        p.add_argument("--format", choices=["text", "json"], default="text")


def run(args) -> int:
    import sys
    from .data.overture import BUCKET
    err = lambda *a: print(*a, file=sys.stderr)  # noqa: E731
    as_json = args.format == "json"

    def show(infos: list[RegionInfo]) -> None:
        if as_json:
            print(json.dumps([i.to_dict() for i in infos], indent=2))
        else:
            print("\n\n".join(str(i) for i in infos) if infos else "no regions installed")

    try:
        cmd = args.region_cmd
        if cmd == "list":
            infos = installed_regions()
            if args.all:
                from .data.regions import REGIONS
                have = {i.name for i in infos}
                infos = sorted(infos + [inspect(n) for n in REGIONS if n not in have], key=lambda i: i.name)
            show(infos)
        elif cmd == "inspect":
            show([inspect(args.name)])
        elif cmd in ("download", "update"):
            err(f"[region {cmd}: downloading Overture Maps data over HTTPS from {BUCKET}]")
            fn = download if cmd == "download" else update
            show([fn(args.name, addresses=args.addresses, release=args.release, log=err)])
        elif cmd == "remove":
            info = inspect(args.name)
            what = "address points and derived search index" if args.addresses_only else "all local data"
            if not args.yes:
                size = (info.components["addresses"].bytes + info.components["place_index"].bytes
                        if args.addresses_only else info.size_bytes)
                err(f"would delete {what} for region {args.name!r} in {info.path} "
                    f"({human_bytes(size)}); "
                    "rerun with --yes to confirm")
                return 1
            show([remove(args.name, addresses_only=args.addresses_only, log=err)])
        return 0
    except (RegionDataError, ValueError, OSError) as e:
        err(f"error: {e}")
        return 2
