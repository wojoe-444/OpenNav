# Custom regions and verified prebuilt maps

Issue #77. Code: `opennav/tiles/region.py`. Tests: `tests/test_custom_region.py`. Builds on the #70
[`.opennav` packs](tile-packs.md) and the #57 [tile package](tile-usage.md). Neither format changes. A region
pack is a #70 pack with one extra member, `region.json`.

What this adds:

- Build a routable region for any bounds from local road files, with the same bytes every time.
- Fetch Overture data, but only when you ask for it explicitly.
- Record attribution, sources and coverage inside the pack.
- Move packs between machines through catalogs and mirrors, then import them offline after checking their
  integrity.

## Use

From a shell. The root `opennav` command is unchanged.

```
# 1. Optional, the only step that uses the network. Needs --allow-network and a pinned release.
python -m opennav.tiles.region acquire --bounds=-84.45,33.70,-84.30,33.82 --release 2026-11-19.0 \
    --out data/midtown.parquet --allow-network

# 2. Build offline from one or more local segments files. Repeat --source for several files.
python -m opennav.tiles.region build --name midtown --bounds=-84.45,33.70,-84.30,33.82 \
    --source data/midtown.parquet --out midtown.opennav

#    For a local file that is not from Overture, say who made the roads:
python -m opennav.tiles.region build --name survey --bounds=... --source roads.parquet \
    --attribution "Roads (c) County Survey" --license CC-BY-4.0 --out survey.opennav

# 3. Check a pack and print its region.json.
python -m opennav.tiles.region inspect midtown.opennav

# 4. Distribute: a catalog lists each pack with its size and SHA-256, plus the mirrors that hold the packs.
python -m opennav.tiles.region catalog midtown.opennav --out catalog.json \
    --mirror . --mirror /media/usb/packs --mirror https://example.org/packs

# 5. Import on the target machine, offline. Use a file you were handed, or a catalog with its mirrors.
python -m opennav.tiles.region import midtown.opennav --library ~/opennav-regions --sha256 <hex>
python -m opennav.tiles.region import --catalog catalog.json --name midtown --library ~/opennav-regions
python -m opennav.tiles.region list --library ~/opennav-regions --verify
```

Write `--bounds=W,S,E,N` with an `=`. Without it, `argparse` reads a negative west value as an option.
Every command exits 1 with `FAILED: ...` on any problem.

From Python:

```python
from opennav.tiles import TileRouter
from opennav.tiles.region import Bounds, build_region, import_pack, open_region, region_for

res = build_region(["roads.parquet"], "survey.opennav", bounds=Bounds.parse("-30.0,-20.0,-29.9,-19.9"),
                   name="survey", attribution="Roads (c) County Survey", license="CC-BY-4.0")
import_pack("survey.opennav", "lib/", expected_sha256=res["sha256"])
name = region_for("lib/", [origin, destination])          # the smallest imported region holding both
with open_region("lib/", name) as store:                  # a PackedTileStore; routes in place
    route = TileRouter(store).route(origin, destination, departure)
```

## Bounds and clipping

- Bounds are `(west, south, east, north)` in WGS84 degrees. West must be less than east, so a box cannot
  cross the antimeridian; split such an area into two regions. The box may cover at most 4 square degrees
  (about 220 × 220 km at mid latitudes) unless you raise `max_area_deg2` / `--max-area`. The cap protects
  memory and disk; it is not a format limit.
- A segment is kept when its bounding box touches the bounds. This is the rule the Overture extractor
  (`opennav.data.overture`) uses. The `bbox` column is used when present; otherwise the box is computed from
  the WKB geometry. Only `subtype == "road"` is kept; rows without a subtype count as roads.
- Several sources are merged. Rows are de-duplicated by `id`, so overlapping extracts are fine. Two different
  rows with the same `id` are an error, not a silent choice. Rows are then sorted by `id`, so neither the file
  order nor the row order changes the result. Sources are read in record batches; only kept rows stay in
  memory.

## Reproducibility

The tile `data_version` is `<name>+<first 16 hex of recipe_hash>`. The recipe covers:

- the builder version
- the tile schema
- the name
- the bounds
- the SHA-256 of every source (sorted, de-duplicated)
- the tile size target
- whether a snap-order sidecar was added
- the SHA-256 of the cost parameters

The recipe has no clock, no path and no file name. Building again from the same bytes on the same Python
and OS gives the same pack bytes. A test checks this with renamed copies in another order, and the benchmark
below checks it on a 13-tile region.

The #57 manifest records `build_host` (Python version and OS), so pack bytes can differ between hosts.
`content_digest` (returned by `build_region`) hashes the manifest without `build_host`, plus `region.json`.
The manifest lists every tile's SHA-256, so equal digests mean equal tiles. Compare digests across hosts.
Floating-point results across different numpy builds have not been tested.

