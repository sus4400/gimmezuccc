"""Audio-reactive multi-state PNGTuber mascot overlay engine.

Supports multiple mascot packs under `storage/mascots/<name>/`:
  - `idle.png`       (required): calm pose shown during narration pauses
  - `explaining.png` (optional, falls back to idle): speaking/gesturing pose
  - `hook.png`       (optional, falls back to explaining): opening hook pose

Modes:
  - `always`:   PNGTuber mode (stays in corner, switches idle/explaining/hook
                with narration audio loudness + subtle lively vertical bounce).
  - `periodic`: Documentary mode (slides in for opening hook, periodic check-ins,
                and outro, leaving full-screen footage clean in between).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

import numpy as np
from loguru import logger
from moviepy import VideoClip
from PIL import Image, ImageFilter

from app.utils import utils

_DEFAULT_ENVELOPE_FPS = 12


def mascots_root() -> Path:
    path = Path(utils.storage_dir("mascots", create=True))
    path.mkdir(parents=True, exist_ok=True)
    return path


def list_mascots() -> list[dict[str, Any]]:
    """Return metadata for every valid mascot pack under storage/mascots/."""
    root = mascots_root()
    packs: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        idle = entry / "idle.png"
        if not idle.is_file():
            continue
        states = [
            state
            for state in ("idle", "explaining", "hook", "serious")
            if (entry / f"{state}.png").is_file()
        ]
        meta_path = entry / "mascot.json"
        meta: dict[str, Any] = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        packs.append(
            {
                "name": entry.name,
                "display_name": meta.get("display_name") or entry.name,
                "states": states,
                "path": str(entry),
            }
        )
    return packs


def resolve_mascot_dir(mascot_name: str) -> Path | None:
    cleaned = str(mascot_name or "").strip()
    if not cleaned or any(sep in cleaned for sep in ("/", "\\", "..")):
        return None
    candidate = mascots_root() / cleaned
    if candidate.is_dir() and (candidate / "idle.png").is_file():
        return candidate
    return None


# ---------------------------------------------------------------------------
# Sprite sheet slicer with border flood-fill transparency (preserves white collar/teeth!)
# ---------------------------------------------------------------------------


def remove_white_background_floodfill(
    img: Image.Image, *, white_threshold: int = 248, feather_px: float = 0.8
) -> Image.Image:
    """Remove only exterior connected white background, keeping interior whites intact."""
    rgba = img.convert("RGBA")
    arr = np.array(rgba, dtype=np.uint8)
    h, w, _ = arr.shape

    is_white = (
        (arr[:, :, 0] >= white_threshold)
        & (arr[:, :, 1] >= white_threshold)
        & (arr[:, :, 2] >= white_threshold)
    )
    visited = np.zeros((h, w), dtype=bool)
    bg_mask = np.zeros((h, w), dtype=bool)
    queue: deque[tuple[int, int]] = deque()

    # Seed BFS from all 4 image borders
    for x in range(w):
        for y in (0, h - 1):
            if is_white[y, x] and not visited[y, x]:
                visited[y, x] = True
                queue.append((y, x))
    for y in range(h):
        for x in (0, w - 1):
            if is_white[y, x] and not visited[y, x]:
                visited[y, x] = True
                queue.append((y, x))

    while queue:
        cy, cx = queue.popleft()
        bg_mask[cy, cx] = True
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < h and 0 <= nx < w and not visited[ny, nx] and is_white[ny, nx]:
                visited[ny, nx] = True
                queue.append((ny, nx))

    alpha = np.where(bg_mask, 0, 255).astype(np.uint8)
    alpha_img = Image.fromarray(alpha, mode="L")
    if feather_px > 0:
        # Soften only the exterior silhouette edge by 1px to avoid jagged white halos
        blurred = alpha_img.filter(ImageFilter.GaussianBlur(radius=feather_px))
        alpha_arr = np.minimum(alpha, np.array(blurred, dtype=np.uint8))
        # Darken near-white semi-transparent edge pixels slightly to eliminate white fringe
        fringe = (alpha_arr > 0) & (alpha_arr < 220)
        arr[fringe, :3] = (arr[fringe, :3].astype(np.float32) * 0.78).astype(np.uint8)
        arr[:, :, 3] = alpha_arr
    else:
        arr[:, :, 3] = alpha

    return Image.fromarray(arr, mode="RGBA")


def slice_three_pose_sheet(
    sheet_path: str | Path,
    mascot_name: str,
    *,
    display_name: str | None = None,
    pose_names: tuple[str, str, str] = ("idle", "explaining", "hook"),
) -> dict[str, str]:
    """Split a 3-pose horizontal character sheet into aligned transparent PNG sprites."""
    src = Image.open(sheet_path).convert("RGBA")
    transparent = remove_white_background_floodfill(src)
    arr = np.array(transparent)
    col_has_fg = np.any(arr[:, :, 3] > 20, axis=0)

    # Find horizontal foreground spans (left, center, right poses)
    spans: list[tuple[int, int]] = []
    in_span = False
    start = 0
    for x, active in enumerate(col_has_fg):
        if active and not in_span:
            start = x
            in_span = True
        elif not active and in_span:
            if x - start >= 30:
                spans.append((start, x))
            in_span = False
    if in_span and len(col_has_fg) - start >= 30:
        spans.append((start, len(col_has_fg)))

    if len(spans) != 3:
        # Fallback to equal thirds if poses touch slightly
        third = src.width // 3
        spans = [(0, third), (third, third * 2), (third * 2, src.width)]

    # Crop each pose tightly, then normalize all 3 to identical height anchored at bottom
    cropped: list[Image.Image] = []
    for x0, x1 in spans:
        panel = transparent.crop((x0, 0, x1, transparent.height))
        bbox = panel.getbbox()
        if bbox:
            panel = panel.crop(bbox)
        cropped.append(panel)

    max_w = max(im.width for im in cropped) + 16
    max_h = max(im.height for im in cropped) + 16

    out_dir = mascots_root() / mascot_name
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[str, str] = {}

    for name, pose_img in zip(pose_names, cropped):
        canvas = Image.new("RGBA", (max_w, max_h), (0, 0, 0, 0))
        # Anchor horizontally centered, vertically flush to bottom edge
        paste_x = (max_w - pose_img.width) // 2
        paste_y = max_h - pose_img.height
        canvas.paste(pose_img, (paste_x, paste_y), pose_img)
        target = out_dir / f"{name}.png"
        canvas.save(target, format="PNG", optimize=True)
        saved[name] = str(target)

    meta = {
        "name": mascot_name,
        "display_name": display_name or mascot_name,
        "states": list(pose_names),
        "sprite_size": [max_w, max_h],
    }
    (out_dir / "mascot.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )
    return saved


# ---------------------------------------------------------------------------
# Audio Speech Envelope Analysis
# ---------------------------------------------------------------------------


def analyze_audio_speech_envelope(
    audio_path: str,
    *,
    sample_fps: int = _DEFAULT_ENVELOPE_FPS,
    hangover_seconds: float = 0.22,
) -> np.ndarray:
    """Return a 1D float array (0.0..1.0) at `sample_fps` indicating speech activity."""
    ffmpeg = utils.get_ffmpeg_binary()
    if not ffmpeg or not audio_path or not os.path.isfile(audio_path):
        return np.zeros(1, dtype=np.float32)

    sample_rate = 8000
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(audio_path),
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
        if proc.returncode != 0 or not proc.stdout:
            return np.zeros(1, dtype=np.float32)
    except Exception as exc:
        logger.warning(f"failed to analyze audio envelope for mascot: {exc}")
        return np.zeros(1, dtype=np.float32)

    pcm = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    if pcm.size == 0:
        return np.zeros(1, dtype=np.float32)

    hop = max(1, sample_rate // sample_fps)
    n_frames = max(1, int(math.ceil(pcm.size / hop)))
    rms = np.zeros(n_frames, dtype=np.float32)
    for i in range(n_frames):
        seg = pcm[i * hop : (i + 1) * hop]
        if seg.size:
            rms[i] = float(np.sqrt(np.mean(seg * seg)))

    peak = float(np.percentile(rms, 95)) if rms.size > 4 else float(np.max(rms))
    if peak <= 1e-5:
        return np.zeros(n_frames, dtype=np.float32)

    norm = np.clip(rms / peak, 0.0, 1.0)
    # Apply short hangover smoothing so mouth stays open across brief consonant gaps
    hang_frames = max(1, int(round(hangover_seconds * sample_fps)))
    smoothed = np.copy(norm)
    for i in range(1, n_frames):
        if smoothed[i] < 0.16:
            window_start = max(0, i - hang_frames)
            if np.max(norm[window_start:i]) >= 0.22:
                smoothed[i] = max(smoothed[i], 0.25)
    return smoothed


# ---------------------------------------------------------------------------
# MoviePy Overlay Clip Builder
# ---------------------------------------------------------------------------


def _prepare_pose_arrays(
    mascot_dir: Path, target_height: int
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Load, scale, and add subtle drop shadow to each mascot pose once."""
    pose_files = {
        "idle": mascot_dir / "idle.png",
        "explaining": mascot_dir / "explaining.png",
        "hook": mascot_dir / "hook.png",
    }
    loaded: dict[str, Image.Image] = {}
    for key, path in pose_files.items():
        if path.is_file():
            with Image.open(path) as im:
                loaded[key] = im.convert("RGBA")

    if "idle" not in loaded:
        raise FileNotFoundError(f"mascot pack missing idle.png: {mascot_dir}")
    loaded.setdefault("explaining", loaded["idle"])
    loaded.setdefault("hook", loaded["explaining"])

    prepared: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for key, im in loaded.items():
        scale_ratio = target_height / max(1, im.height)
        new_w = max(2, int(round(im.width * scale_ratio)))
        new_h = max(2, int(round(target_height)))
        resized = im.resize((new_w, new_h), Image.Resampling.LANCZOS)

        # Add subtle soft drop shadow so mascot stands out over bright & dark footage
        pad = 12
        shadow_canvas = Image.new(
            "RGBA", (new_w + pad * 2, new_h + pad * 2), (0, 0, 0, 0)
        )
        alpha = resized.getchannel("A")
        shadow = Image.new("RGBA", resized.size, (0, 0, 0, 110))
        shadow.putalpha(alpha.point(lambda a: int(a * 0.45)))
        shadow_canvas.paste(shadow, (pad + 4, pad + 5), shadow)
        shadow_canvas = shadow_canvas.filter(ImageFilter.GaussianBlur(radius=4))
        shadow_canvas.paste(resized, (pad, pad), resized)

        arr = np.asarray(shadow_canvas, dtype=np.uint8)
        rgb = arr[:, :, :3].copy()
        mask = (arr[:, :, 3].astype(np.float32) / 255.0).copy()
        prepared[key] = (rgb, mask)
    return prepared


