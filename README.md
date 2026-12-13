# StarWish (星愿记忆)

English · [简体中文](README.zh-CN.md)

StarWish is a local memory library for AI assistants. Keep conversations, project lessons, and preferences in a portable, backed-up **Soul Pack** so you can carry them with you when you switch models or clients.

[Download for Windows](https://github.com/HINIKOA/-starwish-/releases/latest) · [User guide (Chinese)](使用说明书.md) · [Changelog (Chinese)](CHANGELOG.md)

![The StarWish dashboard with its star map, memory totals, and assistant entry point. Shown with demo data.](docs/starwish-overview.webp)

StarWish is an independent Python implementation derived from [星汐 (dsh-xingxi)](https://github.com/Yuuyuko-uu/dsh-xingxi) by **Yuuyuko-uu**. It imports dsh-xingxi archives and adds layered memory recall, approvals for core memory changes, MCP integration, and a local dashboard. See the [attribution and changes](LICENSE-NOTICE.md) and the [upstream license](LICENSE-XINGXI.txt).

The dependencies and permissions below describe the current source. For a packaged release, see its [release notes](CHANGELOG.md).

## Quick start

1. Download `StarWish-windows-amd64.exe` from [Releases](https://github.com/HINIKOA/-starwish-/releases), put it in a writable folder, and double-click it. The first launch extracts the bundled runtime. No separate Python installation is needed.
2. In **Settings → Model Services** (设置 → 模型服务), add and test a provider, then choose default models for chat, organization, or image understanding. You can browse, import, and search by keyword locally without configuring a model.
3. On the home screen, choose **New Star** (新星) to add a memory, or **Import** (导入) to bring in existing material. Find it again with the search box or connect your AI client.

## Connect an AI client

| Option | Setup |
| --- | --- |
| MCP | Add a local stdio server in your client. Use the executable's absolute path as the command and `--mcp` as the argument. For a source checkout, use `python mcp_server.py`. |
| OpenAI-compatible proxy | Set a proxy key in StarWish, then point your client at StarWish's `/v1` endpoint and use the proxy key as the API key. The proxy rejects requests when no proxy key is configured. This key is separate from the owner token. Use the address shown when StarWish starts. |
| Web dashboard | Browse, search, import, and back up memories, or use the built-in StarWish assistant without connecting a separate client. |

Use MCP when your client supports it. The assistant can check the memory index, retrieve summaries within a budget, and read full entries only when needed. Use the proxy if your client does not support MCP. See the [user guide](使用说明书.md) for client setup examples.

The current MCP server registers 43 tools: 13 for memory and skills, and 30 for source-code workflows. Registering the latter does not grant workspace access or approval to edit or run tests. Changes to core memory are proposals by default. Direct MCP edits can take effect only if explicitly enabled, an owner token is configured, and `owner_token` is validated for that call. Locks still take precedence. Never put the owner token in a chat or a public example.

## What you can do

| Feature | What it does |
| --- | --- |
| Star map and search | Browse memories on the star map, see an estimated total token count, and search by keyword or meaning. |
| Core memory | Store identity details, preferred names, and long-term preferences. Background organization proposes changes; only approved changes are written to core memory. Review or undo past changes. |
| Conversation archive and skill library | Summarize conversations according to your client settings and save reusable steps. Review or roll back skill changes. |
| Cosmic Eye (宇宙之眼) | Share a screen, window, or camera view with the assistant. Images are not saved locally by default, and you can choose a separate vision model. |
| Backup and restore | Create local snapshots or configure WebDAV. StarWish backs up your current data before a restore. |

## Data and privacy

- `soul/` holds memories, core settings, archives, skills, and configuration. Close StarWish before backing up or copying this directory to another computer. Do not let multiple computers write to the same synced directory.
- StarWish runs locally. When you use an external model, relevant prompts, retrieved memories, or images for that turn are sent to the selected provider. Check for private memories and API keys before sharing a Soul Pack. If you use WebDAV, set a backup passphrase.
- To import from a local path, first add its directory to the path-import allowlist under **Personal Information** (个人信息). Regular file uploads do not require allowlisting a local directory.
- Do not expose the local dashboard directly to the internet. If the web app and MCP share a Soul Pack, close both before upgrading.

## Run from source

The source version requires **Python 3.11 or later**. The portable Windows release bundles Python 3.12, so you do not need to install Python separately. To run from source on Windows:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements.lock
.\.venv\Scripts\python.exe run.py --no-browser
```

StarWish listens on `127.0.0.1:7860` by default. On macOS and Linux, `./start.sh` creates `.venv` and installs the locked dependencies. The `./mcp.sh` launcher uses the same environment. If your existing `.venv` uses Python 3.10, rename it as a backup before recreating it. Point source-based client configurations at the interpreter with the locked dependencies installed so the client does not resolve unpinned dependencies at startup. See the [project notes (Chinese)](项目说明.md) for build, module, and maintenance details.

## Credits and license

The archive format and star map concept come from [星汐 (dsh-xingxi)](https://github.com/Yuuyuko-uu/dsh-xingxi). StarWish is an independent implementation that can import dsh-xingxi archives. See the [license notice](LICENSE-NOTICE.md) and [upstream license](LICENSE-XINGXI.txt).
