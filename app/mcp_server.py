"""Local zero-dependency MCP (Model Context Protocol) stdio server for Antigravity.

Lets Antigravity act as the $0 script/terms/orchestration brain and drive
MoneyPrinterTurbo directly over stdio JSON-RPC 2.0 using real stock footage
(`pexels` / `pixabay` / `coverr` / `local`) and free/local TTS (`edge` /
`kokoro` / `chatterbox`), with `cost_policy="free_only"` enforced by default.

Run:
    python -m app.mcp_server
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping

from loguru import logger

# Keep stdout exclusively for JSON-RPC frames; all logs go to stderr.
logger.remove()
logger.add(sys.stderr, level=os.getenv("MPT_MCP_LOG_LEVEL", "WARNING"))

from app import __version__  # noqa: E402
from app.models.workflow_schema import (  # noqa: E402
    WorkflowResumeRequest,
    WorkflowRunRequest,
)
from app.services import (  # noqa: E402
    bgm as bgm_service,
    cost_guard,
    material_upload as material_upload_service,
    voice as voice_service,
    webhook as webhook_service,
    workflow as workflow_service,
)
from app.utils import utils  # noqa: E402
from app.utils.logging_utils import configure_terminal_logger  # noqa: E402

# Re-bind terminal logger to stderr AFTER app.config/__init__.py runs so
# background workflow threads never write log lines onto the MCP stdout pipe.
configure_terminal_logger(
    sys.stderr,
    level=os.getenv("MPT_MCP_LOG_LEVEL", "WARNING"),
    colorize=False,
)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "mpt_render_stock_video",
        "description": (
            "Render a short/landscape video locally using Antigravity-authored "
            "script and search terms with real stock footage (pexels, pixabay, "
            "coverr, or local) and free TTS (Edge/Kokoro/Chatterbox). "
            "Skips paid LLM APIs and blocks AI video/image sources by default."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_subject": {
                    "type": "string",
                    "description": "Topic or title of the video.",
                },
                "video_script": {
                    "type": "string",
                    "description": "Full narration script written by Antigravity (skips LLM API).",
                },
                "video_terms": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "English stock-footage search keywords (skips LLM API).",
                },
                "video_source": {
                    "type": "string",
                    "enum": ["pexels", "pixabay", "coverr", "local"],
                    "default": "pexels",
                    "description": "Stock footage source (defaults to pexels).",
                },
                "video_aspect": {
                    "type": "string",
                    "enum": ["9:16", "16:9", "1:1"],
                    "default": "9:16",
                },
                "voice_name": {
                    "type": "string",
                    "default": "en-US-AriaNeural-Female",
                    "description": "Free/local voice id (e.g. en-US-AriaNeural-Female, zh-CN-XiaoxiaoNeural-Female, no-voice).",
                },
                "bgm_type": {
                    "type": "string",
                    "enum": ["random", "none", "custom"],
                    "default": "random",
                },
                "bgm_volume": {"type": "number", "default": 0.2},
                "subtitle_enabled": {"type": "boolean", "default": True},
                "video_clip_duration": {"type": "integer", "default": 5, "minimum": 1, "maximum": 15},
                "export_dir": {
                    "type": "string",
                    "description": "Optional local directory to copy final MP4/SRT/metadata.",
                },
                "idempotency_key": {"type": "string"},
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "Validate and return cost/stock report without rendering.",
                },
                "wait": {
                    "type": "boolean",
                    "default": False,
                    "description": "Wait synchronously for completion instead of returning immediately.",
                },
            },
            "required": ["video_subject", "video_script", "video_terms"],
        },
    },
    {
        "name": "mpt_run_workflow",
        "description": "Run or dry-run a saved MoneyPrinterTurbo workflow template.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_id": {"type": "string"},
                "inputs": {"type": "object", "default": {}},
                "cost_policy": {
                    "type": "string",
                    "enum": ["free_only", "confirm_paid", "allow_all"],
                },
                "dry_run": {"type": "boolean", "default": False},
                "idempotency_key": {"type": "string"},
                "start_from_step": {"type": "string"},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["workflow_id"],
        },
    },
    {
        "name": "mpt_list_workflows",
        "description": "List all saved local workflow templates.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mpt_get_workflow",
        "description": "Get full definition of a workflow template by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"workflow_id": {"type": "string"}},
            "required": ["workflow_id"],
        },
    },
    {
        "name": "mpt_get_run_status",
        "description": "Check progress, step states, artifacts, and output MP4 paths of a workflow run.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    },
    {
        "name": "mpt_list_runs",
        "description": "List recent workflow runs, optionally filtered by workflow_id or status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workflow_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["queued", "running", "waiting_approval", "completed", "failed", "cancelled"],
                },
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "mpt_approve_run",
        "description": "Approve a workflow run paused at an approval_gate or confirm_paid step.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "mpt_resume_run",
        "description": "Resume a failed or completed workflow run from a checkpoint step without re-running earlier steps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "from_step": {"type": "string"},
                "input_overrides": {"type": "object", "default": {}},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "mpt_cancel_run",
        "description": "Cancel a queued, waiting, or running workflow.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    },
    {
        "name": "mpt_list_resources",
        "description": "List available free Edge voices, local BGM files, and local video/image materials.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "voice_filter": {
                    "type": "string",
                    "description": "Optional case-insensitive substring filter for voices (e.g. 'en-US', 'zh-CN').",
                },
                "voice_limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 200},
            },
        },
    },
    {
        "name": "mpt_webhooks",
        "description": "Inspect or test configured local inbound/outbound webhooks and recent deliveries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list_out", "list_in", "test", "deliveries"],
                },
                "target_id": {
                    "type": "string",
                    "description": "Required when action='test'.",
                },
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
            "required": ["action"],
        },
    },
]


def call_tool(name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Execute a registered MCP tool and return a JSON-serializable result dict."""
    args = dict(arguments or {})

    if name == "mpt_render_stock_video":
        video_source = str(args.get("video_source") or "pexels").strip().lower()
        video_aspect = str(args.get("video_aspect") or "9:16").strip()
        template_id = (
            "antigravity_pixabay_landscape"
            if video_source == "pixabay" and video_aspect == "16:9"
            else "antigravity_pexels_shorts"
        )
        inputs = {
            key: args[key]
            for key in (
                "video_subject",
                "video_script",
                "video_terms",
                "video_source",
                "video_aspect",
                "voice_name",
                "bgm_type",
                "bgm_volume",
                "subtitle_enabled",
                "video_clip_duration",
                "export_dir",
            )
            if key in args and args[key] is not None
        }
        inputs.setdefault("video_source", video_source)
        inputs.setdefault("video_aspect", video_aspect)
        req = WorkflowRunRequest(
            inputs=inputs,
            dry_run=bool(args.get("dry_run", False)),
            cost_policy="free_only",
            idempotency_key=args.get("idempotency_key"),
            trigger="mcp:antigravity",
        )
        return workflow_service.start_workflow_run(
            template_id, req, background=not bool(args.get("wait", False))
        )

    if name == "mpt_run_workflow":
        workflow_id = str(args["workflow_id"])
        req = WorkflowRunRequest(
            inputs=dict(args.get("inputs") or {}),
            dry_run=bool(args.get("dry_run", False)),
            cost_policy=args.get("cost_policy"),
            idempotency_key=args.get("idempotency_key"),
            start_from_step=args.get("start_from_step"),
            trigger="mcp:antigravity",
        )
        return workflow_service.start_workflow_run(
            workflow_id, req, background=not bool(args.get("wait", False))
        )

    if name == "mpt_list_workflows":
        return {
            "workflows": [
                {
                    "id": t.id,
                    "name": t.name,
                    "description": t.description,
                    "cost_policy": t.cost_policy,
                    "default_video_source": t.defaults.get("video_source", "pexels"),
                    "default_video_aspect": t.defaults.get("video_aspect", "9:16"),
                }
                for t in workflow_service.list_templates()
            ]
        }

    if name == "mpt_get_workflow":
        template = workflow_service.get_template(str(args["workflow_id"]))
        if template is None:
            raise KeyError(f"workflow template not found: {args['workflow_id']}")
        return template.model_dump(mode="json")

    if name == "mpt_get_run_status":
        run = workflow_service.get_run(str(args["run_id"]))
        if run is None:
            raise KeyError(f"workflow run not found: {args['run_id']}")
        return run.model_dump(mode="json")

    if name == "mpt_list_runs":
        runs = workflow_service.list_runs(
            workflow_id=args.get("workflow_id"),
            status=args.get("status"),
            limit=int(args.get("limit", 20)),
        )
        return {
            "runs": [
                {
                    "run_id": r.run_id,
                    "workflow_id": r.workflow_id,
                    "status": r.status,
                    "current_step": r.current_step,
                    "waiting_step": r.waiting_step,
                    "videos": r.artifacts.get("videos") or [],
                    "error": r.error,
                    "created_at": r.created_at,
                }
                for r in runs
            ]
        }

    if name == "mpt_approve_run":
        run = workflow_service.approve_workflow_run(
            str(args["run_id"]), background=not bool(args.get("wait", False))
        )
        return run.model_dump(mode="json")

    if name == "mpt_resume_run":
        req = WorkflowResumeRequest(
            from_step=args.get("from_step"),
            input_overrides=dict(args.get("input_overrides") or {}),
        )
        run = workflow_service.resume_workflow_run(
            str(args["run_id"]), req, background=not bool(args.get("wait", False))
        )
        return run.model_dump(mode="json")

    if name == "mpt_cancel_run":
        run = workflow_service.cancel_workflow_run(str(args["run_id"]))
        return run.model_dump(mode="json")

    if name == "mpt_list_resources":
        voice_filter = str(args.get("voice_filter") or "").strip().lower()
        voice_limit = max(1, min(200, int(args.get("voice_limit", 30))))
        voices = voice_service.get_all_azure_voices()
        if voice_filter:
            voices = [v for v in voices if voice_filter in v.lower()]
        bgm_files = [os.path.basename(f) for f in bgm_service.list_bgm_files()]
        local_dir = Path(utils.storage_dir("local_videos", create=True))
        allowed_ext = material_upload_service.SUPPORTED_MATERIAL_EXTENSIONS
        local_materials = sorted(
            entry.name
            for entry in local_dir.iterdir()
            if entry.is_file()
            and not entry.name.startswith(".")
            and entry.suffix.lower() in allowed_ext
        )
        return {
            "free_stock_sources": sorted(cost_guard.FREE_STOCK_VIDEO_SOURCES),
            "voices": voices[:voice_limit],
            "total_matching_voices": len(voices),
            "bgm_files": bgm_files,
            "local_materials": local_materials,
        }

    if name == "mpt_webhooks":
        action = str(args["action"])
        if action == "list_out":
            targets = [t.model_dump(mode="json") for t in webhook_service.list_outbound_targets()]
            for item in targets:
                if item.get("secret"):
                    item["secret"] = "***"
            return {"targets": targets}
        if action == "list_in":
            hooks = [h.model_dump(mode="json") for h in webhook_service.list_inbound_hooks()]
            for item in hooks:
                if item.get("secret"):
                    item["secret"] = "***"
            return {"hooks": hooks}
        if action == "test":
            target_id = str(args.get("target_id") or "").strip()
            if not target_id:
                raise ValueError("target_id is required when action='test'")
            record = webhook_service.test_outbound_target(target_id)
            return record.model_dump(mode="json")
        if action == "deliveries":
            limit = max(1, min(100, int(args.get("limit", 20))))
            return {
                "deliveries": [
                    r.model_dump(mode="json")
                    for r in webhook_service.list_delivery_records(limit=limit)
                ]
            }
        raise ValueError(f"unsupported webhook action: {action}")

    raise KeyError(f"unknown MCP tool: {name}")


