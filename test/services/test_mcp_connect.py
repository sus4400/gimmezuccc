"""Unit tests for universal MCP client connection & `mcp` LLM provider."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from app.config import config
from app.models.llm_provider import get_llm_provider
from app.services import cost_guard, llm, mcp_connect


class TestMCPConnectService(unittest.TestCase):
    def test_snippets_for_all_presets(self):
        for preset in mcp_connect.MCP_CLIENT_PRESETS:
            snippet = mcp_connect.build_client_config_snippet(
                preset.client_id,
                python_exe="C:/venv/Scripts/python.exe",
                repo_root="D:/MoneyPrinterTurbo",
            )
            if preset.config_format == "opencode":
                entry = snippet["mcp"][mcp_connect.SERVER_KEY]
                self.assertEqual(entry["type"], "local")
                self.assertEqual(entry["command"][-2:], ["-m", "app.mcp_server"])
                self.assertTrue(entry["enabled"])
            else:
                entry = snippet["mcpServers"][mcp_connect.SERVER_KEY]
                self.assertEqual(entry["args"], ["-m", "app.mcp_server"])
                self.assertEqual(entry["env"]["MPT_HOME"], "D:/MoneyPrinterTurbo")

    def test_install_client_config_merges_without_clobbering_existing_servers(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            repo = Path(tmp) / "repo"
            home.mkdir()
            repo.mkdir()

            # Pre-seed an existing Antigravity config with another MCP server
            ag_path = mcp_connect.resolve_client_config_path("antigravity", home_dir=home)
            assert ag_path is not None
            ag_path.parent.mkdir(parents=True, exist_ok=True)
            ag_path.write_text(
                json.dumps({"mcpServers": {"netlify": {"command": "npx", "args": ["netlify"]}}}),
                encoding="utf-8",
            )
            self.assertFalse(mcp_connect.is_client_configured("antigravity", home_dir=home))

            res = mcp_connect.install_client_config(
                "antigravity",
                home_dir=home,
                repo_root=repo,
                python_exe="C:/py/python.exe",
            )
            self.assertTrue(res["installed"])
            self.assertTrue(mcp_connect.is_client_configured("antigravity", home_dir=home))

            merged = json.loads(ag_path.read_text(encoding="utf-8"))
            self.assertIn("netlify", merged["mcpServers"])
            self.assertIn("moneyprinterturbo", merged["mcpServers"])

            # Also verify OpenCode format install
            oc_res = mcp_connect.install_client_config(
                "opencode",
                home_dir=home,
                repo_root=repo,
                python_exe="C:/py/python.exe",
            )
            self.assertTrue(oc_res["installed"])
            self.assertTrue(mcp_connect.is_client_configured("opencode", home_dir=home))
            oc_data = json.loads(Path(oc_res["config_path"]).read_text(encoding="utf-8"))
            self.assertEqual(oc_data["mcp"]["moneyprinterturbo"]["type"], "local")

    def test_live_mcp_handshake_and_llm_provider_integration(self):
        spec = get_llm_provider("mcp")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.adapter, "mcp")
        self.assertFalse(spec.requires_api_key)
        self.assertIn("mcp", cost_guard.FREE_OR_LOCAL_LLM_PROVIDERS)

        ok, summary, tools, elapsed = mcp_connect.test_mcp_server_handshake(timeout_seconds=20.0)
        self.assertTrue(ok, msg=summary)
        self.assertGreaterEqual(len(tools), 10)
        self.assertIn("mpt_render_curated_video", tools)
        self.assertGreater(elapsed, 0.0)

        prev_provider = config.app.get("llm_provider")
        prev_bridge = config.app.get("mcp_bridge_url")
        prev_cli = config.app.get("mcp_cli_command")
        try:
            config.app["llm_provider"] = "mcp"
            config.app["mcp_bridge_url"] = ""
            config.app["mcp_cli_command"] = ""
            conn_ok, conn_err, _ = llm.test_connection()
            self.assertTrue(conn_ok, msg=conn_err)
        finally:
            if prev_provider is None:
                config.app.pop("llm_provider", None)
            else:
                config.app["llm_provider"] = prev_provider
            if prev_bridge is None:
                config.app.pop("mcp_bridge_url", None)
            else:
                config.app["mcp_bridge_url"] = prev_bridge
            if prev_cli is None:
                config.app.pop("mcp_cli_command", None)
            else:
                config.app["mcp_cli_command"] = prev_cli


if __name__ == "__main__":
    unittest.main()
