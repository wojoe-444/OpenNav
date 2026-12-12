# Packaging: one wheel with Rust acceleration

`opennav` builds as **one wheel per platform**. Each wheel contains:

- the `opennav` Python package and its data: `engine/params.json` and the built viewer
  (`viewer/static/**`)
- the `opennav` console script (CLI)
- the Rust extension `opennav._native`, compiled from `bindings/` (PyO3, #64) with its path
  dependency `native/`, and exposed as **`opennav.accel`**

The extension uses the stable ABI (`abi3`, CPython ≥ 3.10). One wheel per platform therefore
serves CPython 3.10, 3.11, 3.12, 3.13 and newer. Installing it needs no Rust, no compiler and no
network beyond the dependency wheels.

Road data is **not** in the wheel. `opennav data build --region NAME` downloads it explicitly,
as before (see the README, "Offline by default").

## Platforms

`.github/workflows/wheels.yml` builds these with cibuildwheel and runs a check on each. Nothing
is published.

| Platform | Runner | Wheel tag |
|---|---|---|
| Linux x86-64 (glibc ≥ 2.28) | `ubuntu-latest` | `cp310-abi3-manylinux_*_x86_64` |
| Linux ARM64 (glibc ≥ 2.28) | `ubuntu-24.04-arm` | `cp310-abi3-manylinux_*_aarch64` |
| Windows x64 | `windows-latest` | `cp310-abi3-win_amd64` |
| macOS Intel (≥ 11) | `macos-15-intel` | `cp310-abi3-macosx_11_0_x86_64` |
| macOS Apple silicon (≥ 11) | `macos-14` | `cp310-abi3-macosx_11_0_arm64` |

Not built: musl Linux (Alpine), 32-bit Windows and Linux, Windows ARM64, PyPy, free-threaded
CPython. On those platforms `pip install` falls back to the sdist (see below).

### What CI checks for every wheel

1. **cibuildwheel** builds it with `OPENNAV_NATIVE=required`, so a wheel without the extension
   fails the build. It then runs `auditwheel`/`delocate` and `abi3audit`. Its test step installs
   the wheel in a clean venv and runs `opennav --help` and `.github/check_wheel.py --native`.
2. **Air-gapped install**, on Python 3.10 and 3.13 for each platform:
   `pip download --only-binary=:all:` stages the wheel and every dependency into a wheelhouse. Then,
   with Rust removed from `PATH`, a fresh venv installs it with
   `pip install --no-index --find-links wheelhouse opennav`, and the job runs `pip check`,
   `opennav --help` and `check_wheel.py --native --no-rust`.
3. **Staging.** The 5 wheels and the sdist are merged into one workflow artifact, `opennav-dist`,
   with a `SHA256SUMS` file. It is kept for the repository's artifact retention period and never
   uploaded to a registry or a release.

`check_wheel.py` runs with `python -I` from outside the checkout. It asserts that:

- `opennav` and its data load from the venv, not from the repository
- there is exactly one `opennav/_native.*` file, owned by the `opennav` distribution
- the standalone `opennav_native` package is **not** also installed
- `opennav.accel` loads `opennav._native` from that directory
- a real query answers as expected: on a 4-edge graph, a blocked turn forces a detour, the
  costs and distances are exact, and an unreachable destination raises `NoRouteError`
- with `--no-rust`, no `cargo`, `rustc` or `rustup` is on `PATH`

The sdist job also builds a native wheel from the sdist alone, which proves the sdist carries the
Rust sources and `Cargo.lock`.

## Air-gapped installation

On a connected machine with the **same OS, architecture and Python minor version** as the target:

```bash
# opennav-*.whl comes from the opennav-dist CI artifact (or your own build, below)
python -m pip download --only-binary=:all: -d wheelhouse opennav-0.1.0-cp310-abi3-<platform>.whl
```

To stage for a different target, add `--platform <tag> --python-version 3.12` (for example
`--platform manylinux_2_28_x86_64`). Copy `wheelhouse/` to the target, then:

```bash
python -m venv .venv && . .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install --no-index --find-links wheelhouse opennav
opennav --help
python -c "from opennav import accel; print(accel.available(), accel.origin())"
```

Road data needs the network once. Run `opennav data build --region atlanta` on a connected
machine, then copy the data directory (`$OPENNAV_DATA_DIR`, otherwise the platform default listed
in `docs/python.md`) to the same place on the target. Routing never downloads anything.

## Building from source

The build backend is setuptools with `setuptools-rust` (see `setup.py`). `OPENNAV_NATIVE`
controls the extension:

| `OPENNAV_NATIVE` | Effect |
|---|---|
| `auto` (default) | Build the extension if a Rust toolchain (≥ 1.85) is on `PATH`. Otherwise warn and build a pure-Python package. |
| `required` | Fail if the extension cannot be built. CI and release wheels use this. |
| `off` | Never build it. No Rust needed. |

```bash
OPENNAV_NATIVE=required python -m pip wheel --no-deps -w dist .   # a release-style wheel
python -m build                                                   # sdist + wheel
pipx run cibuildwheel --platform linux                            # the CI build, needs Docker
```

Every build uses `cargo --locked` against `bindings/Cargo.lock`. Once the crates are in the
local cargo cache, it builds offline.

## Developer workflow

```bash
pip install -e '.[dev]'                       # with Rust: also compiles opennav/_native.* in place
OPENNAV_NATIVE=off pip install -e '.[dev]'    # pure Python, no Rust
python -m pytest -q
```

- Editable installs compile the extension once at install time. After changing Rust code in
  `bindings/` or `native/`, re-run `pip install -e .`. The in-place file
  (`opennav/_native.cp3XX-<platform>.pyd/.so`) is git-ignored.
- `bindings/` still builds standalone (`cd bindings && maturin develop`) as the package
  `opennav_native`, for work on the bindings alone. `opennav.accel` uses it **only when the
  bundled extension is absent**, and `origin()` reports which one loaded. Do not install both
  into one environment: `check_wheel.py` fails if you do, and `tests/test_accel.py` fails when
  the bundled build is present.
- `tests/test_accel.py` checks that there is at most one `opennav/_native.*` build, that the
  bundled extension wins over the standalone one, that a real query works, and that the engine,
  API, batch and CLI never import the extension. With `OPENNAV_EXPECT_NATIVE=1` (the 3.12 CI
  job), a missing extension fails the run instead of skipping. `bindings/tests` runs the full
  parity suite through `opennav.accel`.
- `setup.py` deletes any `_native*` left in `build/lib*` before building, so a stale extension
  cannot leak into a new wheel.

## Capabilities and limitations

- **What is accelerated.** `opennav.accel` is the #64 API: `Graph`, `Router` (exact, or with the
  tiled shortcut overlay), `Route`, `NoRouteError`, `route` and `route_many`. Details are in
  `bindings/README.md`. It runs in-process, releases the GIL and is thread-safe.
