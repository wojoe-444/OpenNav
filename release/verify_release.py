"""Repeatable local release verification for OpenNav (#83). Builds and checks; never publishes.

Every step works on a scratch directory (`--work`, default `out/release`, git-ignored). Only
`stage` touches the network: it downloads the build and runtime dependency wheels into a local
wheelhouse and fetches the locked Rust crates into the cargo cache. Every later step is offline
(`pip --no-index`, `cargo --offline`).

  python release/verify_release.py audit [--check-names] [--strict]   metadata + publishing blockers
  python release/verify_release.py stage                               network: wheelhouse, cargo fetch
  python release/verify_release.py build [--ref HEAD]                  sdist, wheel from sdist, CLI, crate
  python release/verify_release.py checksums                           SHA256SUMS + PROVENANCE.json
  python release/verify_release.py verify-checksums [DIR]              re-check SHA256SUMS
  python release/verify_release.py smoke [--previous WHEEL|git:REF]    offline installs, upgrade, CLI
  python release/verify_release.py repro                               rebuild and compare hashes
  python release/verify_release.py all                                 stage, build, checksums, audit, smoke

Nothing here uploads to a registry, creates a release, reads secrets or changes an account.
See docs/release.md.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

REPO = Path(__file__).resolve().parent.parent
WIN = os.name == "nt"
EXE = ".exe" if WIN else ""
CLI_NAME = "opennav-shortcuts"

# Build-time requirements beyond pyproject's build-system.requires: the `build` frontend itself
# and `wheel` (older setuptools asks for it). All pure Python.
FRONTEND_REQUIRES = ["build>=1.0", "wheel", "pip"]

# Never in a release artifact: secrets, local data, caches, build trees, VCS metadata.
FORBIDDEN = [
    "*.env", ".env", "*/.env", "*.pem", "*.key", "*.p12", "*.pfx", "*id_rsa*", "*id_ed25519*",
    "*credentials*", "*secret*", "*.pkl", "*.pickle", "*.parquet", "*.opennav", "*.sqlite", "*.db",
    "*/out/*", "out/*", "*/ground_truth/*", "ground_truth/*", "*/.git/*", ".git/*", "*/__pycache__/*",
    "*.pyc", "*/target/*", "*/node_modules/*", "*.log",
]

REQUIRED = {
    "wheel": ["opennav/__init__.py", "opennav/cli.py", "opennav/accel.py", "opennav/engine/params.json",
              "opennav/viewer/static/index.html", "*.dist-info/METADATA", "*.dist-info/entry_points.txt",
              "*.dist-info/RECORD"],
    "wheel-native": ["opennav/_native.*"],
    "sdist": ["*/PKG-INFO", "*/pyproject.toml", "*/setup.py", "*/bindings/Cargo.toml", "*/bindings/Cargo.lock",
              "*/bindings/src/lib.rs", "*/native/Cargo.toml", "*/native/Cargo.lock", "*/native/src/lib.rs",
              "*/opennav/engine/params.json", "*/opennav/viewer/static/index.html"],
    "crate": ["*/Cargo.toml", "*/Cargo.lock", "*/src/main.rs", "*/src/api.rs", "*/fixtures/networks/fernbrook.txt"],
}


# --------------------------------------------------------------------------------------------
# Small helpers


def log(msg: str) -> None:
    print(f"[release] {msg}", flush=True)


def run(cmd: list, *, cwd: Path | None = None, env: dict | None = None, capture: bool = False,
        check: bool = True) -> subprocess.CompletedProcess:
    log("$ " + " ".join(str(c) for c in cmd))
    p = subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, text=True,
                       stdout=subprocess.PIPE if capture else None,
                       stderr=subprocess.STDOUT if capture else None)
    if check and p.returncode != 0:
        if capture:
            print(p.stdout)
        raise SystemExit(f"command failed ({p.returncode}): {' '.join(str(c) for c in cmd)}")
    return p


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_toml(path: Path) -> dict:
    if tomllib is None:
        raise SystemExit("reading TOML needs Python >= 3.11 (or `pip install tomli` on 3.10)")
    with open(path, "rb") as f:
        return tomllib.load(f)


def venv_bin(venv: Path, name: str) -> Path:
    return venv / ("Scripts" if WIN else "bin") / (name + EXE)


def make_venv(python: str, path: Path) -> Path:
    if path.exists():
        shutil.rmtree(path)
    run([python, "-m", "venv", path])
    return venv_bin(path, "python")


def without_rust(env: dict) -> dict:
    """A copy of env whose PATH has no directory holding cargo, rustc or rustup."""
    tools = [t + EXE for t in ("cargo", "rustc", "rustup")]
    keep = [d for d in env.get("PATH", "").split(os.pathsep)
            if d and not any((Path(d) / t).exists() for t in tools)]
    out = dict(env)
    out["PATH"] = os.pathsep.join(keep)
    return out


def offline_env(wheelhouse: Path, base: dict | None = None) -> dict:
    """pip (including build-isolation installs) and cargo may not reach the network."""
    env = dict(os.environ if base is None else base)
    env.update({"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(wheelhouse), "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_CACHE_DIR": "1",
                "CARGO_NET_OFFLINE": "true", "PYTHONUTF8": "1"})
    env.pop("PIP_INDEX_URL", None)
    env.pop("PIP_EXTRA_INDEX_URL", None)
    return env


def remap_rustflags(env: dict, work: Path, src: Path) -> dict:
    """Keep the builder's home directory and checkout path out of compiled binaries.

    Rust embeds source paths (for panics and debug info) of the crate and of registry
    dependencies such as pyo3. Without remapping they leak the builder's user name."""
    cargo_home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo"))
    pairs = [(cargo_home, "/cargo"), (src, "/opennav"), (work, "/build"), (Path.home(), "/home")]
    flags = [f"--remap-path-prefix={a}={b}" for a, b in pairs]
    out = dict(env)
    out.pop("RUSTFLAGS", None)
    out["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(flags)
    return out


@dataclass
class Layout:
    work: Path

    @property
    def wheelhouse(self) -> Path: return self.work / "wheelhouse"
    @property
    def dist(self) -> Path: return self.work / "dist"
    @property
    def aux(self) -> Path: return self.work / "aux"
    @property
    def src(self) -> Path: return self.work / "build" / "src"  # pytest never recurses into build/
    @property
    def venvs(self) -> Path: return self.work / "venvs"
    @property
    def target(self) -> Path: return self.work / "target"
    @property
    def reports(self) -> Path: return self.work / "reports"


def project_version(root: Path = REPO) -> str:
    return load_toml(root / "pyproject.toml")["project"]["version"]


def git(*args: str, cwd: Path = REPO) -> str:
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True).stdout.strip()


