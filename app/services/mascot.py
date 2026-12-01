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


def resolve_active_mascot_name(
    mascot_enabled: bool | None, mascot_name: str | None
) -> str:
    """Resolve effective mascot pack name honoring the explicit on/off toggle.

    - ``mascot_enabled is False``: strictly OFF (even if ``mascot_name`` is set).
    - ``mascot_enabled is True``: ON (uses ``mascot_name`` or first installed pack).
    - ``mascot_enabled is None``: backward-compatible auto mode (ON iff ``mascot_name`` is set).
    """
    if mascot_enabled is False:
        return ""
    cleaned = str(mascot_name or "").strip()
    if cleaned:
        return cleaned
    if mascot_enabled is True:
        packs = list_mascots()
        if packs:
            return str(packs[0]["name"])
    return ""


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


def _find_torso_horizontal_span(img: Image.Image) -> tuple[int, int, float]:
    """Return (left_x, right_x, center_x) of the main contiguous torso near the bottom."""
    alpha = np.array(img.convert("RGBA"))[:, :, 3]
    h, w = alpha.shape
    y_start = max(0, int(h * 0.78))
    y_end = max(y_start + 1, h - 2)
    spans: list[tuple[int, int]] = []
    for y in range(y_start, y_end):
        row = alpha[y] > 40
        if not np.any(row):
            continue
        # Find the widest contiguous opaque run on this row (ignores thin cane/hands)
        best_len = 0
        best_span = (0, w - 1)
        run_start = -1
        for x, active in enumerate(row):
            if active and run_start < 0:
                run_start = x
            elif not active and run_start >= 0:
                if x - run_start > best_len:
                    best_len = x - run_start
                    best_span = (run_start, x - 1)
                run_start = -1
        if run_start >= 0 and (w - run_start) > best_len:
            best_len = w - run_start
            best_span = (run_start, w - 1)
        if best_len > 0:
            spans.append(best_span)

    if not spans:
        return 0, max(0, w - 1), w / 2.0

    left_x = int(round(float(np.median([s[0] for s in spans]))))
    right_x = int(round(float(np.median([s[1] for s in spans]))))
    return left_x, right_x, (left_x + right_x) / 2.0


