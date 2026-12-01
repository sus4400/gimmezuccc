"""Chapter-by-chapter long-form 1080p video stitcher (lossless FFmpeg concat).

Enables producing 10-minute+ curated stock videos cleanly in ~2-minute chapters:
- Each chapter is curated and rendered independently (checkpointed, resumable).
- `stitch_chapters()` joins all chapters losslessly (`-c copy`, ~2 seconds),
  optionally overlays one continuous looping BGM track without re-encoding video
  (`-c:v copy`), and emits ready-to-paste YouTube chapter timestamps.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from loguru import logger

from app.services import bgm as bgm_service, webhook as webhook_service
from app.utils import utils

_SLUG_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_RES_RE = re.compile(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})(?:\s|\[|,|$)")


def _format_youtube_timestamp(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def probe_media_info(file_path: str) -> tuple[float, tuple[int, int] | None]:
    """Probe (duration_seconds, (width, height) | None) using FFmpeg."""
    ffmpeg = utils.get_ffmpeg_binary()
    if not ffmpeg:
        return 0.0, None
    try:
        res = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(file_path)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        stderr = res.stderr or ""
        duration = 0.0
        match = _DURATION_RE.search(stderr)
        if match:
            h, m, s = int(match.group(1)), int(match.group(2)), float(match.group(3))
            duration = h * 3600.0 + m * 60.0 + s
        resolution: tuple[int, int] | None = None
        res_match = _VIDEO_RES_RE.search(stderr)
        if res_match:
            resolution = (int(res_match.group(1)), int(res_match.group(2)))
        return duration, resolution
    except Exception as exc:
        logger.warning(f"failed to probe media info for {file_path}: {exc}")
    return 0.0, None


def probe_media_duration(file_path: str) -> float:
    """Probe media duration in seconds using FFmpeg (no separate ffprobe required)."""
    duration, _ = probe_media_info(file_path)
    return duration


def _ffmpeg_concat_escape(path_str: str) -> str:
    normalized = os.path.abspath(path_str).replace("\\", "/")
    return normalized.replace("'", "'\\''")


def _resolve_continuous_bgm(bgm_type: str, bgm_file: str) -> str | None:
    cleaned_type = str(bgm_type or "none").strip().lower()
    if cleaned_type in ("", "none"):
        return None
    if cleaned_type == "custom" and bgm_file:
        resolved = bgm_service.resolve_bgm_file(bgm_file)
        if resolved and os.path.isfile(resolved):
            return resolved
    if cleaned_type == "random":
        candidates = bgm_service.list_bgm_files()
        if candidates:
            chosen = random.choice(candidates)
            if chosen and os.path.isfile(chosen):
                return chosen
    return None


def stitch_chapters(
    *,
    chapters: Sequence[str | Mapping[str, Any]],
    output_name: str = "longform_video",
    output_dir: str | None = None,
    bgm_type: str = "none",
    bgm_file: str = "",
    bgm_volume: float = 0.12,
) -> dict[str, Any]:
    """Losslessly concatenate rendered chapter MP4s into one long-form 1080p MP4."""
    if not chapters:
        raise ValueError("chapters must contain at least one rendered MP4 path")

    ffmpeg = utils.get_ffmpeg_binary()
    if not ffmpeg:
        raise RuntimeError("ffmpeg binary is not available")

    normalized_chapters: list[dict[str, Any]] = []
    expected_res: tuple[int, int] | None = None
    for idx, entry in enumerate(chapters, start=1):
        if isinstance(entry, str):
            vpath = entry.strip()
            title = f"Chapter {idx}"
        elif isinstance(entry, Mapping):
            vpath = str(entry.get("video_path") or entry.get("path") or "").strip()
            title = str(entry.get("title") or f"Chapter {idx}").strip()
        else:
            raise ValueError(f"invalid chapter item at index {idx}")
        if not vpath or not os.path.isfile(vpath):
            raise FileNotFoundError(f"chapter {idx} video not found: {vpath}")
        duration, resolution = probe_media_info(vpath)
        if resolution is not None:
            if expected_res is None:
                expected_res = resolution
            elif resolution != expected_res:
                raise ValueError(
                    f"chapter {idx} resolution {resolution[0]}x{resolution[1]} does not match "
                    f"chapter 1 resolution {expected_res[0]}x{expected_res[1]} "
                    f"(lossless stitch requires matching dimensions)"
                )
        normalized_chapters.append(
            {
                "index": idx,
                "title": title,
                "video_path": os.path.abspath(vpath),
                "duration": round(duration, 2),
                "resolution": f"{resolution[0]}x{resolution[1]}" if resolution else None,
            }
        )

    slug = (
        _SLUG_CLEAN_RE.sub("_", str(output_name or "longform_video").strip()).strip("_")[:60]
        or "longform_video"
    )
    if output_dir:
        dest_dir = Path(output_dir)
    else:
        dest_dir = (
            Path(utils.storage_dir("exports", create=True))
            / "longform"
            / f"{slug}-{uuid4().hex[:8]}"
        )
    dest_dir.mkdir(parents=True, exist_ok=True)
    output_mp4 = dest_dir / f"{slug}.mp4"

    # Compute YouTube chapter timestamps
    offset = 0.0
    yt_lines: list[str] = []
    for ch in normalized_chapters:
        ts = _format_youtube_timestamp(offset)
        ch["start_seconds"] = round(offset, 2)
        ch["timestamp"] = ts
        yt_lines.append(f"{ts} {ch['title']}")
        offset += float(ch["duration"])

    resolved_bgm = (
        _resolve_continuous_bgm(bgm_type, bgm_file)
        if bgm_volume and float(bgm_volume) > 0
        else None
    )

    concat_list_path: Path | None = None
    temp_out: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=dest_dir,
            prefix=".concat-",
            suffix=".txt",
            delete=False,
        ) as fp:
            concat_list_path = Path(fp.name)
            for ch in normalized_chapters:
                fp.write(f"file '{_ffmpeg_concat_escape(ch['video_path'])}'\n")

        temp_out = dest_dir / f".{slug}-{uuid4().hex[:6]}.mp4"
        if resolved_bgm:
            vol = max(0.01, min(1.0, float(bgm_volume)))
            fade_dur = min(2.5, max(0.5, offset * 0.1)) if offset > 2.0 else 0.0
            bgm_chain = f"[1:a]volume={vol:.3f}"
            if fade_dur > 0 and offset > fade_dur:
                fade_start = max(0.0, offset - fade_dur)
                bgm_chain += f",afade=t=out:st={fade_start:.2f}:d={fade_dur:.2f}"
            bgm_chain += "[ba]"
            cmd = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list_path),
                "-stream_loop",
                "-1",
                "-i",
                resolved_bgm,
                "-filter_complex",
                (
                    f"[0:a]volume=1.0[va];"
                    f"{bgm_chain};"
                    f"[va][ba]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[aout]"
                ),
                "-map",
                "0:v",
                "-map",
                "[aout]",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(temp_out),
            ]
        else:
            cmd = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list_path),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(temp_out),
            ]

        logger.info(
            f"stitching {len(normalized_chapters)} chapters into {output_mp4} "
            f"(continuous_bgm={bool(resolved_bgm)})"
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0 or not temp_out.is_file() or temp_out.stat().st_size == 0:
            raise RuntimeError(
                f"ffmpeg chapter stitch failed: {(proc.stderr or proc.stdout or '').strip()}"
            )
        os.replace(temp_out, output_mp4)
        temp_out = None
    finally:
        if concat_list_path is not None:
            concat_list_path.unlink(missing_ok=True)
        if temp_out is not None:
            temp_out.unlink(missing_ok=True)

    final_duration = probe_media_duration(str(output_mp4)) or offset
    yt_txt_path = dest_dir / f"{slug}_youtube_chapters.txt"
    yt_txt_path.write_text("\n".join(yt_lines) + "\n", encoding="utf-8")

    manifest = {
        "output_video": str(output_mp4),
        "youtube_chapters_file": str(yt_txt_path),
        "youtube_chapters": yt_lines,
        "total_duration_seconds": round(final_duration, 2),
        "file_size_bytes": output_mp4.stat().st_size,
        "continuous_bgm": os.path.basename(resolved_bgm) if resolved_bgm else None,
        "chapter_count": len(normalized_chapters),
        "chapters": normalized_chapters,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    manifest_path = dest_dir / f"{slug}_chapters.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    manifest["manifest_file"] = str(manifest_path)

    webhook_service.emit_event(
        "workflow.completed",
        {
            "workflow_id": "longform_stitch",
            "status": "completed",
            "videos": [str(output_mp4)],
            "chapter_count": len(normalized_chapters),
            "total_duration_seconds": manifest["total_duration_seconds"],
        },
    )
    return manifest
