"""Integration tests for FastAPI workflow/webhook routes and CLI subcommands."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import cli
from app.asgi import app


class TestWorkflowApiAndCli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "workflows" / "templates").mkdir(parents=True, exist_ok=True)
        (root / "workflows" / "runs").mkdir(parents=True, exist_ok=True)
        (root / "webhooks").mkdir(parents=True, exist_ok=True)
        self._patches = [
            mock.patch("app.services.workflow._workflows_root", return_value=root / "workflows"),
            mock.patch("app.services.webhook._webhooks_dir", return_value=root / "webhooks"),
        ]
        for p in self._patches:
            p.start()
        self.client = TestClient(app)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_rest_workflows_and_inbound_webhook_dry_run(self):
        resp = self.client.get("/api/v1/workflows")
        self.assertEqual(resp.status_code, 200)
        workflows = resp.json()["data"]["workflows"]
        ids = {w["id"] for w in workflows}
        self.assertIn("antigravity_pexels_shorts", ids)

        # Register inbound webhook
        create_hook = self.client.post(
            "/api/v1/webhooks/in",
            json={
                "id": "n8n_stock",
                "name": "n8n Stock Trigger",
                "workflow_id": "antigravity_pexels_shorts",
                "secret": "local-secret",
                "field_mapping": {
                    "video_subject": "$.title",
                    "video_script": "$.script",
                    "video_terms": "$.terms",
                },
                "cost_policy": "free_only",
            },
        )
        self.assertEqual(create_hook.status_code, 200)
        self.assertEqual(create_hook.json()["data"]["secret"], "***")

        # Wrong secret -> 401
        bad_auth = self.client.post(
            "/api/v1/webhooks/in/n8n_stock?dry_run=true",
            headers={"X-Webhook-Secret": "wrong"},
            json={"title": "Test", "script": "Hi", "terms": ["nature"]},
        )
        self.assertEqual(bad_auth.status_code, 401)

        # Valid secret -> dry_run succeeds with free_only stock report
        good_resp = self.client.post(
            "/api/v1/webhooks/in/n8n_stock?dry_run=true",
            headers={"X-Webhook-Secret": "local-secret"},
            json={
                "title": "Mountain Calm",
                "script": "Breathe in the crisp mountain air.",
                "terms": ["mountain", "sunrise"],
            },
        )
        self.assertEqual(good_resp.status_code, 200)
        data = good_resp.json()["data"]
        self.assertTrue(data["dry_run"])
        self.assertTrue(data["allowed"])

        # Attempting AI source under free_only -> 403
        blocked = self.client.post(
            "/api/v1/workflows/antigravity_pexels_shorts/run",
            json={
                "inputs": {
                    "video_subject": "AI blocked",
                    "video_script": "Hi",
                    "video_terms": ["city"],
                    "video_source": "wavespeed",
                },
                "dry_run": False,
            },
        )
        self.assertEqual(blocked.status_code, 403)

    def test_cli_workflow_list_and_dry_run(self):
        with mock.patch("builtins.print") as mocked_print:
            code = cli.run_cli(["workflow", "list"])
            self.assertEqual(code, 0)
            payload = json.loads(mocked_print.call_args[0][0])
            self.assertTrue(any(w["id"] == "antigravity_pexels_shorts" for w in payload))

        with mock.patch("builtins.print") as mocked_print:
            code = cli.run_cli(
                [
                    "workflow",
                    "run",
                    "antigravity_pixabay_landscape",
                    "--subject",
                    "Ocean",
                    "--script",
                    "Deep blue sea.",
                    "--terms",
                    "ocean,waves",
                    "--dry-run",
                ]
            )
            self.assertEqual(code, 0)
            payload = json.loads(mocked_print.call_args[0][0])
            self.assertTrue(payload["allowed"])
            self.assertEqual(payload["resolved_inputs"]["video_source"], "pixabay")


if __name__ == "__main__":
    unittest.main()
