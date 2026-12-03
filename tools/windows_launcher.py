"""Compile Windows launcher variants without publishing partial binaries."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

DEFAULT_CC = "x86_64-w64-mingw32-gcc"
DEFAULT_WINDRES = "x86_64-w64-mingw32-windres"
_FLAGS = ("-O2", "-s", "-municode", "-mwindows", "-static")
_LINK_INPUTS = {
    "launcher": ((), ()),
    "onefile": (("miniz/miniz.c",), ("-lcomctl32", "-lshell32")),
}


def _ascii_temp(parent: Path):
    candidates = (parent, Path(tempfile.gettempdir()).resolve(), *parent.parents)
    for directory in dict.fromkeys(candidates):
        if str(directory).isascii() and directory.is_dir():
            try:
                return tempfile.TemporaryDirectory(prefix=".launcher-", dir=directory)
            except PermissionError:
                continue
    raise ValueError("No writable ASCII path for compiling the Windows launcher.")


def compile_launcher(source: Path, destination: Path, variant: str, *, cc: str, windres: str, run) -> Path:
    destination = destination.absolute()
    source = source.absolute()
    files, libraries = _LINK_INPUTS[variant]
    with _ascii_temp(destination.parent) as temporary:
        stage = Path(temporary)
        if not str(source).isascii():
            icon = source.parent.parent / "assets" / "starwish.ico"
            (stage / "assets").mkdir()
            shutil.copyfile(icon, stage / "assets" / icon.name)
            source = shutil.copytree(source, stage / "tools" / "launcher")
        inputs = (source / f"{variant}.c", *(source / name for name in files))
        resource, exe = stage / "icon.res", stage / "launcher.exe"
        run(windres, "-c", "65001", source / f"{variant}.rc", "-O", "coff", "-o", resource, cwd=source)
        run(cc, *_FLAGS, "-o", exe, *inputs, resource, *libraries, cwd=source)
        with exe.open("rb") as stream:
            if stream.read(2) != b"MZ":
                raise ValueError("Compiler did not produce a Windows executable.")
        with tempfile.TemporaryDirectory(prefix=".launcher-output-", dir=destination.parent) as promotion:
            staged = Path(promotion) / "launcher.exe"
            shutil.copyfile(exe, staged)
            staged.replace(destination)
    return destination
