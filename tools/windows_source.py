"""Stage only the application and public documentation selected for Windows."""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

if __package__:
    from .windows_runtime_inputs import plain_path
else:
    from windows_runtime_inputs import plain_path


APP_INPUTS = ("app", "web", "assets", "desktop.py", "run.py", "mcp_server.py", "requirements.txt",
              "README.md", "README.zh-CN.md", "CHANGELOG.md", "LICENSE", "LICENSE-NOTICE.md", "LICENSE-XINGXI.txt", "项目说明.md", "使用说明书.md")
PUBLIC_DOCS = frozenset({
    "graphflow-roadmap.md", "screenshot-core.png", "screenshot-drawers.png", "screenshot-eye.png",
    "screenshot-map-grown.png", "screenshot-map-start.png", "screenshot-settings-appearance.png",
    "screenshot-settings-data.png", "screenshot-settings-defaults.png", "screenshot-settings-providers.png",
    "screenshot-skills-detail.png", "screenshot-skills-list.png", "screenshot-skills.png", "starwish-overview.webp",
})
_USER_DOCS = ("README.md", "README.zh-CN.md", "项目说明.md", "使用说明书.md", "CHANGELOG.md")
_DEV_HEADINGS = ("测试", "自测", "尚未实测")
_DEV_LINES = re.compile(r"测试|测过|实测|自测|tests?/|_test\.py|\d+/\d+ 通过|模拟上游|模拟源|模拟接口|内存替身|实机|验证|沙箱")
_BYTECODE = shutil.ignore_patterns("__pycache__", "*.pyc")


def copied_directories(root: Path):
    for name in APP_INPUTS:
        path = root / name
        if path.is_dir():
            yield path.resolve()


def _require_plain(path: Path, *, directory: bool = False) -> None:
    if not plain_path(path, directory=directory):
        raise ValueError(f"Windows build input is a link or special file: {path}")


def _check_children(parent, names: list[str]) -> set[str]:
    ignored = _BYTECODE(parent, names)
    for name in set(names) - ignored:
        path = Path(parent) / name
        _require_plain(path, directory=path.is_dir())
    return ignored


def _copy_input(source: Path, destination: Path) -> None:
    directory = source.is_dir()
    _require_plain(source, directory=directory)
    if directory:
        shutil.copytree(source, destination, ignore=_check_children)
    else:
        shutil.copy2(source, destination)


def _public_docs(root: Path, out: Path) -> None:
    docs = root / "docs"
    if not os.path.lexists(docs):
        return
    _require_plain(docs, directory=True)
    destination = out / "docs"
    destination.mkdir(exist_ok=True)
    for name in sorted(PUBLIC_DOCS):
        source = docs / name
        if os.path.lexists(source):
            _copy_file(source, destination / name)


def verify_release_docs(folder: Path) -> None:
    docs = folder / "docs"
    if os.path.lexists(docs) and (not plain_path(docs, directory=True)
                                 or any(path.name not in PUBLIC_DOCS or not plain_path(path)
                                        for path in docs.iterdir())):
        raise SystemExit("发布包包含不在白名单内的文档。")


def _copy_file(source: Path, destination: Path) -> None:
    _require_plain(source)
    shutil.copy2(source, destination)


def copy_graphflow_tools(root: Path, out: Path) -> None:
    source, destination = root / "tools", out / "tools"
    _require_plain(source, directory=True)
    _require_plain(source / "graphflow_runtime", directory=True)
    (destination / "graphflow_runtime").mkdir(parents=True)
    for name in ("graphflow_engine.py", "graphflow_codex.py", "graphflow_codex_probe.py",
                 "graphflow_runtime/package.json", "graphflow_runtime/package-lock.json"):
        _copy_file(source / name, destination / name)


def _user_text(text: str) -> str:
    lines, skip = [], False
    for line in text.splitlines(keepends=True):
        if line.startswith("## "):
            skip = any(heading in line for heading in _DEV_HEADINGS)
        if not skip and not _DEV_LINES.search(line):
            lines.append(line)
    content = re.sub(r"```(?:bash)?\n\s*```\n?", "", "".join(lines))
    return re.sub(r"\n{3,}", "\n\n", content)


def copy_app(root: Path, out: Path, model_files: tuple[Path, Path]) -> None:
    for name in APP_INPUTS:
        source = root / name
        if os.path.lexists(source):
            _copy_input(source, out / name)
    _public_docs(root, out)
    verify_release_docs(out)
    copy_graphflow_tools(root, out)
    for name in _USER_DOCS:
        path = out / name
        if path.exists():
            path.write_text(_user_text(path.read_text("utf-8")), "utf-8")
    small = out / "models" / "embed" / "small"
    small.mkdir(parents=True)
    for source in model_files:
        _copy_file(source, small / source.name)
    (out / "MCP接入.bat").write_bytes(
        "@echo off\r\nchcp 65001 >nul\r\nREM 供 Claude Desktop / Cursor 等以 MCP stdio 方式调用\r\n"
        'cd /d "%~dp0"\r\n"runtime\\python.exe" mcp_server.py\r\n'.encode("utf-8"))
