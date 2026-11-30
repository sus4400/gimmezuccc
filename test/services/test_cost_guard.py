"""Unit tests for app.services.cost_guard (zero-cost & stock-only policy)."""

from __future__ import annotations

import unittest

from app.services import cost_guard


class TestCostGuard(unittest.TestCase):
    def test_free_only_allows_antigravity_pexels_stock_flow(self):
        params = {
            "video_subject": "Morning coffee routine",
            "video_script": "Start your day calm and focused.",
            "video_terms": ["coffee pouring", "morning sunlight"],
            "video_source": "pexels",
            "voice_name": "en-US-AriaNeural-Female",
            "bgm_type": "random",
            "bgm_volume": 0.2,
            "subtitle_enabled": True,
        }
        # Even if config has a paid LLM configured, pre-supplied script & terms bypass it
        report = cost_guard.enforce_cost_policy(
            params,
            cost_policy="free_only",
            app_settings={"llm_provider": "openai", "openai_base_url": "https://api.openai.com/v1"},
        )
        self.assertTrue(report.allowed)
        self.assertFalse(report.requires_approval)
        tiers = {s.stage: s.tier for s in report.stages}
        self.assertEqual(tiers["script"], "bypassed")
        self.assertEqual(tiers["terms"], "bypassed")
        self.assertEqual(tiers["materials"], "free_stock")
        self.assertEqual(tiers["audio"], "free_local")

    def test_free_only_allows_pixabay_and_local_tts(self):
        params = {
            "video_subject": "Nature documentary",
            "video_script": "Forests cover a third of Earth.",
            "video_terms": ["green forest", "waterfall"],
            "video_source": "pixabay",
            "voice_name": "kokoro:af_heart-Female",
            "bgm_type": "none",
            "bgm_volume": 0.0,
        }
        report = cost_guard.enforce_cost_policy(params, cost_policy="free_only")
        self.assertTrue(report.allowed)

    def test_free_only_blocks_ai_video_sources(self):
        for ai_source in ("wavespeed", "volcengine_seedance", "loomloom", "ofox", "useapi", "openai_image"):
            params = {
                "video_subject": "Test",
                "video_script": "Hello world.",
                "video_terms": ["city"],
                "video_source": ai_source,
                "voice_name": "en-US-AriaNeural-Female",
            }
            with self.assertRaises(cost_guard.CostPolicyViolation) as ctx:
                cost_guard.enforce_cost_policy(params, cost_policy="free_only")
            self.assertIn(ai_source, str(ctx.exception))

    def test_free_only_blocks_paid_llm_when_script_missing_but_allows_ollama(self):
        params = {
            "video_subject": "Space facts",
            "video_script": "",
            "video_terms": [],
            "video_source": "pexels",
            "voice_name": "en-US-AriaNeural-Female",
        }
        with self.assertRaises(cost_guard.CostPolicyViolation):
            cost_guard.enforce_cost_policy(
                params,
                cost_policy="free_only",
                app_settings={"llm_provider": "openai", "openai_base_url": ""},
            )

        ollama_report = cost_guard.enforce_cost_policy(
            params,
            cost_policy="free_only",
            app_settings={"llm_provider": "ollama"},
        )
        self.assertTrue(ollama_report.allowed)

        loopback_report = cost_guard.enforce_cost_policy(
            params,
            cost_policy="free_only",
            app_settings={
                "llm_provider": "openai",
                "openai_base_url": "http://127.0.0.1:11434/v1",
            },
        )
        self.assertTrue(loopback_report.allowed)

    def test_free_only_blocks_paid_tts_and_paid_bgm(self):
        params = {
            "video_subject": "Test",
            "video_script": "Hello",
            "video_terms": ["sky"],
            "video_source": "pexels",
            "voice_name": "elevenlabs:voice123",
            "bgm_type": "sonilo",
            "bgm_volume": 0.3,
        }
        evaluation = cost_guard.evaluate_cost(params, cost_policy="free_only")
        self.assertFalse(evaluation.allowed)
        self.assertEqual(len(evaluation.violations), 2)

    def test_confirm_paid_flags_approval_instead_of_blocking(self):
        params = {
            "video_subject": "Test",
            "video_script": "Hello",
            "video_terms": ["sky"],
            "video_source": "wavespeed",
            "voice_name": "en-US-AriaNeural-Female",
        }
        evaluation = cost_guard.evaluate_cost(params, cost_policy="confirm_paid")
        self.assertTrue(evaluation.allowed)
        self.assertTrue(evaluation.requires_approval)


if __name__ == "__main__":
    unittest.main()
