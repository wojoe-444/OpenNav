# Release verification (local, offline, nothing published)

`release/verify_release.py` builds a release candidate from a git commit and checks it the way a user
would install it: offline, in clean virtual environments, with no Rust toolchain on `PATH`. It covers
the sdist, the wheel with the bundled Rust extension (see [packaging.md](packaging.md)), the Rust crate
and the standalone `opennav-shortcuts` CLI. It also audits the metadata that blocks publication:
licensing, namespace and the registry guards.

It **never** uploads to a registry, creates a GitHub release, signs anything, reads secrets or changes
an account. Publishing stays a separate, explicit step that a maintainer takes by hand (see
[Publishing blockers](#publishing-blockers)). The script uses only the standard library and runs on
Python 3.11+, or on 3.10 with `tomli`.

## Quick start

```bash
python release/verify_release.py all              # stage, build, checksums, audit, smoke
python release/verify_release.py all --check-names # also query PyPI and crates.io name availability (read-only)
```

Everything goes into `out/release/` (git-ignored; change it with `--work DIR`):

```text
out/release/
  wheelhouse/   dependency wheels for this Python (the only thing downloaded)
  dist/         the release candidate: sdist, wheel, CLI binary, .crate, PROVENANCE.json, SHA256SUMS
  reports/      build.json, audit.json, smoke.json, repro.json
  build/        source exported with `git archive` (pytest never collects it)
  venvs/        throwaway environments: builder, wheel, upgrade, sdist
  target/       cargo target directories
```

Expect about 10 minutes on a laptop. Most of it is compiling the extension and building three
virtual environments.

## Steps

Each step is a subcommand, so you can rerun just one of them.

| Step | Network | What it does |
|---|---|---|
| `audit [--check-names] [--strict]` | only with `--check-names` | Licensing, notices, registry guards, versions, metadata, and the name lookup if asked. If `dist/` exists, it also checks the contents of every artifact. `--strict` exits 1 on any blocker. |
| `stage` | **yes** | `pip download --only-binary=:all:` of the build requirements (`setuptools`, `setuptools-rust`, `build`, `wheel`) and the runtime dependencies into `wheelhouse/`, then `cargo fetch --locked` for both crates. |
| `build [--ref REF]` | no | Exports `REF` (default `HEAD`) with `git archive`, so uncommitted changes never ship. Builds the sdist, then the wheel **from the unpacked sdist** with `OPENNAV_NATIVE=required`. Also builds a pure-Python wheel for the upgrade test, the release CLI binary, and the crate with `cargo package`, which compiles it from its own packaged files. |
| `checksums` | no | Writes `PROVENANCE.json`, then `SHA256SUMS` in `sha256sum` format over everything in `dist/`. |
| `verify-checksums [DIR]` | no | Rechecks `SHA256SUMS`. It fails on a mismatch, on a listed file that is missing, and on any file that is not listed. |
| `smoke [--previous WHEEL\|git:REF]` | no | Offline installs, clean upgrade, uninstall, source install and the CLI checks. See below. |
| `repro` | no | Rebuilds into `repro/` and compares hashes. For archives it lists the members whose contents differ. Informational unless `--strict`. |

The offline steps set `PIP_NO_INDEX=1`, `PIP_FIND_LINKS=wheelhouse`, `PIP_NO_CACHE_DIR=1` and
`CARGO_NET_OFFLINE=true`, and use `cargo --locked --offline`. If anything tries to download, the step
fails. pip's wheel cache is off, so a wheel cached from an earlier build cannot stand in for a new one.
`SOURCE_DATE_EPOCH` is set to the commit time.

The Rust builds pass `--remap-path-prefix` (through `CARGO_ENCODED_RUSTFLAGS`) for the cargo home,
the checkout, the work directory and the user's home directory. Without it, the extension and the CLI
contain the builder's paths, and with them the user name. The artifact audit checks every file in
every artifact for those paths.

## What `smoke` proves

| Check | How |
|---|---|
| Checksums | `dist/` still matches `SHA256SUMS`. |
| Artifact contents | Wheel: package data, viewer, console script, exactly one `opennav/_native.*`. Sdist: the Rust sources and both `Cargo.lock` files. Crate: sources and the Fernbrook network. Nothing in any of them matches the forbidden patterns (`.env`, keys, `*credentials*`, `*secret*`, pickles, parquet, `.opennav` packs, `out/`, `ground_truth/`, `target/`, `.git/`, bytecode, logs), and no file contains the builder's home directory or checkout path. |
| Air-gapped wheel install | A fresh venv runs `pip install --no-index --find-links wheelhouse <wheel>` with every directory holding `cargo`, `rustc` or `rustup` removed from `PATH`. Then `pip check`, `opennav --help`, `opennav route --help` and `.github/check_wheel.py --native --no-rust`, which makes a real Python-to-Rust call. |
| Offline Python API | `release/smoke_installed.py` runs with `python -I`, replaces `socket.connect`, `create_connection` and `getaddrinfo` with functions that fail, builds the generated Fernbrook town and routes two trips. |
| Clean upgrade | The previous install, then this wheel with `--upgrade --force-reinstall`, then the same wheel again. After each, `check_wheel.py` runs and asserts exactly one extension. No file under `opennav/` may be left that the new wheel does not ship. `pip uninstall` must then leave no `opennav*` entry in site-packages and no `opennav` script. By default the previous install is a pure-Python wheel of the same sdist (pure to native). `--previous git:REF` builds the previous version from any commit, and `--previous path/to.whl` uses a downloaded wheel. |
| Source install without Rust | `pip install --no-index <sdist>` with Rust hidden and `OPENNAV_NATIVE` unset. The `auto` mode must fall back to pure Python: `accel.available()` is `False` and everything else works. |
| Same answers everywhere | The native wheel, the upgraded install and the pure-Python source install must return identical Fernbrook routes (minutes, metres, number of alternatives). The engine never uses the extension, and this checks it end to end. |
| Rust CLI | `version` and `info` return JSON with `ok: true`. `check fernbrook.txt` replays the Python engine's recorded answers. `route` reproduces query `q0000`'s cost to 1e-6, both with `--shortcuts none` and with `grid:4x4`. A bad endpoint returns a JSON error with `ok: false`. |

## Verifying a candidate by hand

```bash
cd out/release/dist
sha256sum -c SHA256SUMS                                    # Linux; macOS: shasum -a 256 -c SHA256SUMS
python ../../../release/verify_release.py verify-checksums . # any OS
```

On Windows PowerShell: `Get-FileHash opennav-*.whl -Algorithm SHA256`, then compare the hash with its
line in `SHA256SUMS`.

`PROVENANCE.json` records the commit, the commit time (`SOURCE_DATE_EPOCH`), the build flags, the
setuptools and setuptools-rust wheels used, the Python, rustc and cargo versions, the OS and
architecture, and each artifact's size and SHA-256. It deliberately leaves out user names, host
names and absolute paths so it can be shared. It is not a signed attestation.

Offline installs on another machine follow
[packaging.md, "Air-gapped installation"](packaging.md#air-gapped-installation). Copy `wheelhouse/`
and the wheel, then run `pip install --no-index --find-links wheelhouse opennav`. The wheelhouse only
fits the same OS, architecture and Python minor version it was staged on.

To install the CLI, copy `opennav-shortcuts-<version>-<target>[.exe]` anywhere and run
`opennav-shortcuts version`. It has no runtime dependencies and needs a network file (see
[native/api.md](../native/api.md)). A release binary's `check` needs explicit fixture files: only
debug builds (`cargo run -- check`) default to the crate's own fixtures, so release binaries carry
no build path.

## Evidence from this change (Windows x64, CPython 3.12.16, rustc 1.100.1 `x86_64-pc-windows-gnu`)

`all --check-names` from a clean `out/release`:

| Step | Result |
|---|---|
| stage | 19 wheels; cargo crates fetched |
| build | sdist, `cp310-abi3-win_amd64` wheel (from the sdist), CLI binary, `.crate` |
| audit | 7 metadata blockers (below). Every artifact passes its contents check, with no builder paths after the fixes in this change |
| smoke | 7/7 passed: checksums, artifact contents, offline wheel install (no Rust), clean upgrade and uninstall, offline sdist install (pure fallback), identical answers, Rust CLI |
| smoke `--previous git:87751b9` | 7/7 passed: upgrade from a native wheel of an earlier commit |
| repro | wheel, CLI binary and crate rebuild bit-for-bit. The sdist's **contents** are identical, but the archive bytes are not: setuptools writes tar and gzip metadata at build time |

Fernbrook answers, identical in all three installs: Old Mill to Fernbrook Station 12.560396 min and
8520.354 m; Old Mill to Harbor Market 21.251377 min and 16528.222 m (3 route options each).

Two leaks of the builder's paths were found and fixed along the way:

1. `native/src/main.rs` compiled `env!("CARGO_MANIFEST_DIR")` (an absolute path in the builder's home
   directory) into release CLI binaries, for `check`'s default fixtures. Path remapping cannot
   remove a string literal, so release builds now have no default.
2. A wheel built straight from the sdist with `pip wheel` was compiled in a random temp directory, and
   that path ended up in `_native.pyd`, so two builds always differed. Building from the unpacked
   sdist at a fixed path, with remapping, makes the wheel bit-for-bit reproducible.

## Publishing blockers

`audit` reports these. This change resolves none of them, because each one is the owner's decision.

| Blocker | Why it blocks | What resolving it needs |
|---|---|---|
| **No license** (no `LICENSE`, no `license` in `pyproject.toml` or either `Cargo.toml`) | Without a license nobody else may redistribute the code. crates.io refuses a crate without one, and PyPI would publish an unlicensed project | The owner chooses a license and adds `LICENSE`, `project.license`/`license-files` and `license` in both crates |
| **No third-party notices** | The wheel ships the built viewer, which bundles React, Leaflet, MapLibre GL, Radix, lucide and the Inter and JetBrains Mono fonts (MIT, BSD-2/3, ISC, OFL-1.1). The extension links pyo3 (Apache-2.0/MIT) and Rust std. Most of these licenses require their notice to travel with the redistributed copy | A generated `THIRD_PARTY_NOTICES` file (for example from `npm ls --all --json` and `cargo about`) included in the sdist and wheel |
| **`Private :: Do Not Upload`** classifier | PyPI rejects the upload. This is a deliberate guard | Remove it in the release commit, and only then |
| **`publish = false`** in `native/Cargo.toml` | `cargo publish` refuses. This is a deliberate guard | Same. `bindings` is the wheel's extension and need not be published |
| **Names not reserved** | `opennav` (PyPI) and `opennav-shortcuts` (crates.io) were unregistered when checked on 2026-12-12, but nothing reserves them, and the first upload by anyone claims them. "OpenNav"/"opennav" is also a common name for unrelated navigation projects, so check trademark and confusion before publishing | Decide the names. Optionally claim them with a first real release |

Warnings that do not block publication but should be fixed before the first one:

- **Version mismatch.** The Python package and the bindings are `0.1.0`, but the CLI crate is `0.0.0`,
  so `opennav-shortcuts version` and the binary's file name say 0.0.0.
- **Missing metadata.** `pyproject.toml` has no `readme` (the PyPI page would be empty), `authors` or
  `urls`.
- **Static version.** Every commit is `0.1.0`, so an upgrade between two commits needs
  `--force-reinstall`. pip would otherwise report the requirement as already satisfied.
- **Namespace.** The extension is `opennav._native`, but its classes report
  `__module__ == "opennav_native"`. This is documented in [packaging.md](packaging.md).

## Limitations

- **One platform verified locally.** Everything above ran on Windows x64 only. The script is
  cross-platform (`.exe` handling, `bin`/`Scripts` venvs, both path styles in the leak scan), but
  Linux and macOS runs, and the manylinux/delocate repair that CI does, were not run here. The
  per-platform builds stay in `.github/workflows/wheels.yml`, which this change does not touch.
- **CI does not use this script yet.** Workflows and root packaging files are owned by concurrent
  PRs. Suggested follow-ups for whoever owns `wheels.yml`: build the CLI binaries, set
  `CARGO_ENCODED_RUSTFLAGS` with `--remap-path-prefix` as `remap_rustflags()` does, and run
  `verify_release.py audit` on the `opennav-dist` artifact. CI paths (`/home/runner/...`) are not
  private, but they still make builds less reproducible.
- **The sdist is not bit-for-bit reproducible** (its contents are). Fixing that means normalising the
  tar and gzip metadata after setuptools writes it, or changing the build backend.
- **No signing or attestation.** `PROVENANCE.json` plus `SHA256SUMS` let you check integrity against a
  hash obtained over a trusted channel. They do not prove who built the files. Sigstore or SLSA
  attestations and code signing (Authenticode, notarisation) would need accounts and are out of
  scope.
- **The upgrade test compares equal versions** (both `0.1.0`), so it uses `--force-reinstall`.
  pip's version-ordering behaviour is not tested.
- **The wheelhouse is per platform and Python version.** `stage` downloads for the interpreter it
  runs with (`--python`). Staging for other targets is described in packaging.md.
- **The name check** is a read-only, unauthenticated lookup. A 404 means "not registered today", not
  "available to us". PyPI may also refuse names that are too similar to existing projects.
