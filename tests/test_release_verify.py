"""Offline tests for release/verify_release.py (#83): checksums, artifact audits, metadata audit.

The end-to-end run (build, offline installs, upgrade, CLI) is `python release/verify_release.py all`;
it needs a Rust toolchain and one networked staging step, so it is not part of pytest.
"""

import importlib.util
import io
import os
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("verify_release", ROOT / "release" / "verify_release.py")
vr = importlib.util.module_from_spec(spec)
sys.modules["verify_release"] = vr
spec.loader.exec_module(vr)

needs_toml = pytest.mark.skipif(vr.tomllib is None, reason="needs tomllib (Python >= 3.11) or tomli")


# ---- checksums


def test_sha256sums_roundtrip_and_tamper(tmp_path):
    (tmp_path / "a.whl").write_bytes(b"wheel")
    (tmp_path / "b.tar.gz").write_bytes(b"sdist")
    sums = vr.write_sha256sums(tmp_path)
    text = sums.read_text(encoding="utf-8")
    # sha256sum-compatible: "<hex>  <name>", sorted, LF line endings
    assert text.splitlines()[0].endswith("  a.whl") and "\r" not in text
    assert vr.verify_sha256sums(tmp_path) == []

    (tmp_path / "a.whl").write_bytes(b"tampered")
    assert vr.verify_sha256sums(tmp_path) == ["a.whl: checksum mismatch"]
    (tmp_path / "a.whl").write_bytes(b"wheel")

    (tmp_path / "extra.exe").write_bytes(b"x")
    assert vr.verify_sha256sums(tmp_path) == ["extra.exe: present but not listed in SHA256SUMS"]
    (tmp_path / "extra.exe").unlink()

    (tmp_path / "b.tar.gz").unlink()
    assert vr.verify_sha256sums(tmp_path) == ["b.tar.gz: listed but missing"]


def test_sha256sums_rejects_malformed_and_paths(tmp_path):
    assert vr.verify_sha256sums(tmp_path) == [f"no SHA256SUMS in {tmp_path}"]
    (tmp_path / "SHA256SUMS").write_text("nothex  a\n" + "0" * 64 + "  ../escape\n", encoding="utf-8")
    problems = vr.verify_sha256sums(tmp_path)
    assert problems == ["SHA256SUMS line 1 is malformed", "SHA256SUMS line 2: unexpected path '../escape'"]


# ---- artifact audits