def _visibility_progress(
    t: float,
    duration: float,
    *,
    mode: str,
    hook_seconds: float,
    periodic_interval: float = 45.0,
    periodic_show: float = 12.0,
    transition: float = 0.35,
) -> float:
    """Return 0.0 (hidden below frame) to 1.0 (fully visible) with smooth ease-out."""
    def _ease(x: float) -> float:
        x = max(0.0, min(1.0, x))
        return 1.0 - (1.0 - x) ** 3

    if mode == "always":
        if t < transition:
            return _ease(t / max(transition, 1e-3))
        if duration - t < transition:
            return _ease((duration - t) / max(transition, 1e-3))
        return 1.0

    # Periodic documentary mode: show during opening hook, periodic check-ins, and outro
    windows: list[tuple[float, float]] = [(0.0, max(hook_seconds, 10.0))]
    cursor = periodic_interval
    while cursor < duration - 14.0:
        windows.append((cursor, min(duration, cursor + periodic_show)))
        cursor += periodic_interval
    if duration > 25.0:
        windows.append((max(0.0, duration - 10.0), duration))

    for start, end in windows:
        if start <= t <= end:
            if t - start < transition:
                return _ease((t - start) / max(transition, 1e-3))
            if end - t < transition:
                return _ease((end - t) / max(transition, 1e-3))
            return 1.0
    return 0.0


