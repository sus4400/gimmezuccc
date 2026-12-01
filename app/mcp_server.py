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
    longform as longform_service,
    mascot as mascot_service,
    material_upload as material_upload_service,
    stock_curator,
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
        "name": "mpt_search_stock_media",
        "description": (
            "Search multiple real stock video & photo platforms (Pixabay, Pexels, "
            "Coverr) in parallel in 1 call, score candidates for resolution/aspect/"
            "relevance, and generate numbered visual contact sheet JPGs. Use read_file "
            "on the returned contact_sheets paths to visually inspect every clip/photo "
            "for relevance and quality, then pass your approved selected_ids to "
            "mpt_render_curated_video."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "search_terms": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "English stock search keywords across your video's scenes.",
                },
                "video_subject": {
                    "type": "string",
                    "default": "",
                    "description": "Topic/subject used to boost relevance scoring.",
                },
                "sources": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "auto",
                            "pixabay",
                            "pexels",
                            "coverr",
                            "unsplash",
                            "openverse",
                            "wikimedia",
                            "pixabay_video",
                            "pixabay_photo",
                            "pexels_video",
                            "pexels_photo",
                            "coverr_video",
                            "unsplash_photo",
                            "openverse_photo",
                            "wikimedia_video",
                        ],
                    },
                    "default": ["auto"],
                    "description": "Platforms to query in parallel. ['auto'] calls every configured stock video & photo source at once.",
                },
                "media_types": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["video", "photo"]},
                    "default": ["video", "photo"],
                    "description": "Include stock videos, stock photos (animated with smooth zoom), or both.",
                },
                "video_aspect": {
                    "type": "string",
                    "enum": ["9:16", "16:9", "1:1"],
                    "default": "9:16",
                },
                "minimum_duration": {
                    "type": "integer",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 30,
                },
                "max_candidates": {
                    "type": "integer",
                    "default": 12,
                    "minimum": 4,
                    "maximum": 24,
                },
            },
            "required": ["search_terms"],
        },
    },
    {
        "name": "mpt_render_curated_video",
        "description": (
            "Render a final $0 stock video using ONLY the visually verified "
            "selected_ids from an mpt_search_stock_media session in exact order. "
            "Approved videos are cached; approved photos are smoothly animated with "
            "Ken Burns zoom. Enforces cost_policy='free_only'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID returned by mpt_search_stock_media.",
                },
                "selected_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Candidate numbers (e.g. [3, 1, 7, 5]) in exact scene playback order.",
                },
                "video_subject": {"type": "string"},
                "video_script": {
                    "type": "string",
                    "description": "Full narration script written by Antigravity (skips LLM API).",
                },
                "video_aspect": {
                    "type": "string",
                    "enum": ["9:16", "16:9", "1:1"],
                    "default": "9:16",
                },
                "voice_name": {
                    "type": "string",
                    "default": "en-US-AndrewNeural-Male",
                },
                "bgm_type": {
                    "type": "string",
                    "enum": ["random", "none", "custom"],
                    "default": "random",
                },
                "bgm_volume": {"type": "number", "default": 0.15},
                "subtitle_enabled": {"type": "boolean", "default": False},
                "video_clip_duration": {
                    "type": "integer",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 15,
                },
                "image_motion": {
                    "type": "string",
                    "enum": ["zoom", "static"],
                    "default": "zoom",
                },
                "mascot_enabled": {
                    "type": "boolean",
                    "default": False,
                    "description": "Toggle mascot overlay ON (true) or OFF (false). False always disables the mascot even if mascot_name is set; true uses mascot_name or defaults to the first installed mascot (e.g. professor_geo).",
                },
                "mascot_name": {
                    "type": "string",
                    "default": "",
                    "description": "Optional mascot pack name from storage/mascots/ (e.g. 'professor_geo').",
                },
                "mascot_mode": {
                    "type": "string",
                    "enum": ["always", "periodic"],
                    "default": "always",
                },
                "mascot_position": {
                    "type": "string",
                    "enum": ["bottom-right", "bottom-left", "bottom-center"],
                    "default": "bottom-right",
                },
                "mascot_scale": {"type": "number", "default": 0.28},
                "mascot_hook_seconds": {"type": "number", "default": 6.0},
                "export_dir": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["session_id", "selected_ids", "video_subject", "video_script"],
        },
    },
    {
        "name": "mpt_stitch_chapters",
        "description": (
            "Losslessly stitch multiple rendered chapter MP4s (e.g. five 2-minute "
            "chapters for a 10-minute 1080p YouTube video) into one final MP4 with "
            "optional continuous background music (video stream is copied without "
            "re-encoding) and auto-generated YouTube chapter timestamps."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "chapters": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "video_path": {"type": "string"},
                        },
                        "required": ["video_path"],
                    },
                    "description": "Ordered list of rendered chapter videos with optional titles for YouTube timestamps.",
                },
                "output_name": {
                    "type": "string",
                    "default": "longform_video",
                },
                "output_dir": {
                    "type": "string",
                    "description": "Optional target directory (defaults to storage/exports/longform/...).",
                },
                "bgm_type": {
                    "type": "string",
                    "enum": ["none", "random", "custom"],
                    "default": "none",
                },
                "bgm_file": {"type": "string", "default": ""},
                "bgm_volume": {"type": "number", "default": 0.12},
            },
            "required": ["chapters"],
        },
    },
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
                    "enum": ["multi_stock", "pexels", "pixabay", "coverr", "local"],
                    "default": "pexels",
                    "description": "Stock footage source ('multi_stock' queries all configured stock platforms at once).",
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
                "mascot_enabled": {
                    "type": "boolean",
                    "default": False,
                    "description": "Toggle mascot overlay ON (true) or OFF (false).",
                },
                "mascot_name": {
                    "type": "string",
                    "default": "",
                    "description": "Optional mascot pack name from storage/mascots/ (e.g. 'professor_geo').",
                },
                "mascot_mode": {
                    "type": "string",
                    "enum": ["always", "periodic"],
                    "default": "always",
                },
                "mascot_position": {
                    "type": "string",
                    "enum": ["bottom-right", "bottom-left", "bottom-center"],
                    "default": "bottom-right",
                },
                "mascot_scale": {"type": "number", "default": 0.28},
                "mascot_hook_seconds": {"type": "number", "default": 6.0},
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

    if name == "mpt_search_stock_media":
        session = stock_curator.search_stock_media(
            search_terms=list(args.get("search_terms") or []),
            video_subject=str(args.get("video_subject") or ""),
            sources=args.get("sources"),
            media_types=args.get("media_types"),
            video_aspect=str(args.get("video_aspect") or "9:16"),
            minimum_duration=int(args.get("minimum_duration", 5)),
            max_candidates=max(4, min(24, int(args.get("max_candidates", 12)))),
            build_sheets=True,
        )
        # Keep response concise while preserving full inspection info
        compact_candidates = [
            {
                "id": c["candidate_id"],
                "source": c["source"],
                "media_type": c["media_type"],
                "search_term": c["search_term"],
                "width": c["width"],
                "height": c["height"],
                "duration": c["duration"],
                "quality_score": c["quality_score"],
                "tags": c["tags"][:8],
                "description": c["description"][:160],
            }
            for c in session["candidates"]
        ]
        return {
            "session_id": session["session_id"],
            "sources_queried": session["sources_queried"],
            "source_counts": session["source_counts"],
            "contact_sheets": session["contact_sheets"],
            "candidate_count": len(compact_candidates),
            "candidates": compact_candidates,
            "next_step": (
                "Inspect contact_sheets via read_file, then call "
                "mpt_render_curated_video with session_id and your chosen selected_ids."
            ),
        }

    if name == "mpt_render_curated_video":
        session_id = str(args["session_id"])
        session = stock_curator.load_curation_session(session_id)
        if session is None:
            raise KeyError(f"curation session not found: {session_id}")
        selected_ids = [int(i) for i in (args.get("selected_ids") or [])]
        if not selected_ids:
            raise ValueError("selected_ids must contain at least one candidate id")
        inputs = {
            "video_subject": str(args["video_subject"]),
            "video_script": str(args["video_script"]),
            "video_terms": session.get("search_terms") or ["stock"],
            "video_source": "multi_stock",
            "video_concat_mode": "sequential",
            "curated_session_id": session_id,
            "selected_candidate_ids": selected_ids,
            "video_aspect": str(
                args.get("video_aspect") or session.get("video_aspect") or "9:16"
            ),
            "voice_name": str(args.get("voice_name") or "en-US-AndrewNeural-Male"),
            "bgm_type": str(args.get("bgm_type") or "random"),
            "bgm_volume": float(args.get("bgm_volume", 0.15)),
            "subtitle_enabled": bool(args.get("subtitle_enabled", False)),
            "video_clip_duration": int(args.get("video_clip_duration", 5)),
            "image_motion": str(args.get("image_motion") or "zoom"),
            "mascot_enabled": (
                bool(args["mascot_enabled"]) if "mascot_enabled" in args and args["mascot_enabled"] is not None else None
            ),
            "mascot_name": str(args.get("mascot_name") or ""),
            "mascot_mode": str(args.get("mascot_mode") or "always"),
            "mascot_position": str(args.get("mascot_position") or "bottom-right"),
            "mascot_scale": float(args.get("mascot_scale", 0.28)),
            "mascot_hook_seconds": float(args.get("mascot_hook_seconds", 6.0)),
        }
        if args.get("export_dir"):
            inputs["export_dir"] = str(args["export_dir"])
        req = WorkflowRunRequest(
            inputs=inputs,
            dry_run=bool(args.get("dry_run", False)),
            cost_policy="free_only",
            trigger="mcp:antigravity_curated",
        )
        return workflow_service.start_workflow_run(
            "antigravity_curated_multistock",
            req,
            background=not bool(args.get("wait", False)),
        )

    if name == "mpt_stitch_chapters":
        return longform_service.stitch_chapters(
            chapters=list(args.get("chapters") or []),
            output_name=str(args.get("output_name") or "longform_video"),
            output_dir=args.get("output_dir"),
            bgm_type=str(args.get("bgm_type") or "none"),
            bgm_file=str(args.get("bgm_file") or ""),
            bgm_volume=float(args.get("bgm_volume", 0.12)),
        )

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
                "mascot_enabled",
                "mascot_name",
                "mascot_mode",
                "mascot_position",
                "mascot_scale",
                "mascot_hook_seconds",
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
            "mascots": mascot_service.list_mascots(),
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
