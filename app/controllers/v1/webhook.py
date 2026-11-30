"""FastAPI routes for outbound webhook management and inbound workflow triggers."""

from __future__ import annotations

from typing import Any

from fastapi import Body, Depends, Path, Query, Request
from fastapi.responses import JSONResponse

from app.controllers import base
from app.controllers.v1.base import new_router
from app.models.exception import HttpException
from app.models.workflow_schema import (
    InboundWebhook,
    WebhookTarget,
    WorkflowRunRequest,
)
from app.services import cost_guard, webhook as webhook_service
from app.services import workflow as workflow_service
from app.utils import utils

router = new_router(dependencies=[Depends(base.verify_token)])


# ---------------------------------------------------------------------------
# Outbound Webhooks
# ---------------------------------------------------------------------------


@router.get("/webhooks/out", summary="List outbound webhook targets")
def list_outbound_webhooks(request: Request):
    targets = [t.model_dump(mode="json") for t in webhook_service.list_outbound_targets()]
    # Redact secrets on read
    for item in targets:
        if item.get("secret"):
            item["secret"] = "***"
    return utils.get_response(200, {"targets": targets})


@router.post("/webhooks/out", summary="Create or update an outbound webhook target")
def create_outbound_webhook(request: Request, body: WebhookTarget):
    saved = webhook_service.upsert_outbound_target(body)
    data = saved.model_dump(mode="json")
    if data.get("secret"):
        data["secret"] = "***"
    return utils.get_response(200, data)


@router.delete("/webhooks/out/{target_id}", summary="Delete an outbound webhook target")
def delete_outbound_webhook(request: Request, target_id: str = Path(...)):
    request_id = base.get_task_id(request)
    if not webhook_service.delete_outbound_target(target_id):
        raise HttpException(
            task_id=request_id, status_code=404, message="outbound webhook not found"
        )
    return utils.get_response(200, {"deleted": target_id})


@router.post("/webhooks/out/{target_id}/test", summary="Send a test webhook event")
def test_outbound_webhook(request: Request, target_id: str = Path(...)):
    request_id = base.get_task_id(request)
    try:
        record = webhook_service.test_outbound_target(target_id)
    except KeyError as exc:
        raise HttpException(
            task_id=request_id, status_code=404, message=str(exc)
        ) from exc
    return utils.get_response(200, record.model_dump(mode="json"))


@router.get("/webhooks/deliveries", summary="List recent outbound webhook deliveries")
def list_webhook_deliveries(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
):
    records = [
        r.model_dump(mode="json")
        for r in webhook_service.list_delivery_records(limit=limit)
    ]
    return utils.get_response(200, {"deliveries": records})


# ---------------------------------------------------------------------------
# Inbound Webhooks
# ---------------------------------------------------------------------------


@router.get("/webhooks/in", summary="List inbound webhook triggers")
def list_inbound_webhooks(request: Request):
    hooks = [h.model_dump(mode="json") for h in webhook_service.list_inbound_hooks()]
    for item in hooks:
        if item.get("secret"):
            item["secret"] = "***"
    return utils.get_response(200, {"hooks": hooks})


@router.post("/webhooks/in", summary="Create or update an inbound webhook trigger")
def create_inbound_webhook(request: Request, body: InboundWebhook):
    request_id = base.get_task_id(request)
    if workflow_service.get_template(body.workflow_id) is None:
        raise HttpException(
            task_id=request_id,
            status_code=404,
            message=f"workflow template not found: {body.workflow_id}",
        )
    saved = webhook_service.upsert_inbound_hook(body)
    data = saved.model_dump(mode="json")
    if data.get("secret"):
        data["secret"] = "***"
    return utils.get_response(200, data)


@router.delete("/webhooks/in/{hook_id}", summary="Delete an inbound webhook trigger")
def delete_inbound_webhook(request: Request, hook_id: str = Path(...)):
    request_id = base.get_task_id(request)
    if not webhook_service.delete_inbound_hook(hook_id):
        raise HttpException(
            task_id=request_id, status_code=404, message="inbound webhook not found"
        )
    return utils.get_response(200, {"deleted": hook_id})


@router.post(
    "/webhooks/in/{hook_id}",
    summary="Trigger a workflow via an inbound webhook",
)
def trigger_inbound_webhook(
    request: Request,
    hook_id: str = Path(...),
    payload: dict[str, Any] = Body(default_factory=dict),
    dry_run: bool = Query(False),
):
    request_id = base.get_task_id(request)
    hook = webhook_service.get_inbound_hook(hook_id)
    if hook is None or not hook.enabled:
        raise HttpException(
            task_id=request_id, status_code=404, message="inbound webhook not found"
        )

    provided_secret = request.headers.get("x-webhook-secret")
    if not webhook_service.verify_inbound_secret(hook, provided_secret):
        raise HttpException(
            task_id=request_id, status_code=401, message="invalid webhook secret"
        )

    inputs, idempotency_key = webhook_service.map_inbound_payload(hook, payload)
    header_idem = request.headers.get("x-idempotency-key")
    if header_idem:
        idempotency_key = f"hook:{hook.id}:{header_idem}"

    run_request = WorkflowRunRequest(
        inputs=inputs,
        dry_run=dry_run,
        cost_policy=hook.cost_policy,
        idempotency_key=idempotency_key,
        trigger=f"webhook:{hook.id}",
    )
    try:
        result = workflow_service.start_workflow_run(hook.workflow_id, run_request)
    except cost_guard.CostPolicyViolation as exc:
        raise HttpException(
            task_id=request_id,
            status_code=403,
            message=str(exc),
            data=exc.report,
        ) from exc
    except KeyError as exc:
        raise HttpException(
            task_id=request_id, status_code=404, message=str(exc)
        ) from exc
    except ValueError as exc:
        raise HttpException(
            task_id=request_id, status_code=400, message=str(exc)
        ) from exc

    status_code = 200 if dry_run else 202
    return JSONResponse(
        status_code=status_code,
        content=utils.get_response(status_code, result),
    )