## Overture acquisition is explicit

`acquire_overture` (`acquire`) is the only network path. Without `allow_network=True` / `--allow-network` it
refuses before importing the downloader. It needs a pinned release (`YYYY-MM-DD.N`); the literal `latest`
also works and is resolved once and recorded. It reads Overture's public bucket through
`opennav.data.overture`, with no key, account or paid service.

Next to the parquet it writes `<file>.source.json`, which records the release, bounds, SHA-256, row count,
licence (`ODbL-1.0`) and attribution. The build reads this sidecar. If the parquet has changed since
acquisition, the SHA-256 no longer matches and the build stops. Files from `opennav data fetch` carry the
release in their parquet metadata and are also recognised as Overture. For Overture sources, Overture's
licence and attribution always win over a `--attribution` meant for local files.

## `region.json`

| Field | Meaning |
|---|---|
| `name`, `bounds` | slug (`[a-z0-9][a-z0-9-]*`) and requested box |
| `coverage` | segments read, kept, outside, not road, duplicate and without geometry; extent of the kept segments and of the nodes; nodes, edges, tiles; how many cells of a 16 × 16 grid over the bounds hold a node |
| `sources` | per source: SHA-256, bytes, rows, kind (`local`/`overture`), release, licence, attribution. No file names or paths |
| `attribution`, `licenses` | de-duplicated lists. A build with no attribution for some source fails |
| `recipe`, `recipe_hash` | see Reproducibility |
| `tiles` | `data_version`, `manifest_hash`, schema and profile of the package it belongs to |
| `region_hash` | SHA-256 of the canonical JSON of everything else |

`read_region` and every import check that:

- the format and version are known
- `region_hash` verifies
- `tiles` matches the manifest in the same pack (so a `region.json` cannot be moved to another package)
- the name and bounds are valid
- attribution is present

## Catalogs, mirrors and transfer

- `catalog.json` lists, for each pack, its name, file name, size, SHA-256, `data_version`, `manifest_hash`,
  `region_hash`, bounds, attribution and licences. It also lists the mirrors. A `catalog_hash` seals the
  catalog. Every pack is deep-validated before it is listed. File names must be bare `*.opennav` names, so a
  catalog cannot point outside a mirror.
- A mirror is a directory (absolute, or relative to the catalog), a `file://` URL, or an http(s) base URL.
  `fetch_from_catalog` tries the mirrors in order. Each copy is streamed into a temporary file, refused if it
  is longer than the catalog says, and checked for size and SHA-256. Only a good copy is renamed into place,
  and a bad or missing mirror moves on to the next one. If every mirror fails, the error lists every mirror
  and why it failed.
- http(s) mirrors are skipped unless `allow_network=True` / `--allow-network`. You can pass `opener=` to
  supply your own transport. This PR hosts and publishes nothing.
- For a USB stick, a shared drive or `scp`: copy the `.opennav` file, plus `catalog.json` if you want the
  mirror flow, and import. Nothing else is needed.

## Offline import and the library

`import_pack` checks, before it writes anything:

- the expected SHA-256, if given
- a deep `validate` (header, manifest, every payload hash, every tile header)
- `region.json`

It then copies the pack through a temporary file to `<library>/<name>/<data_version>.opennav`, hashing it
again as it copies, and records it in `<library>/index.json` as that name's current version. Importing the
same pack twice does nothing new. A different file under the same `data_version` is refused.

- `open_region` opens the pack in place for `TileRouter`.
- `region_for` picks the smallest imported region whose bounds hold every given point.
- `verify_library` (`list --verify`) re-hashes every pack and checks it against the index.

## Evidence (offline, synthetic, Windows dev host)

The second geography is a generated street grid near 20° S, 30° W, in open ocean, so it cannot be mistaken
for a real place. It exercises negative latitudes and longitudes. It has primary arterials, random one-ways,
bends, 25 turn bans and a non-road row. It is split into two overlapping source files.
`tests/test_custom_region.py` has 31 tests, and all of them patch sockets, `requests` and the Overture
fetchers to fail:

- **Clipping and coverage:** rows outside the bounds, non-road rows and duplicate rows are dropped and
  counted, the counts add up, and the kept extent stays near the bounds. A `bbox` column is used in
  preference to the geometry.
- **Reproducibility:** renamed copies given in reverse order build a byte-identical pack. A different tile
  target gives a different recipe and `data_version`. `content_digest` ignores `build_host` and nothing else.
- **Routing:** 40 random origin/destination pairs (free flow and 08:00 traffic) on the imported pack, routed
  in place, match the monolithic `Router` oracle on the same clipped data. Cost is within a relative 1e-9,
  and the edge sequence is identical except for at most two equal-cost snap ties.
