"""Create and verify the StarWish Windows single-file artifact."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

MAGIC = b"SWPKG01\0"
TRAILER = struct.Struct("<8sQQ40s")
CHUNK = 1 << 20


def _chunks(stream):
    return iter(lambda: stream.read(CHUNK), b"")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in _chunks(stream):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _atomic_output(destination: Path):
    stream = tempfile.NamedTemporaryFile(dir=destination.parent, prefix=f".{destination.name}.",
                                         suffix=".tmp", delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            yield stream
        temp.replace(destination)
    finally:
        temp.unlink(missing_ok=True)


def make_trailer(offset: int, size: int, tag: str) -> bytes:
    return TRAILER.pack(MAGIC, offset, size, tag.encode("utf-8")[:39])


def _trailer(stream) -> dict:
    stream.seek(0, os.SEEK_END)
    total = stream.tell()
    if total < TRAILER.size:
        raise ValueError("Windows artifact trailer is missing.")
    stream.seek(-TRAILER.size, os.SEEK_END)
    raw = stream.read(TRAILER.size)
    if len(raw) != TRAILER.size:
        raise ValueError("Windows artifact trailer is incomplete.")
    magic, offset, size, tag = TRAILER.unpack(raw)
    if magic != MAGIC:
        raise ValueError("Invalid Windows artifact magic.")
    return {"offset": offset, "size": size, "tag": tag.split(b"\0", 1)[0].decode(), "total": total}


def read_trailer(exe: Path) -> dict:
    with exe.open("rb") as stream:
        return _trailer(stream)


def _write_zip(folder: Path, payload: Path, skip: set[str]) -> None:
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder).as_posix()
            if relative not in skip and path.is_file():
                archive.write(path, relative)


def assemble(folder: Path, destination: Path, version: str, stub: bytes, *, skip: set[str]) -> str:
    if not stub.startswith(b"MZ"):
        raise ValueError("The onefile stub must be a Windows executable.")
    with tempfile.TemporaryDirectory() as temp:
        payload = Path(temp) / "payload.zip"
        _write_zip(folder, payload, skip)
        tag = f"{version}-{file_sha256(payload)[:10]}"
        with _atomic_output(destination) as output, payload.open("rb") as stream:
            output.write(stub)
            shutil.copyfileobj(stream, output, CHUNK)
            output.write(make_trailer(len(stub), payload.stat().st_size, tag))
    return tag


def _fingerprint(stream, offset: int, size: int) -> tuple[str, str, int]:
    artifact, payload = hashlib.sha256(), hashlib.sha256()
    length = 0
    for chunk in _chunks(stream):
        left, right = max(0, offset - length), min(len(chunk), offset + size - length)
        if left < right:
            payload.update(chunk[left:right])
        artifact.update(chunk)
        length += len(chunk)
    return artifact.hexdigest(), payload.hexdigest(), length


def write_release_manifest(exe: Path, version: str, source_commit: str | None = None) -> Path:
    with exe.open("rb") as stream:
        trailer = _trailer(stream)
        offset, size = trailer["offset"], trailer["size"]
        if offset < 2 or size == 0 or offset + size + TRAILER.size != trailer["total"]:
            raise ValueError("Invalid Windows artifact ranges.")
        stream.seek(0)
        artifact, payload, length = _fingerprint(stream, offset, size)
    if length != trailer["total"] or trailer["tag"] != f"{version}-{payload[:10]}":
        raise ValueError("Windows artifact payload and version tag do not match.")
    info = {"artifact": exe.name, "version": version, "platform": "windows-amd64",
            "bytes": length, "sha256": artifact, "payload_sha256": payload,
            "cache_tag": trailer["tag"], "source_commit": source_commit}
    destination = exe.with_suffix(".json")
    with _atomic_output(destination) as output:
        output.write((json.dumps(info, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return destination
