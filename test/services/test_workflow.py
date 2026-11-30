"""Unit tests for app.services.workflow (stock templates, checkpoints, approval, resume, inbox)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.models.workflow_schema import (
    WorkflowResumeRequest,
    WorkflowRunRequest,
    WorkflowStep,
    WorkflowTemplate,
)
from app.services import cost_guard, workflow as workflow_service


class TestWorkflowService(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._patches = [
            mock.patch("app.services.workflow._workflows_root", return_value=root / "workflows"),
            mock.patch("app.services.workflow._inbox_dir", return_value=root / "inbox"),
            mock.patch("app.services.workflow._exports_dir", return_value=root / "exports"),
            mock.patch("app.services.webhook.emit_event", return_value=0),
        ]
        for p in self._patches:
            p.start()
        (root / "workflows" / "templates").mkdir(parents=True, exist_ok=True)
        (root / "workflows" / "runs").mkdir(parents=True, exist_ok=True)
        (root / "inbox").mkdir(parents=True, exist_ok=True)
        (root / "exports").mkdir(parents=True, exist_ok=True)
        self.root = root

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_starter_templates_are_stock_only_and_free(self):
        templates = workflow_service.list_templates()
        ids = {t.id for t in templates}
        self.assertIn("antigravity_pexels_shorts", ids)
        self.assertIn("antigravity_pixabay_landscape", ids)
        self.assertIn("antigravity_curated_multistock", ids)
        self.assertIn("inbox_stock_batch", ids)
        for tpl in templates:
            self.assertEqual(tpl.cost_policy, "free_only")
            self.assertIn(tpl.defaults["video_source"], ("pexels", "pixabay", "multi_stock"))

    def test_dry_run_and_cost_policy_enforcement(self):
        dry_ok = workflow_service.start_workflow_run(
            "antigravity_pexels_shorts",
            WorkflowRunRequest(
                inputs={
                    "video_subject": "Coffee",
                    "video_script": "Drink good coffee.",
                    "video_terms": ["coffee", "cafe"],
                },
                dry_run=True,
            ),
        )
        self.assertTrue(dry_ok["dry_run"])
        self.assertTrue(dry_ok["allowed"])

        # Attempting to use an AI video generator under free_only must be blocked
        with self.assertRaises(cost_guard.CostPolicyViolation):
            workflow_service.start_workflow_run(
                "antigravity_pexels_shorts",
                WorkflowRunRequest(
                    inputs={
                        "video_subject": "Coffee",
                        "video_script": "Drink good coffee.",
                        "video_terms": ["coffee"],
                        "video_source": "wavespeed",
                    },
                    dry_run=False,
                ),
                background=False,
            )

    def test_full_execution_checkpoint_resume_and_export(self):
        fake_audio = self.root / "audio.mp3"
        fake_audio.write_bytes(b"ID3-audio")
        fake_sub = self.root / "sub.srt"
        fake_sub.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
        fake_video = self.root / "final-1.mp4"
        fake_video.write_bytes(b"mp4-bytes")

        call_counts = {"audio": 0, "render": 0}

        def fake_audio_fn(task_id, params, script):
            call_counts["audio"] += 1
            return str(fake_audio), 5.0, None

        def fake_render_fn(task_id, params, materials, audio_file, subtitle_path, audio_duration):
            call_counts["render"] += 1
            if call_counts["render"] == 1:
                raise RuntimeError("transient ffmpeg failure")
            return [str(fake_video)], [str(fake_video)], []

        tpl = WorkflowTemplate(
            id="checkpoint_flow",
            name="Checkpoint Flow",
            cost_policy="free_only",
            defaults={"video_source": "pexels", "voice_name": "en-US-AriaNeural-Female"},
            steps=[
                WorkflowStep(id="script", type="script"),
                WorkflowStep(id="terms", type="terms"),
                WorkflowStep(id="audio", type="audio"),
                WorkflowStep(id="subtitle", type="subtitle"),
                WorkflowStep(id="materials", type="materials"),
                WorkflowStep(id="render", type="render"),
                WorkflowStep(id="export", type="export_files", enabled=True),
            ],
        )
        workflow_service.save_template(tpl)

        with (
            mock.patch("app.services.task.save_script_data"),
            mock.patch("app.services.task.generate_audio", side_effect=fake_audio_fn),
            mock.patch("app.services.task.generate_subtitle", return_value=str(fake_sub)),
            mock.patch("app.services.task.get_video_materials", return_value=["clip1.mp4"]),
            mock.patch("app.services.task.generate_final_videos", side_effect=fake_render_fn),
        ):
            first = workflow_service.start_workflow_run(
                "checkpoint_flow",
                WorkflowRunRequest(
                    inputs={
                        "video_subject": "Sunrise",
                        "video_script": "Watch the sunrise.",
                        "video_terms": ["sunrise", "mountains"],
                    },
                    idempotency_key="idem-1",
                ),
                background=False,
            )
            self.assertEqual(first["status"], "failed")
            self.assertEqual(call_counts["audio"], 1)
            self.assertEqual(call_counts["render"], 1)

            # Resume from checkpoint: must NOT re-run audio, only render + export
            resumed = workflow_service.resume_workflow_run(
                first["run_id"],
                WorkflowResumeRequest(),
                background=False,
            )
            self.assertEqual(resumed.status, "completed")
            self.assertEqual(call_counts["audio"], 1)
            self.assertEqual(call_counts["render"], 2)
            self.assertTrue(resumed.artifacts.get("exported_files"))
            for exported in resumed.artifacts["exported_files"]:
                self.assertTrue(Path(exported).is_file())

            # Idempotency dedup returns the completed run without re-running
            dup = workflow_service.start_workflow_run(
                "checkpoint_flow",
                WorkflowRunRequest(
                    inputs={
                        "video_subject": "Sunrise",
                        "video_script": "Watch the sunrise.",
                        "video_terms": ["sunrise"],
                    },
                    idempotency_key="idem-1",
                ),
                background=False,
            )
            self.assertTrue(dup["deduplicated"])
            self.assertEqual(dup["run_id"], first["run_id"])

    def test_approval_gate_pauses_and_continues_after_approve(self):
        tpl = WorkflowTemplate(
            id="gated_flow",
            name="Gated Flow",
            cost_policy="free_only",
            defaults={"video_source": "pexels"},
            steps=[
                WorkflowStep(id="script", type="script"),
                WorkflowStep(id="gate", type="approval_gate", params={"message": "Review script"}),
                WorkflowStep(id="terms", type="terms"),
            ],
        )
        workflow_service.save_template(tpl)

        with mock.patch("app.services.task.save_script_data"):
            started = workflow_service.start_workflow_run(
                "gated_flow",
                WorkflowRunRequest(
                    inputs={
                        "video_subject": "Gated",
                        "video_script": "Script text",
                        "video_terms": ["nature"],
                    }
                ),
                background=False,
            )
            self.assertEqual(started["status"], "waiting_approval")

            approved = workflow_service.approve_workflow_run(
                started["run_id"], background=False
            )
            self.assertEqual(approved.status, "completed")
            self.assertEqual(approved.artifacts["terms"], ["nature"])

    def test_inbox_watcher_processes_json_and_moves_to_processed(self):
        inbox_wf_dir = self.root / "inbox" / "inbox_stock_batch"
        inbox_wf_dir.mkdir(parents=True, exist_ok=True)
        job_file = inbox_wf_dir / "job1.json"
        job_file.write_text(
            json.dumps(
                {
                    "video_subject": "City Night",
                    "video_script": "Neon lights shine over the city.",
                    "video_terms": ["city night", "neon street"],
                    "video_source": "pexels",
                }
            ),
            encoding="utf-8",
        )

        with mock.patch(
            "app.services.workflow.start_workflow_run",
            return_value={"run_id": "run-inbox1", "status": "queued"},
        ) as mocked_start:
            results = workflow_service.process_inbox_once()
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["run_id"], "run-inbox1")
            mocked_start.assert_called_once()
            self.assertFalse(job_file.exists())
            self.assertTrue((inbox_wf_dir / "processed" / "job1.json").is_file())


if __name__ == "__main__":
    unittest.main()