- **Nothing switches to it automatically.** The engine, `opennav route`, `opennav batch`, the
  Python API and the viewer never import it, which `tests/test_accel.py` checks. Their answers,
  accuracy and memory use are unchanged, and so are the #52 resource goals. The ctypes kernels
  (`opennav/engine/native.py`, `opennav/tiles/native.py`) are still built separately from
  `native/` (`cargo build --release`) and are **not** in the wheel.
- **Pure-Python fallback.** Without the extension (a source build without Rust, or `off`),
  everything except `opennav.accel` works. `accel.available()` is then `False`, and
  `accel.require()` or any attribute access raises an `ImportError` that explains how to get it.
  On such a build the wheel is still tagged `abi3`/platform even though it holds no extension.
  Only CI wheels are guaranteed to contain it.
- **Not published.** `Private :: Do Not Upload` is set, so PyPI rejects an upload. No workflow
  publishes, creates releases or uses secrets. Releasing means downloading `opennav-dist` and
  attaching it by hand.
- **Not code-signed.** There is no macOS notarisation or Windows Authenticode signature. Verify
  wheels with `SHA256SUMS` from the same CI run.
- **Version.** The package and extension are both `0.1.0` (static). `accel.__version__` is the
  Rust crate version.
- **Type names.** The classes keep `__module__ == "opennav_native"`, which is set in the
  Rust source. Import them from `opennav.accel`. Pickling is not supported in either case.
- **Local verification** for this change covered only Windows x64 (CPython 3.10 and 3.12). The
  other platforms rely on the CI matrix above.