def handle_jsonrpc_message(message: Mapping[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request/notification dict."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

    # Notifications have no id and require no response
    if msg_id is None and isinstance(method, str) and method.startswith("notifications/"):
        return None

    def _ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _err(code: int, text: str, data: Any = None) -> dict[str, Any]:
        error_obj: dict[str, Any] = {"code": code, "message": text}
        if data is not None:
            error_obj["data"] = data
        return {"jsonrpc": "2.0", "id": msg_id, "error": error_obj}

    if method == "initialize":
        requested = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSIONS[0])
        negotiated = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else SUPPORTED_PROTOCOL_VERSIONS[0]
        )
        return _ok(
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "moneyprinterturbo",
                    "version": __version__,
                },
            }
        )

    if method == "ping":
        return _ok({})

    if method == "tools/list":
        return _ok({"tools": MCP_TOOLS})

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        try:
            with contextlib.redirect_stdout(sys.stderr):
                result = call_tool(tool_name, tool_args)
            return _ok(
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": False,
                }
            )
        except cost_guard.CostPolicyViolation as exc:
            return _ok(
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": str(exc), "cost_report": exc.report},
                                ensure_ascii=False,
                                indent=2,
                            ),
                        }
                    ],
                    "isError": True,
                }
            )
        except Exception as exc:
            return _ok(
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"error": f"{type(exc).__name__}: {exc}"},
                                ensure_ascii=False,
                            ),
                        }
                    ],
                    "isError": True,
                }
            )

    return _err(-32601, f"Method not found: {method}")


def main() -> int:
    """Run the stdio JSON-RPC loop until EOF."""
    workflow_service.ensure_starter_templates()
    stdin = sys.stdin
    stdout = sys.stdout
    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("JSON-RPC message must be an object")
        except Exception as exc:
            error_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            stdout.write(json.dumps(error_resp, ensure_ascii=False) + "\n")
            stdout.flush()
            continue

        response = handle_jsonrpc_message(request)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()

    workflow_service.shutdown_workflow_engine(wait=False)
    webhook_service.shutdown_dispatcher(wait=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