def slice_three_pose_sheet(
    sheet_path: str | Path,
    mascot_name: str,
    *,
    display_name: str | None = None,
    pose_names: tuple[str, str, str] = ("idle", "explaining", "hook"),
) -> dict[str, str]:
    """Split a 3-pose horizontal character sheet into torso-aligned transparent PNGs."""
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

    # Crop each pose tightly, then align horizontally by torso center and flush at bottom
    cropped: list[Image.Image] = []
    centers: list[float] = []
    for x0, x1 in spans:
        panel = transparent.crop((x0, 0, x1, transparent.height))
        bbox = panel.getbbox()
        if bbox:
            panel = panel.crop(bbox)
        cropped.append(panel)
        _, _, cx = _find_torso_horizontal_span(panel)
        centers.append(cx)

    max_left = int(math.ceil(max(cx for cx in centers))) + 8
    max_right = (
        int(math.ceil(max(im.width - cx for im, cx in zip(cropped, centers, strict=True)))) + 8
    )
    max_w = max_left + max_right
    max_h = max(im.height for im in cropped) + 12

    out_dir = mascots_root() / mascot_name
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[str, str] = {}

    for name, pose_img, cx in zip(pose_names, cropped, centers, strict=True):
        canvas = Image.new("RGBA", (max_w, max_h), (0, 0, 0, 0))
        # Anchor torso center identically across all poses, flush to bottom edge
        paste_x = int(round(max_left - cx))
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
        "torso_anchor_x": max_left,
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
    mascot_dir: Path,
    target_height: int,
    *,
    flip_x: bool = False,
) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], tuple[int, int, float]]:
    """Load, torso-align, scale, and add top/side drop shadow to each mascot pose once.

    Returns ``(poses, (torso_x0, torso_x1, torso_cx))`` where every pose shares
    identical dimensions, identical torso center X, and zero bottom padding so
    the character's waist sits strictly flush with the bottom edge of the frame.
    """
    pose_files = {
        "idle": mascot_dir / "idle.png",
        "explaining": mascot_dir / "explaining.png",
        "hook": mascot_dir / "hook.png",
    }
    raw_loaded: dict[str, Image.Image] = {}
    for key, path in pose_files.items():
        if path.is_file():
            with Image.open(path) as im:
                rgba = im.convert("RGBA")
                if flip_x:
                    rgba = rgba.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
                bbox = rgba.getbbox()
                if bbox:
                    rgba = rgba.crop(bbox)
                raw_loaded[key] = rgba

    if "idle" not in raw_loaded:
        raise FileNotFoundError(f"mascot pack missing idle.png: {mascot_dir}")
    raw_loaded.setdefault("explaining", raw_loaded["idle"])
    raw_loaded.setdefault("hook", raw_loaded["explaining"])

    # Normalize all poses onto a shared torso-centered canvas flush at bottom
    spans = {key: _find_torso_horizontal_span(im) for key, im in raw_loaded.items()}
    max_left = int(math.ceil(max(spans[k][2] for k in raw_loaded)))
    max_right = int(
        math.ceil(max(im.width - spans[k][2] for k, im in raw_loaded.items()))
    )
    norm_w = max(2, max_left + max_right)
    norm_h = max(2, max(im.height for im in raw_loaded.values()))

    scale_ratio = target_height / max(1, norm_h)
    new_w = max(2, int(round(norm_w * scale_ratio)))
    new_h = max(2, int(round(target_height)))
    pad_x = 12
    pad_top = 12  # No bottom pad so torso sits strictly flush against frame bottom

    prepared: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for key, pose_img in raw_loaded.items():
        cx = spans[key][2]
        canvas = Image.new("RGBA", (norm_w, norm_h), (0, 0, 0, 0))
        paste_x = int(round(max_left - cx))
        paste_y = norm_h - pose_img.height
        canvas.paste(pose_img, (paste_x, paste_y), pose_img)

        resized = canvas.resize((new_w, new_h), Image.Resampling.LANCZOS)

        # Soft drop shadow on top/sides only (bottom remains crisp & flush to border)
        shadow_canvas = Image.new(
            "RGBA", (new_w + pad_x * 2, new_h + pad_top), (0, 0, 0, 0)
        )
        alpha = resized.getchannel("A")
        shadow = Image.new("RGBA", resized.size, (0, 0, 0, 110))
        shadow.putalpha(alpha.point(lambda a: int(a * 0.42)))
        shadow_shift_x = -3 if flip_x else 3
        shadow_canvas.paste(shadow, (pad_x + shadow_shift_x, pad_top + 3), shadow)
        shadow_canvas = shadow_canvas.filter(ImageFilter.GaussianBlur(radius=4))
        shadow_canvas.paste(resized, (pad_x, pad_top), resized)

        arr = np.asarray(shadow_canvas, dtype=np.uint8)
        rgb = arr[:, :, :3].copy()
        mask = (arr[:, :, 3].astype(np.float32) / 255.0).copy()
        prepared[key] = (rgb, mask)

    idle_left, idle_right, idle_cx = spans["idle"]
    idle_offset = max_left - idle_cx
    torso_x0 = int(round((idle_offset + idle_left) * scale_ratio)) + pad_x
    torso_x1 = int(round((idle_offset + idle_right) * scale_ratio)) + pad_x
    torso_cx = float(max_left * scale_ratio + pad_x)
    return prepared, (torso_x0, torso_x1, torso_cx)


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
    normalized_pos = str(position or "bottom-right").strip().lower()
    if normalized_pos not in {"bottom-right", "bottom-left", "bottom-center"}:
        normalized_pos = "bottom-right"

    # Mirror horizontally on bottom-right so the mascot naturally faces & points inward
    flip_x = normalized_pos == "bottom-right"
    target_h = max(120, int(round(vid_h * max(0.10, min(0.50, float(scale))))))
    poses, (torso_x0, torso_x1, torso_cx) = _prepare_pose_arrays(
        mascot_dir, target_h, flip_x=flip_x
    )
    envelope = analyze_audio_speech_envelope(
        audio_path, sample_fps=_DEFAULT_ENVELOPE_FPS
    )

    sample_rgb, _ = poses["idle"]
    sprite_h, sprite_w = sample_rgb.shape[:2]

    # Anchor waist strictly flush with the bottom edge even at peak speaking bounce:
    # at rest (bounce=0), the bottom (bounce_px + bleed_px) of the jacket sits below
    # the bottom border; at peak bounce (bounce=bounce_px), bleed_px still anchors it
    # cleanly to the edge so the cut-off torso NEVER floats into mid-air.
    bounce_px = max(4, int(round(target_h * 0.022)))
    bleed_px = max(4, int(round(target_h * 0.012)))
    canvas_h = max(2, sprite_h - bleed_px)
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

    # Cache rendered (rgb, mask) frames by (pose, y_top) to avoid allocating two
    # full-canvas numpy arrays on every frame across 10-minute renders.
    frame_cache: dict[tuple[str, int], tuple[np.ndarray, np.ndarray]] = {}
    _MAX_CACHE_ENTRIES = 64

    def _render_pair(t: float) -> tuple[np.ndarray, np.ndarray]:
        pose, vis, bounce = _frame_state(t)
        if vis <= 0.01:
            return empty_rgb, empty_mask
        slide_offset = int(round((1.0 - vis) * canvas_h))
        y_top = bounce_px - int(round(bounce)) + slide_offset
        if y_top >= canvas_h:
            return empty_rgb, empty_mask

        cache_key = (pose, y_top)
        cached = frame_cache.get(cache_key)
        if cached is not None:
            return cached

        rgb, mask = poses[pose]
        out_rgb = np.zeros_like(empty_rgb)
        out_mask = np.zeros_like(empty_mask)
        src_y0 = max(0, -y_top)
        dst_y0 = max(0, y_top)
        copy_h = min(sprite_h - src_y0, canvas_h - dst_y0)
        if copy_h > 0:
            out_rgb[dst_y0 : dst_y0 + copy_h, :, :] = rgb[src_y0 : src_y0 + copy_h, :, :]
            out_mask[dst_y0 : dst_y0 + copy_h, :] = mask[src_y0 : src_y0 + copy_h, :]
        pair = (out_rgb, out_mask)
        if len(frame_cache) >= _MAX_CACHE_ENTRIES:
            frame_cache.clear()
        frame_cache[cache_key] = pair
        return pair

    rgb_clip = VideoClip(lambda t: _render_pair(t)[0], duration=duration)
    mask_clip = VideoClip(lambda t: _render_pair(t)[1], is_mask=True, duration=duration)
    overlay = rgb_clip.with_mask(mask_clip)

    margin_x = max(12, int(round(vid_w * 0.018)))
    if normalized_pos == "bottom-center":
        desired_x = int(round((vid_w / 2.0) - torso_cx))
    elif normalized_pos == "bottom-left":
        desired_x = margin_x - torso_x0
    else:
        desired_x = (vid_w - margin_x) - torso_x1

    max_x = max(0, vid_w - canvas_w)
    pos_x = max(0, min(max_x, desired_x))
    pos_y = max(0, vid_h - canvas_h)
    return overlay.with_position((pos_x, pos_y))
