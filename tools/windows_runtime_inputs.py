"""Validate a trusted embeddable Windows runtime before copying it."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path


def plain_path(path: Path, directory: bool = False) -> bool:
    info = path.lstat()
    type_check = stat.S_ISDIR if directory else stat.S_ISREG
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return type_check(info.st_mode) and not reparse


def _walk_error(error: OSError) -> None:
    raise error


def _verify_site(site: Path) -> None:
    if not all(plain_path(path, directory=True) for path in (site.parent, site)):
        raise ValueError("Runtime site-packages must be an ordinary directory.")
    for root, dirs, files in os.walk(site, onerror=_walk_error):
        for entries, directory in ((dirs, True), (files, False)):
            if any(not plain_path(Path(root) / name, directory=directory) for name in entries):
                raise ValueError("Runtime site-packages contains a link or special file.")


def _probe(source: Path, site: Path, version: str) -> None:
    probe = (
        "import platform, sys, sysconfig, pathlib; "
        f"assert platform.python_version() == {version!r} and sysconfig.get_platform() == 'win-amd64' "
        "and sys.platform == 'win32' and sys.maxsize > 2**32; "
        "import fastapi, mcp, uvicorn, sqlite3, webview, onnxruntime, tokenizers, numpy, sherpa_onnx; "
        "site = pathlib.Path(sys.argv[1]); "
        "assert all(pathlib.Path(m.__file__).resolve().is_relative_to(site) "
        "for m in (fastapi, mcp, uvicorn, webview, onnxruntime, tokenizers, numpy, sherpa_onnx))"
    )
    subprocess.run([str(source / "python.exe"), "-I", "-B", "-c", probe, str(site)],
                   cwd=source, check=True, timeout=30, capture_output=True)


def inspect_runtime(directory: Path, version: str) -> tuple[Path, tuple[Path, ...]]:
    try:
        source = directory.resolve()
        tag = "".join(version.split(".")[:2])
        site = source / "Lib" / "site-packages"
        required = {"python.exe", "pythonw.exe", f"python{tag}.dll", f"python{tag}.zip", "LICENSE.txt"}
        core = tuple(sorted(path for path in source.iterdir()
                            if path.name in required or path.suffix.lower() in {".dll", ".pyd"}))
        if not required.issubset(path.name for path in core) or not all(map(plain_path, core)):
            raise ValueError("Missing or invalid Windows runtime files.")
        _verify_site(site)
        _probe(source, site, version)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"--runtime-dir requires a complete, trusted Windows x64 Python {version} runtime.") from exc
    return site, core
