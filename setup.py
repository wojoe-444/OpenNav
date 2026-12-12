"""Build hook for the Rust extension. Everything else is declared in pyproject.toml.

The root `opennav` wheel compiles `bindings/` (PyO3, stable ABI, CPython >= 3.10) into
`opennav._native` and exposes it through `opennav.accel`. OPENNAV_NATIVE picks what happens:

  auto      (default) build it when a Rust toolchain is available; otherwise warn and build a
            pure-Python package (the engine never needs the extension).
  required  fail the build when the extension cannot be built (CI and release wheels).
  off       do not build it (pure-Python editable installs, no Rust needed).
"""
import glob
import os

from setuptools import setup

# setuptools reuses build/lib*; never let an extension from an earlier build reach a new wheel.
_here = os.path.dirname(os.path.abspath(__file__))
for stale in glob.glob(os.path.join(_here, "build", "lib*", "opennav", "_native*")):
    os.remove(stale)

mode = os.environ.get("OPENNAV_NATIVE", "auto").strip().lower() or "auto"
if mode not in {"auto", "required", "off"}:
    raise SystemExit(f"OPENNAV_NATIVE must be auto, required or off, not {mode!r}")

kwargs = {}
if mode != "off":
    from setuptools_rust import Binding, RustExtension

    kwargs["rust_extensions"] = [
        RustExtension(
            "opennav._native",
            path="bindings/Cargo.toml",
            binding=Binding.PyO3,
            features=["python"],
            py_limited_api="auto",
            cargo_manifest_args=["--locked"],
            debug=False,
            optional=(mode == "auto"),
        )
    ]
    # One abi3 wheel per platform serves every CPython >= 3.10 (pyo3's abi3-py310 feature).
    kwargs["options"] = {"bdist_wheel": {"py_limited_api": "cp310"}}

setup(**kwargs)