def build_mascot_overlay_clip(
    *,
    audio_path: str,
    video_size: tuple[int, int],
    duration: float,
    mascot_name: str,
    mode: str = "always",
    position: str = "bottom-right",
    scale: float = 0.28,
    hook_seconds: float = 6.0,
) -> VideoClip:
    """Build a fast audio-reactive MoviePy VideoClip (with alpha mask) for compositing."""
    mascot_dir = resolve_mascot_dir(mascot_name)
    if mascot_dir is None:
        raise FileNotFoundError(f"mascot pack not found: {mascot_name}")

    vid_w, vid_h = video_size
    target_h = max(120, int(round(vid_h * max(0.10, min(0.50, float(scale))))))
    poses = _prepare_pose_arrays(mascot_dir, target_h)
    envelope = analyze_audio_speech_envelope(
        audio_path, sample_fps=_DEFAULT_ENVELOPE_FPS
    )

    sample_rgb, sample_mask = poses["idle"]
    sprite_h, sprite_w = sample_rgb.shape[:2]
    # Add small vertical headroom for bounce animation
    bounce_px = max(4, int(round(target_h * 0.025)))
    canvas_h = sprite_h + bounce_px + 4
    canvas_w = sprite_w

    empty_rgb = np.zeros((canvas_h, canvas_w, 3), dtype=np.uint8)
    empty_mask = np.zeros((canvas_h, canvas_w), dtype=np.float32)

    def _frame_state(t: float) -> tuple[str, float, float]:
        vis = _visibility_progress(
            t, duration, mode=mode, hook_seconds=hook_seconds
        )
        if vis <= 0.01:
            return "idle", 0.0, 0.0
        idx = min(len(envelope) - 1, max(0, int(t * _DEFAULT_ENVELOPE_FPS)))
        loudness = float(envelope[idx]) if len(envelope) else 0.0
        speaking = loudness >= 0.16
        if t <= hook_seconds:
            pose = "hook" if speaking or t <= min(2.0, hook_seconds) else "idle"
        else:
            pose = "explaining" if speaking else "idle"
        # Gentle lively vertical bounce while speaking
        bounce = (
            abs(math.sin(t * 9.0)) * bounce_px * min(1.0, loudness * 1.4)
            if speaking
            else 0.0
        )
        return pose, vis, bounce

    def _render_channel(t: float, is_mask: bool) -> np.ndarray:
        pose, vis, bounce = _frame_state(t)
        if vis <= 0.01:
            return empty_mask if is_mask else empty_rgb
        rgb, mask = poses[pose]
        src = mask if is_mask else rgb
        out = np.zeros_like(empty_mask if is_mask else empty_rgb)
        # Slide up from bottom as vis goes 0 -> 1, plus bounce upward
        slide_offset = int(round((1.0 - vis) * sprite_h))
        y_top = bounce_px - int(round(bounce)) + slide_offset
        if y_top >= canvas_h:
            return out
        src_y0 = max(0, -y_top)
        dst_y0 = max(0, y_top)
        copy_h = min(sprite_h - src_y0, canvas_h - dst_y0)
        if copy_h > 0:
            out[dst_y0 : dst_y0 + copy_h, :, ...] = src[src_y0 : src_y0 + copy_h, :, ...]
        return out

    rgb_clip = VideoClip(lambda t: _render_channel(t, False), duration=duration)
    mask_clip = VideoClip(
        lambda t: _render_channel(t, True), is_mask=True, duration=duration
    )
    overlay = rgb_clip.with_mask(mask_clip)

    margin_x = max(16, int(round(vid_w * 0.025)))
    pos_x = margin_x if position == "bottom-left" else max(0, vid_w - canvas_w - margin_x)
    pos_y = max(0, vid_h - canvas_h + 10)  # Slight overlap at bottom so torso sits flush
    return overlay.with_position((pos_x, pos_y))
