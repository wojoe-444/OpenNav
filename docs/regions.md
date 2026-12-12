# Managing region data

OpenNav routes on data stored on your machine. A region (a bbox in
`opennav/data/regions.py`, Atlanta today) is installed into `<data dir>/regions/<name>/`
(`$OPENNAV_DATA_DIR`, else `%APPDATA%\opennav`, `~/Library/Application Support/opennav` or
`~/.local/share/opennav`):

| File | What it is | Network? |
| --- | --- | --- |
| `segments.parquet` | Overture road segments for the bbox (~450 MB download for Atlanta) | downloaded |
| `graph.pkl` | the road graph, built locally from the segments | built locally |
| `addresses.parquet` | optional Overture address points for local geocoding | downloaded |
| `places.parquet` | optional named places | downloaded separately |
| `place_index.parquet` | [place and address index](place-search.md) | built locally |
| `region.json` | manifest: bbox, source, Overture release, time and size of each part | written locally |

`nav.open` never downloads. Installing and updating are separate, explicit steps.

## Command line

```bash
opennav region list [--all]                 # installed regions (--all: also configured, not installed)
opennav region inspect atlanta              # coverage, source, release, sizes, status
opennav region download atlanta [--addresses] [--release 2026-11-19.0]   # uses the network
opennav region update atlanta [--addresses | --no-addresses] [--release R] # uses the network
opennav region remove atlanta --yes         # delete everything for the region
opennav region remove atlanta --addresses-only --yes
```

Every subcommand takes `--format json`. `download` and `update` print the host they
contact before they start. `remove` without `--yes` only says what it would delete.
Errors exit with status 2 and leave the installation unchanged.

```text
$ opennav region inspect atlanta
atlanta: ready
  path       <data dir>/regions/atlanta
  coverage   -84.75, 33.5, -84.2, 34.05 (west, south, east, north)
  source     Overture Maps (OpenStreetMap-derived, ODbL)
  release    2026-11-19.0
  size       ...
  installed  2026-12-12T15:04:05+00:00 (opennav 0.1.0)
  segments   segments.parquet   ...  (release 2026-11-19.0, ... rows)
  graph      graph.pkl          ...
  addresses  addresses.parquet    missing
```

`opennav data build --region NAME` still works as before (download if missing, then build).
With `--refresh`, it stages and verifies the replacement before swapping it in.
Without `--addresses`, a refresh keeps existing address data.
Road-only updates preserve place data and the search index. Replacing or removing
addresses discards the derived index. Rebuild it from the remaining sources with
`python -m opennav.places build --region NAME` and reopen it in any active notebooks.
`opennav region` is the managed path, with staged updates, a manifest and removal.

## Python

```python
import opennav as nav

nav.installed_regions()                 # list[nav.RegionInfo], no network
info = nav.inspect("atlanta")           # works whether or not it is installed
info.status, info.release, info.size_bytes, info.bbox, info.has_addresses
info.components["graph"].bytes
print(info)                             # the text block above; info.to_dict() for JSON

nav.download("atlanta")                 # install what is missing; nothing if already installed
nav.download("atlanta", addresses=True) # add address points, keep the roads as they are
nav.update("atlanta")                   # re-download roads (+ addresses if installed), rebuild
nav.update("atlanta", addresses=False)  # refresh roads only, keep the current address file
nav.remove("atlanta", addresses_only=True)
nav.remove("atlanta")
```

All five raise `nav.RegionDataError` for a refused operation (unknown or unsafe region
name, not installed, another process holding the lock, not enough disk space). Download
errors propagate as they happen. In every case the existing installation is unchanged.
`download`, `update` and `remove` take `log=` (default `print`) for progress messages.

## Guarantees

- **Explicit network only.** `download` and `update` are the only functions that contact the
  network, and only Overture's public S3 bucket over HTTPS (Parquet footers and row-group
  ranges for the bbox). `installed_regions`, `inspect`, `remove`, `nav.open` and routing are
  offline. No telemetry, no paid services.
- **Atomic updates.** A change is assembled in `regions/.staging-<name>-<id>/`, on the same
  filesystem as the region: new files are downloaded and built there, unchanged files are
  hard-linked (or copied if links are unsupported), and the new files are checked (readable
  Parquet footers, at least one road segment, non-empty graph). The current region is then
  renamed aside and the staging directory renamed into place. If anything fails before that,
  the staging directory is deleted and nothing else changes. If the process dies between the
  two renames, the next `download`/`update`/`remove` of that region restores the old
  directory before doing anything else.
- **Caches follow changes.** After a successful change the process-wide engine for the region
  and the address-lookup cache are dropped, so the next `nav.open` reads the new files. A
  `Region` you already hold keeps the graph it loaded.
- **Safe paths.** Region names must match `[a-z0-9][a-z0-9_-]*` (max 64 characters). Region
  directories that are links, or that resolve outside the data dir, are refused. A per-region
  lock file (`regions/.<name>.lock`) stops two processes from changing a region at once.
  A whole-region replacement or removal stops if it finds unrelated files in
  the region folder. Move those files elsewhere before retrying. After a crash,
  check that no process is changing the region before removing a stale lock file.
- **Cheap inventory.** Listing and inspection read file sizes and Parquet footers only. They
  never load a graph, so they stay fast and small next to the 1 GB budget in #52.

## Limitations

- Only regions in `opennav/data/regions.py` can be downloaded. Data for a region that is no
  longer configured is still listed and can be removed.
- An update needs roughly the region's current size in free space, because the old and new
  copies coexist until the swap. The space check covers the files being replaced. A first
  download has no size estimate and is not checked in advance.
- The swap is two renames, not one: other processes can briefly see the region as missing.
  On Windows a rename fails if another program has a file in the region open. The update is
  then refused and the old data kept.
- "Version" is the Overture release recorded in the Parquet metadata, plus the manifest's
  install time and OpenNav version. Installations made with `opennav data build` have no
  manifest until their next `update`. Their release still comes from the segments file.
- Inspection does not validate graph contents. A stale graph (older than the graph builder)
  is reported, and `nav.open` rebuilds it from local segments as before.
- Downloads are not resumable. A failed download starts again from the beginning next time.
