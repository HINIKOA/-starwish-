"""快照与 WebDAV 备份。

- 本地快照：soul/snapshots/starwish-时间.zip（不含 config.json 与 snapshots 本身）。
- WebDAV：直接用 requests 发 MKCOL / PUT / PROPFIND / GET / DELETE。
- 加密：设置了备份口令时，用 PBKDF2(SHA256, 39 万次) 派生密钥 + Fernet 加密整个 zip（.zip.enc）；
  未设置口令则上传明文 zip 并给出警告。
"""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote

import requests

from . import config
from .db import init_db, log_event
from .snapshot_guard import soul_guard
from .durable_files import durable_mkdir, durable_replace, sync_directory
from .http_read import read_with_retry

MAGIC = b"SSENC1"
_JOURNAL = ".starwish-restore"
_CLEANUP = ".starwish-restore-cleanup"
_LOCAL_ONLY = {"mcp-connections", "soul.schema.lock", ".star-add-audit.lock", ".archive.lock",
               ".cloud.lock", ".webdav.lock"} | {
    base + suffix for base in ("codex-compact.sqlite3", "graphflow-workspaces.sqlite3")
    for suffix in ("", "-wal", "-shm", "-journal")
}
_SKILL_LOCKS = {"skills/.usage.lock", "skills/.pending.lock"}
EXCLUDE_TOP = {
    "snapshots", "config.json", "config.json.tmp", "soul.db", "soul.db-wal", "soul.db-shm", "soul.db-journal",
    "cache", "core.lock", "config.lock", "events.lock", "state.lock", ".starwish-soul.lock", _JOURNAL, _CLEANUP,
} | _LOCAL_ONLY
_CANONICAL_FILES = {"core.json", "core.md", "events.jsonl", "soul.db", "state.json"}
_WINDOWS_DEVICES = {"con", "prn", "aux", "nul", "conin$", "conout$"} | {
    prefix + digit for prefix in ("com", "lpt") for digit in "123456789¹²³"
}


