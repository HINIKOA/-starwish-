"""Stage a complete Windows build before replacing published local outputs."""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

if __package__:
    from .windows_runtime_inputs import plain_path
else:
    from windows_runtime_inputs import plain_path


def _check_output(target: Path, *, folder: bool) -> None:
    if not os.path.lexists(target):
        return
    if not plain_path(target, directory=folder):
        raise ValueError(f"Build output is not an ordinary {'directory' if folder else 'file'}: {target}")
    if folder and os.path.lexists(target / "soul"):
        raise ValueError(f"Will not replace a portable directory containing user data: {target}")


def _move(source: Path, destination: Path, undo: list) -> None:
    source.rename(destination)
    undo.append((destination, source))


class BuildOutput:
    def __init__(self, root: Path, portable: str, assets: tuple[str, ...]):
        self.root = root.resolve()
        self.portable = portable
        self.names = (portable, *assets)
        self.stage: Path | None = None
        self._retain = False

    def validate(self) -> None:
        for name in self.names:
            if not name or Path(name).name != name or name in (".", ".."):
                raise ValueError("Invalid build output name.")
            _check_output(self.root / name, folder=name == self.portable)

    def __enter__(self) -> Path:
        self.validate()
        self.root.mkdir(parents=True, exist_ok=True)
        self.stage = Path(tempfile.mkdtemp(prefix=".starwish-build-", dir=self.root))
        return self.stage

    def __exit__(self, *_):
        if not self._retain:
            shutil.rmtree(self.stage, ignore_errors=True)

    def promote(self) -> None:
        if self.stage is None:
            raise RuntimeError("Build outputs must be staged before promotion.")
        self.validate()
        for name in self.names:
            if not plain_path(self.stage / name, directory=name == self.portable):
                raise ValueError(f"Invalid staged build output: {name}")
        previous = self.stage / ".previous"
        previous.mkdir()
        undo = []
        try:
            for name in self.names:
                target = self.root / name
                if os.path.lexists(target):
                    _move(target, previous / name, undo)
                _move(self.stage / name, target, undo)
        except BaseException:
            self._restore(undo)
            raise

    def _restore(self, undo: list) -> None:
        self._retain = True
        try:
            for source, destination in reversed(undo):
                if os.path.lexists(destination):
                    raise FileExistsError(destination)
                source.rename(destination)
        except OSError as exc:
            raise RuntimeError(f"Could not restore the previous build; recovery files retained at {self.stage}") from exc
        self._retain = False
