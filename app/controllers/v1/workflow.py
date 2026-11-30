"""FastAPI routes for local-first workflows, checkpoints, approvals, and inbox."""

from __future__ import annotations

from fastapi import Depends, Path, Query, Request
from fastapi.responses import JSONResponse

from app.controllers import base
from app.controllers.v1.base import new_router
from app.models.exception import HttpException
from app.models.workflow_schema import (
    WorkflowResumeRequest,
    WorkflowRunRequest,
    WorkflowTemplate,
)
from app.services import cost_guard, workflow as workflow_service
from app.utils import utils

router = new_router(dependencies=[Depends(base.verify_token)])


@router.get("/workflows", summary="List saved workflow templates")
def list_workflows(request: Request):
    templates = [t.model_dump(mode="json") for t in workflow_service.list_templates()]
    return utils.get_response(200, {"workflows": templates})


@router.get("/workflows/{workflow_id}", summary="Get a workflow template")
def get_workflow(request: Request, workflow_id: str = Path(...)):
    request_id = base.get_task_id(request)
    template = workflow_service.get_template(workflow_id)
    if template is None:
        raise HttpException(
            task_id=request_id, status_code=404, message="workflow template not found"
        )
    return utils.get_response(200, template.model_dump(mode="json"))


@router.post("/workflows", summary="Create or update a workflow template")
def save_workflow(request: Request, body: WorkflowTemplate):
    saved = workflow_service.save_template(body)
    return utils.get_response(200, saved.model_dump(mode="json"))


@router.delete("/workflows/{workflow_id}", summary="Delete a workflow template")
def delete_workflow(request: Request, workflow_id: str = Path(...)):
    request_id = base.get_task_id(request)
    if not workflow_service.delete_template(workflow_id):
        raise HttpException(
            task_id=request_id, status_code=404, message="workflow template not found"
        )
    return utils.get_response(200, {"deleted": workflow_id})


@router.post("/workflows/{workflow_id}/run", summary="Run or dry-run a workflow")
def run_workflow(
    request: Request,
    workflow_id: str = Path(...),
    body: WorkflowRunRequest = WorkflowRunRequest(),
):
    request_id = base.get_task_id(request)
    try:
        result = workflow_service.start_workflow_run(workflow_id, body, background=True)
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

    status_code = 200 if body.dry_run else 202
    return JSONResponse(
        status_code=status_code,
        content=utils.get_response(status_code, result),
    )


@router.get("/workflow-runs", summary="List workflow runs")
def list_workflow_runs(
    request: Request,
    workflow_id: str | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
):
    runs = [
        r.model_dump(mode="json")
        for r in workflow_service.list_runs(
            workflow_id=workflow_id, status=status, limit=limit
        )
    ]
    return utils.get_response(200, {"runs": runs})


@router.get("/workflow-runs/{run_id}", summary="Get workflow run details")
def get_workflow_run(request: Request, run_id: str = Path(...)):
    request_id = base.get_task_id(request)
    run = workflow_service.get_run(run_id)
    if run is None:
        raise HttpException(
            task_id=request_id, status_code=404, message="workflow run not found"
        )
    return utils.get_response(200, run.model_dump(mode="json"))


@router.post("/workflow-runs/{run_id}/approve", summary="Approve a paused workflow run")
def approve_workflow_run(request: Request, run_id: str = Path(...)):
    request_id = base.get_task_id(request)
    try:
        run = workflow_service.approve_workflow_run(run_id, background=True)
    except KeyError as exc:
        raise HttpException(
            task_id=request_id, status_code=404, message=str(exc)
        ) from exc
    except ValueError as exc:
        raise HttpException(
            task_id=request_id, status_code=400, message=str(exc)
        ) from exc
    return utils.get_response(200, run.model_dump(mode="json"))


@router.post(
    "/workflow-runs/{run_id}/resume",
    summary="Resume a workflow run from a checkpoint step",
)
def resume_workflow_run(
    request: Request,
    run_id: str = Path(...),
    body: WorkflowResumeRequest = WorkflowResumeRequest(),
):
    request_id = base.get_task_id(request)
    try:
        run = workflow_service.resume_workflow_run(run_id, body, background=True)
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
    return utils.get_response(200, run.model_dump(mode="json"))


@router.post("/workflow-runs/{run_id}/cancel", summary="Cancel a workflow run")
def cancel_workflow_run(request: Request, run_id: str = Path(...)):
    request_id = base.get_task_id(request)
    try:
        run = workflow_service.cancel_workflow_run(run_id)
    except KeyError as exc:
        raise HttpException(
            task_id=request_id, status_code=404, message=str(exc)
        ) from exc
    return utils.get_response(200, run.model_dump(mode="json"))


@router.post("/workflows/inbox/scan", summary="Trigger a one-shot scan of storage/inbox")
def scan_workflow_inbox(request: Request):
    processed = workflow_service.process_inbox_once()
    return utils.get_response(200, {"processed": processed})
