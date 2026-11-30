"""Unit and stdio protocol tests for app.mcp_server."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from app import mcp_server


class TestMcpServer(unittest.TestCase):
    def test_initialize_ping_and_tools_list(self):
        init_resp = mcp_server.handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            }
        )
        self.assertEqual(init_resp["id"], 1)
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "moneyprinterturbo")

        ping_resp = mcp_server.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        )
        self.assertEqual(ping_resp["result"], {})

        tools_resp = mcp_server.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
        )
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("mpt_render_stock_video", tool_names)
        self.assertIn("mpt_run_workflow", tool_names)
        self.assertIn("mpt_get_run_status", tool_names)
        self.assertIn("mpt_webhooks", tool_names)

        # Notification produces no response
        notif = mcp_server.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        self.assertIsNone(notif)

    def test_mcp_stock_video_dry_run_and_ai_source_blocking(self):
        ok_resp = mcp_server.handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "mpt_render_stock_video",
                    "arguments": {
                        "video_subject": "Focus habits",
                        "video_script": "Work in calm 25 minute sprints.",
                        "video_terms": ["desk workspace", "timer", "notebook"],
                        "video_source": "pexels",
                        "dry_run": True,
                    },
                },
            }
        )
        self.assertFalse(ok_resp["result"]["isError"])
        body = json.loads(ok_resp["result"]["content"][0]["text"])
        self.assertTrue(body["dry_run"])
        self.assertTrue(body["allowed"])
        self.assertEqual(body["cost_policy"], "free_only")

        blocked_resp = mcp_server.handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "mpt_run_workflow",
                    "arguments": {
                        "workflow_id": "antigravity_pexels_shorts",
                        "inputs": {
                            "video_subject": "Blocked AI",
                            "video_script": "Hello.",
                            "video_terms": ["city"],
                            "video_source": "wavespeed",
                        },
                        "dry_run": False,
                    },
                },
            }
        )
        self.assertTrue(blocked_resp["result"]["isError"])
        blocked_body = json.loads(blocked_resp["result"]["content"][0]["text"])
        self.assertIn("free_only", blocked_body["error"])

    def test_stdio_subprocess_emits_clean_jsonrpc_only(self):
        requests_payload = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "mpt_list_workflows", "arguments": {}},
                }
            )
            + "\n"
        )
        repo_root = Path(__file__).resolve().parent.parent.parent
        proc = subprocess.run(
            [sys.executable, "-m", "app.mcp_server"],
            input=requests_payload,
            capture_output=True,
            text=True,
            cwd=str(repo_root),
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 2, msg=f"unexpected stdout: {proc.stdout!r}")
        first = json.loads(lines[0])
        second = json.loads(lines[1])
        self.assertEqual(first["id"], 1)
        self.assertEqual(second["id"], 2)
        wf_payload = json.loads(second["result"]["content"][0]["text"])
        wf_ids = {w["id"] for w in wf_payload["workflows"]}
        self.assertIn("antigravity_pexels_shorts", wf_ids)
        self.assertIn("antigravity_pixabay_landscape", wf_ids)


if __name__ == "__main__":
    unittest.main()
