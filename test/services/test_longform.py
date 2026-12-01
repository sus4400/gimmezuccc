"""Unit & real FFmpeg integration tests for app.services.longform and 1080p photo pre-scaling."""

from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app import mcp_server
from app.services import longform, stock_curator
from app.utils import utils


class TestLongformStitcher(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_sample_mp4(self, name: str, duration: float = 1.0, color: str = "blue") -> Path:
        ffmpeg = utils.get_ffmpeg_binary()
        out = self.root / name
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=640x360:d={duration}:r=30",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(out),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        return out

    def test_lossless_chapter_stitch_and_youtube_timestamps(self):
        ch1 = self._make_sample_mp4("ch1.mp4", duration=1.5, color="navy")
        ch2 = self._make_sample_mp4("ch2.mp4", duration=2.0, color="darkgreen")
        out_dir = self.root / "out"

        with mock.patch("app.services.webhook.emit_event", return_value=0):
            result = longform.stitch_chapters(
                chapters=[
                    {"title": "Intro", "video_path": str(ch1)},
                    {"title": "Core Strategy", "video_path": str(ch2)},
                ],
                output_name="finance_longform",
                output_dir=str(out_dir),
                bgm_type="none",
            )

        out_mp4 = Path(result["output_video"])
        self.assertTrue(out_mp4.is_file())
        self.assertGreater(out_mp4.stat().st_size, 0)
        self.assertGreaterEqual(result["total_duration_seconds"], 3.0)
        self.assertEqual(result["chapter_count"], 2)
        self.assertEqual(result["youtube_chapters"][0], "00:00 Intro")
        self.assertTrue(result["youtube_chapters"][1].endswith("Core Strategy"))
        self.assertTrue(Path(result["youtube_chapters_file"]).is_file())
        self.assertTrue(Path(result["manifest_file"]).is_file())

    def test_stitch_chapters_rejects_mismatched_resolutions(self):
        ch_landscape = self.root / "ch_landscape.mp4"
        ch_portrait = self.root / "ch_portrait.mp4"
        ffmpeg = utils.get_ffmpeg_binary()
        for path, size in ((ch_landscape, "320x180"), (ch_portrait, "180x320")):
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c=blue:s={size}:d=1:r=24",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=44100:cl=stereo:d=1",
                    "-shortest",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(path),
                ],
                check=True,
                capture_output=True,
            )
        with self.assertRaises(ValueError):
            longform.stitch_chapters(
                chapters=[
                    {"title": "A", "video_path": str(ch_landscape)},
                    {"title": "B", "video_path": str(ch_portrait)},
                ],
                output_name="mismatch_test",
                output_dir=str(self.root / "out_mismatch"),
            )

    def test_download_stock_photo_prescales_4k_to_1080p_margin(self):
        buf = io.BytesIO()
        Image.new("RGB", (4000, 6000), (40, 80, 120)).save(buf, format="JPEG")
        raw_bytes = buf.getvalue()

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size):
                yield raw_bytes

        with (
            mock.patch(
                "app.services.stock_curator._photo_cache_dir",
                return_value=self.root / "photos",
            ),
            mock.patch("requests.get", return_value=_FakeResp()),
        ):
            (self.root / "photos").mkdir(parents=True, exist_ok=True)
            saved = stock_curator._download_stock_photo(
                "https://example.com/big_photo.jpg", max_long_edge=2304
            )
            with Image.open(saved) as img:
                self.assertLessEqual(max(img.width, img.height), 2304)
                self.assertEqual(img.height, 2304)

    def test_mcp_exposes_stitch_chapters(self):
        resp = mcp_server.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        names = {t["name"] for t in resp["result"]["tools"]}
        self.assertIn("mpt_stitch_chapters", names)


if __name__ == "__main__":
    unittest.main()
