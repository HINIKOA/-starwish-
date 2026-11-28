"""Compile Windows launcher variants without publishing partial binaries."""
from __future__ import annotations

import tempfile
from pathlib import Path

DEFAULT_CC = "x86_64-w64-mingw32-gcc"
DEFAULT_WINDRES = "x86_64-w64-mingw32-windres"
_FLAGS = ("-O2", "-s", "-municode", "-mwindows", "-static")
_LINK_INPUTS = {
    "launcher": ((), ()),
    "onefile": (("miniz/miniz.c",), ("-lcomctl32", "-lshell32")),
}


def compile_launcher(source: Path, destination: Path, variant: str, *, cc: str, windres: str, run) -> Path:
    destination = destination.absolute()
    source = source.absolute()
    files, libraries = _LINK_INPUTS[variant]
    inputs = (source / f"{variant}.c", *(source / name for name in files))
    with tempfile.TemporaryDirectory(prefix=".launcher-", dir=destination.parent) as temporary:
        stage = Path(temporary)
        resource, exe = stage / "icon.res", stage / "launcher.exe"
        run(windres, "-c", "65001", source / f"{variant}.rc", "-O", "coff", "-o", resource, cwd=source)
        run(cc, *_FLAGS, "-o", exe, *inputs, resource, *libraries, cwd=source)
        with exe.open("rb") as stream:
            if stream.read(2) != b"MZ":
                raise ValueError("Compiler did not produce a Windows executable.")
        exe.replace(destination)
    return destination
