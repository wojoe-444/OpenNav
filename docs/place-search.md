# Local place and address search (`opennav.places`)

An optional, fully offline index for named places (POIs) and street addresses in a
configured region. Searches never touch the network and never call a paid service.
It sits beside the existing address geocoder (`opennav/geocode.py`) and does not
change it, the CLI or the routing engine.

## Data

| Source file (in the region data dir) | Where it comes from | Used for |
| --- | --- | --- |
| `addresses.parquet` | `opennav data build --region R --addresses` (optional download) | address search |
| `places.parquet` | `python -m opennav.places fetch --region R` (Overture places; **opt-in download**, public bucket, no key) | POI search |
| `place_index.parquet` | `python -m opennav.places build --region R` (offline) | what searches load |

Either source alone is enough to build. The region data dir is `$OPENNAV_DATA_DIR/regions/R`
(see `opennav.cases.data_dir`). None of these files are committed.

## Usage

Rebuild after adding, removing or updating sources. `PlaceIndex.for_region`
checks the source list and modification times when opening the index.
Use `PlaceIndex.load(path)` to open a standalone copy without the source files.

```bash
python -m opennav.places build --region atlanta            # or --dir PATH with the parquet sources
python -m opennav.places search "Ponce City Market" --region atlanta
python -m opennav.places search "Krispy Kreme" --region atlanta --near 33.77,-84.36 --radius-km 3
python -m opennav.places search "55 Peachtree St NE, Atlanta GA 30303" --region atlanta
```

`search` prints JSON and exits 0 for one result, 1 for ambiguous or not found, 2 for
missing data or a bad query.

```python
from opennav.places import PlaceIndex, AmbiguousPlace, PlaceNotFound, PlaceDataMissing

idx = PlaceIndex.for_region("atlanta")          # PlaceDataMissing if the index is not built
res = idx.search("Krispy Kreme", city="Marietta")
res.status        # "found" | "ambiguous" | "not_found" | "missing_data"
res.best          # PlaceMatch when found, else None
res.matches       # ranked candidates (all ties when ambiguous)
idx.resolve("Piedmont Park")                    # (lat, lon) or a typed exception
```

## Matching and ranking

- **Normalization** (index and query alike): Unicode accents stripped, case folded,
  punctuation and apostrophes removed, `&` → `and`, common street and direction
  abbreviations expanded (`St` → `street`, `NE` → `northeast`, `Ave` → `avenue`, ...).
- **Query parsing**: text starting with a house number is an address
  (`NUMBER STREET [unit][, CITY STATE ZIP]`; `Apt 4`, `Unit 4`, `#4` are the same unit).
  Anything else is a place name with an optional `, CITY` / ZIP. In `auto` mode an
  "address" that matches no address is retried as a place name (`1600 Club`).
- **Tiers**, best first; only the best non-empty tier is returned:
  `exact` → `prefix` (words in order, last one may be cut short: `krog` → Kroger,
  `10 Main` → Main Street East) → `tokens` (all words, any order; places only) →
  `fuzzy` (each word within a 0.8 similarity of a same-initial word of length ≥ 4;
  used only when nothing else matched).
- **Filters before ranking**: ZIP is strict; city rejects only rows that name a
  different city; unit is strict when given; `category` (places), `near` + `radius_km`.
- **Order** within a tier: distance to `near` (if given), then confidence (places),
  then normalized name, house number, unit, coordinates, id. This key is total, so
  source row order, file order and repeated runs cannot change a result. The index
  file itself is written in a canonical order and is reproducible.
- **Duplicates**: same normalized label within 50 m collapse to the best-ranked one.

## Ambiguity and missing data

- Two or more distinct candidates in the best tier → `ambiguous`; all are returned
  in rank order (decided before `limit`). Nothing is averaged or guessed; narrow with
  a city, ZIP, category or `near`/`radius_km`. `near` alone only reorders.
- No index file, or one from another index version → `PlaceDataMissing` with the
  command that fixes it. No source files → `PlaceDataMissing` from `build`.
- An index built without places (or addresses) answers such a query with
  `missing_data`, naming the source file to add.

## Evidence

Offline tests: `tests/test_places.py` (synthetic Overture-shaped fixtures in a temp dir;
normalization, parsing, every tier, ZIP/city/unit/category/radius filters, ambiguity,
duplicate collapse, permutation-invariance of results and of the index file, missing
and stale data, the module's command line and a benchmark smoke run).

Scale: `python benchmarks/place_search.py --addresses N --places M` on synthetic data,
Windows 11, Python 3.12, 16 logical CPUs (build and load+query each in a fresh process):

| Records | Build | Build peak RSS | Index size | Load | Load + 474 queries peak RSS | Query p50 / p95 / max |
| --- | --- | --- | --- | --- | --- | --- |
| 200k addresses + 50k places | 4.4 s | 300 MB | 9.0 MB | 0.10 s | 172 MB | 0.09 / 9.9 / 17 ms |
| 1M addresses + 100k places | 21 s | 615 MB | 39 MB | 0.17 s | 410 MB | 0.14 / 19 / 27 ms |

A bare interpreter with pyarrow imported is about 50 MB of that RSS. The slowest
queries are ambiguous chain names with hundreds of locations.

## Limitations

- Accuracy has not been measured on real Overture data here (no local region data
  was available); the numbers above are synthetic scale evidence only. Coverage is
  whatever the sources hold: Overture address coverage is uneven (e.g. much of Cobb
  County has none), and POI names and categories vary in quality.
- No address interpolation along streets, no house-number ranges, no PO boxes, no
  intersections ("A & B"), no alternate or historic names (only `names.primary`).
- Abbreviation expansion is fixed and English/US-centric; `St` always means
  `street`, so "St Joseph" and "Saint Joseph" do not match each other.
- Fuzzy matching needs the right first letter and a word of 4+ characters.
- The index is held in memory (~370 MB above interpreter baseline at 1.1M records).
  It is optional and separate from the routing resource goals in #52; nothing in
  routing or batch loads it.
- Not wired into `opennav route` or `geocode.py` yet; that integration is left to the
  PRs that own those files.
