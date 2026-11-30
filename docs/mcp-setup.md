# Local MCP, Workflows & Webhooks Setup (Zero-Cost Stock Mode)

This setup lets **Antigravity** write video scripts and stock-footage search keywords directly (no external LLM API key needed), while MoneyPrinterTurbo downloads real stock footage from **Pexels** or **Pixabay**, generates voiceover with free/local TTS (**Edge TTS**, **Kokoro**, or **Chatterbox**), and renders videos locally with FFmpeg.

---

## 1. Connect MoneyPrinterTurbo to Antigravity via Local MCP

Add this entry to your Antigravity MCP servers config (`mcp_config.json`):

```json
{
  "mcpServers": {
    "moneyprinterturbo": {
      "command": "C:/Users/Something/AppData/Local/mpt-win-venv/Scripts/python.exe",
      "args": ["-m", "app.mcp_server"],
      "env": {
        "PYTHONPATH": "D:/MoneyPrinterTurbo",
        "MPT_HOME": "D:/MoneyPrinterTurbo",
        "PYTHONUTF8": "1",
        "MPT_MCP_LOG_LEVEL": "WARNING"
      }
    }
  }
}
```

Once connected, Antigravity can call:
- `mpt_search_stock_media` — queries multiple stock video & photo platforms (`pixabay_video`, `pixabay_photo`, `pexels_video`, `pexels_photo`, `coverr_video`, or `"auto"`) in parallel in 1 call, ranks quality/relevance, and generates numbered visual contact sheets (`contact_sheet_*.jpg`) so Antigravity can inspect every clip/photo via `read_file`.
- `mpt_render_curated_video` — renders a \$0 video using ONLY the visually verified `selected_ids` from `mpt_search_stock_media` in exact scene order (videos are cached; photos get smooth Ken Burns zoom).
- `mpt_render_stock_video` — pass `video_subject`, `video_script`, `video_terms`, `video_source` (`"multi_stock"`, `"pexels"`, or `"pixabay"`), `voice_name`, and `dry_run`. Enforces `cost_policy="free_only"` (blocks paid APIs & AI visuals).
- `mpt_run_workflow`, `mpt_list_workflows`, `mpt_get_workflow`
- `mpt_get_run_status`, `mpt_list_runs`, `mpt_approve_run`, `mpt_resume_run`, `mpt_cancel_run`
- `mpt_list_resources` — list available Edge voices, BGM files, and local footage
- `mpt_webhooks` — inspect/test outbound & inbound webhooks and delivery logs

---

## 2. Webhooks (Localhost `127.0.0.1:8080`)

Start the local API server with `python main.py`:

- **Outbound webhooks**: `POST /api/v1/webhooks/out` (supports `json` for n8n/scripts, `discord`, and `telegram` formats; emits `workflow.*` and `task.*` events asynchronously with retries).
- **Inbound webhooks**: `POST /api/v1/webhooks/in` to register a hook, then trigger via `POST /api/v1/webhooks/in/{hook_id}` with optional `X-Webhook-Secret` and `X-Idempotency-Key`.

---

## 3. Drop-Folder Batch Automation (Optional)

Set `enable_inbox_watcher = true` under `[app]` in `config.toml` (or call `POST /api/v1/workflows/inbox/scan` / `mpt cli workflow inbox-scan`), then drop `.json` or `.txt` files into:

```text
storage/inbox/inbox_stock_batch/
```

Finished files move to `processed/`; errors move to `failed/` with an `.error.txt` sidecar.