# --------------------------------------------------------------------------------------------
# Checksums


def write_sha256sums(directory: Path) -> Path:
    """sha256sum-compatible `SHA256SUMS` over every file in directory (not recursive)."""
    lines = [f"{sha256_file(p)}  {p.name}" for p in sorted(directory.iterdir())
             if p.is_file() and p.name != "SHA256SUMS"]
    out = directory / "SHA256SUMS"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return out


def verify_sha256sums(directory: Path) -> list[str]:
    """Problems found (empty when every listed file matches and nothing is unlisted)."""
    sums = directory / "SHA256SUMS"
    if not sums.is_file():
        return [f"no SHA256SUMS in {directory}"]
    problems, listed = [], set()
    for n, line in enumerate(sums.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        m = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        if not m:
            problems.append(f"SHA256SUMS line {n} is malformed")
            continue
        digest, name = m.groups()
        if "/" in name or "\\" in name or name.startswith("."):
            problems.append(f"SHA256SUMS line {n}: unexpected path {name!r}")
            continue
        listed.add(name)
        path = directory / name
        if not path.is_file():
            problems.append(f"{name}: listed but missing")
        elif sha256_file(path) != digest:
            problems.append(f"{name}: checksum mismatch")
    for p in directory.iterdir():
        if p.is_file() and p.name != "SHA256SUMS" and p.name not in listed:
            problems.append(f"{p.name}: present but not listed in SHA256SUMS")
    return problems


# --------------------------------------------------------------------------------------------
# Audits


@dataclass
class Finding:
    id: str
    level: str  # blocker | warning | ok | info
    message: str


def audit_metadata(root: Path = REPO, check_names: bool = False) -> list[Finding]:
    """Licensing, namespace and publishing readiness. Reports; never decides or fixes."""
    out: list[Finding] = []
    py = load_toml(root / "pyproject.toml")
    proj = py.get("project", {})
    crates = {rel: load_toml(root / rel / "Cargo.toml")["package"] for rel in ("native", "bindings")}

    license_files = [p.name for p in root.iterdir() if p.is_file() and re.match(r"(LICEN[CS]E|COPYING)", p.name, re.I)]
    if license_files:
        out.append(Finding("license-file", "ok", f"license file present: {', '.join(license_files)}"))
    else:
        out.append(Finding("license-file", "blocker",
                           "no LICENSE/COPYING file in the repository. Without one the code is all-rights-reserved "
                           "and cannot be redistributed. Choosing a license is the owner's decision."))
    if proj.get("license") or proj.get("license-files"):
        out.append(Finding("license-python", "ok", f"pyproject license: {proj.get('license') or proj.get('license-files')}"))
    else:
        out.append(Finding("license-python", "blocker", "pyproject.toml [project] has no `license` / `license-files`"))
    for rel, pkg in crates.items():
        if pkg.get("license") or pkg.get("license-file"):
            out.append(Finding(f"license-crate-{rel}", "ok", f"{pkg['name']}: license {pkg.get('license') or pkg.get('license-file')}"))
        else:
            out.append(Finding(f"license-crate-{rel}", "blocker",
                               f"{rel}/Cargo.toml ({pkg['name']}) has no `license` / `license-file`; crates.io refuses it"))

    notices = [p.name for p in root.iterdir() if p.is_file() and re.match(r"(NOTICE|THIRD[_-]?PARTY)", p.name, re.I)]
    static = root / "opennav/viewer/static/assets"
    bundled_js = static.is_dir() and any(static.glob("*.js"))
    bundled_fonts = static.is_dir() and any(static.glob("*.woff2"))
    if (bundled_js or bundled_fonts) and not notices:
        out.append(Finding("third-party-notices", "blocker",
                           "the wheel redistributes a built web viewer (bundled JS from React, Leaflet, MapLibre, "
                           "Radix, lucide; Inter and JetBrains Mono fonts) and pyo3/Rust std code in the extension, "
                           "but there is no NOTICE/THIRD_PARTY file carrying their license texts (MIT, BSD, ISC, OFL-1.1)"))
    elif notices:
        out.append(Finding("third-party-notices", "ok", f"notices present: {', '.join(notices)}"))

    classifiers = proj.get("classifiers", [])
    if "Private :: Do Not Upload" in classifiers:
        out.append(Finding("pypi-guard", "blocker",
                           "`Private :: Do Not Upload` classifier is set, so PyPI rejects any upload. This is a "
                           "deliberate guard; remove it only as part of an explicit release decision"))
    for rel, pkg in crates.items():
        if pkg.get("publish") is False:
            out.append(Finding(f"crate-guard-{rel}", "blocker" if rel == "native" else "info",
                               f"{pkg['name']}: `publish = false` (deliberate guard against `cargo publish`)"
                               + ("" if rel == "native" else "; this crate is the wheel's extension and need not be published")))
    dep = load_toml(root / "bindings/Cargo.toml").get("dependencies", {}).get("opennav-shortcuts")
    if isinstance(dep, dict) and "path" in dep and "version" not in dep:
        out.append(Finding("crate-path-dep", "info",
                           "bindings depends on native by path only; publishing bindings would need a version requirement too"))

    versions = {"python": proj.get("version"), "bindings": crates["bindings"].get("version"),
                "native": crates["native"].get("version")}
    if len(set(versions.values())) == 1:
        out.append(Finding("versions", "ok", f"versions agree: {versions['python']}"))
    else:
        out.append(Finding("versions", "warning",
                           f"versions differ: {versions}; the CLI crate reports {versions['native']} as its version"))
    if "version" in proj and "version" not in proj.get("dynamic", []):
        out.append(Finding("version-static", "info",
                           "version is static in pyproject.toml; an upgrade test between two commits has equal versions "
                           "and needs --force-reinstall"))

    for key, why in (("readme", "PyPI page would be empty"), ("authors", "no author/maintainer contact"),
                     ("urls", "no project URLs (source, issues)")):
        if not proj.get(key):
            out.append(Finding(f"metadata-{key}", "warning", f"pyproject [project] has no `{key}`: {why}"))
    for rel, pkg in crates.items():
        if rel == "native" and pkg.get("readme") and not (root / rel / pkg["readme"]).is_file():
            out.append(Finding("crate-readme", "warning", f"{rel}: readme {pkg['readme']} missing"))

    out.append(Finding("namespace-module", "info",
                       "the bundled extension is `opennav._native` but its classes report `__module__ == "
                       "'opennav_native'` (the standalone bindings name); harmless, documented in docs/packaging.md"))

    names = {"pypi": [proj.get("name", "opennav")], "crates.io": [crates["native"]["name"]]}
    if check_names:
        out.extend(check_name_availability(names))
    else:
        out.append(Finding("names", "info",
                           f"name availability not checked (offline). Run with --check-names to query PyPI {names['pypi']} "
                           f"and crates.io {names['crates.io']} read-only"))
    return out


def check_name_availability(names: dict[str, list[str]]) -> list[Finding]:
    """Read-only, unauthenticated lookups. A 404 means unregistered *today*; it does not reserve
    the name, and PyPI can still refuse names too similar to existing projects."""
    out = []
    urls = {"pypi": "https://pypi.org/pypi/{}/json", "crates.io": "https://crates.io/api/v1/crates/{}"}
    for registry, items in names.items():
        for name in items:
            req = urllib.request.Request(urls[registry].format(name), headers={"User-Agent": "opennav-release-verify"})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    status = r.status
            except urllib.error.HTTPError as e:
                status = e.code
            except OSError as e:
                out.append(Finding(f"name-{registry}-{name}", "warning", f"{registry} {name}: lookup failed ({e})"))
                continue
            if status == 404:
                out.append(Finding(f"name-{registry}-{name}", "info",
                                   f"{registry} `{name}`: not registered today (not reserved; first upload claims it)"))
            elif status == 200:
                out.append(Finding(f"name-{registry}-{name}", "blocker", f"{registry} `{name}`: already taken"))
            else:
                out.append(Finding(f"name-{registry}-{name}", "warning", f"{registry} {name}: HTTP {status}"))
    return out


def archive_members(path: Path) -> dict[str, int]:
    """name -> size for a wheel (zip) or sdist/crate (tar.gz)."""
    if path.suffix == ".whl" or path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            return {i.filename: i.file_size for i in z.infolist() if not i.is_dir()}
    with tarfile.open(path, "r:gz") as t:
        return {m.name: m.size for m in t.getmembers() if m.isfile()}


def _read_member(path: Path, name: str) -> bytes:
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as z:
            return z.read(name)
    with tarfile.open(path, "r:gz") as t:
        f = t.extractfile(name)
        return f.read() if f else b""


def private_markers(extra: list[str] | None = None) -> list[bytes]:
    """Byte strings that must not appear in a release: the builder's home dir and user name in
    path form. Short or generic user names are skipped to avoid false positives."""
    home = Path.home()
    marks = {str(home), home.as_posix(), str(REPO), REPO.as_posix()}
    user = home.name
    if len(user) >= 4 and user.lower() not in {"user", "runner", "admin", "root", "home"}:
        marks |= {f"\\Users\\{user}\\", f"/Users/{user}/", f"/home/{user}/"}
    marks |= set(extra or [])
    return sorted({m.encode() for m in marks if m and len(m) >= 4}, key=len, reverse=True)


def audit_artifact(path: Path, kind: str, *, native: bool = True, markers: list[bytes] | None = None) -> list[Finding]:
    """Contents check for one wheel / sdist / crate / CLI binary."""
    out: list[Finding] = []
    markers = private_markers() if markers is None else markers
    if kind == "cli":
        data = path.read_bytes()
        leaks = [m for m in markers if m in data]
        out.append(Finding(f"{path.name}:private-paths", "blocker" if leaks else "ok",
                           f"{len(leaks)} builder path(s) embedded in the binary" if leaks else "no builder paths embedded"))
        return out

    members = archive_members(path)
    bad = sorted(n for n in members if any(fnmatch.fnmatch(n.lower(), pat) for pat in FORBIDDEN))
    out.append(Finding(f"{path.name}:forbidden", "blocker" if bad else "ok",
                       f"forbidden files: {bad[:10]}" if bad else f"{len(members)} files, none forbidden"))
    required = list(REQUIRED[kind]) + (REQUIRED["wheel-native"] if kind == "wheel" and native else [])
    missing = [pat for pat in required if not any(fnmatch.fnmatch(n, pat) for n in members)]
    out.append(Finding(f"{path.name}:required", "blocker" if missing else "ok",
                       f"missing: {missing}" if missing else "all required files present"))
    if kind == "wheel":
        natives = [n for n in members if re.fullmatch(r"opennav/_native\.[^/]+\.(pyd|so)|opennav/_native\.(pyd|so)", n)]
        if len(natives) > 1:
            out.append(Finding(f"{path.name}:native-count", "blocker", f"more than one extension: {natives}"))
        eps = _read_member(path, next(n for n in members if n.endswith(".dist-info/entry_points.txt"))).decode()
        ok = re.search(r"^opennav\s*=\s*opennav\.cli:main", eps, re.M)
        out.append(Finding(f"{path.name}:console-script", "ok" if ok else "blocker",
                           "opennav console script declared" if ok else "no `opennav = opennav.cli:main` entry point"))
    leaks = set()
    for name, size in members.items():
        if size > 64 << 20:
            continue
        data = _read_member(path, name)
        leaks |= {(name, m) for m in markers if m in data}
    out.append(Finding(f"{path.name}:private-paths", "blocker" if leaks else "ok",
                       f"builder paths embedded in: {sorted({n for n, _ in leaks})[:10]}" if leaks
                       else "no builder paths embedded"))
    return out


def archive_diff(a: Path, b: Path) -> list[str]:
    """Members whose name or content differs between two archives (timestamps ignored)."""
    ma, mb = archive_members(a), archive_members(b)
    names = sorted(set(ma) | set(mb))
    return [n for n in names if n not in ma or n not in mb
            or hashlib.sha256(_read_member(a, n)).digest() != hashlib.sha256(_read_member(b, n)).digest()]


def classify(name: str) -> str | None:
    if name.endswith(".whl"):
        return "wheel"
    if name.endswith(".tar.gz"):
        return "sdist"
    if name.endswith(".crate"):
        return "crate"
    if name.startswith(CLI_NAME):
        return "cli"
    return None


def print_findings(title: str, findings: list[Finding]) -> None:
    print(f"\n== {title}")
    mark = {"blocker": "BLOCKER", "warning": "warning", "ok": "ok", "info": "info"}
    for f in findings:
        print(f"  [{mark[f.level]:>7}] {f.id}: {f.message}")


# --------------------------------------------------------------------------------------------
# Steps


def cmd_audit(args) -> int:
    findings = audit_metadata(REPO, check_names=args.check_names)
    print_findings("release metadata (licensing, namespace, publishing)", findings)
    lay = Layout(args.work)
    if lay.dist.is_dir():
        art = []
        for p in sorted(lay.dist.iterdir()):
            kind = classify(p.name)
            if kind:
                art += audit_artifact(p, kind)
        print_findings(f"artifacts in {lay.dist}", art)
        findings += art
    lay.reports.mkdir(parents=True, exist_ok=True)
    (lay.reports / "audit.json").write_text(json.dumps([asdict(f) for f in findings], indent=2), encoding="utf-8")
    blockers = [f for f in findings if f.level == "blocker"]
    print(f"\n{len(blockers)} blocker(s). Report: {lay.reports / 'audit.json'}")
    return 1 if (blockers and args.strict) else 0


def cmd_stage(args) -> int:
    """The only networked step: dependency wheels for this Python, and the locked crates."""
    lay = Layout(args.work)
    lay.wheelhouse.mkdir(parents=True, exist_ok=True)
    py = load_toml(REPO / "pyproject.toml")
    tools = make_venv(args.python, lay.venvs / "stage")
    reqs_build = py["build-system"]["requires"] + FRONTEND_REQUIRES
    reqs_run = py["project"]["dependencies"]
    env = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1")
    run([tools, "-m", "pip", "download", "--only-binary=:all:", "-d", lay.wheelhouse, *reqs_build], env=env)
    run([tools, "-m", "pip", "download", "--only-binary=:all:", "-d", lay.wheelhouse, *reqs_run], env=env)
    for manifest in ("bindings/Cargo.toml", "native/Cargo.toml"):
        run(["cargo", "fetch", "--locked", "--manifest-path", REPO / manifest])
    log(f"staged {len(list(lay.wheelhouse.glob('*.whl')))} wheels in {lay.wheelhouse}")
    return 0


def _extract(t: tarfile.TarFile, dest: Path) -> None:
    if sys.version_info >= (3, 12):
        t.extractall(dest, filter="data")
    else:  # trusted input only: our own git archive / sdist
        t.extractall(dest)  # noqa: S202


def export_source(ref: str, dest: Path, root: Path = REPO) -> dict:
    """`git archive REF` into dest: the release is built from a commit, never a dirty tree."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    commit = git("rev-parse", f"{ref}^{{commit}}", cwd=root)
    data = subprocess.run(["git", "archive", "--format=tar", commit], cwd=root, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        _extract(t, dest)
    return {"commit": commit, "commit_time": int(git("show", "-s", "--format=%ct", commit, cwd=root)),
            "describe": git("describe", "--always", "--tags", commit, cwd=root)}


def host_triple() -> str:
    out = run(["rustc", "-vV"], capture=True).stdout
    return re.search(r"^host: (\S+)", out, re.M).group(1)


def build_python(lay: Layout, src: Path, out: Path, env: dict, python: str, native: str = "required",
                 aux: Path | None = None) -> tuple[Path, Path]:
    """sdist from the exported tree, then the wheel built *from that sdist* (proves it is complete)."""
    builder = venv_bin(lay.venvs / "builder", "python")
    if not builder.exists():
        builder = make_venv(python, lay.venvs / "builder")
        run([builder, "-m", "pip", "install", "build"], env=env)
    out.mkdir(parents=True, exist_ok=True)
    tmp = lay.work / "tmp-build"
    shutil.rmtree(tmp, ignore_errors=True)
    run([builder, "-m", "build", "--sdist", "-o", tmp, src], env=env)
    sdist = next(tmp.glob("*.tar.gz"))
    # Build the wheel from the sdist's own files, unpacked at a fixed path. (pip would otherwise
    # unpack it into a random temp dir, and that path ends up in the compiled extension.)
    tree = lay.work / "build" / "sdist-tree"
    shutil.rmtree(tree, ignore_errors=True)
    with tarfile.open(sdist, "r:gz") as t:
        _extract(t, tree)
    unpacked = next(tree.iterdir())
    wenv = dict(env, OPENNAV_NATIVE=native, CARGO_TARGET_DIR=str(lay.target / "wheel"))
    run([builder, "-m", "pip", "wheel", "--no-deps", "-w", tmp, unpacked], env=wenv)
    wheel = next(tmp.glob("*.whl"))
    final_sdist, final_wheel = out / sdist.name, out / wheel.name
    shutil.move(sdist, final_sdist)
    shutil.move(wheel, final_wheel)
    if aux is not None:  # a pure-Python wheel from the same sdist: the "before" of the upgrade test
        shutil.rmtree(unpacked / "build", ignore_errors=True)
        run([builder, "-m", "pip", "wheel", "--no-deps", "-w", tmp, unpacked], env=dict(env, OPENNAV_NATIVE="off"))
        aux.mkdir(parents=True, exist_ok=True)
        pure = next(tmp.glob("*.whl"))
        shutil.move(pure, aux / ("pure-" + pure.name))
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(tree, ignore_errors=True)
    return final_sdist, final_wheel


def build_cli(lay: Layout, src: Path, out: Path, env: dict, target: Path) -> tuple[Path, Path]:
    manifest = src / "native/Cargo.toml"
    cenv = dict(env, CARGO_TARGET_DIR=str(target))
    run(["cargo", "build", "--release", "--locked", "--offline", "--bin", CLI_NAME, "--manifest-path", manifest], env=cenv)
    version = load_toml(manifest)["package"]["version"]
    binary = out / f"{CLI_NAME}-{version}-{host_triple()}{EXE}"
    shutil.copy2(target / "release" / (CLI_NAME + EXE), binary)
    # `cargo package` builds the packaged crate in isolation: proves it compiles from its own files.
    run(["cargo", "package", "--locked", "--offline", "--allow-dirty", "--manifest-path", manifest], env=cenv)
    crate = next((target / "package").glob(f"{CLI_NAME}-{version}.crate"))
    shutil.copy2(crate, out / crate.name)
    return binary, out / crate.name


def cmd_build(args) -> int:
    lay = Layout(args.work)
    if not any(lay.wheelhouse.glob("*.whl")):
        raise SystemExit(f"no wheelhouse at {lay.wheelhouse}; run `stage` first (the only networked step)")
    meta = export_source(args.ref, lay.src)
    shutil.rmtree(lay.dist, ignore_errors=True)
    shutil.rmtree(lay.aux, ignore_errors=True)
    lay.dist.mkdir(parents=True)
    env = offline_env(lay.wheelhouse)
    env["SOURCE_DATE_EPOCH"] = str(meta["commit_time"])
    env = remap_rustflags(env, lay.work, lay.src)
    sdist, wheel = build_python(lay, lay.src, lay.dist, env, args.python, aux=lay.aux)
    binary, crate = build_cli(lay, lay.src, lay.dist, env, lay.target / "cli")
    lay.reports.mkdir(parents=True, exist_ok=True)
    (lay.reports / "build.json").write_text(json.dumps({**meta, "ref": args.ref, "remap_path_prefix": True,
                                                        "artifacts": [p.name for p in (sdist, wheel, binary, crate)]},
                                                       indent=2), encoding="utf-8")
    log(f"built {sdist.name}, {wheel.name}, {binary.name}, {crate.name} from {meta['commit'][:12]}")
    return 0


def tool_version(cmd: list[str]) -> str | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip().splitlines()[0]
    except (OSError, subprocess.CalledProcessError, IndexError):
        return None


def cmd_checksums(args) -> int:
    lay = Layout(args.work)
    build = json.loads((lay.reports / "build.json").read_text(encoding="utf-8"))
    pins = sorted(p.name for p in lay.wheelhouse.glob("*.whl") if p.name.split("-")[0].lower().replace("_", "-")
                  in {"setuptools", "setuptools-rust", "wheel", "build"})
    files = [p for p in sorted(lay.dist.iterdir()) if p.is_file() and p.name not in {"SHA256SUMS", "PROVENANCE.json"}]
    # No user names, host names or absolute paths: provenance is meant to be shared.
    prov = {
        "schema": 1,
        "project": "opennav",
        "version": project_version(lay.src),
        "source": {"repository": "https://github.com/wojoe-444/OpenNav", "commit": build["commit"],
                   "describe": build["describe"], "commit_time": build["commit_time"],
                   "built_from": "git archive of the commit (not the working tree)"},
        "build": {"source_date_epoch": build["commit_time"], "OPENNAV_NATIVE": "required",
                  "wheel_from_sdist": True, "cargo_locked_offline": True, "remap_path_prefix": build["remap_path_prefix"],
                  "build_backend_wheels": pins},
        "toolchain": {"python": platform.python_version(), "implementation": platform.python_implementation(),
                      "rustc": tool_version(["rustc", "-V"]), "cargo": tool_version(["cargo", "-V"])},
        "host": {"system": platform.system(), "machine": platform.machine()},
        "artifacts": [{"name": p.name, "kind": classify(p.name), "size": p.stat().st_size, "sha256": sha256_file(p)}
                      for p in files],
        "not_done": ["no registry upload", "no release", "no signing", "no SLSA attestation"],
    }
    (lay.dist / "PROVENANCE.json").write_text(json.dumps(prov, indent=2) + "\n", encoding="utf-8", newline="\n")
    sums = write_sha256sums(lay.dist)
    print(sums.read_text(encoding="utf-8"))
    return 0


def cmd_verify_checksums(args) -> int:
    directory = Path(args.dir) if args.dir else Layout(args.work).dist
    problems = verify_sha256sums(directory)
    for p in problems:
        print(f"  FAIL {p}")
    if not problems:
        print(f"ok: every file in {directory} matches SHA256SUMS")
    return 1 if problems else 0


@dataclass
class Smoke:
    results: list[dict] = field(default_factory=list)

    def check(self, name: str, fn) -> object:
        t0 = time.perf_counter()
        try:
            value = fn()
            self.results.append({"step": name, "ok": True, "seconds": round(time.perf_counter() - t0, 1)})
            log(f"PASS {name}")
            return value
        except (AssertionError, SystemExit, subprocess.CalledProcessError, StopIteration, OSError) as e:
            self.results.append({"step": name, "ok": False, "error": str(e)[:2000],
                                 "seconds": round(time.perf_counter() - t0, 1)})
            log(f"FAIL {name}: {e}")
            return None


def _py_smoke(py: Path, lay: Layout, env: dict) -> dict:
    """check-free part: route Fernbrook in the venv, sockets blocked."""
    p = run([py, "-I", REPO / "release/smoke_installed.py", "--fernbrook", lay.src / "examples/fernbrook.py"],
            env=env, capture=True, cwd=lay.work)
    return json.loads(p.stdout.strip().splitlines()[-1])


def _check_wheel(py: Path, lay: Layout, env: dict, *flags: str) -> str:
    return run([py, "-I", lay.src / ".github/check_wheel.py", *flags], env=env, capture=True, cwd=lay.work).stdout


def _site_has_opennav(py: Path, env: dict) -> list[str]:
    code = ("import sysconfig,pathlib,json;p=pathlib.Path(sysconfig.get_paths()['purelib']);"
            "print(json.dumps([x.name for x in p.iterdir() if x.name.lower().startswith('opennav')]))")
    return json.loads(run([py, "-I", "-c", code], env=env, capture=True).stdout.strip().splitlines()[-1])


def _installed_package_files(py: Path, env: dict) -> set[str]:
    """Files under the venv's opennav/ (posix, relative to site-packages), bytecode caches excluded."""
    code = ("import sysconfig,pathlib,json;p=pathlib.Path(sysconfig.get_paths()['purelib']);"
            "print(json.dumps(sorted(f.relative_to(p).as_posix() for f in (p/'opennav').rglob('*') "
            "if f.is_file() and '__pycache__' not in f.parts)))")
    return set(json.loads(run([py, "-I", "-c", code], env=env, capture=True).stdout.strip().splitlines()[-1]))


def build_previous(spec: str, lay: Layout, python: str) -> Path:
    if not spec.startswith("git:"):
        return Path(spec).resolve()
    src = lay.work / "build" / "prev-src"
    export_source(spec[4:], src)
    env = remap_rustflags(offline_env(lay.wheelhouse), lay.work, src)
    out = lay.work / "prev-dist"
    shutil.rmtree(out, ignore_errors=True)
    builder = venv_bin(lay.venvs / "builder", "python")
    run([builder, "-m", "pip", "wheel", "--no-deps", "-w", out, src], env=dict(env, OPENNAV_NATIVE="auto"))
    return next(out.glob("opennav-*.whl"))


def cmd_smoke(args) -> int:
    lay = Layout(args.work)
    s = Smoke()
    base = offline_env(lay.wheelhouse)
    norust = without_rust(base)
    wheel = next(lay.dist.glob("opennav-*.whl"))
    sdist = next(lay.dist.glob("opennav-*.tar.gz"))
    answers: dict[str, dict] = {}

    def checks():
        problems = verify_sha256sums(lay.dist)
        assert not problems, problems
    s.check("checksums", checks)

    def artifacts():
        fs = []
        for p in sorted(lay.dist.iterdir()):
            if classify(p.name):
                fs += audit_artifact(p, classify(p.name))
        print_findings("artifact contents", fs)
        bad = [f"{f.id}: {f.message}" for f in fs if f.level == "blocker"]
        assert not bad, bad
    s.check("artifact-contents", artifacts)

    # 1. Air-gapped wheel install, no Rust on PATH.
    def wheel_offline():
        py = make_venv(args.python, lay.venvs / "wheel")
        run([py, "-m", "pip", "install", "--no-index", "--find-links", lay.wheelhouse, wheel], env=norust)
        run([py, "-m", "pip", "check"], env=norust)
        run([venv_bin(lay.venvs / "wheel", "opennav"), "--help"], env=norust, capture=True)
        run([venv_bin(lay.venvs / "wheel", "opennav"), "route", "--help"], env=norust, capture=True)
        print(_check_wheel(py, lay, norust, "--native", "--no-rust"))
        answers["wheel"] = _py_smoke(py, lay, norust)
        assert answers["wheel"]["accel"] is True, answers["wheel"]
    s.check("wheel-offline-install", wheel_offline)

    # 2. Clean upgrade: previous install -> this wheel -> reinstall -> uninstall leaves nothing.
    def upgrade():
        prev = build_previous(args.previous, lay, args.python) if args.previous else next(lay.aux.glob("pure-*.whl"))
        venv = lay.venvs / "upgrade"
        py = make_venv(args.python, venv)
        install = [py, "-m", "pip", "install", "--no-index", "--find-links", lay.wheelhouse]
        if prev.name.startswith("pure-"):  # pip needs the canonical file name
            canon = lay.aux / "prev" / prev.name[len("pure-"):]
            canon.parent.mkdir(exist_ok=True)
            shutil.copy2(prev, canon)
            prev = canon
        run([*install, prev], env=norust)
        _check_wheel(py, lay, norust)
        run([*install, "--upgrade", "--force-reinstall", "--no-deps", wheel], env=norust)
        run([py, "-m", "pip", "check"], env=norust)
        print(_check_wheel(py, lay, norust, "--native", "--no-rust"))
        run([*install, "--force-reinstall", "--no-deps", wheel], env=norust)  # idempotent
        _check_wheel(py, lay, norust, "--native")
        shipped = {n for n in archive_members(wheel) if n.startswith("opennav/")}
        orphans = sorted(_installed_package_files(py, norust) - shipped)
        assert not orphans, f"files from the previous install survived the upgrade: {orphans[:10]}"
        answers["upgrade"] = _py_smoke(py, lay, norust)
        run([py, "-m", "pip", "uninstall", "-y", "opennav"], env=norust)
        left = _site_has_opennav(py, norust)
        assert not left, f"uninstall left files behind: {left}"
        assert not venv_bin(venv, "opennav").exists(), "uninstall left the opennav script behind"
    s.check("clean-upgrade-and-uninstall", upgrade)

    # 3. Source install with no Rust anywhere: OPENNAV_NATIVE=auto falls back to pure Python.
    def sdist_offline():
        py = make_venv(args.python, lay.venvs / "sdist")
        env = dict(norust)
        env.pop("OPENNAV_NATIVE", None)
        run([py, "-m", "pip", "install", "--no-index", "--find-links", lay.wheelhouse, sdist], env=env)
        run([py, "-m", "pip", "check"], env=env)
        out = _check_wheel(py, lay, env, "--no-rust")
        assert "native: not built" in out, out
        answers["sdist-pure"] = _py_smoke(py, lay, env)
        assert answers["sdist-pure"]["accel"] is False
    s.check("sdist-offline-install-no-rust", sdist_offline)

    # The engine never uses the extension: every install must give the same routes.
    def same_answers():
        routes = {k: v["routes"] for k, v in answers.items()}
        assert len(routes) >= 2, f"not enough installs to compare: {sorted(routes)}"
        first = next(iter(routes.values()))
        assert all(r == first for r in routes.values()), routes
        print(json.dumps(first, indent=2))
    s.check("identical-answers-across-installs", same_answers)

    # 4. Rust CLI: offline JSON commands and the Fernbrook parity oracle (Python engine answers).
    def cli():
        binary = next(p for p in lay.dist.iterdir() if p.name.startswith(CLI_NAME) and classify(p.name) == "cli")
        net = lay.src / "native/fixtures/networks/fernbrook.txt"
        ver = json.loads(run([binary, "version"], env=norust, capture=True).stdout)
        assert ver["ok"], ver
        info = json.loads(run([binary, "info", "--network", net], env=norust, capture=True).stdout)
        assert info["ok"], info
        rep = run([binary, "check", net], env=norust, capture=True).stdout
        print(rep.strip().splitlines()[-1] if rep.strip() else rep)
        q = next(line for line in net.read_text(encoding="utf-8").splitlines() if line.startswith("query "))
        parts = q.split()
        src, dst, want = parts[3], parts[5], float(parts[7])
        for shortcuts in ("none", "grid:4x4"):
            r = json.loads(run([binary, "route", "--network", net, "--from", src, "--to", dst,
                                "--shortcuts", shortcuts], env=norust, capture=True).stdout)
            assert r["ok"], r
            got = r["route"]["cost"] if "route" in r else r["cost"]
            assert abs(got - want) <= 1e-6 * max(1.0, want), (shortcuts, got, want)
        bad = json.loads(run([binary, "route", "--network", net, "--from", "bogus", "--to", dst],
                             env=norust, capture=True, check=False).stdout)
        assert bad["ok"] is False and bad["error"]["code"], bad
    s.check("rust-cli-offline", cli)

    lay.reports.mkdir(parents=True, exist_ok=True)
    report = {"results": s.results, "answers": answers, "wheel": wheel.name, "python": platform.python_version(),
              "system": f"{platform.system()} {platform.machine()}"}
    (lay.reports / "smoke.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    failed = [r["step"] for r in s.results if not r["ok"]]
    print(f"\nsmoke: {len(s.results) - len(failed)}/{len(s.results)} passed"
          + (f"; FAILED: {failed}" if failed else "") + f". Report: {lay.reports / 'smoke.json'}")
    return 1 if failed else 0


def cmd_repro(args) -> int:
    """Rebuild into a second directory and compare hashes. Informational unless --strict."""
    lay = Layout(args.work)
    build = json.loads((lay.reports / "build.json").read_text(encoding="utf-8"))
    env = offline_env(lay.wheelhouse)
    env["SOURCE_DATE_EPOCH"] = str(build["commit_time"])
    env = remap_rustflags(env, lay.work, lay.src)
    again = lay.work / "repro"
    shutil.rmtree(again, ignore_errors=True)
    build_python(lay, lay.src, again, env, args.python)
    build_cli(lay, lay.src, again, env, lay.target / "repro")
    rows, differ = [], 0
    for p in sorted(again.iterdir()):
        first = lay.dist / p.name
        same = first.is_file() and sha256_file(first) == sha256_file(p)
        row = {"name": p.name, "identical": same}
        if not same and first.is_file() and classify(p.name) in {"wheel", "sdist", "crate"}:
            row["differing_members"] = archive_diff(first, p)
        differ += not same
        rows.append(row)
        note = "" if same else (" (contents identical; archive metadata differs)" if row.get("differing_members") == []
                                else f" (differs: {row.get('differing_members')})")
        print(f"  {'same' if same else 'DIFF'}  {p.name}{note}")
    (lay.reports / "repro.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    print(f"{len(rows) - differ}/{len(rows)} artifacts rebuilt bit-for-bit")
    return 1 if (differ and args.strict) else 0


def cmd_all(args) -> int:
    for step in (cmd_stage, cmd_build, cmd_checksums):
        if step(args):
            return 1
    audit_rc = cmd_audit(args)
    return cmd_smoke(args) or audit_rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", type=Path, default=REPO / "out" / "release",
                    help="scratch directory (default: out/release, git-ignored)")
    ap.add_argument("--python", default=sys.executable, help="interpreter for the venvs (default: this one)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("audit")
    a.add_argument("--check-names", action="store_true", help="read-only PyPI / crates.io lookups (network)")
    a.add_argument("--strict", action="store_true", help="exit 1 when any blocker is found")
    sub.add_parser("stage")
    b = sub.add_parser("build")
    b.add_argument("--ref", default="HEAD", help="git ref to build (default HEAD; uncommitted changes are ignored)")
    sub.add_parser("checksums")
    v = sub.add_parser("verify-checksums")
    v.add_argument("dir", nargs="?")
    sm = sub.add_parser("smoke")
    sm.add_argument("--previous", help="the install to upgrade from: a wheel path or git:REF "
                                       "(default: a pure-Python wheel of the same sdist)")
    r = sub.add_parser("repro")
    r.add_argument("--strict", action="store_true")
    al = sub.add_parser("all")
    al.add_argument("--ref", default="HEAD")
    al.add_argument("--previous")
    al.add_argument("--check-names", action="store_true")
    al.add_argument("--strict", action="store_true")
    args = ap.parse_args(argv)
    args.work = args.work.resolve()
    return {"audit": cmd_audit, "stage": cmd_stage, "build": cmd_build, "checksums": cmd_checksums,
            "verify-checksums": cmd_verify_checksums, "smoke": cmd_smoke, "repro": cmd_repro,
            "all": cmd_all}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