def _derive(passphrase: str, salt: bytes):
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=390_000)
    return Fernet(base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8"))))


def encrypt_bytes(data: bytes, passphrase: str) -> bytes:
    salt = os.urandom(16)
    return MAGIC + salt + _derive(passphrase, salt).encrypt(data)


def decrypt_bytes(data: bytes, passphrase: str) -> bytes:
    if not data.startswith(MAGIC):
        return data
    salt = data[len(MAGIC):len(MAGIC) + 16]
    return _derive(passphrase, salt).decrypt(data[len(MAGIC) + 16:])


def build_zip_bytes() -> bytes:
    """打包灵魂包。数据库用 SQLite 在线备份 API 拷贝，保证一致性。"""
    with soul_guard(exclusive=True):
        from .core.store import write_lock
        from .core.proposals import recover_pending_decisions
        with write_lock():
            config.ensure_dirs()
            recover_pending_decisions()
            return _build_zip_bytes()


def _build_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        if config.DB_PATH.exists():
            tmp = config.SNAPSHOT_DIR / f".db-{os.getpid()}-{time.time_ns()}.tmp"
            try:
                start = time.monotonic()

                def check_busy(status, _remaining, _total):
                    # The SQLite BUSY/LOCKED constants are not exported by Python 3.10.
                    if status in (5, 6) and time.monotonic() - start > 2:
                        raise TimeoutError("数据库仍被其他进程占用，未生成快照")

                with closing(sqlite3.connect(str(config.DB_PATH), timeout=0.3)) as src, \
                        closing(sqlite3.connect(str(tmp))) as dst:
                    src.backup(dst, pages=128, progress=check_busy, sleep=0.03)
                z.write(tmp, "soul.db")
            finally:
                tmp.unlink(missing_ok=True)
        for p in sorted(config.SOUL_DIR.rglob("*")):
            rel = p.relative_to(config.SOUL_DIR)
            if (rel.parts[0].casefold() in EXCLUDE_TOP or rel.as_posix().casefold() in _SKILL_LOCKS
                    or p.suffix == ".tmp" or _is_alias(p) or not p.is_file()):
                continue
            z.write(p, rel.as_posix())
        z.writestr("STARWISH_SNAPSHOT.txt", f"星愿灵魂包快照\n创建时间: {datetime.now().isoformat()}\n")
    return buf.getvalue()


def _snap_name(enc: bool) -> str:
    return f"starwish-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip" + (".enc" if enc else "")


@soul_guard(exclusive=True)
def local_snapshot(keep: int | None = None) -> dict:
    snapshot = _save_local_snapshot(keep)
    config.update_state(last_snapshot=time.time())
    log_event("snapshot_local", **snapshot)
    return snapshot


def _save_local_snapshot(keep: int | None = None) -> dict:
    data = build_zip_bytes()
    name = _snap_name(False)
    p = config.SNAPSHOT_DIR / name
    i = 1
    while p.exists():
        p = config.SNAPSHOT_DIR / name.replace(".zip", f"-{i}.zip")
        i += 1
    with tempfile.TemporaryDirectory(dir=config.SNAPSHOT_DIR, prefix=".snapshot-") as staging:
        tmp = Path(staging) / "snapshot.tmp"
        _sync_write(tmp, data)
        durable_replace(tmp, p)
    keep = keep or int(config.load_config()["schedules"].get("keep_local_snapshots", 10))
    snaps = list_local()
    for old in snaps[keep:]:
        (config.SNAPSHOT_DIR / old["name"]).unlink(missing_ok=True)
    return {"name": p.name, "size": len(data)}


def list_local() -> list[dict]:
    if not config.SNAPSHOT_DIR.exists():
        return []
    items = [{"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime}
             for p in config.SNAPSHOT_DIR.glob("starwish-*.zip*")]
    return sorted(items, key=lambda d: d["name"], reverse=True)


def _sync_write(path, data):
    durable_mkdir(path.parent)
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    sync_directory(path.parent)


def _is_alias(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _member_target(root: Path, name: str) -> Path:
    if not isinstance(name, str):
        raise ValueError("快照含不规范路径")
    parts = name.split("/")
    if (any(not p or p in (".", "..") or p.endswith((".", " ")) or
            p.split(".")[0].rstrip().casefold() in _WINDOWS_DEVICES or
            any(ord(c) < 32 or c in ':<>"|?*\\' for c in p) for p in parts)
            or PurePosixPath(name).as_posix() != name):
        raise ValueError("快照含不规范路径")
    head = parts[0].casefold()
    if (head in _CANONICAL_FILES and name != head) or head in EXCLUDE_TOP - {"soul.db"}:
        raise ValueError("快照含受保护路径或路径别名")
    current = root
    volume = root.stat().st_dev
    for i, part in enumerate(parts):
        current /= part
        if _is_alias(current):
            raise ValueError("快照目标包含链接或挂载点")
        if current.exists() and (current.stat().st_dev != volume or
                                 (current.is_dir() if i == len(parts) - 1 else not current.is_dir())):
            raise ValueError("快照目标类型不匹配或跨卷")
    if root not in current.resolve().parents:
        raise ValueError("快照含不安全路径")
    return current


def _prepare_target(journal: Path, source: Path, target: Path) -> None:
    durable_mkdir(target.parent)
    tmp = journal / "publish.tmp"
    with source.open("rb") as inp, tmp.open("wb") as out:
        shutil.copyfileobj(inp, out)
        out.flush()
        os.fsync(out.fileno())
    durable_replace(tmp, target)


def _relocate_wal(target: Path, journal: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = target.with_name(target.name + suffix)
        if sidecar.exists():
            durable_replace(sidecar, journal / ("sqlite-discard" + suffix))


def _checkpoint_for_restore() -> None:
    with closing(sqlite3.connect(str(config.DB_PATH), timeout=0.1)) as conn:
        conn.execute("PRAGMA synchronous=FULL")
        if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise RuntimeError("数据库仍有活动连接，无法完成恢复")


def recover_restore():
    """Recover an interrupted restore while the exclusive guard is held."""
    root = config.SOUL_DIR.resolve()
    journal = root / _JOURNAL
    cleanup = root / _CLEANUP
    if _is_alias(journal) or _is_alias(cleanup):
        raise ValueError("恢复工作目录不是本地目录")
    if cleanup.exists():
        shutil.rmtree(cleanup)
    if not journal.exists():
        return
    manifest = journal / "manifest.json"
    if not manifest.exists():
        durable_replace(journal, cleanup)
        shutil.rmtree(cleanup)
        return
    commit = journal / "committed"
    if commit.exists():
        if commit.read_bytes() != b"ok":
            raise ValueError("恢复提交标记损坏")
    else:
        entries = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(entries, list) or not entries:
            raise ValueError("恢复清单损坏")
        old = []
        labels = set()
        for entry in entries:
            name = entry["name"]
            target = _member_target(root, name)
            saved = journal / "old" / name
            if (type(entry["existed"]) is not bool or name.casefold() in labels or
                    (entry["existed"] and (not saved.is_file() or _is_alias(saved)))):
                raise ValueError("恢复清单或回滚副本损坏，保留恢复日志")
            labels.add(name.casefold())
            old.append((name, target, saved, entry["existed"]))
        for name, target, saved, existed in old:
            if name == "soul.db":
                _relocate_wal(target, journal)
            if existed:
                _prepare_target(journal, saved, target)
            elif target.exists():
                durable_replace(target, journal / "discard.tmp")
    durable_replace(journal, cleanup)
    shutil.rmtree(cleanup)


def restore_bytes(data: bytes, passphrase: str = "") -> dict:
    with soul_guard(exclusive=True):
        from .core.store import write_lock
        from .core.proposals import recover_pending_decisions
        with write_lock():
            recover_pending_decisions()
            return _restore_bytes(data, passphrase)


def _restore_bytes(data: bytes, passphrase: str = "") -> dict:
    """用快照内容覆盖当前灵魂包（先自动做一次本地快照，保证可回退）。"""
    if data.startswith(MAGIC):
        if not passphrase:
            raise ValueError("该备份已加密，需要备份口令")
        data = decrypt_bytes(data, passphrase)
    files = {}
    normalized = set()
    root = config.SOUL_DIR.resolve()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        if "soul.db" not in names and "core.json" not in names:
            raise ValueError("不是有效的星愿快照")
        if len(names) != len(set(names)):
            raise ValueError("快照含重复路径")
        for info in zf.infolist():
            name = info.filename
            if (info.is_dir() or name == "STARWISH_SNAPSHOT.txt" or name.casefold().split("/", 1)[0] in _LOCAL_ONLY
                    or name.casefold() in _SKILL_LOCKS):
                continue
            n = name
            _member_target(root, n)
            folded = n.casefold()
            if folded in normalized:
                raise ValueError("快照含冲突路径")
            normalized.add(folded)
            files[n] = zf.read(info)
    if any("/".join(name.split("/")[:i]) in normalized for name in normalized
           for i in range(1, name.count("/") + 1)):
        raise ValueError("快照含冲突路径")
    if "core.json" in files:
        try:
            core = json.loads(files["core.json"].decode("utf-8"))
            sections = core.get("sections", {})
            int(core.get("rev") or 0)
            for key in ("identity", "owner", "preferences"):
                if not isinstance((sections.get(key) or {}).get("content", ""), str):
                    raise ValueError("invalid section")
        except (ValueError, TypeError, AttributeError, UnicodeError) as exc:
            raise ValueError("快照核心记忆格式无效") from exc
    if "soul.db" in files:
        with tempfile.TemporaryDirectory() as temp:
            candidate = Path(temp) / "soul.db"
            candidate.write_bytes(files["soul.db"])
            check = sqlite3.connect(str(candidate))
            try:
                if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("快照数据库校验失败")
                exists = check.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_decision_intent'").fetchone()
                if exists and check.execute("SELECT 1 FROM core_decision_intent LIMIT 1").fetchone():
                    raise ValueError("快照包含未完成的核心决策")
            finally:
                check.close()
    if "soul.db" in files and config.DB_PATH.exists():
        _checkpoint_for_restore()
    safety = _save_local_snapshot()
    journal = root / _JOURNAL
    durable_mkdir(journal)
    entries = []
    try:
        for n, content in files.items():
            target = root / n
            existed = target.exists()
            if existed:
                _sync_write(journal / "old" / n, target.read_bytes())
            _sync_write(journal / "new" / n, content)
            entries.append({"name": n, "existed": existed})
        _sync_write(journal / "manifest.tmp", json.dumps(entries).encode("utf-8"))
        durable_replace(journal / "manifest.tmp", journal / "manifest.json")
        for entry in entries:
            n = entry["name"]
            target = root / n
            if n == "soul.db":
                _relocate_wal(target, journal)
            _prepare_target(journal, journal / "new" / n, target)
        if "soul.db" in files:
            init_db(force=True)
            _checkpoint_for_restore()
        _sync_write(journal / "committed.tmp", b"ok")
        durable_replace(journal / "committed.tmp", journal / "committed")
    except BaseException:
        recover_restore()
        raise
    recover_restore()
    log_event("restore", files=len(names), safety_snapshot=safety["name"])
    return {"ok": True, "files": len(names), "safety_snapshot": safety["name"]}


def restore_local(name: str, passphrase: str = "") -> dict:
    p = (config.SNAPSHOT_DIR / name).resolve()
    if config.SNAPSHOT_DIR.resolve() not in p.parents or not p.exists():
        raise FileNotFoundError("快照不存在")
    return restore_bytes(p.read_bytes(), passphrase)


# ---------------- WebDAV ----------------

class WebDAV:
    def __init__(self, url: str, user: str = "", password: str = "", remote_dir: str = "starwish"):
        if not url:
            raise ValueError("未配置 WebDAV 地址")
        self.base = url.rstrip("/") + "/"
        self.dir = remote_dir.strip("/")
        self.auth = (user, password) if user else None

    def _u(self, name: str = "") -> str:
        path = "/".join(quote(p) for p in [self.dir, name] if p)
        return self.base + path + ("" if name else "/")

    def _req(self, method, url, **kw):
        timeout = kw.pop("timeout", 60)

        def send():
            return requests.request(method, url, auth=self.auth, timeout=timeout, **kw)

        return read_with_retry(send) if method in {"GET", "HEAD", "PROPFIND"} else send()

    def ensure_dir(self) -> None:
        parts = [p for p in self.dir.split("/") if p]
        cur = self.base
        for p in parts:
            cur = cur + quote(p) + "/"
            r = self._req("PROPFIND", cur, headers={"Depth": "0"})
            if r.status_code == 404:
                r2 = self._req("MKCOL", cur)
                if r2.status_code not in (200, 201, 405):
                    raise RuntimeError(f"MKCOL 失败: HTTP {r2.status_code}")
            elif r.status_code >= 400 and r.status_code not in (405,):
                raise RuntimeError(f"PROPFIND 失败: HTTP {r.status_code}")

    def put(self, name: str, data: bytes) -> None:
        r = self._req("PUT", self._u(name), data=data, timeout=300)
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(f"上传失败: HTTP {r.status_code}")

    def get(self, name: str) -> bytes:
        r = self._req("GET", self._u(name), timeout=300)
        if r.status_code != 200:
            raise RuntimeError(f"下载失败: HTTP {r.status_code}")
        return r.content

    def delete(self, name: str) -> None:
        self._req("DELETE", self._u(name))

    def list(self) -> list[dict]:
        body = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:getcontentlength/>'
                '<d:getlastmodified/></d:prop></d:propfind>')
        r = self._req("PROPFIND", self._u(), headers={"Depth": "1", "Content-Type": "application/xml"}, data=body)
        if r.status_code == 404:
            return []
        if r.status_code >= 400:
            raise RuntimeError(f"列目录失败: HTTP {r.status_code}")
        ns = {"d": "DAV:"}
        out = []
        root = ET.fromstring(r.content)
        for resp in root.findall("d:response", ns):
            href = unquote(resp.findtext("d:href", default="", namespaces=ns))
            name = href.rstrip("/").split("/")[-1]
            if not name.startswith("starwish-"):
                continue
            size = resp.findtext(".//d:getcontentlength", default="0", namespaces=ns)
            out.append({"name": name, "size": int(size or 0)})
        return sorted(out, key=lambda d: d["name"], reverse=True)


def _dav(cfg) -> WebDAV:
    w = cfg["webdav"]
    return WebDAV(w["url"], w.get("user", ""), w.get("password", ""), w.get("remote_dir", "starwish"))


def webdav_backup() -> dict:
    cfg = config.load_config()
    dav = _dav(cfg)
    pw = cfg["webdav"].get("passphrase", "")
    data = build_zip_bytes()
    warning = ""
    if pw:
        data = encrypt_bytes(data, pw)
    else:
        warning = "未设置备份口令：本次以明文 zip 上传，建议在设置里填写备份口令。"
    name = _snap_name(bool(pw))
    dav.ensure_dir()
    dav.put(name, data)
    keep = int(cfg["webdav"].get("keep_versions", 10))
    removed = []
    for old in dav.list()[keep:]:
        dav.delete(old["name"])
        removed.append(old["name"])
    config.update_state(last_backup=time.time())
    log_event("backup_webdav", name=name, size=len(data), encrypted=bool(pw), removed=removed)
    return {"ok": True, "name": name, "size": len(data), "encrypted": bool(pw), "warning": warning, "removed": removed}


def webdav_list() -> list[dict]:
    return _dav(config.load_config()).list()


def webdav_restore(name: str, passphrase: str | None = None) -> dict:
    cfg = config.load_config()
    data = _dav(cfg).get(name)
    return restore_bytes(data, passphrase if passphrase is not None else cfg["webdav"].get("passphrase", ""))
