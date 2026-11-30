"""Local inbound and outbound webhook service with non-blocking retries.

- Outbound webhooks emit lifecycle events (task.*, workflow.*, cross_post.*) on
  a dedicated background ThreadPoolExecutor so slow/offline receivers never
  block or fail video renders.
- Supports JSON (n8n/scripts), Discord embeds, and Telegram Bot payloads, plus
  optional HMAC-SHA256 signatures and bounded exponential retries.
- Inbound webhook configs map external payloads into MoneyPrinterTurbo workflow
  inputs with optional secret verification and idempotency-key deduplication.
"""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

import requests
from loguru import logger

from app.models.workflow_schema import (
    InboundWebhook,
    WebhookDeliveryRecord,
    WebhookTarget,
)
from app.utils import utils

_CONFIG_LOCK = threading.RLock()
_LOG_LOCK = threading.RLock()
_DELIVERY_LOG_MAX_ENTRIES = 500
_DEFAULT_RETRY_DELAYS = (2.0, 10.0, 30.0)
_DEFAULT_TIMEOUT = (5.0, 15.0)

_executor_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=4,
                thread_name_prefix="mpt-webhook",
            )
        return _executor


def shutdown_dispatcher(wait: bool = False) -> None:
    global _executor
    with _executor_lock:
        pool = _executor
        _executor = None
    if pool is not None:
        pool.shutdown(wait=wait, cancel_futures=False)


def _webhooks_dir() -> Path:
    path = Path(utils.storage_dir("webhooks", create=True))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _config_path() -> Path:
    return _webhooks_dir() / "config.json"


def _deliveries_path() -> Path:
    return _webhooks_dir() / "deliveries.jsonl"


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


def _load_store() -> dict[str, Any]:
    with _CONFIG_LOCK:
        path = _config_path()
        if not path.is_file():
            return {"outbound": [], "inbound": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"failed to load webhook config ({path}): {exc}")
            return {"outbound": [], "inbound": []}
        if not isinstance(data, dict):
            return {"outbound": [], "inbound": []}
        return {
            "outbound": list(data.get("outbound") or []),
            "inbound": list(data.get("inbound") or []),
        }


def _save_store(store: Mapping[str, Any]) -> None:
    with _CONFIG_LOCK:
        _write_json_atomic(_config_path(), store)


# ---------------------------------------------------------------------------
# Outbound target CRUD
# ---------------------------------------------------------------------------


def list_outbound_targets() -> list[WebhookTarget]:
    store = _load_store()
    targets: list[WebhookTarget] = []
    for raw in store["outbound"]:
        try:
            targets.append(WebhookTarget(**raw))
        except Exception as exc:
            logger.warning(f"skip invalid outbound webhook record: {exc}")
    return targets


def get_outbound_target(target_id: str) -> WebhookTarget | None:
    for target in list_outbound_targets():
        if target.id == target_id:
            return target
    return None


def upsert_outbound_target(target: WebhookTarget) -> WebhookTarget:
    with _CONFIG_LOCK:
        store = _load_store()
        updated = [item for item in store["outbound"] if item.get("id") != target.id]
        updated.append(target.model_dump(mode="json"))
        store["outbound"] = updated
        _save_store(store)
    return target


def delete_outbound_target(target_id: str) -> bool:
    with _CONFIG_LOCK:
        store = _load_store()
        before = len(store["outbound"])
        store["outbound"] = [
            item for item in store["outbound"] if item.get("id") != target_id
        ]
        if len(store["outbound"]) == before:
            return False
        _save_store(store)
        return True


# ---------------------------------------------------------------------------
# Inbound hook CRUD & payload mapping
# ---------------------------------------------------------------------------


def list_inbound_hooks() -> list[InboundWebhook]:
    store = _load_store()
    hooks: list[InboundWebhook] = []
    for raw in store["inbound"]:
        try:
            hooks.append(InboundWebhook(**raw))
        except Exception as exc:
            logger.warning(f"skip invalid inbound webhook record: {exc}")
    return hooks


def get_inbound_hook(hook_id: str) -> InboundWebhook | None:
    for hook in list_inbound_hooks():
        if hook.id == hook_id:
            return hook
    return None