def _wheel(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path


GOOD_WHEEL = {
    "opennav/__init__.py": b"",
    "opennav/cli.py": b"def main(): pass\n",
    "opennav/accel.py": b"",
    "opennav/_native.pyd": b"\x00binary\x00",
    "opennav/engine/params.json": b"{}",
    "opennav/viewer/static/index.html": b"<html></html>",
    "opennav-0.1.0.dist-info/METADATA": b"Name: opennav\n",
    "opennav-0.1.0.dist-info/entry_points.txt": b"[console_scripts]\nopennav = opennav.cli:main\n",
    "opennav-0.1.0.dist-info/RECORD": b"",
}


def _levels(findings):
    return {f.id.split(":", 1)[1]: f.level for f in findings}


def test_audit_wheel_ok(tmp_path):
    w = _wheel(tmp_path / "opennav-0.1.0-cp310-abi3-win_amd64.whl", GOOD_WHEEL)
    levels = _levels(vr.audit_artifact(w, "wheel", markers=[b"/home/builder/"]))
    assert levels == {"forbidden": "ok", "required": "ok", "console-script": "ok", "private-paths": "ok"}


def test_audit_wheel_catches_secrets_private_paths_and_missing_extension(tmp_path):
    files = dict(GOOD_WHEEL)
    del files["opennav/_native.pyd"]
    files["opennav/.env"] = b"TOKEN=x"
    files["opennav/data/graph.pkl"] = b"pickle"
    files["opennav/engine/params.json"] = b'{"src": "/home/builder/OpenNav"}'
    w = _wheel(tmp_path / "opennav-0.1.0-py3-none-any.whl", files)
    findings = {f.id.split(":", 1)[1]: f for f in vr.audit_artifact(w, "wheel", markers=[b"/home/builder/"])}
    assert findings["forbidden"].level == "blocker"
    assert ".env" in findings["forbidden"].message and "graph.pkl" in findings["forbidden"].message
    assert findings["required"].level == "blocker" and "_native" in findings["required"].message
    assert findings["private-paths"].level == "blocker" and "params.json" in findings["private-paths"].message
    # a pure-Python build is allowed to lack the extension
    assert _levels(vr.audit_artifact(w, "wheel", native=False, markers=[]))["required"] == "ok"


def test_audit_wheel_flags_two_extensions_and_missing_console_script(tmp_path):
    files = dict(GOOD_WHEEL)
    files["opennav/_native.cp312-win_amd64.pyd"] = b"x"
    files["opennav-0.1.0.dist-info/entry_points.txt"] = b"[console_scripts]\n"
    levels = _levels(vr.audit_artifact(_wheel(tmp_path / "x.whl", files), "wheel", markers=[]))
    assert levels["native-count"] == "blocker" and levels["console-script"] == "blocker"


def _targz(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return path


def test_audit_sdist_and_crate(tmp_path):
    base = "opennav-0.1.0/"
    sdist_files = {base + n: b"x" for n in (
        "PKG-INFO", "pyproject.toml", "setup.py", "bindings/Cargo.toml", "bindings/Cargo.lock", "bindings/src/lib.rs",
        "native/Cargo.toml", "native/Cargo.lock", "native/src/lib.rs", "opennav/engine/params.json",
        "opennav/viewer/static/index.html")}
    assert {f.level for f in vr.audit_artifact(_targz(tmp_path / "opennav-0.1.0.tar.gz", sdist_files),
                                                "sdist", markers=[])} == {"ok"}
    sdist_files[base + "native/target/release/opennav-shortcuts"] = b"elf"
    sdist_files[base + "out/release/report.json"] = b"{}"
    del sdist_files[base + "bindings/Cargo.lock"]
    levels = _levels(vr.audit_artifact(_targz(tmp_path / "bad.tar.gz", sdist_files), "sdist", markers=[]))
    assert levels["forbidden"] == "blocker" and levels["required"] == "blocker"

    crate = {f"opennav-shortcuts-0.0.0/{n}": b"x" for n in (
        "Cargo.toml", "Cargo.lock", "src/main.rs", "src/api.rs", "fixtures/networks/fernbrook.txt")}
    assert {f.level for f in vr.audit_artifact(_targz(tmp_path / "c.crate", crate), "crate", markers=[])} == {"ok"}


def test_audit_cli_binary_private_paths(tmp_path):
    exe = tmp_path / "opennav-shortcuts-0.0.0-x86_64-unknown-linux-gnu"
    exe.write_bytes(b"\x7fELF...fixtures/" + b"\x00")
    assert vr.audit_artifact(exe, "cli", markers=[b"/home/builder/"])[0].level == "ok"
    exe.write_bytes(b"\x7fELF.../home/builder/OpenNav/native\x00")
    assert vr.audit_artifact(exe, "cli", markers=[b"/home/builder/"])[0].level == "blocker"


def test_private_markers_cover_home_and_checkout():
    marks = vr.private_markers()
    assert str(Path.home()).encode() in marks and vr.REPO.as_posix().encode() in marks
    assert all(len(m) >= 4 for m in marks)


def test_classify_and_archive_diff(tmp_path):
    assert [vr.classify(n) for n in ("a.whl", "a.tar.gz", "a.crate", "opennav-shortcuts-0.0.0-x.exe", "SHA256SUMS")] \
        == ["wheel", "sdist", "crate", "cli", None]
    a = _wheel(tmp_path / "a.whl", {"x": b"1", "y": b"2"})
    b = _wheel(tmp_path / "b.whl", {"x": b"1", "y": b"3", "z": b""})
    assert vr.archive_diff(a, b) == ["y", "z"]
    assert vr.archive_diff(a, a) == []


# ---- environments


def test_without_rust_drops_toolchain_dirs(tmp_path):
    rust, other = tmp_path / "cargo-bin", tmp_path / "bin"
    rust.mkdir()
    other.mkdir()
    (rust / ("cargo" + vr.EXE)).write_bytes(b"")
    env = vr.without_rust({"PATH": os.pathsep.join([str(rust), str(other)]), "KEEP": "1"})
    assert env["PATH"] == str(other) and env["KEEP"] == "1"


def test_offline_env_and_remap(tmp_path):
    env = vr.offline_env(tmp_path, {"PIP_INDEX_URL": "https://example.invalid", "RUSTFLAGS": "-Cfoo"})
    assert env["PIP_NO_INDEX"] == "1" and env["PIP_FIND_LINKS"] == str(tmp_path)
    assert env["CARGO_NET_OFFLINE"] == "true" and env["PIP_NO_CACHE_DIR"] == "1"
    assert "PIP_INDEX_URL" not in env
    remapped = vr.remap_rustflags(env, tmp_path / "work", tmp_path / "src")
    assert "RUSTFLAGS" not in remapped
    flags = remapped["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")
    assert f"--remap-path-prefix={tmp_path / 'src'}=/opennav" in flags
    assert all(f.startswith("--remap-path-prefix=") for f in flags)


# ---- metadata audit


def _mini_repo(root: Path, *, licensed: bool) -> Path:
    lic = 'license = "TEST-ONLY"\n' if licensed else ""
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools"]\n[project]\nname = "opennav"\nversion = "0.1.0"\n' + lic
        + ('readme = "README.md"\nauthors = [{name = "x"}]\nurls = {Source = "https://example.invalid"}\n'
           if licensed else 'classifiers = ["Private :: Do Not Upload"]\n'), encoding="utf-8")
    for rel, version in (("native", "0.1.0" if licensed else "0.0.0"), ("bindings", "0.1.0")):
        (root / rel).mkdir()
        (root / rel / "Cargo.toml").write_text(
            f'[package]\nname = "opennav-{rel}"\nversion = "{version}"\n' + lic
            + ("" if licensed else "publish = false\n"), encoding="utf-8")
    if licensed:
        (root / "LICENSE").write_text("test only", encoding="utf-8")
    return root


@needs_toml
def test_audit_metadata_reports_blockers_without_deciding(tmp_path):
    findings = {f.id: f for f in vr.audit_metadata(_mini_repo(tmp_path, licensed=False))}
    for blocker in ("license-file", "license-python", "license-crate-native", "license-crate-bindings",
                    "pypi-guard", "crate-guard-native"):
        assert findings[blocker].level == "blocker", blocker
    assert findings["crate-guard-bindings"].level == "info"
    assert findings["versions"].level == "warning"
    assert findings["names"].level == "info"  # offline by default: no lookup made
    assert "owner's decision" in findings["license-file"].message


@needs_toml
def test_audit_metadata_clean_repo(tmp_path):
    findings = vr.audit_metadata(_mini_repo(tmp_path, licensed=True))
    assert [f.id for f in findings if f.level in {"blocker", "warning"}] == []


@needs_toml
def test_audit_metadata_flags_bundled_assets_without_notices(tmp_path):
    root = _mini_repo(tmp_path, licensed=True)
    assets = root / "opennav/viewer/static/assets"
    assets.mkdir(parents=True)
    (assets / "index.js").write_text("", encoding="utf-8")
    assert {f.id: f.level for f in vr.audit_metadata(root)}["third-party-notices"] == "blocker"
    (root / "THIRD_PARTY_NOTICES.md").write_text("", encoding="utf-8")
    assert {f.id: f.level for f in vr.audit_metadata(root)}["third-party-notices"] == "ok"


@needs_toml
def test_audit_metadata_on_this_repository_runs_offline():
    findings = vr.audit_metadata(vr.REPO)
    ids = {f.id for f in findings}
    assert {"license-file", "license-python", "pypi-guard", "versions", "names"} <= ids
    assert all(f.level in {"blocker", "warning", "ok", "info"} for f in findings)


def test_smoke_script_blocks_network():
    spec2 = importlib.util.spec_from_file_location("smoke_installed", ROOT / "release" / "smoke_installed.py")
    smoke = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(smoke)
    import socket

    saved = (socket.socket.connect, socket.socket.connect_ex, socket.create_connection, socket.getaddrinfo)
    try:
        smoke.block_network()
        with pytest.raises(AssertionError, match="network access attempted"):
            socket.create_connection(("example.invalid", 80))
        with pytest.raises(AssertionError):
            socket.getaddrinfo("example.invalid", 80)
    finally:
        socket.socket.connect, socket.socket.connect_ex, socket.create_connection, socket.getaddrinfo = saved
