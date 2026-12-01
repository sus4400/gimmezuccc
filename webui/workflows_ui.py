"""Modular Streamlit UI dialog for Local Workflows, Cost Guardrails, Webhooks & MCP."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import streamlit as st

from app.models.workflow_schema import (
    InboundWebhook,
    WebhookTarget,
    WorkflowResumeRequest,
    WorkflowRunRequest,
    WorkflowTemplate,
)
from app.services import (
    cost_guard,
    mascot as mascot_service,
    webhook as webhook_service,
    workflow as workflow_service,
)

WORKFLOWS_DIALOG_KEY = "workflows_dialog_open"


def open_workflows_dialog() -> None:
    st.session_state["settings_dialog_open"] = False
    st.session_state[WORKFLOWS_DIALOG_KEY] = True


def _close_workflows_dialog() -> None:
    st.session_state[WORKFLOWS_DIALOG_KEY] = False


def _format_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _render_run_tab() -> None:
    templates = workflow_service.list_templates()
    if not templates:
        st.info("No workflow templates found.")
        return

    template_ids = [t.id for t in templates]
    selected_id = st.selectbox(
        "Workflow Template",
        options=template_ids,
        format_func=lambda tid: next(
            (f"{t.name} ({t.cost_policy})" for t in templates if t.id == tid), tid
        ),
        key="wf_run_selected_template",
    )
    template = next(t for t in templates if t.id == selected_id)
    if template.description:
        st.caption(template.description)

    col1, col2, col3 = st.columns(3)
    stock_options = ["multi_stock", "pexels", "pixabay", "coverr", "local"]
    default_src = template.defaults.get("video_source", "pexels")
    with col1:
        video_source = st.selectbox(
            "Stock Source (Non-AI)",
            options=stock_options,
            index=stock_options.index(default_src) if default_src in stock_options else 0,
            key="wf_run_video_source",
        )
    with col2:
        aspect_options = ["9:16", "16:9", "1:1"]
        default_aspect = template.defaults.get("video_aspect", "9:16")
        video_aspect = st.selectbox(
            "Aspect Ratio",
            options=aspect_options,
            index=aspect_options.index(default_aspect)
            if default_aspect in aspect_options
            else 0,
            key="wf_run_aspect",
        )
    with col3:
        cost_policy = st.selectbox(
            "Cost Policy",
            options=["free_only", "confirm_paid", "allow_all"],
            index=["free_only", "confirm_paid", "allow_all"].index(
                template.cost_policy
            ),
            key="wf_run_cost_policy",
        )

    subject = st.text_input(
        "Video Subject",
        value=st.session_state.get("video_subject", ""),
        key="wf_run_subject",
    )
    script = st.text_area(
        "Video Script (pre-fill to skip LLM API completely)",
        value=st.session_state.get("video_script", ""),
        height=120,
        key="wf_run_script",
    )
    terms_raw = st.text_input(
        "Stock Search Keywords (comma-separated, skips LLM API)",
        value=st.session_state.get("video_terms", ""),
        key="wf_run_terms",
    )
    voice_name = st.text_input(
        "Voice Name (Edge / Kokoro / Chatterbox / no-voice)",
        value=str(template.defaults.get("voice_name", "en-US-AriaNeural-Female")),
        key="wf_run_voice",
    )

    mascot_packs = [m["name"] for m in mascot_service.list_mascots()]
    mascot_enabled = st.checkbox(
        "Enable Mascot Overlay",
        value=bool(template.defaults.get("mascot_enabled", False)),
        key="wf_run_mascot_enabled",
        disabled=not mascot_packs,
        help="Turn the audio-reactive mascot on or off for this run.",
    )
    mascot_disabled = not mascot_enabled or not mascot_packs
    mcol1, mcol2, mcol3, mcol4 = st.columns(4)
    with mcol1:
        mascot_name = st.selectbox(
            "Mascot",
            options=mascot_packs or [""],
            format_func=lambda m: "No mascot installed" if not m else m,
            key="wf_run_mascot_name",
            disabled=mascot_disabled,
        )
    with mcol2:
        mascot_mode = st.selectbox(
            "Mascot Mode",
            options=["always", "periodic"],
            key="wf_run_mascot_mode",
            disabled=mascot_disabled,
        )
    with mcol3:
        mascot_position = st.selectbox(
            "Mascot Position",
            options=["bottom-center", "bottom-right", "bottom-left"],
            key="wf_run_mascot_position",
            disabled=mascot_disabled,
        )
    with mcol4:
        mascot_scale = st.slider(
            "Mascot Scale",
            min_value=0.14,
            max_value=0.40,
            value=0.26,
            step=0.02,
            key="wf_run_mascot_scale",
            disabled=mascot_disabled,
        )

    inputs = {
        "video_subject": subject,
        "video_script": script,
        "video_terms": [t.strip() for t in terms_raw.split(",") if t.strip()],
        "video_source": video_source,
        "video_aspect": video_aspect,
        "voice_name": voice_name,
        "mascot_enabled": mascot_enabled,
        "mascot_name": mascot_name if mascot_enabled else "",
        "mascot_mode": mascot_mode,
        "mascot_position": mascot_position,
        "mascot_scale": mascot_scale,
    }

    btn_col1, btn_col2 = st.columns(2)
    with btn_col1:
        if st.button("Dry Run (Check Cost & Stock Policy)", use_container_width=True):
            result = workflow_service.start_workflow_run(
                template.id,
                WorkflowRunRequest(
                    inputs=inputs,
                    dry_run=True,
                    cost_policy=cost_policy,
                    trigger="webui:dry_run",
                ),
            )
            if result.get("allowed"):
                st.success("Dry run passed: all active stages are free / stock-only.")
            else:
                st.error("Dry run blocked by cost policy.")
            st.json(result.get("cost_report", {}))
    with btn_col2:
        if st.button("Run Workflow", type="primary", use_container_width=True):
            try:
                result = workflow_service.start_workflow_run(
                    template.id,
                    WorkflowRunRequest(
                        inputs=inputs,
                        dry_run=False,
                        cost_policy=cost_policy,
                        trigger="webui",
                    ),
                    background=True,
                )
                st.success(f"Workflow started: `{result['run_id']}` (status: {result['status']})")
            except cost_guard.CostPolicyViolation as exc:
                st.error(str(exc))
                st.json(exc.report)
            except Exception as exc:
                st.error(f"Failed to start workflow: {exc}")


def _render_runs_tab() -> None:
    col_a, col_b = st.columns([3, 1])
    with col_b:
        if st.button("Scan Inbox Folder", use_container_width=True):
            processed = workflow_service.process_inbox_once()
            st.info(f"Processed {len(processed)} inbox item(s).")

    runs = workflow_service.list_runs(limit=30)
    if not runs:
        st.info("No workflow runs recorded yet.")
        return

    for run in runs:
        header = (
            f"`{run.run_id}` | **{run.workflow_id}** | "
            f"status: **{run.status}** | {_format_ts(run.created_at)}"
        )
        with st.expander(header, expanded=run.status in ("running", "waiting_approval")):
            st.caption(
                f"Trigger: `{run.trigger}` | Policy: `{run.cost_policy}` | Task: `{run.task_id}`"
            )
            if run.error:
                st.error(run.error)

            step_rows = [
                {
                    "step": s.step_id,
                    "type": s.type,
                    "status": s.status,
                    "error": s.error or "",
                }
                for s in run.steps
            ]
            st.dataframe(step_rows, use_container_width=True, hide_index=True)

            videos = run.artifacts.get("videos") or []
            if videos:
                st.write("Output videos:")
                for v in videos:
                    st.code(str(v), language=None)

            c1, c2, c3 = st.columns(3)
            with c1:
                if run.status == "waiting_approval" and st.button(
                    "Approve", key=f"wf_approve_{run.run_id}", type="primary"
                ):
                    workflow_service.approve_workflow_run(run.run_id, background=True)
                    st.rerun()
            with c2:
                if run.status in ("failed", "completed", "cancelled") and st.button(
                    "Resume from Checkpoint", key=f"wf_resume_{run.run_id}"
                ):
                    try:
                        workflow_service.resume_workflow_run(
                            run.run_id, WorkflowResumeRequest(), background=True
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))
            with c3:
                if run.status in ("queued", "running", "waiting_approval") and st.button(
                    "Cancel", key=f"wf_cancel_{run.run_id}"
                ):
                    workflow_service.cancel_workflow_run(run.run_id)
                    st.rerun()


def _render_templates_tab() -> None:
    templates = workflow_service.list_templates()
    st.caption("Saved templates live in `storage/workflows/templates/`.")
    for tpl in templates:
        with st.expander(f"`{tpl.id}` — {tpl.name} ({tpl.cost_policy})"):
            st.json(tpl.model_dump(mode="json"))

    st.divider()
    st.subheader("Create / Update Template (JSON)")
    default_json = json.dumps(
        {
            "id": "my_custom_stock_flow",
            "name": "Custom Stock Video Flow",
            "description": "Free stock workflow using Pixabay + Edge TTS",
            "cost_policy": "free_only",
            "max_runs_per_day": 30,
            "max_items_per_run": 3,
            "defaults": {
                "video_source": "pixabay",
                "video_aspect": "9:16",
                "voice_name": "en-US-AriaNeural-Female",
                "bgm_type": "random",
                "subtitle_enabled": True,
            },
            "steps": [],
        },
        indent=2,
    )
    raw_tpl = st.text_area("Template JSON", value=default_json, height=220, key="wf_tpl_editor")
    if st.button("Save Template", key="wf_tpl_save_btn"):
        try:
            parsed = WorkflowTemplate(**json.loads(raw_tpl))
            workflow_service.save_template(parsed)
            st.success(f"Saved workflow template `{parsed.id}`.")
            st.rerun()
        except Exception as exc:
            st.error(f"Invalid template: {exc}")


def _render_webhooks_and_mcp_tab() -> None:
    st.subheader("Outbound Webhooks (Discord / Telegram / n8n / Local HTTP)")
    targets = webhook_service.list_outbound_targets()
    if targets:
        for t in targets:
            c1, c2, c3 = st.columns([4, 1, 1])
            with c1:
                st.write(f"**{t.name}** (`{t.id}`) — `{t.format}` → `{t.url}`")
                st.caption(f"Events: {', '.join(t.events)}")
            with c2:
                if st.button("Test", key=f"wh_test_{t.id}"):
                    rec = webhook_service.test_outbound_target(t.id)
                    if rec.status == "success":
                        st.success(f"HTTP {rec.status_code}")
                    else:
                        st.error(rec.error or "Failed")
            with c3:
                if st.button("Delete", key=f"wh_del_out_{t.id}"):
                    webhook_service.delete_outbound_target(t.id)
                    st.rerun()
    else:
        st.caption("No outbound webhooks configured yet.")

    with st.expander("Add Outbound Webhook"):
        wh_id = st.text_input("ID", value="local_n8n", key="wh_out_id")
        wh_name = st.text_input("Name", value="Local n8n", key="wh_out_name")
        wh_url = st.text_input(
            "URL", value="http://127.0.0.1:5678/webhook/mpt", key="wh_out_url"
        )
        wh_fmt = st.selectbox("Format", options=["json", "discord", "telegram"], key="wh_out_fmt")
        wh_chat = st.text_input("Telegram Chat ID (optional)", value="", key="wh_out_chat")
        wh_secret = st.text_input("HMAC Secret (optional)", type="password", key="wh_out_secret")
        if st.button("Save Outbound Webhook", key="wh_out_save"):
            try:
                webhook_service.upsert_outbound_target(
                    WebhookTarget(
                        id=wh_id,
                        name=wh_name,
                        url=wh_url,
                        format=wh_fmt,
                        telegram_chat_id=wh_chat,
                        secret=wh_secret,
                    )
                )
                st.success(f"Saved outbound webhook `{wh_id}`.")
                st.rerun()
            except Exception as exc:
                st.error(str(exc))

    st.divider()
    st.subheader("Inbound Webhook Triggers (`POST /api/v1/webhooks/in/{id}`)")
    hooks = webhook_service.list_inbound_hooks()
    for h in hooks:
        c1, c2 = st.columns([5, 1])
        with c1:
            st.write(
                f"**{h.name}** (`{h.id}`) → workflow `{h.workflow_id}` (`{h.cost_policy}`)"
            )
            st.code(f"POST http://127.0.0.1:8080/api/v1/webhooks/in/{h.id}", language=None)
        with c2:
            if st.button("Delete", key=f"wh_del_in_{h.id}"):
                webhook_service.delete_inbound_hook(h.id)
                st.rerun()

    with st.expander("Add Inbound Webhook"):
        templates = workflow_service.list_templates()
        in_id = st.text_input("Hook ID", value="stock_shorts", key="wh_in_id")
        in_name = st.text_input("Hook Name", value="Stock Shorts Trigger", key="wh_in_name")
        in_wf = st.selectbox(
            "Target Workflow",
            options=[t.id for t in templates],
            key="wh_in_wf",
        )
        in_secret = st.text_input("Shared Secret (optional)", type="password", key="wh_in_secret")
        if st.button("Save Inbound Webhook", key="wh_in_save"):
            try:
                webhook_service.upsert_inbound_hook(
                    InboundWebhook(
                        id=in_id,
                        name=in_name,
                        workflow_id=in_wf,
                        secret=in_secret,
                        cost_policy="free_only",
                    )
                )
                st.success(f"Saved inbound webhook `{in_id}`.")
                st.rerun()
            except Exception as exc:
                st.error(str(exc))

    st.divider()
    st.subheader("Antigravity Local MCP Config")
    project_root = str(Path(__file__).resolve().parent.parent).replace("\\", "/")
    st.code(
        json.dumps(
            {
                "mcpServers": {
                    "moneyprinterturbo": {
                        "command": "python",
                        "args": ["-m", "app.mcp_server"],
                        "cwd": project_root,
                        "env": {"PYTHONUTF8": "1", "MPT_MCP_LOG_LEVEL": "WARNING"},
                    }
                }
            },
            indent=2,
        ),
        language="json",
    )


@st.dialog("Workflows, Webhooks & Antigravity MCP", width="large", on_dismiss=_close_workflows_dialog)
def render_workflows_dialog() -> None:
    tab_run, tab_runs, tab_tpl, tab_hooks = st.tabs(
        ["Run Stock Workflow", "Runs & Checkpoints", "Templates", "Webhooks & MCP"]
    )
    with tab_run:
        _render_run_tab()
    with tab_runs:
        _render_runs_tab()
    with tab_tpl:
        _render_templates_tab()
    with tab_hooks:
        _render_webhooks_and_mcp_tab()