def upsert_inbound_hook(hook: InboundWebhook) -> InboundWebhook:
    with _CONFIG_LOCK:
        store = _load_store()
        updated = [item for item in store["inbound"] if item.get("id") != hook.id]
        updated.append(hook.model_dump(mode="json"))
        store["inbound"] = updated
        _save_store(store)
    return hook


def delete_inbound_hook(hook_id: str) -> bool:
    with _CONFIG_LOCK:
        store = _load_store()
        before = len(store["inbound"])
        store["inbound"] = [
            item for item in store["inbound"] if item.get("id") != hook_id
        ]
        if len(store["inbound"]) == before:
            return False
        _save_store(store)
        return True


def verify_inbound_secret(hook: InboundWebhook, provided_secret: str | None) -> bool:
    if not hook.secret:
        return True
    if not provided_secret:
        return False
    return secrets.compare_digest(
        provided_secret.encode("utf-8"), hook.secret.encode("utf-8")
    )


def extract_json_path(payload: Any, path: str) -> Any:
    """Resolve dot-separated paths like `$.data.title` or `data.items.0`."""
    cleaned = str(path or "").strip()
    if cleaned.startswith("$."):
        cleaned = cleaned[2:]
    elif cleaned == "$":
        return payload
    if not cleaned:
        return None
    current = payload
    for part in cleaned.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(current):
                current = current[idx]
            else:
                return None
        else:
            return None
    return current


