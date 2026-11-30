"""Schemas for local-first workflows, cost guardrails, and webhooks."""

from __future__ import annotations

import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

CostPolicy = Literal["free_only", "confirm_paid", "allow_all"]
WorkflowStepType = Literal[
    "script",
    "terms",
    "audio",
    "subtitle",
    "materials",
    "render",
    "approval_gate",
    "export_files",
    "webhook",
]
WorkflowStepStatus = Literal[
    "pending",
    "running",
    "waiting_approval",
    "completed",
    "failed",
    "skipped",
    "cancelled",
]
WorkflowRunStatus = Literal[
    "queued",
    "running",
    "waiting_approval",
    "completed",
    "failed",
    "cancelled",
]
WebhookFormat = Literal["json", "discord", "telegram"]

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def validate_slug(value: str, field_name: str = "id") -> str:
    cleaned = str(value or "").strip()
    if not _SLUG_RE.fullmatch(cleaned):
        raise ValueError(
            f"{field_name} must be 1-64 chars of letters, digits, '_' or '-'"
        )
    return cleaned


class WorkflowStep(BaseModel):
    id: str
    type: WorkflowStepType
    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return validate_slug(value, "step.id")


class WorkflowTemplate(BaseModel):
    id: str
    name: str
    description: str = ""
    cost_policy: CostPolicy = "free_only"
    max_runs_per_day: int = Field(default=50, ge=1, le=1000)
    max_items_per_run: int = Field(default=5, ge=1, le=50)
    defaults: dict[str, Any] = Field(default_factory=dict)
    steps: list[WorkflowStep] = Field(default_factory=list)
    created_at: Optional[float] = None
    updated_at: Optional[float] = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return validate_slug(value, "workflow.id")

    @field_validator("steps")
    @classmethod
    def _validate_unique_steps(cls, steps: list[WorkflowStep]) -> list[WorkflowStep]:
        seen: set[str] = set()
        for step in steps:
            if step.id in seen:
                raise ValueError(f"duplicate workflow step id: {step.id}")
            seen.add(step.id)
        return steps


class WorkflowRunRequest(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    dry_run: bool = False
    cost_policy: Optional[CostPolicy] = None
    idempotency_key: Optional[str] = Field(default=None, max_length=256)
    start_from_step: Optional[str] = None
    trigger: str = Field(default="manual", max_length=64)


class WorkflowResumeRequest(BaseModel):
    from_step: Optional[str] = None
    input_overrides: dict[str, Any] = Field(default_factory=dict)


class WorkflowStepState(BaseModel):
    step_id: str
    type: str
    status: WorkflowStepStatus = "pending"
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    output: dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None


class WorkflowRun(BaseModel):
    run_id: str
    workflow_id: str
    task_id: str
    trigger: str = "manual"
    cost_policy: CostPolicy = "free_only"
    status: WorkflowRunStatus = "queued"
    current_step: Optional[str] = None
    waiting_step: Optional[str] = None
    idempotency_key: Optional[str] = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    artifacts: dict[str, Any] = Field(default_factory=dict)
    steps: list[WorkflowStepState] = Field(default_factory=list)
    cost_report: dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None
    created_at: float
    updated_at: float
    finished_at: Optional[float] = None


class WebhookTarget(BaseModel):
    id: str
    name: str
    url: str
    enabled: bool = True
    format: WebhookFormat = "json"
    events: list[str] = Field(
        default_factory=lambda: [
            "workflow.completed",
            "workflow.failed",
            "workflow.waiting_approval",
            "task.completed",
            "task.failed",
        ]
    )
    secret: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    telegram_chat_id: str = ""
    max_retries: int = Field(default=3, ge=0, le=5)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return validate_slug(value, "webhook.id")

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        cleaned = str(value or "").strip()
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("webhook url must start with http:// or https://")
        return cleaned


class InboundWebhook(BaseModel):
    id: str
    name: str
    workflow_id: str
    enabled: bool = True
    secret: str = ""
    field_mapping: dict[str, str] = Field(default_factory=dict)
    default_inputs: dict[str, Any] = Field(default_factory=dict)
    idempotency_field: str = ""
    cost_policy: CostPolicy = "free_only"

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return validate_slug(value, "inbound_webhook.id")

    @field_validator("workflow_id")
    @classmethod
    def _validate_workflow_id(cls, value: str) -> str:
        return validate_slug(value, "workflow_id")


class WebhookDeliveryRecord(BaseModel):
    delivery_id: str
    target_id: str
    target_name: str
    event: str
    url: str
    status: Literal["success", "failed"]
    status_code: Optional[int] = None
    attempts: int = 1
    error: Optional[str] = None
    timestamp: float
    payload: dict[str, Any] = Field(default_factory=dict)
