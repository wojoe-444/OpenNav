# Portable `.opennav` region packs

Issue #70. Code: `opennav/tiles/pack.py`. Tests: `tests/test_tile_pack.py`. Builds on the #57 tile package
([tile-usage.md](tile-usage.md)); the tile format, manifest and router are unchanged.

A `.opennav` file is one tile package directory (`manifest.json`, `tiles/*.otile`, and any sidecar such as
`snap-order/`) stored in a single file. You can copy it as one file, check it offline, unpack it safely, or
route on it directly without unpacking.

To build a pack for your own bounds, with attribution, catalogs, mirrors and offline import, see
[custom-regions.md](custom-regions.md) (#77).

## Use

```python
from opennav.tiles import TileRouter
from opennav.tiles.pack import pack, validate, unpack, open_pack, read_header

pack("pkg/", "atlanta.opennav")              # verifies the package first (TileStore verify="full")
validate("atlanta.opennav")                  # deep: header, manifest, every payload SHA-256, every tile header
validate("atlanta.opennav", deep=False)      # quick: header, manifest and file listing only
unpack("atlanta.opennav", "atlanta/")        # new or empty directory; staged, verified, then renamed
with open_pack("atlanta.opennav") as store:  # route in place, one tile read at a time
    r = TileRouter(store, cache_bytes=50_000_000).route(o, d, departure)
```

From a shell (no root CLI changes):

```
python -m opennav.tiles.pack pack PKG_DIR OUT.opennav [--overwrite]
python -m opennav.tiles.pack validate PACK [--quick]
python -m opennav.tiles.pack unpack PACK DEST_DIR
python -m opennav.tiles.pack info PACK
```

Every command exits 1 with `FAILED: ...` on any problem.

## Format, version 1

All integers are little-endian.

| Offset | Size | Field |
|---:|---:|---|
| 0 | 8 | magic `ONAVPACK` |
| 8 | 4 | `pack_version` (u32). An unknown value raises `PackVersionError` before anything else is parsed |
| 12 | 4 | `header_len` (u32), at most 32 MiB and within the file |
| 16 | 32 | SHA-256 of the header bytes |
| 48 | `header_len` | header: UTF-8 JSON |
| | | zero padding to a 4096-byte boundary |
| | | payloads: each file at its own 4096-aligned offset, in header order, zero padding in between |

The header holds these fields:

```json
{"format": "opennav-pack", "pack_version": 1, "align": 4096, "pack_bytes": <exact file size>,
 "content": {"format": "opennav-tiles", "schema_version": 1, "data_version": "...", "manifest_hash": "...",
             "profile": "car@1", "tiles": <n>},
 "files": [{"path": "manifest.json", "offset": 4096, "size": ..., "sha256": "..."}, ...]}
```

- `manifest.json` comes first. The other files follow sorted by path. The pack has no timestamps or host
  fields, so packing the same package twice gives the same bytes. Repacking an unpacked copy also gives the
  same bytes.
- Each offset must equal the position the layout rules give it. The payloads must end exactly at
  `pack_bytes`, which must equal the file size. This catches truncation, appended bytes, overlaps and gaps.
- `content` must match the manifest inside the pack.
- The manifest goes through the same checks `TileStore` runs: its format, `schema_version` (a mismatch raises
  `PackVersionError`) and its hash chain.
- Every tile the manifest lists must be in the pack with the same size and SHA-256. An `.otile` the manifest
  does not list is an error.
- The tile files are stored unchanged at aligned offsets, so a later version could memory-map them from the
  pack.

## Safety

- **No pickle and no code.** A pack holds JSON and raw bytes only. Reading or unpacking a pack never calls
  `pickle`, `eval` or `importlib`, and no tool here makes a network call.
- **Paths.** Every member path is relative POSIX. Each component matches `[A-Za-z0-9_][A-Za-z0-9._-]*`, is at
  most 128 characters and does not end in `.`. Paths are at most 240 characters and 8 levels deep. A member
  path cannot be or contain any of the following:
  - `..`, `.`, a hidden name, or an empty component
  - an absolute path, a drive letter, a backslash or a colon
  - a Windows device name (`CON`, `NUL`, `COM1`, ...)
  - a duplicate of another path when case is ignored
  - both a file and a directory

  Packing refuses symlinks and non-regular files. Unpacking checks every resolved target against the staging
  root as a second line of defense.
- **Unpacking is all-or-nothing.** `dest` must not exist or must be an empty directory. Files are streamed
  into a fresh staging directory beside it (`open(..., "xb")`), and each SHA-256 is checked as the file is
  written. The staged package must then open with `TileStore(verify="full")`. Only after that is the staging
  directory renamed to `dest`. On any error the staging directory is removed and `dest` is not touched.
- **Bounded memory.** `validate`, `unpack` and `pack` read in 1 MiB chunks. Pack hashes each file and then
  copies it, and a file that changes between those two passes is an error. The in-place reader
  (`PackedTileStore`) reads exactly one tile per `read_bytes`. The largest single read is the largest of one
  chunk, one tile, the manifest (at most 64 MiB) and the header (at most 32 MiB). A test spies on every read
  to check this.
- **Errors.** All errors are subclasses of `opennav.tiles.TileError`:
  - `PackIntegrityError` (also a `TileIntegrityError`) for corruption, truncation and inconsistency
  - `UnsafePathError` (a kind of `PackIntegrityError`) for member paths
  - `PackVersionError` for an unknown pack version or tile schema
  - `PackError` for usage problems, such as a destination that exists or a pack written inside its own
    source

SHA-256 catches corruption and accidentally mixed files. It is **not a signature**. Anyone who can rewrite
the whole file can also rewrite the hashes. Only accept packs you built or got from someone you trust.

## Local reader

`open_pack(path)` returns a `PackedTileStore`, a `TileStore` subclass, so `TileRouter`, `TileCache`,
`check_build_parity` and the other existing code take it unchanged. Opening it checks the header, the
manifest and the file listing. `verify="full"` also hashes every tile up front. Every tile read checks that
tile's SHA-256 against the manifest unless you pass `check_tiles=False`. A tile corrupted after opening
therefore fails with an error when it is read; it never produces a wrong route (tested). Reads are guarded
by a lock and can be called from several threads. Call `close()` or use `with` to release the file.

## Evidence (offline, synthetic, Windows dev host)

The tests use the #57 two-tile fixture and generated grids, and need no downloads.

- **Round trip:** the 14 fixture routes (7 origin/destination pairs, free flow and 08:00 traffic) are run
  straight from the pack with `cache_bytes=0`. Each one matches the monolithic `Router` oracle: same edge
  keys, with cost, distance and ETA within a relative 1e-9.
- **Unpacking** gives byte-identical files.
- **Determinism and transfer:** packing twice gives byte-identical packs. A pack copied in 7,919-byte chunks
  under another name still validates and routes, and repacking it reproduces the original bytes.
- **Grid region:** 9 × 7 nodes, ≥ 6 tiles, plus a `snap-order` sidecar. The sidecar travels in the pack and
  verifies after unpacking. Routing in place is bit-identical to routing on the source directory with the
  same snapping semantics. With the sidecar, ETA matches the oracle.
- **Failures:** each case below must fail `validate`, `PackedTileStore(verify="full")` and `unpack`, with no
  leftover staging directory or destination:
  - a flipped bit in a tile, the manifest, the header, the magic or the header checksum
  - a truncated, appended, empty or header-only file
  - a newer `pack_version` or an unsupported tile schema (these raise `PackVersionError`)
  - a header edited with a valid header checksum:
    - unsafe paths (`../`, `C:/`, a case duplicate, a file/directory clash)
    - a shifted offset or a wrong size
    - a SHA-256 that disagrees with the manifest
    - a wrong `pack_bytes`
    - a missing tile
    - a content summary that disagrees with the manifest
    - a wrong format name

  A header length over the limit is refused before the header is read. Packing refuses a corrupt source
  package, a file name that is not portable, and an output path inside the source.

A one-off benchmark ran with a script in the session scratchpad, outside the repo. Its region was a 70 × 70
generated grid: 18,160 directed edges in 31 tiles, 3.8 MB of tiles, the largest tile 0.13 MB. Results:

| Step | Wall time | Peak Python allocation (tracemalloc) |
|---|---:|---:|
| pack (includes the full verify of the source) | 441 ms | 1.26 MB |
| validate (deep) | 25 ms | 0.30 MB |
| validate (quick) | 1 ms | 0.08 MB |
| unpack (includes the full verify of the staged package) | 459 ms | 0.29 MB |

The pack file was 3.9 MB, about 2.6 % more than the tile bytes because of the 4 KiB alignment. 30 random
routes gave identical results in place and unpacked: 166 ms per route in place, 155 ms per route unpacked,
and the in-place cache peaked at 5.8 MB under a 10 MB cap.

Peak allocation follows the chunk size and the largest tile, not the pack size. These figures do not
certify RSS or cgroup memory and do not count toward the #52 gates.

## Limitations

- **Sidecars are not served in place.** `PackedTileStore.root` is the pack file, so `SnapOrder` finds no
  sidecar and the router falls back to stable edge keys for snap ties (`TileSnap.tie`). `snap_order=True`
  raises an error. Unpack the pack to use `snap-order/`.
- **No signing or authenticity.** Integrity only (see above). No encryption.
- **No compression.** The format stores files as-is so they can be memory-mapped later. Tiles hold mostly
  float64 columns, so a general compressor might save some space. The design (section 6) keeps compression
  for the archive form, and this pack does not use it yet.
- **One package per pack.** No multi-region bundles and no delta or incremental updates. A new
  `data_version` means a new pack.
- **Unbounded total size.** Packing is limited to 250,000 files. Validate and unpack stream, so memory does
  not grow with the pack, but nothing checks free disk space before unpacking.
- **Windows rename.** Unpacking renames a directory with `os.replace`. On Windows this fails if `dest`
  appears at the same moment from another process; the error is reported and the staging directory is
  cleaned up.
- **Not wired into the root CLI.** The `opennav` command and `opennav.tiles.__init__` are unchanged. Import
  from `opennav.tiles.pack`.
- **Synthetic evidence only.** Nothing here was measured on Atlanta or national data, and nothing here
  changes the #52 accuracy or resource figures. Routing in place uses the same tile bytes and the same
  `TileRouter`, so its accuracy is the #57 package's.