def map_inbound_payload(
    hook: InboundWebhook, payload: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Map an external JSON payload into workflow inputs + optional idempotency key."""
    inputs: dict[str, Any] = dict(hook.default_inputs)
    if hook.field_mapping:
        for dest_key, source_path in hook.field_mapping.items():
            value = extract_json_path(payload, source_path)
            if value is not None:
                inputs[dest_key] = value
    else:
        # Direct pass-through when no explicit field mapping is defined.
        for key, value in payload.items():
            if value is not None:
                inputs[key] = value

    idempotency_key: str | None = None
    if hook.idempotency_field:
        raw_key = extract_json_path(payload, hook.idempotency_field)
        if raw_key not in (None, ""):
            idempotency_key = f"hook:{hook.id}:{raw_key}"
    return inputs, idempotency_key


# ---------------------------------------------------------------------------
# Formatting, signing & delivery
# ---------------------------------------------------------------------------


def event_matches(patterns: list[str], event_name: str) -> bool:
    if not patterns:
        return False
    return any(fnmatch.fnmatchcase(event_name, pattern) for pattern in patterns)


def format_outbound_payload(
    target: WebhookTarget, event_name: str, data: Mapping[str, Any]
) -> dict[str, Any]:
    timestamp = datetime.now(timezone.utc).isoformat()
    if target.format == "discord":
        is_error = "failed" in event_name
        color = 0xE74C3C if is_error else 0x2ECC71
        fields = []
        for key in ("workflow_id", "run_id", "task_id", "status", "error"):
            val = data.get(key)
            if val not in (None, ""):
                fields.append(
                    {"name": key, "value": str(val)[:1000], "inline": key != "error"}
                )
        videos = data.get("videos")
        if isinstance(videos, list) and videos:
            fields.append(
                {
                    "name": "videos",
                    "value": "\n".join(str(v) for v in videos[:5])[:1000],
                    "inline": False,
                }
            )
        return {
            "content": f"**MoneyPrinterTurbo** `{event_name}`",
            "embeds": [
                {
                    "title": f"Event: {event_name}",
                    "color": color,
                    "fields": fields,
                    "timestamp": timestamp,
                }
            ],
        }

    if target.format == "telegram":
        lines = [f"MoneyPrinterTurbo: {event_name}"]
        for key in ("workflow_id", "run_id", "task_id", "status", "error"):
            val = data.get(key)
            if val not in (None, ""):
                lines.append(f"{key}: {val}")
        videos = data.get("videos")
        if isinstance(videos, list) and videos:
            lines.append("videos:\n" + "\n".join(str(v) for v in videos[:5]))
        return {
            "chat_id": target.telegram_chat_id,
            "text": "\n".join(lines)[:4000],
            "disable_web_page_preview": True,
        }

    return {
        "event": event_name,
        "timestamp": timestamp,
        "data": dict(data),
    }


def sign_payload(secret: str, body_bytes: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _append_delivery_record(record: WebhookDeliveryRecord) -> None:
    with _LOG_LOCK:
        path = _deliveries_path()
        existing: list[str] = []
        if path.is_file():
            try:
                existing = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                existing = []
        existing.append(json.dumps(record.model_dump(mode="json"), ensure_ascii=False))
        trimmed = existing[-_DELIVERY_LOG_MAX_ENTRIES:]
        path.write_text("\n".join(trimmed) + "\n", encoding="utf-8")


def list_delivery_records(limit: int = 50) -> list[WebhookDeliveryRecord]:
    with _LOG_LOCK:
        path = _deliveries_path()
        if not path.is_file():
            return []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
    records: list[WebhookDeliveryRecord] = []
    for line in reversed(lines[-max(1, limit) :]):
        if not line.strip():
            continue
        try:
            records.append(WebhookDeliveryRecord(**json.loads(line)))
        except Exception:
            continue
    return records


def deliver_to_target(
    target: WebhookTarget,
    event_name: str,
    data: Mapping[str, Any],
    *,
    retry_delays: tuple[float, ...] = _DEFAULT_RETRY_DELAYS,
    timeout: tuple[float, float] = _DEFAULT_TIMEOUT,
) -> WebhookDeliveryRecord:
    """Deliver a single webhook event synchronously with bounded retries."""
    delivery_id = uuid4().hex
    payload = format_outbound_payload(target, event_name, data)
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "MoneyPrinterTurbo-Webhook/1.0",
        "X-MPT-Event": event_name,
        "X-MPT-Delivery-Id": delivery_id,
    }
    headers.update(target.headers or {})
    if target.secret:
        headers["X-MPT-Signature"] = sign_payload(target.secret, body_bytes)

    max_attempts = max(1, 1 + int(target.max_retries))
    last_status: int | None = None
    last_error: str | None = None
    attempts = 0

    for attempt in range(max_attempts):
        attempts = attempt + 1
        try:
            response = requests.post(
                target.url,
                data=body_bytes,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            )
            last_status = response.status_code
            if 200 <= response.status_code < 300:
                record = WebhookDeliveryRecord(
                    delivery_id=delivery_id,
                    target_id=target.id,
                    target_name=target.name,
                    event=event_name,
                    url=target.url,
                    status="success",
                    status_code=response.status_code,
                    attempts=attempts,
                    timestamp=time.time(),
                    payload=payload,
                )
                _append_delivery_record(record)
                return record
            last_error = f"HTTP {response.status_code}"
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"

        if attempt + 1 < max_attempts:
            delay = (
                retry_delays[min(attempt, len(retry_delays) - 1)]
                if retry_delays
                else 0.0
            )
            if delay > 0:
                time.sleep(delay)

    logger.warning(
        f"outbound webhook failed: target={target.id}, event={event_name}, "
        f"attempts={attempts}, error={last_error}"
    )
    record = WebhookDeliveryRecord(
        delivery_id=delivery_id,
        target_id=target.id,
        target_name=target.name,
        event=event_name,
        url=target.url,
        status="failed",
        status_code=last_status,
        attempts=attempts,
        error=last_error,
        timestamp=time.time(),
        payload=payload,
    )
    _append_delivery_record(record)
    return record


def emit_event(event_name: str, data: Mapping[str, Any]) -> int:
    """Queue outbound webhook deliveries asynchronously; never raises to callers."""
    try:
        targets = [
            target
            for target in list_outbound_targets()
            if target.enabled and event_matches(target.events, event_name)
        ]
        if not targets:
            return 0
        payload_snapshot = dict(data)
        pool = _get_executor()
        for target in targets:
            pool.submit(deliver_to_target, target, event_name, payload_snapshot)
        return len(targets)
    except Exception as exc:
        logger.warning(f"failed to emit webhook event {event_name}: {exc}")
        return 0


def test_outbound_target(target_id: str) -> WebhookDeliveryRecord:
    target = get_outbound_target(target_id)
    if target is None:
        raise KeyError(f"outbound webhook not found: {target_id}")
    return deliver_to_target(
        target,
        "webhook.test",
        {
            "message": "Test notification from MoneyPrinterTurbo",
            "target_id": target.id,
            "status": "ok",
        },
        retry_delays=(0.0,),
    )
