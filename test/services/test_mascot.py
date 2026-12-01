"""Unit tests for app.services.mascot (flood-fill transparency, slicing, speech envelope, overlay)."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image, ImageDraw

from app.services import mascot
from app.utils import utils


class TestMascotService(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._patch = mock.patch(
            "app.services.mascot.mascots_root",
            return_value=self.root / "mascots",
        )
        self._patch.start()
        (self.root / "mascots").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def test_floodfill_removes_exterior_white_but_preserves_interior_white(self):
        img = Image.new("RGB", (120, 120), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        # Dark navy torso with an interior pure-white shirt collar
        draw.rectangle([20, 20, 100, 100], fill=(30, 45, 75))
        draw.rectangle([45, 35, 75, 65], fill=(255, 255, 255))

        out = mascot.remove_white_background_floodfill(img, feather_px=0.0)
        arr = np.array(out)
        # Exterior corner is fully transparent
        self.assertEqual(arr[5, 5, 3], 0)
        # Interior white collar remains fully opaque
        self.assertEqual(arr[50, 60, 3], 255)

    def test_slice_three_pose_sheet_and_build_overlay_clip(self):
        sheet = Image.new("RGB", (600, 240), (255, 255, 255))
        draw = ImageDraw.Draw(sheet)
        # 3 distinct poses with generous whitespace
        draw.rectangle([40, 40, 140, 220], fill=(40, 60, 100))
        draw.rectangle([250, 40, 350, 220], fill=(60, 120, 90))
        draw.rectangle([460, 40, 560, 220], fill=(140, 80, 50))
        sheet_path = self.root / "sheet.png"
        sheet.save(sheet_path)

        saved = mascot.slice_three_pose_sheet(sheet_path, "test_geo", display_name="Test Geo")
        self.assertEqual(set(saved.keys()), {"idle", "explaining", "hook"})
        packs = mascot.list_mascots()
        self.assertEqual(len(packs), 1)
        self.assertEqual(packs[0]["name"], "test_geo")

        # Generate a 2-second test audio WAV (1s tone + 1s silence)
        ffmpeg = utils.get_ffmpeg_binary()
        wav_path = self.root / "voice.wav"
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
                "sine=frequency=440:duration=1.0",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=16000:cl=mono:d=1.0",
                "-filter_complex",
                "[0:a][1:a]concat=n=2:v=0:a=1[a]",
                "-map",
                "[a]",
                str(wav_path),
            ],
            check=True,
            capture_output=True,
        )

        env = mascot.analyze_audio_speech_envelope(str(wav_path))
        self.assertGreater(float(np.max(env[:10])), 0.5)
        self.assertLess(float(np.min(env[-4:])), 0.1)

        clip = mascot.build_mascot_overlay_clip(
            audio_path=str(wav_path),
            video_size=(1280, 720),
            duration=2.0,
            mascot_name="test_geo",
            mode="always",
            position="bottom-right",
            scale=0.25,
            hook_seconds=0.8,
        )
        try:
            frame_hook = clip.get_frame(0.5)
            frame_explain = clip.get_frame(1.1)
            self.assertEqual(frame_hook.ndim, 3)
            self.assertEqual(frame_explain.shape, frame_hook.shape)
            self.assertIsNotNone(clip.mask)
            mask_mid = clip.mask.get_frame(0.5)
            mask_rest = clip.mask.get_frame(1.6)
            self.assertGreater(float(np.max(mask_mid)), 0.5)
            # Bottom row of the overlay stays flush-opaque both while speaking and at rest
            self.assertGreater(float(np.max(mask_mid[-1, :])), 0.5)
            self.assertGreater(float(np.max(mask_rest[-1, :])), 0.5)
            pos_x, pos_y = clip.pos(0.5)
            self.assertEqual(pos_y + frame_hook.shape[0], 720)
            self.assertGreater(pos_x, 1280 // 2)
        finally:
            clip.close()

        # Verify bottom-center and bottom-left coordinate boundaries
        clip_center = mascot.build_mascot_overlay_clip(
            audio_path=str(wav_path),
            video_size=(1080, 1920),
            duration=2.0,
            mascot_name="test_geo",
            mode="always",
            position="bottom-center",
            scale=0.25,
            hook_seconds=0.8,
        )
        clip_left = mascot.build_mascot_overlay_clip(
            audio_path=str(wav_path),
            video_size=(1080, 1920),
            duration=2.0,
            mascot_name="test_geo",
            mode="always",
            position="bottom-left",
            scale=0.25,
            hook_seconds=0.8,
        )
        try:
            cx, cy = clip_center.pos(0.5)
            lx, ly = clip_left.pos(0.5)
            ch, cw = clip_center.get_frame(0.5).shape[:2]
            self.assertEqual(cy + ch, 1920)
            self.assertEqual(ly + ch, 1920)
            self.assertAlmostEqual(cx + cw / 2.0, 540.0, delta=6.0)
            self.assertLess(lx, cx)
        finally:
            clip_center.close()
            clip_left.close()

    def test_periodic_mode_visibility_windows(self):
        self.assertGreater(
            mascot._visibility_progress(5.0, 120.0, mode="periodic", hook_seconds=6.0),
            0.9,
        )
        self.assertEqual(
            mascot._visibility_progress(25.0, 120.0, mode="periodic", hook_seconds=6.0),
            0.0,
        )
        self.assertGreater(
            mascot._visibility_progress(50.0, 120.0, mode="periodic", hook_seconds=6.0),
            0.9,
        )

    def test_mascot_enabled_on_off_toggle(self):
        # Install a sample pack in the temp mascots root
        pack = self.root / "mascots" / "professor_geo"
        pack.mkdir(parents=True, exist_ok=True)
        Image.new("RGBA", (64, 64), (30, 45, 75, 255)).save(pack / "idle.png")

        # Explicit OFF overrides even a populated mascot_name
        self.assertEqual(
            mascot.resolve_active_mascot_name(False, "professor_geo"), ""
        )
        # Explicit ON with empty name falls back to the first installed pack
        self.assertEqual(
            mascot.resolve_active_mascot_name(True, ""), "professor_geo"
        )
        # Explicit ON with explicit name honors that name
        self.assertEqual(
            mascot.resolve_active_mascot_name(True, "professor_geo"), "professor_geo"
        )
        # Omitted (None) keeps backward-compatible auto behavior
        self.assertEqual(
            mascot.resolve_active_mascot_name(None, "professor_geo"), "professor_geo"
        )
        self.assertEqual(mascot.resolve_active_mascot_name(None, ""), "")


if __name__ == "__main__":
    unittest.main()
