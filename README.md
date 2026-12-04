<div align="center">

# MoneyPrinterTurbo — Local-First MCP & Curated Stock Edition (`gimmezuccc`)

### Zero-Cost, Agent-Ready Short & Long-Form 1080p Video Generator

Connect **any MCP client** (Antigravity, Claude Desktop, Claude Code, OpenCode, Cursor, Windsurf, Cline, DeepSeek, etc.) to write scripts, visually curate real non-AI stock footage, overlay an optional audio-reactive mascot, and render 1080p Shorts or 10-minute+ YouTube documentaries locally at **$0 LLM cost**.

[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)](#quick-start)
[![MCP](https://img.shields.io/badge/MCP-14%20Local%20Tools-10B981.svg)](#mcp-setup-connect-any-ai-client)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

*Forked from [harry0703/MoneyPrinterTurbo](https://github.com/harry0703/MoneyPrinterTurbo) · [Detailed MCP & Webhooks Guide](docs/mcp-setup.md)*

</div>

---

## What's New in This Edition

| Feature | What It Does |
|---|---|
| **Universal MCP Connection (`$0` LLM)** | Built-in local stdio MCP server (`python -m app.mcp_server`, 14 tools) plus an explicit **MCP Connection** provider in **Settings → LLM Settings** with one-click setup for Antigravity, Claude Desktop, Claude Code, OpenCode, Cursor, Windsurf, and generic MCP clients. |
| **Multi-Platform Curated Stock Engine** | Searches **Coverr**, **Pixabay** (video + photo), **Openverse CC0** (zero API key), **Unsplash**, **Pexels**, and **Wikimedia CC0** in parallel, filters out AI-generated tags, applies a per-source failure circuit breaker, and builds numbered visual contact sheets so you or your agent pick only clean, relevant footage before rendering. |
| **Long-Form 1080p Chapter Stitcher** | Build 10-minute+ YouTube videos in ~2-minute curated chapters and stitch them losslessly (`-c:v copy`) with continuous looping BGM (full narration volume + smooth fade-out), resolution checks, and ready-to-paste YouTube chapter timestamps. |
| **Audio-Reactive PNGTuber Mascot (On/Off)** | Optional 3-state mascot (`idle`, `explaining`, `hook`) driven by narration loudness, with `always` (Shorts) and `periodic` (documentary) modes, flush bottom anchoring, automatic inward facing, `bottom-center` / `bottom-right` / `bottom-left` placement, and an explicit **Enable Mascot Overlay** On/Off toggle across WebUI, Workflows, MCP, and API. |
| **Workflow Engine & Zero-Cost Guardrails** | Reusable workflow templates with `cost_policy="free_only"` (default, blocks paid APIs and AI media), `confirm_paid` approval gates, idempotency deduplication, resumable steps, and a local drop-folder inbox watcher. |
| **Inbound & Outbound Webhooks** | Trigger workflows from external tools (n8n, scripts) via `POST /api/v1/webhooks/in/{hook_id}` with constant-time secret verification, and emit async lifecycle notifications (`json`, Discord embeds, Telegram) with retries and HMAC-SHA256 signing. |
| **GPU Hardware Acceleration** | Supports AMD `h264_amf` (tuned with `preset=balanced` and YouTube-grade 1080p VBR `-rc vbr_peak -b:v 6M -maxrate 9M`, plus automatic `libx264` fallback on tiny/odd frames), NVIDIA `h264_nvenc`, and macOS `h264_videotoolbox`. |

---

## Quick Start

### 1. Clone & Install Dependencies (Python 3.11+)

```bash
git clone https://github.com/sus4400/gimmezuccc.git
cd gimmezuccc

# Recommended: uv (uses uv.lock for exact reproducible installs)
uv sync --frozen
```

Or with a standard virtual environment:

```bash
python -m venv .venv
# Windows (PowerShell):
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

> **Windows tip:** Ensure `ffmpeg` is available (installed automatically via `imageio-ffmpeg` in the venv, or install system FFmpeg on `PATH`).

### 2. Configure `config.toml`

Copy the example config:

```bash
cp config.example.toml config.toml
```

Open `config.toml` (git-ignored — never committed) and add free stock media keys under `[app]`:

```toml
[app]
# Use MCP Connection so your AI client writes scripts at $0 API cost
llm_provider = "mcp"

# Free real stock media sources (add whichever you have; Openverse CC0 needs no key)
pixabay_api_keys = ["YOUR_PIXABAY_KEY"]
coverr_api_keys = ["YOUR_COVERR_KEY"]
# Optional additional stock pools:
# unsplash_api_keys = ["YOUR_UNSPLASH_ACCESS_KEY"]
# pexels_api_keys = ["YOUR_PEXELS_KEY"]

# Optional GPU hardware encoding (default: "libx264")
# AMD Radeon: "h264_amf" | NVIDIA: "h264_nvenc" | Apple Silicon: "h264_videotoolbox"
video_codec = "libx264"
video_clip_concurrency = 3
```

### 3. Run the WebUI or REST API

**WebUI (Streamlit):**
```bash
# Windows
webui.bat

# macOS / Linux
sh webui.sh

# Or directly with your venv:
streamlit run ./webui/Main.py --server.address=127.0.0.1 --server.port=8501
```
Open **http://127.0.0.1:8501**. (To access from another device on your LAN, set `MPT_WEBUI_HOST=0.0.0.0` before launching.)

**REST API (FastAPI + Swagger UI):**
```bash
python main.py
```
API docs are available at **http://127.0.0.1:8080/docs**.

---

## MCP Setup (Connect Any AI Client)

MoneyPrinterTurbo ships a local **stdio MCP server** (`python -m app.mcp_server`) so any MCP-compatible coding agent or chat app can write scripts, inspect stock contact sheets, and render videos locally at **$0 LLM API cost**.

### Option A: One-Click Setup Inside the WebUI (Recommended)

1. Open the WebUI (`http://127.0.0.1:8501`) and click **Settings → LLM Settings**.
2. Set **LLM Provider** to **`MCP Connection (Claude / OpenCode / Antigravity / Cursor / Any)`**.
3. Under **MCP Client Setup**, pick your client from **Target MCP Client**:
   - **Antigravity (Gemini)** (`~/.gemini/config/mcp_config.json`)
   - **Claude Desktop** (`%APPDATA%\Claude\claude_desktop_config.json` / `~/Library/Application Support/Claude/claude_desktop_config.json`)
   - **Claude Code** (`.mcp.json` + CLI one-liner)
   - **OpenCode** (`~/.config/opencode/opencode.json`)
   - **Cursor** (`~/.cursor/mcp.json`)
   - **Windsurf** (`~/.codeium/windsurf/mcp_config.json`)
   - **DeepSeek / Cline / Roo Code / Any MCP Client** (manual JSON snippet)
4. Click **Auto-Connect** (safely merges the `moneyprinterturbo` entry without touching your other MCP servers) and reload your AI client.
5. Click **Test Model Connection** to run a live JSON-RPC `initialize` + `tools/list` handshake against the local server.

### Option B: Manual Configuration Snippets

Replace `<PYTHON_PATH>` with your virtual environment Python (e.g., `C:/path/to/.venv/Scripts/python.exe` or `/path/to/.venv/bin/python`) and `<REPO_PATH>` with your cloned repo folder (e.g., `D:/gimmezuccc` or `/home/user/gimmezuccc`).

#### Antigravity / Claude Desktop / Cursor / Windsurf / Cline / Generic (`mcpServers` JSON)

```json
{
  "mcpServers": {
    "moneyprinterturbo": {
      "command": "<PYTHON_PATH>",
      "args": ["-m", "app.mcp_server"],
      "env": {
        "PYTHONPATH": "<REPO_PATH>",
        "MPT_HOME": "<REPO_PATH>",
        "PYTHONUTF8": "1",
        "MPT_MCP_LOG_LEVEL": "WARNING"
      }
    }
  }
}
```

#### OpenCode (`~/.config/opencode/opencode.json`)

```json
{
  "mcp": {
    "moneyprinterturbo": {
      "type": "local",
      "command": ["<PYTHON_PATH>", "-m", "app.mcp_server"],
      "environment": {
        "PYTHONPATH": "<REPO_PATH>",
        "MPT_HOME": "<REPO_PATH>"
      },
      "enabled": true
    }
  }
}
```

#### Claude Code (CLI One-Liner)

```bash
claude mcp add --transport stdio moneyprinterturbo \
  -e PYTHONPATH="<REPO_PATH>" -e MPT_HOME="<REPO_PATH>" \
  -- "<PYTHON_PATH>" -m app.mcp_server
```

### Optional Outbound Bridge (Generate Scripts Inside the WebUI)

By default, `MCP Connection` runs in **Inbound MCP Server mode ($0)** where your external AI client drives MoneyPrinterTurbo. If you also want to click **Generate Script** inside the WebUI while `MCP Connection` is selected, fill either optional field in **Settings → LLM Settings**:
- **Optional OpenAI / MCP Bridge URL** (+ optional key/model): point to any local OpenAI-compatible gateway (e.g., OpenCode server, LiteLLM, DeepSeek proxy).
- **Optional Agent CLI Command**: run a local CLI command (e.g., `opencode run` or `claude -p`) with the prompt on stdin.

### Exposed Local MCP Tools (14)

| Tool | Purpose |
|---|---|
| `mpt_search_stock_media` | Search multiple stock video & photo sources in parallel, reject AI-tagged assets, and generate numbered visual contact sheets (`contact_sheet_*.jpg`). |
| `mpt_render_curated_video` | Render a `$0` video using only visually approved `selected_ids` in exact scene order (supports optional mascot overlay & smooth Ken Burns zoom on photos). |
| `mpt_stitch_chapters` | Losslessly concatenate multiple rendered chapter MP4s (`-c:v copy`) with optional continuous BGM + fade-out and auto-generated YouTube chapter timestamps. |
| `mpt_render_stock_video` | Direct `$0` stock video render from caller-authored script & search terms (`cost_policy="free_only"`). |
| `mpt_run_workflow` | Execute any saved workflow template with custom inputs and optional `dry_run`. |
| `mpt_list_workflows` / `mpt_get_workflow` | Inspect available workflow templates and schemas. |
| `mpt_get_run_status` / `mpt_list_runs` | Track run progress, artifacts, and output video paths. |
| `mpt_approve_run` / `mpt_resume_run` / `mpt_cancel_run` | Control approval gates, resume failed/paused steps, or cancel active runs. |
| `mpt_list_resources` | List available free Edge/local TTS voices, BGM tracks, and local footage. |
| `mpt_webhooks` | List, inspect, or test configured inbound/outbound webhooks and delivery logs. |

---

## Multi-Platform Visual Curation & Long-Form 10-Minute Workflow

Avoid generic or off-topic B-roll and AI-generated content flags with the 3-step curated pipeline:

1. **Search & Inspect:** Call `mpt_search_stock_media` with 3–5 descriptive search terms and `video_aspect` (`"9:16"` or `"16:9"`). Open the generated `storage/curation/<session_id>/contact_sheet_1.jpg` to visually inspect numbered thumbnails.
2. **Render Curated Chapters:** Call `mpt_render_curated_video` passing only the approved `selected_ids` (for a 10-minute YouTube video, render five ~2-minute 1080p chapters with `bgm_type="none"`).
3. **Lossless Stitch:** Call `mpt_stitch_chapters` with your ordered chapter MP4 paths, `bgm_type="random"` (or `"custom"`), and `bgm_volume=0.10`. Produces one seamless 1080p MP4 plus `*_youtube_chapters.txt` ready to paste into YouTube's description.

---

## Audio-Reactive Mascot Overlay (On/Off Toggle)

Add a lively PNGTuber-style presenter that reacts to your narration audio:

- **Toggle On/Off anywhere:**
  - **Main WebUI:** **Mascot Overlay** card right below Subtitle Settings (`Enable Mascot Overlay` checkbox, Off by default).
  - **Workflows UI:** **Enable Mascot Overlay** checkbox inside the Workflows dialog.
  - **MCP / API:** Pass `mascot_enabled: true` (or `false` to force off even if a pack name is saved), `mascot_name`, `mascot_mode` (`"always"` for Shorts, `"periodic"` for documentaries), `mascot_position` (`"bottom-center"`, `"bottom-right"`, or `"bottom-left"`), and `mascot_scale` (`0.14`–`0.40`).
- **Custom Mascot Packs:** Place transparent PNG sprites under `storage/mascots/<pack_name>/`:
  - `idle.png` (required) — calm resting pose during pauses
  - `explaining.png` (optional) — active speaking pose
  - `hook.png` (optional) — opening hook pose for the first few seconds
  - Or slice any 3-pose horizontal white-background character sheet automatically using `app.services.mascot.slice_three_pose_sheet(sheet_path, "my_mascot")` (uses border flood-fill transparency so interior whites like collars/teeth stay intact, aligns all 3 poses by torso center, anchors flush to the bottom edge, and auto-mirrors on `bottom-right` so the character faces inward).

---

## Workflows, Webhooks & Automation

- **WebUI:** Click **Workflows** in the top bar to run templates, dry-run cost checks, manage webhooks, and inspect runs.
- **CLI:**
  ```bash
  python cli.py workflow list
  python cli.py workflow run antigravity_pexels_shorts --input video_subject="Personal Finance" --dry-run
  python cli.py workflow inbox-scan
  ```
- **Webhooks (`http://127.0.0.1:8080/api/v1/webhooks/*`):**
  - Register outbound targets (`json`, `discord`, `telegram`) with `POST /api/v1/webhooks/out`.
  - Register inbound triggers with `POST /api/v1/webhooks/in` and trigger via `POST /api/v1/webhooks/in/{hook_id}` (`X-Webhook-Secret`, `X-Idempotency-Key`).
- **Drop-Folder Batch Mode:** Set `enable_inbox_watcher = true` under `[app]` in `config.toml` and drop `.txt` or `.json` scripts into `storage/inbox/inbox_stock_batch/`. Completed files move to `processed/`; failures move to `failed/` with an `.error.txt` sidecar.

See [docs/mcp-setup.md](docs/mcp-setup.md) for full API payloads and examples.

---

## Development & Testing

Run the unit test suites for the new features:

```bash
pytest -q \
  test/services/test_cost_guard.py \
  test/services/test_webhook.py \
  test/services/test_workflow.py \
  test/services/test_stock_curator.py \
  test/services/test_longform.py \
  test/services/test_mascot.py \
  test/services/test_mcp_server.py \
  test/services/test_mcp_connect.py \
  test/services/test_workflow_api_and_cli.py
```

---

## Credits & License

Built on top of the open-source [MoneyPrinterTurbo](https://github.com/harry0703/MoneyPrinterTurbo) project. Released under the [MIT License](LICENSE).
