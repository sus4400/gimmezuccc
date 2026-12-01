"""Streamlit UI panel for connecting any MCP client to MoneyPrinterTurbo."""

from __future__ import annotations

import json

import streamlit as st

from app import mcp_server
from app.services import mcp_connect


def render_mcp_connect_panel() -> None:
    """Render universal MCP client connection & setup controls inside LLM Settings."""
    with st.container(border=True):
        st.markdown("##### MCP Client Setup (Connect Claude / OpenCode / Antigravity / Cursor / Any)")
        st.caption(
            "Connect any MCP-compatible coding agent or chat client directly to "
            "MoneyPrinterTurbo's local stdio MCP server (`$0` LLM cost)."
        )

        preset_ids = [p.client_id for p in mcp_connect.MCP_CLIENT_PRESETS]
        preset_labels = {p.client_id: p.display_name for p in mcp_connect.MCP_CLIENT_PRESETS}

        selected_client = st.selectbox(
            "Target MCP Client",
            options=preset_ids,
            format_func=lambda cid: preset_labels.get(cid, cid),
            key="mcp_connect_target_client",
        )
        preset = mcp_connect.get_client_preset(selected_client)
        target_path = mcp_connect.resolve_client_config_path(preset.client_id)
        configured = mcp_connect.is_client_configured(preset.client_id)

        col_status, col_action = st.columns([3, 2])
        with col_status:
            if target_path is not None:
                badge = "Connected in config" if configured else "Not configured yet"
                st.markdown(f"**Status:** `{badge}`  \n**Config file:** `{target_path}`")
            else:
                st.markdown(
                    "**Status:** `Manual JSON paste`  \n"
                    "Paste the snippet below into your MCP client's server configuration."
                )

        with col_action:
            if preset.supports_auto_install and target_path is not None:
                btn_label = (
                    f"Update {preset.display_name.split(' (')[0]} Config"
                    if configured
                    else f"Auto-Connect {preset.display_name.split(' (')[0]}"
                )
                if st.button(
                    btn_label,
                    key=f"mcp_install_btn_{preset.client_id}",
                    use_container_width=True,
                    type="primary" if not configured else "secondary",
                ):
                    try:
                        res = mcp_connect.install_client_config(preset.client_id)
                        st.success(
                            f"Saved `moneyprinterturbo` MCP entry to `{res['config_path']}`. "
                            "Restart or reload your client to pick up the server."
                        )
                    except Exception as exc:
                        st.error(f"Could not write MCP config: {exc}")

        snippet = mcp_connect.build_client_config_snippet(preset.client_id)
        st.code(json.dumps(snippet, indent=2), language="json")

        cli_hint = mcp_connect.build_cli_command_hint(preset.client_id)
        if cli_hint:
            st.caption("Or register via CLI:")
            st.code(cli_hint, language="bash")

        tools = [str(t.get("name") or "") for t in mcp_server.MCP_TOOLS]
        with st.expander(f"Exposed Local MCP Tools ({len(tools)})", expanded=False):
            for t in mcp_server.MCP_TOOLS:
                st.markdown(f"- **`{t['name']}`** — {t['description']}")
