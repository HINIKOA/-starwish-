"""Create and verify the StarWish Windows single-file artifact."""
from __future__ import annotations

import hashlib
import json
import os
import re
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


def _read_at(stream, offset: int, size: int) -> bytes:
    stream.seek(offset)
    result = stream.read(size)
    if len(result) != size:
        raise ValueError("Incomplete Windows artifact header.")
    return result


def _pe_payload_bounds(stream, total: int) -> tuple[int, int, int]:
    dos = _read_at(stream, 0, 64)
    pe = struct.unpack_from("<I", dos, 60)[0]
    if dos[:2] != b"MZ" or not 64 <= pe <= total - 24:
        raise ValueError("Invalid Windows artifact PE header.")
    coff = _read_at(stream, pe, 24)
    machine, sections = struct.unpack_from("<HH", coff, 4)
    opt_size = struct.unpack_from("<H", coff, 20)[0]
    section_start = pe + 24 + opt_size
    if coff[:4] != b"PE\0\0" or machine != 0x8664 or not 1 <= sections <= 96 or opt_size < 112:
        raise ValueError("Invalid Windows artifact x64 PE header.")
    opt = _read_at(stream, pe + 24, opt_size)
    headers = struct.unpack_from("<I", opt, 60)[0]
    directories = struct.unpack_from("<I", opt, 108)[0]
    if (struct.unpack_from("<H", opt)[0] != 0x20B or directories > (opt_size - 112) // 8
            or not section_start + sections * 40 <= headers <= total):
        raise ValueError("Invalid Windows artifact optional header.")
    first_payload_byte = headers
    for i in range(sections):
        section = _read_at(stream, section_start + i * 40, 40)
        size, offset = struct.unpack_from("<II", section, 16)
        if size:
            if offset < headers or offset + size > total:
                raise ValueError("Invalid Windows artifact section range.")
            first_payload_byte = max(first_payload_byte, offset + size)
    if directories < 5:
        return first_payload_byte, total, 0
    cert, size = struct.unpack_from("<II", opt, 112 + 4 * 8)
    if not (cert or size):
        return first_payload_byte, total, 0
    # The PE Security Directory uses file offsets, unlike other directories.
    if cert < first_payload_byte or cert % 8 or size < 8 or size % 8 or cert + size != total:
        raise ValueError("Invalid Windows artifact certificate range.")
    pos = cert
    for _ in range(256):
        length, revision, kind = struct.unpack("<IHH", _read_at(stream, pos, 8))
        if length <= 8 or revision not in (0x100, 0x200) or kind != 2:
            break
        pos += (length + 7) & ~7
        if pos == total:
            return first_payload_byte, cert, 7
        if pos > total - 8:
            break
    raise ValueError("Invalid Windows artifact certificate entry.")


def _trailer(stream) -> dict:
    stream.seek(0, os.SEEK_END)
    total = stream.tell()
    start, boundary, max_pad = _pe_payload_bounds(stream, total)
    tail_size = min(boundary - start, TRAILER.size + max_pad)
    tail = _read_at(stream, boundary - tail_size, tail_size)
    for pad in range(max_pad + 1):
        if tail_size < TRAILER.size + pad or (pad and tail[-pad] != 0):
            break
        footer_end = boundary - pad
        magic, offset, size, field = TRAILER.unpack_from(tail, tail_size - TRAILER.size - pad)
        if magic != MAGIC or offset < start or not size or offset + size + TRAILER.size != footer_end:
            continue
        tag, terminator, reserved = field.partition(b"\0")
        if not terminator or any(reserved) or not re.fullmatch(rb"[A-Za-z0-9][A-Za-z0-9._-]{0,38}", tag):
            continue
        return {"offset": offset, "size": size, "tag": tag.decode("ascii"), "total": total,
                "footer_end": footer_end}
    raise ValueError("Invalid Windows artifact trailer or payload range.")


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
