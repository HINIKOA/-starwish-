"""打出 Windows 免安装版：dist/星愿记忆/

  星愿记忆.exe        无命令窗口启动器（图标 = assets/starwish.ico）
  runtime/            内置 Python 3.12（官方 embeddable）+ 全部依赖，已预装，无需联网
  app/ web/ ...       程序本体
  models/embed/small  内置向量模型 bge-small-zh int8
  models/voice/       宇宙之声声纹模型（预先下载）

单文件版：dist/星愿记忆-windows-amd64.exe（--onefile，默认同时生成）
  = tools/launcher/onefile.c 启动器 + 上面整个文件夹的 zip + 64 字节尾部。
  首次运行解压到 %LOCALAPPDATA%\StarWish\runtime\<版本-哈希>\，以后直接启动；
  记忆数据在 exe 旁边的 soul\ 文件夹。

用法（需要 uv；可在 Linux 上用 x86_64-w64-mingw32-gcc / windres 交叉构建）：
  python tools/build_windows.py [--cache build/cache] [--out dist] [--no-voice-models]
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__:
    from . import windows_runtime_build as _runtime
    from . import windows_source as _source
    from .windows_artifact import (MAGIC as MAGIC, assemble, file_sha256, make_trailer as make_trailer,
                                   read_trailer as read_trailer, write_release_manifest)
    from .windows_build_output import BuildOutput
    from .windows_launcher import DEFAULT_CC, DEFAULT_WINDRES, compile_launcher
    from .windows_runtime_inputs import inspect_runtime, plain_path as _plain_runtime_path
else:
    import windows_runtime_build as _runtime
    import windows_source as _source
    from windows_artifact import (MAGIC as MAGIC, assemble, file_sha256, make_trailer as make_trailer,
                                  read_trailer as read_trailer, write_release_manifest)
    from windows_build_output import BuildOutput
    from windows_launcher import DEFAULT_CC, DEFAULT_WINDRES, compile_launcher
    from windows_runtime_inputs import inspect_runtime, plain_path as _plain_runtime_path

ROOT = Path(__file__).resolve().parent.parent
PY_VER = _runtime.PY_VER
fetch = _runtime.fetch
copy_runtime = _runtime.copy_runtime
APP_NAME = "星愿记忆"
VOICE_SHA256 = {
    "campplus_zh_en_advanced.onnx": "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
    "pyannote_segmentation_3_0_int8.onnx": "d582f4b4c6b48205de7e0643c57df0df5615a3c176189be3fc461e9d18827b5d",
}
# The original Sherpa release and the pinned HF export of CAM++ have different bytes.
VOICE_COMPATIBLE_SHA256 = {
    "campplus_zh_en_advanced.onnx": {"aa3cfc16963a10586a9393f5035d6d6b57e98d358b347f80c2a30bf4f00ceba2"},
}


def sh(*a, **kw):
    print("+", " ".join(map(str, a)))
    subprocess.run(list(map(str, a)), check=True, **kw)


def install_locked_runtime(cache: Path, site: Path) -> None:
    _runtime.install_locked_runtime(ROOT, cache, site, sh)


def runtime(cache: Path, out: Path) -> None:
    _runtime.build_runtime(cache, out, install_locked_runtime)


def runtime_inputs(directory: Path) -> tuple[Path, tuple[Path, ...]]:
    return inspect_runtime(directory, PY_VER)


def launcher(out: Path, *, cc=DEFAULT_CC, windres=DEFAULT_WINDRES):
    compile_launcher(ROOT / "tools" / "launcher", out / f"{APP_NAME}.exe", "launcher",
                     cc=cc, windres=windres, run=sh)


ONEFILE_NAME = f"{APP_NAME}-windows-amd64.exe"


def release_source(commit: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
        raise SystemExit("--release-commit requires a full lowercase Git commit hash.")
    try:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=15).strip()
        changes = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"],
                                          cwd=ROOT, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit("Cannot verify the release checkout.") from exc
    if head != commit or changes.strip():
        raise SystemExit("--release-commit requires a clean checkout at the specified commit.")
    return head




def onefile(folder: Path, dest: Path, version: str, *, cc=DEFAULT_CC, windres=DEFAULT_WINDRES) -> Path:
    with tempfile.TemporaryDirectory() as td:
        stub = compile_launcher(ROOT / "tools" / "launcher", Path(td) / "stub.exe", "onefile",
                                cc=cc, windres=windres, run=sh)
        return pack_onefile(folder, dest, version, stub.read_bytes())


def pack_onefile(folder: Path, dest: Path, version: str, stub: bytes) -> Path:
    _source.verify_release_docs(folder)
    tag = assemble(folder, dest, version, stub, skip={f"{APP_NAME}.exe", "MCP接入.bat"})
    print(f"单文件版：{dest}  {dest.stat().st_size / 1e6:.1f} MB  标签 {tag}")
    return dest


def embedding_assets(models_dir: Path | None = None) -> tuple[Path, Path]:
    root = models_dir or Path(os.environ.get("STARWISH_MODELS_DIR") or (ROOT / "models"))
    small = root.resolve() / "embed" / "small"
    files = (small / "model.onnx", small / "tokenizer.json")
    if any(not path.is_file() or not path.stat().st_size for path in files):
        raise SystemExit("缺少内置向量模型：请用 --models-dir 指向含 embed/small/model.onnx 和 tokenizer.json 的模型目录。")
    return files


def copy_app(out: Path, *, models_dir: Path | None = None, model_files: tuple[Path, Path] | None = None):
    files = model_files if model_files is not None else embedding_assets(models_dir)
    _source.copy_app(ROOT, out, files)


def copy_graphflow_tools(out: Path):
    _source.copy_graphflow_tools(ROOT, out)


def voice_assets(directory: Path) -> tuple[Path, ...]:
    files = []
    for name, expected in VOICE_SHA256.items():
        path = directory / name
        allowed = {expected} | VOICE_COMPATIBLE_SHA256.get(name, set())
        if not path.is_file() or not _plain_runtime_path(path) or file_sha256(path) not in allowed:
            raise SystemExit(f"声纹模型缺失或 SHA-256 不匹配：{name}。请提供已校验的 --voice-models-dir。")
        files.append(path)
    return tuple(files)


def voice_models(out: Path, files: tuple[Path, ...] = ()):
    destination = out / "models" / "voice"
    if files:
        destination.mkdir(parents=True, exist_ok=True)
        for path in files:
            shutil.copy2(path, destination / path.name)
        voice_assets(destination)
        return
    sys.path.insert(0, str(ROOT))
    from app import config
    from app.voice import models as vm

    previous = os.environ.get("STARWISH_MODELS_DIR")
    os.environ["STARWISH_MODELS_DIR"] = str(out / "models")
    try:
        cfg = config.load_config()
        print("声纹模型：", vm.install(cfg.get("voice", {}), deps=False, models=True, wait=True))
        voice_assets(destination)
    finally:
        if previous is None:
            os.environ.pop("STARWISH_MODELS_DIR", None)
        else:
            os.environ["STARWISH_MODELS_DIR"] = previous


def _parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default=str(ROOT / "build" / "cache"))
    ap.add_argument("--out", default=str(ROOT / "dist"))
    ap.add_argument("--models-dir", type=Path, help="模型目录，缺省使用 STARWISH_MODELS_DIR 或源码下的 models")
    ap.add_argument("--runtime-dir", type=Path, help="复用可信的本机嵌入式 Python runtime，不下载 wheels")
    voice = ap.add_mutually_exclusive_group()
    voice.add_argument("--no-voice-models", action="store_true")
    voice.add_argument("--voice-models-dir", type=Path, help="使用本机已有的两个声纹 ONNX 模型，不下载")
    ap.add_argument("--no-onefile", action="store_true", help="只生成文件夹版")
    ap.add_argument("--release-commit", help="仅允许在对应的干净 Git 检出中标记发布来源")
    ap.add_argument("--cc", default=DEFAULT_CC, help="Windows x64 MinGW-compatible C compiler")
    ap.add_argument("--windres", default=DEFAULT_WINDRES, help="Windows x64 resource compiler")
    ap.add_argument("--with-graphflow", action="store_true", help="随包内置固定 GraphFlow 引擎（需要 Windows x64 Node.js/npm）")
    ap.add_argument("--graphflow-offline", action="store_true", help="仅从本机 npm 缓存准备随包引擎")
    a = ap.parse_args()
    if a.graphflow_offline and not a.with_graphflow:
        ap.error("--graphflow-offline requires --with-graphflow")
    if a.release_commit is not None and a.no_onefile:
        ap.error("--release-commit requires the single-file artifact")
    return a, ap


def _overlap(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


def _check_soul(ap, folder: Path, cache: Path) -> None:
    value = os.environ.get("STARWISH_SOUL_DIR")
    if not value:
        return
    soul = Path(value).resolve()
    if _overlap(soul, folder) or cache.is_relative_to(soul):
        ap.error("user data must not overlap the build output or contain the build cache")


def _check_inputs(ap, a, folder: Path, cache: Path, files: tuple[Path, ...]):
    for tree in _source.copied_directories(ROOT):
        if folder.is_relative_to(tree):
            ap.error("--out must be outside source trees copied into the package")
        if cache.is_relative_to(tree):
            ap.error("--cache must be outside source trees copied into the package")
    if any(path.resolve().is_relative_to(folder) for path in files):
        ap.error("model inputs must be outside the build output directory")
    if cache.is_relative_to(folder):
        ap.error("--cache must be outside the build output directory")
    _check_soul(ap, folder, cache)
    if a.runtime_dir is None:
        return None
    source = a.runtime_dir.resolve()
    if _overlap(source, folder):
        ap.error("--runtime-dir must not overlap the build output directory")
    return runtime_inputs(source)


def _build_portable(a, cache, out, models, voice_files, runtime_files) -> None:
    out.mkdir(parents=True)
    copy_app(out, model_files=models)
    if a.with_graphflow:
        if __package__:
            from .graphflow_engine import bundle_windows
        else:
            from graphflow_engine import bundle_windows

        print("GraphFlow:", bundle_windows(out.resolve(), offline=a.graphflow_offline))
    if runtime_files is None:
        runtime(cache, out)
    else:
        copy_runtime(out, runtime_files)
    launcher(out, cc=a.cc, windres=a.windres)
    if not a.no_voice_models:
        voice_models(out, voice_files)


def _build_executable(a, out: Path, source_commit: str | None) -> None:
    sys.path.insert(0, str(ROOT))
    from app import __version__

    exe = onefile(out, out.parent / ONEFILE_NAME, __version__, cc=a.cc, windres=a.windres)
    write_release_manifest(exe, __version__, source_commit)


def main():
    a, ap = _parse_args()
    source_commit = release_source(a.release_commit) if a.release_commit is not None else None
    cache, output = Path(a.cache).resolve(), Path(a.out).resolve()
    names = () if a.no_onefile else (ONEFILE_NAME, Path(ONEFILE_NAME).with_suffix(".json").name)
    target = BuildOutput(output, APP_NAME, names)
    target.validate()
    models = embedding_assets(a.models_dir)
    voice_files = voice_assets(a.voice_models_dir) if a.voice_models_dir is not None else ()
    runtime_files = _check_inputs(ap, a, output / APP_NAME, cache, (*models, *voice_files))
    cache.mkdir(parents=True, exist_ok=True)
    with target as stage:
        out = stage / APP_NAME
        _build_portable(a, cache, out, models, voice_files, runtime_files)
        if names:
            _build_executable(a, out, source_commit)
        if source_commit is not None:
            release_source(source_commit)
        target.promote()
    delivered = output / APP_NAME
    size = sum(f.stat().st_size for f in delivered.rglob("*") if f.is_file())
    print(f"完成：{delivered}  共 {size / 1e6:.1f} MB")
    if names:
        print("校验清单：", output / names[1])


if __name__ == "__main__":
    main()
