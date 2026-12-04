# Local MCP, Workflows & Webhooks Setup (Zero-Cost Stock Mode)

This guide shows how to connect **any MCP client** (Antigravity, Claude Desktop, Claude Code, OpenCode, Cursor, Windsurf, Cline, DeepSeek, etc.) to MoneyPrinterTurbo's local stdio MCP server so your AI client writes scripts and visually curates real stock footage at **$0 LLM API cost**, while MoneyPrinterTurbo generates voiceover with free/local TTS (**Edge TTS**, **Kokoro**, or **Chatterbox**) and renders 1080p videos locally with FFmpeg / GPU acceleration.

---

## 1. Quick Setup via the WebUI (Easiest)

1. Start the WebUI (`webui.bat` on Windows, `sh webui.sh` on macOS/Linux, or `streamlit run ./webui/Main.py`).
2. Click **Settings → LLM Settings**.
3. Select **`MCP Connection (Claude / OpenCode / Antigravity / Cursor / Any)`** under **LLM Provider**.
4. Choose your **Target MCP Client** in the **MCP Client Setup** panel and click **Auto-Connect** (merges cleanly into your client's config file without touching existing servers).
5. Click **Test Model Connection** to verify the live stdio JSON-RPC handshake (`initialize` + `tools/list`).

---

## 2. Manual Client Configurations

Replace `<PYTHON_PATH>` with your virtual environment Python executable (e.g., `C:/path/to/.venv/Scripts/python.exe` or `/path/to/.venv/bin/python`) and `<REPO_PATH>` with your repository root.

### Antigravity / Claude Desktop / Cursor / Windsurf / Cline / Generic

Add this to your client's MCP config file (`~/.gemini/config/mcp_config.json`, `%APPDATA%\Claude\claude_desktop_config.json`, `~/.cursor/mcp.json`, or `~/.codeium/windsurf/mcp_config.json`):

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

### OpenCode (`~/.config/opencode/opencode.json`)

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

### Claude Code (CLI)

```bash
claude mcp add --transport stdio moneyprinterturbo \
  -e PYTHONPATH="<REPO_PATH>" -e MPT_HOME="<REPO_PATH>" \
  -- "<PYTHON_PATH>" -m app.mcp_server
```

---

## 3. Exposed MCP Tools (14)

Once connected, your AI client can invoke:

- `mpt_search_stock_media` — queries configured stock video & photo platforms (`coverr_video`, `pixabay_video`, `pixabay_photo`, `openverse_photo`, `unsplash_photo`, `pexels_video`, `pexels_photo`, `wikimedia_video`) in parallel, filters out AI-generated tags, ranks relevance/resolution, and generates numbered visual contact sheets (`contact_sheet_*.jpg`).
- `mpt_render_curated_video` — renders a `$0` video using only visually verified `selected_ids` from `mpt_search_stock_media` in exact scene order (photos get smooth Ken Burns zoom; supports `mascot_enabled`, `mascot_name`, `mascot_mode`, `mascot_position`, `mascot_scale`).
- `mpt_stitch_chapters` — losslessly concatenates rendered chapter MP4s (`-c:v copy`) into a long-form 1080p video with optional continuous looping BGM (full narration volume + smooth fade-out), resolution checks, and YouTube chapter timestamps.
- `mpt_render_stock_video` — renders directly from caller-authored `video_subject`, `video_script`, and `video_terms` under `cost_policy="free_only"` (supports mascot toggle & `dry_run`).
- `mpt_run_workflow`, `mpt_list_workflows`, `mpt_get_workflow` — manage and trigger reusable local workflow templates.
- `mpt_get_run_status`, `mpt_list_runs`, `mpt_approve_run`, `mpt_resume_run`, `mpt_cancel_run` — monitor and control workflow executions.
- `mpt_list_resources` — list available free Edge/local voices, BGM files, and local footage.
- `mpt_webhooks` — inspect/test outbound & inbound webhooks and delivery logs.

---

## 4. Webhooks (Localhost `127.0.0.1:8080`)

Start the local API server with `python main.py`:

- **Outbound webhooks**: `POST /api/v1/webhooks/out` (supports `json` for n8n/scripts, `discord`, and `telegram` formats; emits `workflow.*` and `task.*` events asynchronously with bounded retries and optional HMAC-SHA256 signing).
- **Inbound webhooks**: `POST /api/v1/webhooks/in` to register a hook, then trigger via `POST /api/v1/webhooks/in/{hook_id}` with optional `X-Webhook-Secret` (constant-time verified) and `X-Idempotency-Key`.

---

## 5. Drop-Folder Batch Automation (Optional)

Set `enable_inbox_watcher = true` under `[app]` in `config.toml` (or call `POST /api/v1/workflows/inbox/scan` / `python cli.py workflow inbox-scan`), then drop `.json` or `.txt` files into:

```text
storage/inbox/inbox_stock_batch/
```

Finished files move to `processed/`; errors move to `failed/` with an `.error.txt` sidecar.
