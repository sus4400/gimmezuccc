"""Local-first declarative workflow engine with cost/stock guardrails,
stage checkpointing, approval gates, resume, and optional inbox watcher.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from loguru import logger

from app.config import config
from app.models import const
from app.models.schema import VideoConcatMode, VideoParams
from app.models.workflow_schema import (
    CostPolicy,
    WebhookTarget,
    WorkflowResumeRequest,
    WorkflowRun,
    WorkflowRunRequest,
    WorkflowStep,
    WorkflowStepState,
    WorkflowTemplate,
    validate_slug,
)
from app.services import (
    cost_guard,
    state as sm,
    stock_curator,
    task as tm,
    webhook as webhook_service,
)
from app.utils import utils

_STORE_LOCK = threading.RLock()
_CANCEL_LOCK = threading.Lock()
_CANCEL_EVENTS: dict[str, threading.Event] = {}

_EXECUTOR_LOCK = threading.Lock()
_EXECUTOR: ThreadPoolExecutor | None = None

_WATCHER_LOCK = threading.Lock()
_WATCHER_STOP = threading.Event()
_WATCHER_THREAD: threading.Thread | None = None

_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")
_FILENAME_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _get_executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            max_workers = max(1, min(4, int(config.app.get("workflow_max_workers", 2))))
            _EXECUTOR = ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="mpt-workflow",
            )
        return _EXECUTOR


def shutdown_workflow_engine(wait: bool = False) -> None:
    stop_inbox_watcher()
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        pool = _EXECUTOR
        _EXECUTOR = None
    if pool is not None:
        pool.shutdown(wait=wait, cancel_futures=False)


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------


def _workflows_root() -> Path:
    root = Path(utils.storage_dir("workflows", create=True))
    (root / "templates").mkdir(parents=True, exist_ok=True)
    (root / "runs").mkdir(parents=True, exist_ok=True)
    return root


def _templates_dir() -> Path:
    return _workflows_root() / "templates"


def _runs_dir() -> Path:
    return _workflows_root() / "runs"


def _inbox_dir() -> Path:
    path = Path(utils.storage_dir("inbox", create=True))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _exports_dir() -> Path:
    path = Path(utils.storage_dir("exports", create=True))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json_atomic(target: Path, payload: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fp:
            temp_path = Path(fp.name)
            json.dump(payload, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp_path, target)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Starter stock-only, zero-cost templates
# ---------------------------------------------------------------------------


def _default_pipeline_steps(*, enable_export: bool = False) -> list[WorkflowStep]:
    return [
        WorkflowStep(id="script", type="script"),
        WorkflowStep(id="terms", type="terms"),
        WorkflowStep(id="audio", type="audio"),
        WorkflowStep(id="subtitle", type="subtitle"),
        WorkflowStep(id="materials", type="materials"),
        WorkflowStep(id="render", type="render"),
        WorkflowStep(id="export", type="export_files", enabled=enable_export),
        WorkflowStep(id="notify", type="webhook", enabled=False),
    ]


def _starter_templates() -> list[WorkflowTemplate]:
    now = time.time()
    return [
        WorkflowTemplate(
            id="antigravity_pexels_shorts",
            name="Antigravity + Pexels Stock Shorts (9:16, Free)",
            description=(
                "Zero-cost vertical short using Antigravity-supplied script & search "
                "terms, Edge TTS, and real Pexels stock videos (no AI visuals)."
            ),
            cost_policy="free_only",
            max_runs_per_day=50,
            max_items_per_run=3,
            defaults={
                "video_source": "pexels",
                "video_aspect": "9:16",
                "video_concat_mode": "random",
                "video_clip_duration": 5,
                "voice_name": "en-US-AriaNeural-Female",
                "bgm_type": "random",
                "bgm_volume": 0.2,
                "subtitle_enabled": True,
                "video_count": 1,
            },
            steps=_default_pipeline_steps(enable_export=False),
            created_at=now,
            updated_at=now,
        ),
        WorkflowTemplate(
            id="antigravity_pixabay_landscape",
            name="Antigravity + Pixabay Stock Video (16:9, Free)",
            description=(
                "Zero-cost 16:9 video using Antigravity-supplied script & search "
                "terms, Edge TTS, and real Pixabay stock footage (no AI visuals)."
            ),
            cost_policy="free_only",
            max_runs_per_day=50,
            max_items_per_run=3,
            defaults={
                "video_source": "pixabay",
                "video_aspect": "16:9",
                "video_concat_mode": "random",
                "video_clip_duration": 5,
                "voice_name": "en-US-AriaNeural-Female",
                "bgm_type": "random",
                "bgm_volume": 0.2,
                "subtitle_enabled": True,
                "video_count": 1,
            },
            steps=_default_pipeline_steps(enable_export=False),
            created_at=now,
            updated_at=now,
        ),
        WorkflowTemplate(
            id="antigravity_curated_multistock",
            name="Antigravity Curated Multi-Stock (Videos + Photos, Free)",
            description=(
                "Searches all configured real stock video & photo platforms "
                "(Pixabay, Pexels, Coverr) in parallel, lets Antigravity visually "
                "inspect contact sheets, and renders only approved clips in order."
            ),
            cost_policy="free_only",
            max_runs_per_day=50,
            max_items_per_run=3,
            defaults={
                "video_source": "multi_stock",
                "video_aspect": "9:16",
                "video_concat_mode": "sequential",
                "video_clip_duration": 5,
                "voice_name": "en-US-AndrewNeural-Male",
                "bgm_type": "random",
                "bgm_volume": 0.15,
                "subtitle_enabled": False,
                "video_count": 1,
            },
            steps=_default_pipeline_steps(enable_export=False),
            created_at=now,
            updated_at=now,
        ),
        WorkflowTemplate(
            id="inbox_stock_batch",
            name="Inbox Folder Stock Batch (Pexels, Auto-Export)",
            description=(
                "Drop .json or .txt scripts into storage/inbox/inbox_stock_batch/ "
                "to render stock videos with Pexels + Edge TTS and export to storage/exports/."
            ),
            cost_policy="free_only",
            max_runs_per_day=100,
            max_items_per_run=5,
            defaults={
                "video_source": "pexels",
                "video_aspect": "9:16",
                "video_concat_mode": "random",
                "video_clip_duration": 5,
                "voice_name": "en-US-AriaNeural-Female",
                "bgm_type": "random",
                "bgm_volume": 0.2,
                "subtitle_enabled": True,
                "video_count": 1,
            },
            steps=_default_pipeline_steps(enable_export=True),
            created_at=now,
            updated_at=now,
        ),
    ]


def ensure_starter_templates() -> None:
    """Seed built-in zero-cost stock templates once without overwriting edits."""
    with _STORE_LOCK:
        tpl_dir = _templates_dir()
        for template in _starter_templates():
            target = tpl_dir / f"{template.id}.json"
            if not target.exists():
                _write_json_atomic(target, template.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# Template CRUD
# ---------------------------------------------------------------------------


def list_templates() -> list[WorkflowTemplate]:
    ensure_starter_templates()
    templates: list[WorkflowTemplate] = []
    with _STORE_LOCK:
        for file_path in sorted(_templates_dir().glob("*.json")):
            try:
                data = json.loads(file_path.read_text(encoding="utf-8"))
                templates.append(WorkflowTemplate(**data))
            except Exception as exc:
                logger.warning(f"skip invalid workflow template {file_path.name}: {exc}")
    return templates


def get_template(workflow_id: str) -> WorkflowTemplate | None:
    ensure_starter_templates()
    try:
        safe_id = validate_slug(workflow_id, "workflow_id")
    except ValueError:
        return None
    target = _templates_dir() / f"{safe_id}.json"
    with _STORE_LOCK:
        if not target.is_file():
            return None
        try:
            return WorkflowTemplate(**json.loads(target.read_text(encoding="utf-8")))
        except Exception as exc:
            logger.warning(f"failed to load workflow template {safe_id}: {exc}")
            return None


def save_template(template: WorkflowTemplate) -> WorkflowTemplate:
    ensure_starter_templates()
    now = time.time()
    existing = get_template(template.id)
    updated = template.model_copy(
        update={
            "created_at": existing.created_at if existing and existing.created_at else (template.created_at or now),
            "updated_at": now,
        }
    )
    if not updated.steps:
        updated = updated.model_copy(update={"steps": _default_pipeline_steps()})
    with _STORE_LOCK:
        _write_json_atomic(
            _templates_dir() / f"{updated.id}.json",
            updated.model_dump(mode="json"),
        )
    return updated


def delete_template(workflow_id: str) -> bool:
    try:
        safe_id = validate_slug(workflow_id, "workflow_id")
    except ValueError:
        return False
    target = _templates_dir() / f"{safe_id}.json"
    with _STORE_LOCK:
        if not target.is_file():
            return False
        target.unlink()
        return True


# ---------------------------------------------------------------------------
# Run persistence & queries
# ---------------------------------------------------------------------------


def _run_path(run_id: str) -> Path:
    safe_id = validate_slug(run_id, "run_id")
    return _runs_dir() / f"{safe_id}.json"


def _save_run(run: WorkflowRun) -> WorkflowRun:
    run.updated_at = time.time()
    with _STORE_LOCK:
        _write_json_atomic(_run_path(run.run_id), run.model_dump(mode="json"))
    return run


def get_run(run_id: str) -> WorkflowRun | None:
    try:
        path = _run_path(run_id)
    except ValueError:
        return None
    with _STORE_LOCK:
        if not path.is_file():
            return None
        try:
            return WorkflowRun(**json.loads(path.read_text(encoding="utf-8")))
        except Exception as exc:
            logger.warning(f"failed to read workflow run {run_id}: {exc}")
            return None


def list_runs(
    *,
    workflow_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[WorkflowRun]:
    runs: list[WorkflowRun] = []
    with _STORE_LOCK:
        for file_path in _runs_dir().glob("*.json"):
            try:
                run = WorkflowRun(**json.loads(file_path.read_text(encoding="utf-8")))
            except Exception:
                continue
            if workflow_id and run.workflow_id != workflow_id:
                continue
            if status and run.status != status:
                continue
            runs.append(run)
    runs.sort(key=lambda item: item.created_at, reverse=True)
    return runs[: max(1, limit)]


def _find_by_idempotency_key(
    workflow_id: str, idempotency_key: str
) -> WorkflowRun | None:
    for run in list_runs(workflow_id=workflow_id, limit=500):
        if run.idempotency_key == idempotency_key and run.status not in (
            "failed",
            "cancelled",
        ):
            return run
    return None


def _count_runs_today(workflow_id: str) -> int:
    today = datetime.now(timezone.utc).date()
    count = 0
    for run in list_runs(workflow_id=workflow_id, limit=1000):
        run_date = datetime.fromtimestamp(run.created_at, tz=timezone.utc).date()
        if run_date == today:
            count += 1
    return count


# ---------------------------------------------------------------------------
# Template interpolation & parameter building
# ---------------------------------------------------------------------------


def _resolve_template_value(value: Any, context: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        def _replace(match: re.Match[str]) -> str:
            path = match.group(1)
            resolved = webhook_service.extract_json_path(context, path)
            return "" if resolved is None else str(resolved)

        return _TEMPLATE_VAR_RE.sub(_replace, value)
    if isinstance(value, list):
        return [_resolve_template_value(item, context) for item in value]
    if isinstance(value, dict):
        return {k: _resolve_template_value(v, context) for k, v in value.items()}
    return value


def _build_video_params(merged_inputs: Mapping[str, Any]) -> VideoParams:
    valid_fields = set(VideoParams.model_fields.keys())
    filtered = {
        key: value
        for key, value in merged_inputs.items()
        if key in valid_fields and value is not None
    }
    if not str(filtered.get("video_subject") or "").strip():
        script_preview = str(filtered.get("video_script") or "").strip()
        filtered["video_subject"] = (
            script_preview[:80] if script_preview else "Untitled Stock Video"
        )
    return VideoParams(**filtered)


def _is_cancelled(run_id: str) -> bool:
    with _CANCEL_LOCK:
        event = _CANCEL_EVENTS.get(run_id)
        return event is not None and event.is_set()


def _register_cancel_event(run_id: str) -> threading.Event:
    with _CANCEL_LOCK:
        event = threading.Event()
        _CANCEL_EVENTS[run_id] = event
        return event


def _clear_cancel_event(run_id: str) -> None:
    with _CANCEL_LOCK:
        _CANCEL_EVENTS.pop(run_id, None)


# ---------------------------------------------------------------------------
# Step execution
# ---------------------------------------------------------------------------


def _export_run_artifacts(
    run: WorkflowRun, step: WorkflowStep, params: VideoParams
) -> dict[str, Any]:
    raw_dir = str(
        step.params.get("export_dir")
        or run.inputs.get("export_dir")
        or (_exports_dir() / run.workflow_id / run.run_id)
    ).strip()
    dest_dir = Path(raw_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    exported: list[str] = []
    slug = _FILENAME_SAFE_RE.sub(
        "_", (params.video_subject or run.run_id).strip()
    ).strip("_")[:48] or run.run_id

    for idx, video_path in enumerate(run.artifacts.get("videos") or [], start=1):
        src = Path(str(video_path))
        if src.is_file():
            dst = dest_dir / f"{slug}-{idx}{src.suffix or '.mp4'}"
            shutil.copy2(src, dst)
            exported.append(str(dst))

    subtitle_path = run.artifacts.get("subtitle_path")
    if subtitle_path and Path(str(subtitle_path)).is_file():
        src = Path(str(subtitle_path))
        dst = dest_dir / f"{slug}{src.suffix or '.srt'}"
        shutil.copy2(src, dst)
        exported.append(str(dst))

    metadata = {
        "run_id": run.run_id,
        "workflow_id": run.workflow_id,
        "task_id": run.task_id,
        "video_subject": params.video_subject,
        "video_source": params.video_source,
        "script": run.artifacts.get("script"),
        "terms": run.artifacts.get("terms"),
        "exported_files": exported,
        "exported_at": datetime.now(timezone.utc).isoformat(),
    }
    meta_path = dest_dir / f"{slug}.metadata.json"
    _write_json_atomic(meta_path, metadata)
    exported.append(str(meta_path))
    return {"export_dir": str(dest_dir), "exported_files": exported}


def _execute_webhook_step(run: WorkflowRun, step: WorkflowStep) -> dict[str, Any]:
    context = {
        "run_id": run.run_id,
        "workflow_id": run.workflow_id,
        "task_id": run.task_id,
        "status": run.status,
        "input": run.inputs,
        "artifacts": run.artifacts,
    }
    url = str(
        _resolve_template_value(
            step.params.get("url") or run.inputs.get("webhook_url") or "",
            context,
        )
    ).strip()
    if not url:
        return {"skipped": True, "reason": "no webhook url configured"}

    target = WebhookTarget(
        id=f"step-{step.id}",
        name=f"Workflow step {step.id}",
        url=url,
        format=step.params.get("format", "json"),
        secret=str(step.params.get("secret") or ""),
        telegram_chat_id=str(step.params.get("telegram_chat_id") or ""),
        max_retries=int(step.params.get("max_retries", 2)),
    )
    payload = _resolve_template_value(
        step.params.get("payload")
        or {
            "run_id": run.run_id,
            "workflow_id": run.workflow_id,
            "task_id": run.task_id,
            "status": "completed",
            "videos": run.artifacts.get("videos") or [],
            "exported_files": run.artifacts.get("exported_files") or [],
        },
        context,
    )
    record = webhook_service.deliver_to_target(
        target,
        str(step.params.get("event") or "workflow.step_webhook"),
        payload,
    )
    return {
        "delivery_id": record.delivery_id,
        "status": record.status,
        "status_code": record.status_code,
        "error": record.error,
    }


def _execute_run(
    run_id: str,
    template: WorkflowTemplate,
    *,
    start_index: int = 0,
    approved_paid: bool = False,
) -> WorkflowRun:
    run = get_run(run_id)
    if run is None:
        raise KeyError(f"workflow run not found: {run_id}")

    _register_cancel_event(run_id)
    try:
        merged_inputs = {**template.defaults, **run.inputs}
        params = _build_video_params(merged_inputs)

        run.status = "running"
        run.waiting_step = None
        run.error = None
        _save_run(run)
        sm.state.update_task(
            run.task_id,
            state=const.TASK_STATE_PROCESSING,
            progress=5,
            video_subject=params.video_subject,
        )
        webhook_service.emit_event(
            "workflow.started",
            {
                "run_id": run.run_id,
                "workflow_id": run.workflow_id,
                "task_id": run.task_id,
                "trigger": run.trigger,
                "cost_policy": run.cost_policy,
            },
        )

        # In-memory object passed between audio -> subtitle when executed in same pass
        sub_maker = None

        step_map = {step.id: step for step in template.steps}
        for idx in range(start_index, len(run.steps)):
            step_state = run.steps[idx]
            step_def = step_map.get(step_state.step_id)
            if step_def is None or not step_def.enabled:
                step_state.status = "skipped"
                _save_run(run)
                continue

            if _is_cancelled(run_id):
                step_state.status = "cancelled"
                run.status = "cancelled"
                run.finished_at = time.time()
                _save_run(run)
                sm.state.update_task(
                    run.task_id,
                    state=const.TASK_STATE_FAILED,
                    failed_stage=step_state.step_id,
                    error="workflow cancelled",
                )
                return run

            # Check if confirm_paid requires pause before this step
            if (
                run.cost_policy == "confirm_paid"
                and not approved_paid
                and step_def.type in {"script", "terms", "audio", "materials", "render"}
            ):
                step_eval = cost_guard.evaluate_cost(
                    merged_inputs,
                    cost_policy="confirm_paid",
                    active_step_types={step_def.type},
                )
                if step_eval.requires_approval:
                    step_state.status = "waiting_approval"
                    run.status = "waiting_approval"
                    run.current_step = step_def.id
                    run.waiting_step = step_def.id
                    _save_run(run)
                    webhook_service.emit_event(
                        "workflow.waiting_approval",
                        {
                            "run_id": run.run_id,
                            "workflow_id": run.workflow_id,
                            "task_id": run.task_id,
                            "waiting_step": step_def.id,
                            "reason": "paid or AI provider requires approval",
                            "cost_report": step_eval.to_dict(),
                        },
                    )
                    return run

            if step_def.type == "approval_gate":
                step_state.status = "waiting_approval"
                run.status = "waiting_approval"
                run.current_step = step_def.id
                run.waiting_step = step_def.id
                _save_run(run)
                webhook_service.emit_event(
                    "workflow.waiting_approval",
                    {
                        "run_id": run.run_id,
                        "workflow_id": run.workflow_id,
                        "task_id": run.task_id,
                        "waiting_step": step_def.id,
                        "reason": step_def.params.get("message")
                        or "awaiting user approval",
                    },
                )
                return run

            run.current_step = step_def.id
            step_state.status = "running"
            step_state.started_at = time.time()
            step_state.error = None
            _save_run(run)

            try:
                output = _run_single_step(
                    run=run,
                    step=step_def,
                    params=params,
                    sub_maker_holder={"sub_maker": sub_maker},
                )
                sub_maker = output.pop("_sub_maker", sub_maker)
                step_state.output = output
                step_state.status = "completed"
                step_state.finished_at = time.time()
                _save_run(run)
                webhook_service.emit_event(
                    "workflow.step_completed",
                    {
                        "run_id": run.run_id,
                        "workflow_id": run.workflow_id,
                        "task_id": run.task_id,
                        "step_id": step_def.id,
                        "step_type": step_def.type,
                    },
                )
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
                logger.exception(
                    f"workflow step failed: run_id={run.run_id}, step={step_def.id}, error={exc}"
                )
                step_state.status = "failed"
                step_state.error = error_msg
                step_state.finished_at = time.time()
                run.status = "failed"
                run.error = error_msg
                run.finished_at = time.time()
                _save_run(run)
                sm.state.update_task(
                    run.task_id,
                    state=const.TASK_STATE_FAILED,
                    failed_stage=step_def.id,
                    error=error_msg,
                )
                webhook_service.emit_event(
                    "workflow.failed",
                    {
                        "run_id": run.run_id,
                        "workflow_id": run.workflow_id,
                        "task_id": run.task_id,
                        "failed_step": step_def.id,
                        "status": "failed",
                        "error": error_msg,
                    },
                )
                return run

        run.status = "completed"
        run.current_step = None
        run.waiting_step = None
        run.finished_at = time.time()
        _save_run(run)
        sm.state.update_task(
            run.task_id,
            state=const.TASK_STATE_COMPLETE,
            progress=100,
            videos=run.artifacts.get("videos") or [],
            combined_videos=run.artifacts.get("combined_videos") or [],
            script=run.artifacts.get("script") or "",
            terms=run.artifacts.get("terms") or [],
            audio_file=run.artifacts.get("audio_file") or "",
            subtitle_path=run.artifacts.get("subtitle_path") or "",
            materials=run.artifacts.get("materials") or [],
        )
        webhook_service.emit_event(
            "workflow.completed",
            {
                "run_id": run.run_id,
                "workflow_id": run.workflow_id,
                "task_id": run.task_id,
                "status": "completed",
                "videos": run.artifacts.get("videos") or [],
                "subtitle_path": run.artifacts.get("subtitle_path") or "",
                "exported_files": run.artifacts.get("exported_files") or [],
            },
        )
        return run
    finally:
        _clear_cancel_event(run_id)


def _run_single_step(
    *,
    run: WorkflowRun,
    step: WorkflowStep,
    params: VideoParams,
    sub_maker_holder: dict[str, Any],
) -> dict[str, Any]:
    task_id = run.task_id

    if step.type == "script":
        script = tm.generate_script(task_id, params)
        if not script or (
            not (params.video_script or "").strip() and script.startswith("Error: ")
        ):
            raise RuntimeError(script or "failed to generate video script")
        run.artifacts["script"] = script
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=10)
        return {"script_length": len(script)}

    if step.type == "terms":
        script = str(run.artifacts.get("script") or params.video_script or "").strip()
        if params.video_source == "local":
            terms: list[str] = []
        else:
            terms = tm.generate_terms(task_id, params, script)
            if not terms:
                raise RuntimeError("failed to generate video search terms")
        run.artifacts["terms"] = terms
        tm.save_script_data(task_id, script, terms, params)
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=20)
        return {"terms": terms}

    if step.type == "audio":
        script = str(run.artifacts.get("script") or params.video_script or "").strip()
        audio_file, audio_duration, sub_maker = tm.generate_audio(
            task_id, params, script
        )
        if not audio_file:
            task_state = sm.state.get_task(task_id) or {}
            detail = task_state.get("error") or "failed to generate narration audio"
            raise RuntimeError(str(detail))
        run.artifacts["audio_file"] = audio_file
        run.artifacts["audio_duration"] = audio_duration
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=30)
        return {
            "audio_file": audio_file,
            "audio_duration": audio_duration,
            "_sub_maker": sub_maker,
        }

    if step.type == "subtitle":
        script = str(run.artifacts.get("script") or params.video_script or "").strip()
        audio_file = str(run.artifacts.get("audio_file") or "")
        if not audio_file:
            raise RuntimeError("subtitle step requires audio_file from audio stage")
        subtitle_path = tm.generate_subtitle(
            task_id, params, script, sub_maker_holder.get("sub_maker"), audio_file
        )
        run.artifacts["subtitle_path"] = subtitle_path or ""
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=40)
        return {"subtitle_path": subtitle_path or ""}

    if step.type == "materials":
        curated_session_id = str(run.inputs.get("curated_session_id") or "").strip()
        if curated_session_id:
            selected_ids = run.inputs.get("selected_candidate_ids")
            materials = stock_curator.materialize_curated_selection(
                session_id=curated_session_id,
                selected_ids=selected_ids,
                clip_duration=params.video_clip_duration,
                image_motion=params.image_motion,
            )
        elif params.video_source == "multi_stock":
            terms = run.artifacts.get("terms") or params.video_terms or []
            if isinstance(terms, str):
                terms = [t.strip() for t in terms.split(",") if t.strip()]
            session = stock_curator.search_stock_media(
                search_terms=terms,
                video_subject=params.video_subject,
                sources=run.inputs.get("stock_sources"),
                media_types=run.inputs.get("stock_media_types"),
                video_aspect=params.video_aspect,
                minimum_duration=params.video_clip_duration,
                max_candidates=max(10, int(run.inputs.get("max_candidates", 12))),
                build_sheets=False,
            )
            run.artifacts["curation_session_id"] = session["session_id"]
            audio_duration = float(run.artifacts.get("audio_duration") or 30.0)
            needed_clips = max(
                4, int(audio_duration / max(1, params.video_clip_duration)) + 2
            )
            materials = stock_curator.materialize_curated_selection(
                session_id=session["session_id"],
                selected_ids=None,
                clip_duration=params.video_clip_duration,
                image_motion=params.image_motion,
                max_items=needed_clips,
            )
        else:
            terms = run.artifacts.get("terms") or params.video_terms or []
            audio_duration = float(run.artifacts.get("audio_duration") or 0.0)
            materials = tm.get_video_materials(task_id, params, terms, audio_duration)
        if not materials:
            raise RuntimeError(
                f"failed to prepare video materials from source={params.video_source}"
            )
        run.artifacts["materials"] = list(materials)
        sm.state.update_task(task_id, state=const.TASK_STATE_PROCESSING, progress=50)
        return {"material_count": len(materials), "materials": list(materials)}

    if step.type == "render":
        materials = list(run.artifacts.get("materials") or [])
        audio_file = str(run.artifacts.get("audio_file") or "")
        subtitle_path = str(run.artifacts.get("subtitle_path") or "")
        audio_duration = float(run.artifacts.get("audio_duration") or 0.0)
        if not materials or not audio_file:
            raise RuntimeError("render step requires materials and audio_file checkpoints")
        if type(params.video_concat_mode) is str:
            params.video_concat_mode = VideoConcatMode(params.video_concat_mode)
        final_videos, combined_videos, warnings = tm.generate_final_videos(
            task_id,
            params,
            materials,
            audio_file,
            subtitle_path,
            audio_duration,
        )
        if not final_videos:
            raise RuntimeError("failed to render final video")
        run.artifacts["videos"] = list(final_videos)
        run.artifacts["combined_videos"] = list(combined_videos)
        if warnings:
            run.artifacts["warnings"] = warnings
        return {
            "videos": list(final_videos),
            "combined_videos": list(combined_videos),
        }

    if step.type == "export_files":
        exported = _export_run_artifacts(run, step, params)
        run.artifacts["exported_files"] = exported["exported_files"]
        run.artifacts["export_dir"] = exported["export_dir"]
        return exported

    if step.type == "webhook":
        return _execute_webhook_step(run, step)

    raise ValueError(f"unsupported workflow step type: {step.type}")


# ---------------------------------------------------------------------------
# Public lifecycle API (used by REST, MCP, CLI, WebUI, Inbox Watcher)
# ---------------------------------------------------------------------------


def start_workflow_run(
    workflow_id: str,
    request: WorkflowRunRequest,
    *,
    background: bool = True,
) -> dict[str, Any]:
    template = get_template(workflow_id)
    if template is None:
        raise KeyError(f"workflow template not found: {workflow_id}")

    effective_policy: CostPolicy = request.cost_policy or template.cost_policy
    merged_inputs = {**template.defaults, **request.inputs}

    # Bound batch count to template safety ceiling
    video_count = int(merged_inputs.get("video_count", 1) or 1)
    if video_count > template.max_items_per_run:
        raise ValueError(
            f"video_count ({video_count}) exceeds workflow max_items_per_run "
            f"({template.max_items_per_run})"
        )

    # Validate VideoParams shape early
    _build_video_params(merged_inputs)

    active_types = {step.type for step in template.steps if step.enabled}
    cost_eval = cost_guard.evaluate_cost(
        merged_inputs,
        cost_policy=effective_policy,
        active_step_types=active_types,
    )

    if request.dry_run:
        return {
            "dry_run": True,
            "workflow_id": template.id,
            "cost_policy": effective_policy,
            "allowed": cost_eval.allowed,
            "requires_approval": cost_eval.requires_approval,
            "cost_report": cost_eval.to_dict(),
            "steps": [
                {"id": step.id, "type": step.type, "enabled": step.enabled}
                for step in template.steps
            ],
            "resolved_inputs": merged_inputs,
        }

    # Enforce cost_policy=free_only before spending anything
    if not cost_eval.allowed:
        raise cost_guard.CostPolicyViolation(
            f"blocked by cost_policy={effective_policy}: "
            + "; ".join(cost_eval.violations),
            report=cost_eval.to_dict(),
        )

    # Deduplicate by idempotency key
    if request.idempotency_key:
        existing = _find_by_idempotency_key(template.id, request.idempotency_key)
        if existing is not None:
            return {
                "run_id": existing.run_id,
                "workflow_id": existing.workflow_id,
                "task_id": existing.task_id,
                "status": existing.status,
                "artifacts": dict(existing.artifacts),
                "videos": list(existing.artifacts.get("videos") or []),
                "error": existing.error,
                "deduplicated": True,
            }

    # Enforce daily run cap
    today_count = _count_runs_today(template.id)
    if today_count >= template.max_runs_per_day:
        raise ValueError(
            f"daily run limit reached for workflow '{template.id}' "
            f"({today_count}/{template.max_runs_per_day})"
        )

    start_index = 0
    if request.start_from_step:
        ids = [step.id for step in template.steps]
        if request.start_from_step not in ids:
            raise ValueError(f"unknown start_from_step: {request.start_from_step}")
        start_index = ids.index(request.start_from_step)

    now = time.time()
    run_id = f"run-{uuid4().hex[:12]}"
    task_id = utils.get_uuid()
    step_states = [
        WorkflowStepState(
            step_id=step.id,
            type=step.type,
            status="skipped" if idx < start_index else "pending",
        )
        for idx, step in enumerate(template.steps)
    ]
    run = WorkflowRun(
        run_id=run_id,
        workflow_id=template.id,
        task_id=task_id,
        trigger=request.trigger,
        cost_policy=effective_policy,
        status="queued",
        idempotency_key=request.idempotency_key,
        inputs=dict(request.inputs),
        steps=step_states,
        cost_report=cost_eval.to_dict(),
        created_at=now,
        updated_at=now,
    )
    _save_run(run)

    if background:
        _get_executor().submit(_execute_run, run_id, template, start_index=start_index)
    else:
        run = _execute_run(run_id, template, start_index=start_index)

    return {
        "run_id": run.run_id,
        "workflow_id": run.workflow_id,
        "task_id": run.task_id,
        "status": run.status,
        "artifacts": dict(run.artifacts),
        "videos": list(run.artifacts.get("videos") or []),
        "error": run.error,
        "cost_policy": run.cost_policy,
        "cost_report": run.cost_report,
        "deduplicated": False,
    }


def approve_workflow_run(run_id: str, *, background: bool = True) -> WorkflowRun:
    run = get_run(run_id)
    if run is None:
        raise KeyError(f"workflow run not found: {run_id}")
    if run.status != "waiting_approval" or not run.waiting_step:
        raise ValueError(f"workflow run '{run_id}' is not waiting for approval")

    template = get_template(run.workflow_id)
    if template is None:
        raise KeyError(f"workflow template not found: {run.workflow_id}")

    ids = [step.step_id for step in run.steps]
    waiting_idx = ids.index(run.waiting_step)
    waiting_step_state = run.steps[waiting_idx]

    if waiting_step_state.type == "approval_gate":
        waiting_step_state.status = "completed"
        waiting_step_state.finished_at = time.time()
        next_index = waiting_idx + 1
    else:
        # confirm_paid paused right before a paid step; resume at that step
        waiting_step_state.status = "pending"
        next_index = waiting_idx

    run.status = "queued"
    run.waiting_step = None
    _save_run(run)

    if background:
        _get_executor().submit(
            _execute_run, run_id, template, start_index=next_index, approved_paid=True
        )
        return run
    return _execute_run(run_id, template, start_index=next_index, approved_paid=True)


def resume_workflow_run(
    run_id: str,
    resume_req: WorkflowResumeRequest,
    *,
    background: bool = True,
) -> WorkflowRun:
    run = get_run(run_id)
    if run is None:
        raise KeyError(f"workflow run not found: {run_id}")
    if run.status == "running":
        raise ValueError(f"workflow run '{run_id}' is currently running")

    template = get_template(run.workflow_id)
    if template is None:
        raise KeyError(f"workflow template not found: {run.workflow_id}")

    if resume_req.input_overrides:
        run.inputs.update(resume_req.input_overrides)

    # Determine step index to resume from
    ids = [step.step_id for step in run.steps]
    if resume_req.from_step:
        if resume_req.from_step not in ids:
            raise ValueError(f"unknown step id: {resume_req.from_step}")
        start_index = ids.index(resume_req.from_step)
    else:
        # Resume from first non-completed step (failed/pending/waiting/cancelled)
        start_index = next(
            (i for i, s in enumerate(run.steps) if s.status != "completed"),
            len(run.steps) - 1,
        )

    # Re-check cost policy after any input overrides
    merged_inputs = {**template.defaults, **run.inputs}
    remaining_types = {run.steps[i].type for i in range(start_index, len(run.steps))}
    cost_guard.enforce_cost_policy(
        merged_inputs,
        cost_policy=run.cost_policy,
        active_step_types=remaining_types,
    )

    for idx in range(start_index, len(run.steps)):
        run.steps[idx].status = "pending"
        run.steps[idx].error = None
        run.steps[idx].started_at = None
        run.steps[idx].finished_at = None

    run.status = "queued"
    run.error = None
    run.finished_at = None
    _save_run(run)

    if background:
        _get_executor().submit(_execute_run, run_id, template, start_index=start_index)
        return run
    return _execute_run(run_id, template, start_index=start_index)


def cancel_workflow_run(run_id: str) -> WorkflowRun:
    run = get_run(run_id)
    if run is None:
        raise KeyError(f"workflow run not found: {run_id}")
    if run.status in ("completed", "failed", "cancelled"):
        return run

    with _CANCEL_LOCK:
        event = _CANCEL_EVENTS.get(run_id)
        if event is not None:
            event.set()

    if run.status in ("queued", "waiting_approval"):
        run.status = "cancelled"
        run.finished_at = time.time()
        _save_run(run)
    return run


# ---------------------------------------------------------------------------
# Local Inbox Folder Watcher (drop .json or .txt scripts -> auto-render)
# ---------------------------------------------------------------------------


def process_inbox_once() -> list[dict[str, Any]]:
    """Scan `storage/inbox/<workflow_id>/` once and trigger workflows for new files."""
    ensure_starter_templates()
    results: list[dict[str, Any]] = []
    root = _inbox_dir()

    for workflow_dir in sorted(root.iterdir()):
        if not workflow_dir.is_dir() or workflow_dir.name.startswith("."):
            continue
        workflow_id = workflow_dir.name
        if get_template(workflow_id) is None:
            continue

        processed_dir = workflow_dir / "processed"
        failed_dir = workflow_dir / "failed"

        for entry in sorted(workflow_dir.iterdir()):
            if not entry.is_file() or entry.name.startswith("."):
                continue
            suffix = entry.suffix.lower()
            if suffix not in {".json", ".txt"}:
                continue

            try:
                raw_text = entry.read_text(encoding="utf-8")
                if suffix == ".json":
                    data = json.loads(raw_text)
                    if not isinstance(data, dict):
                        raise ValueError("inbox JSON file must be an object")
                    inputs = data
                else:
                    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
                    if not lines:
                        raise ValueError("inbox text file is empty")
                    subject = lines[0]
                    script = "\n".join(lines[1:]) if len(lines) > 1 else subject
                    inputs = {
                        "video_subject": subject,
                        "video_script": script,
                    }

                idem_key = f"inbox:{workflow_id}:{entry.name}:{entry.stat().st_mtime_ns}"
                result = start_workflow_run(
                    workflow_id,
                    WorkflowRunRequest(
                        inputs=inputs,
                        idempotency_key=idem_key,
                        trigger=f"inbox:{entry.name}",
                    ),
                    background=True,
                )
                processed_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(entry), str(processed_dir / entry.name))
                results.append({"file": entry.name, "workflow_id": workflow_id, **result})
            except Exception as exc:
                logger.warning(f"inbox file failed ({entry}): {exc}")
                failed_dir.mkdir(parents=True, exist_ok=True)
                target_failed = failed_dir / entry.name
                shutil.move(str(entry), str(target_failed))
                (failed_dir / f"{entry.name}.error.txt").write_text(
                    f"{type(exc).__name__}: {exc}\n", encoding="utf-8"
                )
                results.append(
                    {
                        "file": entry.name,
                        "workflow_id": workflow_id,
                        "status": "failed",
                        "error": str(exc),
                    }
                )
    return results


def start_inbox_watcher(poll_interval_seconds: float = 5.0) -> None:
    global _WATCHER_THREAD
    with _WATCHER_LOCK:
        if _WATCHER_THREAD is not None and _WATCHER_THREAD.is_alive():
            return
        _WATCHER_STOP.clear()

        def _loop():
            logger.info(f"local inbox watcher started: {_inbox_dir()}")
            while not _WATCHER_STOP.is_set():
                try:
                    process_inbox_once()
                except Exception as exc:
                    logger.warning(f"inbox watcher poll error: {exc}")
                _WATCHER_STOP.wait(max(1.0, poll_interval_seconds))

        _WATCHER_THREAD = threading.Thread(
            target=_loop,
            name="mpt-inbox-watcher",
            daemon=True,
        )
        _WATCHER_THREAD.start()


def stop_inbox_watcher() -> None:
    global _WATCHER_THREAD
    with _WATCHER_LOCK:
        thread = _WATCHER_THREAD
        _WATCHER_STOP.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=3.0)
    with _WATCHER_LOCK:
        if _WATCHER_THREAD is thread:
            _WATCHER_THREAD = None
