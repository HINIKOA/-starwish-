"""Produce a complete Windows runtime and expose it only after preparation."""
from __future__ import annotations

import os
import shutil
import tempfile
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from .windows_artifact import file_sha256
    from .windows_runtime_inputs import plain_path
else:
    from windows_artifact import file_sha256
    from windows_runtime_inputs import plain_path

PY_VER = "3.12.10"
PY_EMBED_SHA256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
PY_ARCHIVE = f"python-{PY_VER}-embed-amd64.zip"
PY_URLS = (
    f"https://www.python.org/ftp/python/{PY_VER}/{PY_ARCHIVE}",
    f"https://registry.npmmirror.com/-/binary/python/{PY_VER}/{PY_ARCHIVE}",
)
WIN_PLATFORM = "x86_64-pc-windows-msvc"
_SITE = Path("Lib") / "site-packages"


def _download(url: str, dest: Path, digest: str) -> None:
    stream = tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".part", delete=False)
    temp = Path(stream.name)
    try:
        with stream, urllib.request.urlopen(url, timeout=60) as source:
            shutil.copyfileobj(source, stream)
        if file_sha256(temp) != digest:
            raise ValueError("SHA-256 不匹配")
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)


def fetch(urls, dest: Path, expected_sha256: str) -> None:
    if dest.is_file() and plain_path(dest) and file_sha256(dest) == expected_sha256:
        return
    for url in urls:
        try:
            print("下载", url)
            _download(url, dest, expected_sha256)
            return
        except (OSError, ValueError) as exc:
            print("  失败：", exc)
    raise SystemExit(f"下载失败：{dest.name}")


def install_locked_runtime(root: Path, cache: Path, site: Path, run) -> None:
    uv = shutil.which("uv")
    if uv is None:
        raise SystemExit("默认 Windows 打包需要 uv；请先安装 uv。")
    if os.path.lexists(site):
        raise SystemExit("Windows 依赖只能安装到全新的 site-packages。")
    run(uv, "--no-config", "--cache-dir", cache / "uv", "pip", "install",
        "--no-python-downloads", "--python-version", PY_VER, "--python-platform", WIN_PLATFORM,
        "--target", site, "--link-mode", "copy", "--require-hashes", "-r", root / "requirements-windows.lock",
        "--constraints", root / "requirements.lock", "--build-constraints", root / "requirements-windows-build.lock")
    prune_runtime_site(site)


def _prune_directory(path: Path) -> None:
    if path.is_dir() and plain_path(path, directory=True) and path == path.resolve():
        shutil.rmtree(path)


def prune_runtime_site(site: Path) -> None:
    root = site.resolve()
    for name in ("bin", "Scripts", "hf_xet", "pythonwin"):
        _prune_directory(root / name)
    for name in (".lock", "PyWin32.chm"):
        (root / name).unlink(missing_ok=True)
    for name in ("__pycache__", "tests"):
        for path in sorted(root.rglob(name), reverse=True):
            if name == "__pycache__" or "numpy" not in str(path.relative_to(root)).lower():
                _prune_directory(path)


def runtime_pth(directory: Path) -> None:
    tag = "".join(PY_VER.split(".")[:2])
    (directory / f"python{tag}._pth").write_text(
        f"python{tag}.zip\n.\nLib\\site-packages\n..\nimport site\n", encoding="utf-8")


def _require_new(dest: Path) -> None:
    if os.path.lexists(dest):
        raise SystemExit(f"Windows runtime destination must be new: {dest}")


@contextmanager
def _staging(out: Path):
    dest = out / "runtime"
    _require_new(dest)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".runtime-", dir=out) as directory:
        stage = Path(directory) / "runtime"
        stage.mkdir()
        yield stage
        runtime_pth(stage)
        _require_new(dest)
        stage.rename(dest)


def build_runtime(cache: Path, out: Path, install) -> None:
    with _staging(out) as stage:
        archive = cache / PY_ARCHIVE
        fetch(PY_URLS, archive, PY_EMBED_SHA256)
        with zipfile.ZipFile(archive) as zipped:
            zipped.extractall(stage)
        install(cache, stage / _SITE)


def copy_runtime(out: Path, inputs: tuple[Path, tuple[Path, ...]]) -> None:
    site, core = inputs
    with _staging(out) as stage:
        for path in core:
            shutil.copy2(path, stage / path.name)
        shutil.copytree(site, stage / _SITE, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