- **Refusals:** missing attribution, empty clips, conflicting duplicate rows, bad names, bad or oversized
  bounds. Imports refuse a flipped bit, a wrong expected SHA-256, a plain #70 pack, a `region.json` edited
  without resealing, a resealed one with no attribution, and a resealed one from another package. The library
  is untouched in each case. `verify_library` catches a pack changed after import.
- **Mirrors:** a catalog with an http mirror (skipped offline), a corrupt mirror, a missing mirror and then a
  good `file://` mirror gives the good copy, with no partial files left behind. An http mirror serving an
  over-long body is refused, and the next one is used (through a stub opener). A tampered catalog and a `../`
  file name are refused.
- **Overture:** acquisition is refused without `allow_network`, for too large an area, and for an unpinned
  release, all before any download. With a stub in place of the extractor, the release, licence and
  attribution flow into `region.json`, and a parquet changed after acquisition is caught.
- **CLI:** build → inspect → catalog → import from the catalog → `list --verify` all succeed, and a wrong
  `--sha256` and `acquire` without `--allow-network` both fail.

The full suite passed: 860 tests, 27 skipped.

A one-off benchmark (a scratchpad script, not in the repo) used a 90 × 90 grid of the same generator. Its
bounds kept 12,960 of 16,021 segments, which gave 24,889 directed edges in 13 tiles and a 5.1 MB pack.

| Step | Wall time | Peak Python allocation (tracemalloc) |
|---|---:|---:|
| build (clip, graph, tiles, region.json, pack) | 14.3 s | 43 MB |
| rebuild from the same file | 13.9 s, byte-identical pack | 43 MB |
| catalog (includes deep validation) | 38 ms | 2.1 MB |
| fetch from a local mirror (hash checked) | 15 ms | 2.1 MB |
| import (deep validation and copy) | 41 ms | 2.1 MB |

40 routes in place with 08:00 traffic took 134 ms per route on average, all costs matched the oracle, and the
tile cache peaked at 7.8 MB. Wall times include tracemalloc overhead.

None of this was measured on real Overture data, and none of it changes the #52 accuracy or resource figures.
Building uses the unchanged #57 builder, so routing accuracy on a custom region is the #57 package's.

## Limitations

- **Boxes only:** no polygons, and no box crossing the antimeridian.
- **Clipping by bounding box:** a road that touches the box comes in whole. Its connectors to segments that
  were not kept are dropped, so roads can end abruptly at the edge. Leave a margin around the trips you care
  about (the Atlanta region uses about 15 km).
- **Acquisition streams to disk:** `opennav.data.overture.fetch` filters one row group per worker and writes
  per-file parts, then merges them into one file and renames it into place. Its memory does not grow with the
  area. A 96 square-degree box (GA, AL, SC, TN and NC, release 2026-11-18.0, `--max-area 100`) gave 8,576,119
  segments: 1.63 GB written and 2.99 GB downloaded, in 4 min 11 s. One sample taken during the run showed a
  0.7 GB working set; peak memory was not measured.
- **Memory:** a custom-region build still loads the clipped segments into the monolithic `RoadGraph` before
  tiling, as #57 does, and the area cap is the guard. For larger areas, build the package with
  `python -m opennav.tiles build-streaming` ([tile-usage.md](tile-usage.md#streaming-builder-bounded-memory-all-cores)).
  It writes the same package in bounded memory on all cores, byte-identical to #57's on Atlanta, but it is not yet
  wired into region import or `.opennav` packs.
- **Reproducibility:** byte-identical only on the same Python/OS, because of `build_host`. Use
  `content_digest` across hosts. The same pyarrow, numpy and cost parameters are assumed; a parameter change
  changes the recipe on purpose.
- **Integrity, not authenticity:** SHA-256 throughout, with no signatures and no encryption. A catalog and its
  packs from an untrusted source can be replaced together. Pin `--sha256` from a channel you trust.
- **No live Overture or http test:** the downloader and http mirrors are exercised only through stubs. The
  real extractor is the existing `opennav.data.overture`, unchanged. The Overture bucket URL is not
  configurable, so an Overture mirror would need a change there.
- The library is local. Imports use an OS lock on `.import.lock` so concurrent writers preserve
  each other's entries in `index.json`. Leave this file in place. On Windows a busy lock can time out.
- **Not wired into the root CLI or `Engine`:** use `python -m opennav.tiles.region` and `open_region` with
  `TileRouter`. The `opennav` command, `opennav.data.regions` and packaging are unchanged.
- **Car profile only and no sidecar served in place:** both as in #57 and #70. `--snap-order` packs the
  sidecar, which is used after `unpack`.
