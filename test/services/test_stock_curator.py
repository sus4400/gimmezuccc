"""Unit tests for app.services.stock_curator (multi-platform search, scoring, contact sheets, materialization)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app import mcp_server
from app.models.schema import VideoAspect
from app.services import stock_curator


class TestStockCurator(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._patches = [
            mock.patch(
                "app.services.stock_curator._curation_root",
                return_value=self.root / "curation",
            ),
            mock.patch(
                "app.services.stock_curator._photo_cache_dir",
                return_value=self.root / "cache_photos",
            ),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_quality_scoring_prefers_matching_aspect_high_res_and_relevant_tags(self):
        good = stock_curator.score_candidate(
            width=1080,
            height=1920,
            media_type="video",
            duration=12,
            tags=["business", "office", "meeting"],
            description="corporate business team meeting",
            search_term="business meeting",
            subject="business growth",
            video_aspect=VideoAspect.portrait,
        )
        poor = stock_curator.score_candidate(
            width=640,
            height=360,
            media_type="video",
            duration=2,
            tags=["cat", "funny"],
            description="sleeping kitten",
            search_term="business meeting",
            subject="business growth",
            video_aspect=VideoAspect.portrait,
        )
        self.assertGreater(good, poor + 35)

    def test_multi_platform_parallel_search_builds_contact_sheet_and_session(self):
        def fake_search_single(source, term, **kwargs):
            return [
                {
                    "source": source,
                    "media_type": "photo" if source.endswith("_photo") else "video",
                    "asset_id": f"{source}-{term}-1",
                    "search_term": term,
                    "download_url": f"https://example.com/{source}/{term}.{'jpg' if source.endswith('_photo') else 'mp4'}",
                    "thumbnail_url": f"https://example.com/{source}/{term}_thumb.jpg",
                    "width": 1080,
                    "height": 1920,
                    "duration": 0.0 if source.endswith("_photo") else 10.0,
                    "tags": [term, "business"],
                    "description": f"{term} scene",
                    "creator": "creator",
                    "source_page": "https://example.com/page",
                }
            ]

        def fake_download_thumb(url, dest: Path) -> bool:
            Image.new("RGB", (200, 320), (80, 120, 180)).save(dest, format="JPEG")
            return True

        with (
            mock.patch(
                "app.services.stock_curator._search_single",
                side_effect=fake_search_single,
            ),
            mock.patch(
                "app.services.stock_curator._download_thumbnail",
                side_effect=fake_download_thumb,
            ),
        ):
            session = stock_curator.search_stock_media(
                search_terms=["office", "skyline"],
                video_subject="Business Systems",
                sources=["pixabay_video", "pixabay_photo", "pexels_video"],
                video_aspect="9:16",
                max_candidates=12,
                build_sheets=True,
            )

        self.assertEqual(len(session["sources_queried"]), 3)
        self.assertEqual(session["candidate_count"] if "candidate_count" in session else len(session["candidates"]), 6)
        self.assertEqual(len(session["contact_sheets"]), 1)
        sheet_path = Path(session["contact_sheets"][0])
        self.assertTrue(sheet_path.is_file())
        with Image.open(sheet_path) as sheet_img:
            self.assertGreater(sheet_img.width, 500)
            self.assertGreater(sheet_img.height, 400)

        reloaded = stock_curator.load_curation_session(session["session_id"])
        self.assertIsNotNone(reloaded)
        self.assertEqual(len(reloaded["candidates"]), 6)

    def test_materialize_preserves_selected_order_for_mixed_video_and_photo(self):
        fake_vid = self.root / "vid1.mp4"
        fake_vid.write_bytes(b"mp4-video")
        fake_jpg = self.root / "pic2.jpg"
        Image.new("RGB", (600, 900), (100, 100, 100)).save(fake_jpg, format="JPEG")
        fake_zoom_mp4 = self.root / "pic2_zoom.mp4"
        fake_zoom_mp4.write_bytes(b"mp4-zoomed-photo")

        session_dir = self.root / "curation" / "cur-test123"
        session_dir.mkdir(parents=True, exist_ok=True)
        session_payload = {
            "session_id": "cur-test123",
            "video_subject": "Business",
            "search_terms": ["office"],
            "video_aspect": "9:16",
            "candidates": [
                {
                    "candidate_id": 1,
                    "source": "pixabay_video",
                    "media_type": "video",
                    "download_url": "https://example.com/v1.mp4",
                },
                {
                    "candidate_id": 2,
                    "source": "pixabay_photo",
                    "media_type": "photo",
                    "download_url": "https://example.com/p2.jpg",
                },
            ],
        }
        (session_dir / "session.json").write_text(
            json.dumps(session_payload), encoding="utf-8"
        )

        with (
            mock.patch("app.services.material.save_video", return_value=str(fake_vid)),
            mock.patch(
                "app.services.stock_curator._download_stock_photo",
                return_value=str(fake_jpg),
            ),
            mock.patch(
                "app.services.video.render_image_zoom_video",
                return_value=str(fake_zoom_mp4),
            ),
        ):
            # Request photo #2 BEFORE video #1 to verify exact curated ordering
            files = stock_curator.materialize_curated_selection(
                session_id="cur-test123",
                selected_ids=[2, 1],
                clip_duration=5,
            )

        self.assertEqual(files, [str(fake_zoom_mp4), str(fake_vid)])

    def test_mcp_exposes_search_and_curated_render_tools(self):
        tools_resp = mcp_server.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("mpt_search_stock_media", names)
        self.assertIn("mpt_render_curated_video", names)

    def test_ai_tag_filter_and_zero_key_sources_registered(self):
        self.assertTrue(stock_curator._has_ai_tag(["ai generated", "coins"]))
        self.assertTrue(stock_curator._has_ai_tag([], "Created with Midjourney"))
        self.assertFalse(stock_curator._has_ai_tag(["finance", "office", "real"]))

        sources = stock_curator.get_configured_stock_sources()
        self.assertIn("openverse_photo", sources)
        self.assertIn("wikimedia_video", sources)


if __name__ == "__main__":
    unittest.main()
