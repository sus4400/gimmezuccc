"""Unit & local HTTP tests for app.services.webhook."""

from __future__ import annotations

import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from app.models.workflow_schema import InboundWebhook, WebhookTarget
from app.services import webhook as webhook_service


class TestWebhookService(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._storage_patch = mock.patch(
            "app.services.webhook._webhooks_dir",
            return_value=Path(self._tmp.name),
        )
        self._storage_patch.start()

    def tearDown(self):
        self._storage_patch.stop()
        self._tmp.cleanup()

    def test_outbound_crud_and_event_matching(self):
        target = WebhookTarget(
            id="local_n8n",
            name="Local n8n",
            url="http://127.0.0.1:5678/webhook/test",
            events=["workflow.*", "task.failed"],
            secret="my-secret",
        )
        webhook_service.upsert_outbound_target(target)
        loaded = webhook_service.get_outbound_target("local_n8n")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.url, target.url)
        self.assertTrue(webhook_service.event_matches(loaded.events, "workflow.completed"))
        self.assertTrue(webhook_service.event_matches(loaded.events, "task.failed"))
        self.assertFalse(webhook_service.event_matches(loaded.events, "task.started"))
        self.assertTrue(webhook_service.delete_outbound_target("local_n8n"))
        self.assertIsNone(webhook_service.get_outbound_target("local_n8n"))

    def test_discord_and_telegram_formatting(self):
        discord_target = WebhookTarget(
            id="disc",
            name="Discord",
            url="https://discord.com/api/webhooks/1/abc",
            format="discord",
        )
        d_payload = webhook_service.format_outbound_payload(
            discord_target,
            "workflow.completed",
            {"run_id": "run-1", "videos": ["d:/out/final-1.mp4"]},
        )
        self.assertIn("embeds", d_payload)
        self.assertEqual(d_payload["embeds"][0]["title"], "Event: workflow.completed")

        tg_target = WebhookTarget(
            id="tg",
            name="Telegram",
            url="https://api.telegram.org/bot123/sendMessage",
            format="telegram",
            telegram_chat_id="99999",
        )
        t_payload = webhook_service.format_outbound_payload(
            tg_target,
            "workflow.failed",
            {"run_id": "run-2", "error": "boom"},
        )
        self.assertEqual(t_payload["chat_id"], "99999")
        self.assertIn("boom", t_payload["text"])

    def test_real_local_http_delivery_with_retry_and_hmac(self):
        received: list[dict] = []
        attempts = {"count": 0}

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                attempts["count"] += 1
                received.append(
                    {
                        "event": self.headers.get("X-MPT-Event"),
                        "sig": self.headers.get("X-MPT-Signature"),
                        "body": body,
                    }
                )
                # Fail first attempt, succeed on retry
                status = 500 if attempts["count"] == 1 else 200
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format, *args):
                return

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            target = WebhookTarget(
                id="local_srv",
                name="Local Test Server",
                url=f"http://127.0.0.1:{port}/hook",
                secret="topsecret",
                max_retries=2,
            )
            record = webhook_service.deliver_to_target(
                target,
                "workflow.completed",
                {"run_id": "run-abc", "status": "completed"},
                retry_delays=(0.01, 0.01),
            )
            self.assertEqual(record.status, "success")
            self.assertEqual(record.status_code, 200)
            self.assertEqual(record.attempts, 2)
            self.assertEqual(len(received), 2)
            expected_sig = webhook_service.sign_payload("topsecret", received[-1]["body"])
            self.assertEqual(received[-1]["sig"], expected_sig)
            self.assertEqual(received[-1]["event"], "workflow.completed")

            logs = webhook_service.list_delivery_records(limit=10)
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].delivery_id, record.delivery_id)
        finally:
            server.shutdown()
            server.server_close()

    def test_inbound_mapping_and_secret_verification(self):
        hook = InboundWebhook(
            id="rss_hook",
            name="RSS Stock Video",
            workflow_id="antigravity_pexels_shorts",
            secret="hook-secret",
            field_mapping={
                "video_subject": "$.entry.title",
                "video_script": "$.entry.summary",
                "video_terms": "$.entry.tags",
            },
            default_inputs={"video_source": "pexels"},
            idempotency_field="$.entry.id",
        )
        webhook_service.upsert_inbound_hook(hook)
        self.assertTrue(webhook_service.verify_inbound_secret(hook, "hook-secret"))
        self.assertFalse(webhook_service.verify_inbound_secret(hook, "wrong"))

        inputs, idem = webhook_service.map_inbound_payload(
            hook,
            {
                "entry": {
                    "id": "post-42",
                    "title": "Ocean Waves",
                    "summary": "Calm waves relax the mind.",
                    "tags": ["ocean", "beach"],
                }
            },
        )
        self.assertEqual(inputs["video_subject"], "Ocean Waves")
        self.assertEqual(inputs["video_script"], "Calm waves relax the mind.")
        self.assertEqual(inputs["video_terms"], ["ocean", "beach"])
        self.assertEqual(inputs["video_source"], "pexels")
        self.assertEqual(idem, "hook:rss_hook:post-42")


if __name__ == "__main__":
    unittest.main()
