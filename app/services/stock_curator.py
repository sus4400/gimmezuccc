"""Multi-platform stock video & photo search, quality scoring, and visual curation engine.

Queries multiple free, real-stock platforms in parallel in one call:
  - pixabay_video  (uses pixabay_api_keys)
  - pixabay_photo  (uses pixabay_api_keys)
  - pexels_video   (uses pexels_api_keys)
  - pexels_photo   (uses pexels_api_keys)
  - coverr_video   (uses coverr_api_keys)

Generates numbered Pillow contact sheets (`contact_sheet_*.jpg`) from lightweight
thumbnails so Antigravity (via `read_file`) or a human can visually inspect every
candidate for relevance, composition, and quality before downloading full-res media
and rendering the final video.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlencode
from uuid import uuid4

import requests
from loguru import logger
from PIL import Image, ImageDraw, ImageOps

from app.config import config
from app.models.schema import ImageMotion, VideoAspect
from app.services import material, video as video_service
from app.utils import utils
from app.utils.request_logging import trace_http_call

SUPPORTED_STOCK_SOURCES = (
    "pixabay_video",
    "pixabay_photo",
    "pexels_video",
    "pexels_photo",
    "coverr_video",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
)
_MAX_PHOTO_DOWNLOAD_BYTES = 30 * 1024 * 1024
_MAX_THUMB_DOWNLOAD_BYTES = 5 * 1024 * 1024


@dataclass
class StockCandidate:
    candidate_id: int
    source: str  # pixabay_video | pixabay_photo | pexels_video | pexels_photo | coverr_video
    media_type: str  # "video" | "photo"
    asset_id: str
    search_term: str
    download_url: str
    thumbnail_url: str
    width: int
    height: int
    duration: float = 0.0
    tags: list[str] = field(default_factory=list)
    description: str = ""
    creator: str = ""
    source_page: str = ""
    quality_score: float = 0.0
    thumbnail_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _curation_root() -> Path:
    path = Path(utils.storage_dir("curation", create=True))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _photo_cache_dir() -> Path:
    path = Path(utils.storage_dir("cache_photos", create=True))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _has_config_keys(cfg_key: str) -> bool:
    raw = config.app.get(cfg_key)
    if isinstance(raw, str):
        return bool(raw.strip())
    if isinstance(raw, (list, tuple)):
        return any(isinstance(k, str) and k.strip() for k in raw)
    return False


def get_configured_stock_sources(
    media_types: Sequence[str] | None = None,
) -> list[str]:
    """Return every free stock platform that currently has an API key configured."""
    allowed_types = {str(t).strip().lower() for t in (media_types or ("video", "photo"))}
    sources: list[str] = []
    if _has_config_keys("pixabay_api_keys"):
        if "video" in allowed_types:
            sources.append("pixabay_video")
        if "photo" in allowed_types:
            sources.append("pixabay_photo")
    if _has_config_keys("pexels_api_keys"):
        if "video" in allowed_types:
            sources.append("pexels_video")
        if "photo" in allowed_types:
            sources.append("pexels_photo")
    if _has_config_keys("coverr_api_keys") and "video" in allowed_types:
        sources.append("coverr_video")
    return sources


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(str(text or "").lower()) if len(tok) >= 2}


def score_candidate(
    *,
    width: int,
    height: int,
    media_type: str,
    duration: float,
    tags: Sequence[str],
    description: str,
    search_term: str,
    subject: str,
    video_aspect: VideoAspect,
    minimum_duration: int = 5,
) -> float:
    """Compute a 0-100 visual quality & relevance heuristic score."""
    target_w, target_h = video_aspect.to_resolution()
    target_ratio = target_w / target_h
    actual_ratio = (width / height) if height > 0 else 1.0

    # 1. Resolution score (0..35)
    min_side = min(width, height)
    if min_side >= 1080:
        res_score = 35.0
    elif min_side >= 720:
        res_score = 26.0
    elif min_side >= 480:
        res_score = 16.0
    else:
        res_score = 4.0

    # 2. Aspect-ratio closeness (0..30)
    ratio_diff = abs(math.log(max(actual_ratio, 1e-4) / target_ratio))
    aspect_score = max(0.0, 30.0 * math.exp(-2.2 * ratio_diff))

    # 3. Keyword / subject metadata relevance (0..25)
    query_tokens = _tokenize(search_term) | _tokenize(subject)
    meta_tokens = _tokenize(" ".join(tags) + " " + description)
    if query_tokens and meta_tokens:
        overlap = len(query_tokens & meta_tokens) / max(1, len(query_tokens))
        relevance_score = min(25.0, 8.0 + 22.0 * overlap)
    else:
        relevance_score = 10.0

    # 4. Duration / motion bonus (0..10)
    if media_type == "video":
        if minimum_duration <= duration <= 30:
            motion_score = 10.0
        elif duration > 30:
            motion_score = 7.0
        else:
            motion_score = 3.0
    else:
        # Photos get smooth Ken Burns zoom; slight preference for native videos on ties
        motion_score = 6.5

    return round(res_score + aspect_score + relevance_score + motion_score, 2)


# ---------------------------------------------------------------------------
# Individual Platform Search Adapters
# ---------------------------------------------------------------------------


def _search_pixabay_videos(
    term: str,
    *,
    video_aspect: VideoAspect,
    minimum_duration: int,
    per_source: int,
) -> list[dict[str, Any]]:
    api_key = material.get_api_key("pixabay_api_keys")
    target_w, target_h = video_aspect.to_resolution()
    params = {
        "q": term,
        "video_type": "all",
        "per_page": min(50, max(10, per_source * 3)),
        "safesearch": "true",
        "key": api_key,
    }
    url = f"https://pixabay.com/api/videos/?{urlencode(params)}"
    resp = trace_http_call(
        "GET",
        requests.get,
        url,
        proxies=config.proxy,
        verify=material._get_tls_verify(),
        timeout=(20, 45),
    )
    if material._is_cloudflare_challenge(resp) or resp.status_code >= 400:
        return []
    data = resp.json()
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return []

    results: list[dict[str, Any]] = []
    for v in hits:
        if not isinstance(v, dict):
            continue
        duration = float(v.get("duration") or 0)
        if not math.isfinite(duration) or duration < minimum_duration:
            continue
        videos = v.get("videos")
        if not isinstance(videos, dict):
            continue

        chosen = None
        fallback_hd = None
        for _, rendition in sorted(videos.items(), key=material._pixabay_rendition_area):
            if not isinstance(rendition, dict):
                continue
            w = int(rendition.get("width") or 0)
            h = int(rendition.get("height") or 0)
            link = str(rendition.get("url") or "").strip()
            if not link or w < 480 or h < 480:
                continue
            is_orient = video_aspect == VideoAspect.square or material._matches_video_aspect(
                w, h, video_aspect
            )
            if is_orient and w >= target_w and h >= target_h:
                chosen = rendition
                break
            if is_orient and chosen is None:
                chosen = rendition
            elif min(w, h) >= 1080 and fallback_hd is None:
                fallback_hd = rendition
        chosen = chosen or fallback_hd
        if chosen is None:
            continue

        tags = [t.strip() for t in str(v.get("tags") or "").split(",") if t.strip()]
        thumb = str(chosen.get("thumbnail") or "").strip()
        if not thumb and v.get("picture_id"):
            thumb = f"https://i.vimeocdn.com/video/{v['picture_id']}_640x360.jpg"
        results.append(
            {
                "source": "pixabay_video",
                "media_type": "video",
                "asset_id": str(v.get("id") or ""),
                "search_term": term,
                "download_url": str(chosen.get("url") or ""),
                "thumbnail_url": thumb,
                "width": int(chosen.get("width") or 0),
                "height": int(chosen.get("height") or 0),
                "duration": duration,
                "tags": tags,
                "description": ", ".join(tags),
                "creator": str(v.get("user") or ""),
                "source_page": str(v.get("pageURL") or ""),
            }
        )
        if len(results) >= per_source:
            break
    return results


def _search_pixabay_photos(
    term: str,
    *,
    video_aspect: VideoAspect,
    per_source: int,
) -> list[dict[str, Any]]:
    api_key = material.get_api_key("pixabay_api_keys")
    orientation = "all"
    if video_aspect == VideoAspect.portrait:
        orientation = "vertical"
    elif video_aspect == VideoAspect.landscape:
        orientation = "horizontal"

    params = {
        "q": term,
        "image_type": "photo",
        "orientation": orientation,
        "safesearch": "true",
        "per_page": min(40, max(10, per_source * 2)),
        "min_width": 640,
        "min_height": 640,
        "key": api_key,
    }
    url = f"https://pixabay.com/api/?{urlencode(params)}"
    resp = trace_http_call(
        "GET",
        requests.get,
        url,
        proxies=config.proxy,
        verify=material._get_tls_verify(),
        timeout=(20, 45),
    )
    if material._is_cloudflare_challenge(resp) or resp.status_code >= 400:
        return []
    data = resp.json()
    hits = data.get("hits") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return []

    results: list[dict[str, Any]] = []
    for p in hits:
        if not isinstance(p, dict):
            continue
        dl_url = str(p.get("largeImageURL") or p.get("webformatURL") or "").strip()
        thumb = str(p.get("webformatURL") or p.get("previewURL") or dl_url).strip()
        w = int(p.get("imageWidth") or p.get("webformatWidth") or 0)
        h = int(p.get("imageHeight") or p.get("webformatHeight") or 0)
        if not dl_url or w < 480 or h < 480:
            continue
        tags = [t.strip() for t in str(p.get("tags") or "").split(",") if t.strip()]
        results.append(
            {
                "source": "pixabay_photo",
                "media_type": "photo",
                "asset_id": str(p.get("id") or ""),
                "search_term": term,
                "download_url": dl_url,
                "thumbnail_url": thumb,
                "width": w,
                "height": h,
                "duration": 0.0,
                "tags": tags,
                "description": ", ".join(tags),
                "creator": str(p.get("user") or ""),
                "source_page": str(p.get("pageURL") or ""),
            }
        )
        if len(results) >= per_source:
            break
    return results


def _search_pexels_videos(
    term: str,
    *,
    video_aspect: VideoAspect,
    minimum_duration: int,
    per_source: int,
) -> list[dict[str, Any]]:
    api_key = material.get_api_key("pexels_api_keys")
    target_w, target_h = video_aspect.to_resolution()
    headers = {"Authorization": api_key, "User-Agent": _USER_AGENT}
    params: dict[str, Any] = {"query": term, "per_page": min(30, max(10, per_source * 2))}
    if video_aspect != VideoAspect.square:
        params["orientation"] = video_aspect.name
    url = f"https://api.pexels.com/v1/videos/search?{urlencode(params)}"
    resp = trace_http_call(
        "GET",
        requests.get,
        url,
        headers=headers,
        proxies=config.proxy,
        verify=material._get_tls_verify(),
        timeout=(20, 45),
    )
    videos = material._stock_search_results("pexels", resp, "videos")
    if not videos:
        return []

    results: list[dict[str, Any]] = []
    for v in videos:
        if not isinstance(v, dict):
            continue
        duration = float(v.get("duration") or 0)
        if not math.isfinite(duration) or duration < minimum_duration:
            continue
        files = v.get("video_files")
        if not isinstance(files, list):
            continue

        renditions = []
        for f in files:
            if not isinstance(f, dict):
                continue
            w = int(f.get("width") or 0)
            h = int(f.get("height") or 0)
            link = str(f.get("link") or "").strip()
            if not link or w < 480 or h < 480:
                continue
            is_orient = video_aspect == VideoAspect.square or material._matches_video_aspect(
                w, h, video_aspect
            )
            if is_orient and w >= target_w and h >= target_h:
                renditions.append((0, w * h, w, h, link))
            elif is_orient:
                renditions.append((1, -(w * h), w, h, link))
        if not renditions:
            continue
        _, _, w, h, dl_url = min(renditions, key=lambda item: (item[0], item[1]))
        thumb = str(v.get("image") or "").strip()
        if not thumb:
            pics = v.get("video_pictures") or []
            if isinstance(pics, list) and pics and isinstance(pics[0], dict):
                thumb = str(pics[0].get("picture") or "")
        user = v.get("user") if isinstance(v.get("user"), dict) else {}
        page_url = str(v.get("url") or "")
        # Extract slug words from Pexels URL for relevance scoring
        slug_desc = page_url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ") if page_url else ""
        results.append(
            {
                "source": "pexels_video",
                "media_type": "video",
                "asset_id": str(v.get("id") or ""),
                "search_term": term,
                "download_url": dl_url,
                "thumbnail_url": thumb,
                "width": w,
                "height": h,
                "duration": duration,
                "tags": [t for t in slug_desc.split() if not t.isdigit()],
                "description": slug_desc,
                "creator": str(user.get("name") or ""),
                "source_page": page_url,
            }
        )
        if len(results) >= per_source:
            break
    return results


def _search_pexels_photos(
    term: str,
    *,
    video_aspect: VideoAspect,
    per_source: int,
) -> list[dict[str, Any]]:
    api_key = material.get_api_key("pexels_api_keys")
    headers = {"Authorization": api_key, "User-Agent": _USER_AGENT}
    params: dict[str, Any] = {
        "query": term,
        "per_page": min(30, max(10, per_source * 2)),
        "orientation": video_aspect.name,
    }
    url = f"https://api.pexels.com/v1/search?{urlencode(params)}"
    resp = trace_http_call(
        "GET",
        requests.get,
        url,
        headers=headers,
        proxies=config.proxy,
        verify=material._get_tls_verify(),
        timeout=(20, 45),
    )
    photos = material._stock_search_results("pexels", resp, "photos")
    if not photos:
        return []

    results: list[dict[str, Any]] = []
    for p in photos:
        if not isinstance(p, dict):
            continue
        src = p.get("src") if isinstance(p.get("src"), dict) else {}
        dl_url = str(src.get("large2x") or src.get("original") or src.get("large") or "").strip()
        thumb = str(src.get("medium") or src.get("small") or dl_url).strip()
        w = int(p.get("width") or 0)
        h = int(p.get("height") or 0)
        if not dl_url or w < 480 or h < 480:
            continue
        alt = str(p.get("alt") or "").strip()
        results.append(
            {
                "source": "pexels_photo",
                "media_type": "photo",
                "asset_id": str(p.get("id") or ""),
                "search_term": term,
                "download_url": dl_url,
                "thumbnail_url": thumb,
                "width": w,
                "height": h,
                "duration": 0.0,
                "tags": list(_tokenize(alt)),
                "description": alt,
                "creator": str(p.get("photographer") or ""),
                "source_page": str(p.get("url") or ""),
            }
        )
        if len(results) >= per_source:
            break
    return results


def _search_coverr_videos(
    term: str,
    *,
    video_aspect: VideoAspect,
    minimum_duration: int,
    per_source: int,
) -> list[dict[str, Any]]:
    api_key = material.get_api_key("coverr_api_keys")
    headers = {"Authorization": f"Bearer {api_key}"}
    params: dict[str, Any] = {
        "query": term,
        "page_size": min(20, max(10, per_source * 2)),
        "urls": "true",
        "sort": "popular",
    }
    if video_aspect == VideoAspect.portrait:
        params["filter"] = "is_vertical:true"
    elif video_aspect == VideoAspect.landscape:
        params["filter"] = "is_vertical:false"
    url = f"https://api.coverr.co/videos?{urlencode(params)}"
    resp = trace_http_call(
        "GET",
        requests.get,
        url,
        headers=headers,
        proxies=config.proxy,
        verify=material._get_tls_verify(),
        timeout=(20, 45),
    )
    hits = material._stock_search_results("coverr", resp, "hits")
    if not hits:
        return []

    results: list[dict[str, Any]] = []
    for v in hits:
        if not isinstance(v, dict):
            continue
        duration = float(v.get("duration") or 0)
        if not math.isfinite(duration) or duration < minimum_duration:
            continue
        urls = v.get("urls") if isinstance(v.get("urls"), dict) else {}
        dl_url = str(urls.get("mp4_download") or "").strip()
        if not dl_url:
            continue
        thumb = str(
            v.get("thumbnail")
            or v.get("poster")
            or urls.get("thumbnail")
            or urls.get("poster")
            or ""
        ).strip()
        title = str(v.get("title") or "").strip()
        raw_tags = v.get("tags") or []
        tags = [str(t).strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
        results.append(
            {
                "source": "coverr_video",
                "media_type": "video",
                "asset_id": str(v.get("id") or ""),
                "search_term": term,
                "download_url": dl_url,
                "thumbnail_url": thumb,
                "width": int(v.get("max_width") or 1080),
                "height": int(v.get("max_height") or 1920),
                "duration": duration,
                "tags": tags,
                "description": title or ", ".join(tags),
                "creator": str(v.get("creator") or v.get("author") or ""),
                "source_page": str(v.get("canonical_url") or v.get("url") or ""),
            }
        )
        if len(results) >= per_source:
            break
    return results


def _search_single(
    source: str,
    term: str,
    *,
    video_aspect: VideoAspect,
    minimum_duration: int,
    per_source: int,
) -> list[dict[str, Any]]:
    try:
        if source == "pixabay_video":
            return _search_pixabay_videos(
                term,
                video_aspect=video_aspect,
                minimum_duration=minimum_duration,
                per_source=per_source,
            )
        if source == "pixabay_photo":
            return _search_pixabay_photos(
                term, video_aspect=video_aspect, per_source=per_source
            )
        if source == "pexels_video":
            return _search_pexels_videos(
                term,
                video_aspect=video_aspect,
                minimum_duration=minimum_duration,
                per_source=per_source,
            )
        if source == "pexels_photo":
            return _search_pexels_photos(
                term, video_aspect=video_aspect, per_source=per_source
            )
        if source == "coverr_video":
            return _search_coverr_videos(
                term,
                video_aspect=video_aspect,
                minimum_duration=minimum_duration,
                per_source=per_source,
            )
    except Exception as exc:
        logger.warning(f"stock search failed for source={source}, term={term!r}: {exc}")
    return []


# ---------------------------------------------------------------------------
# Thumbnails & Numbered Visual Contact Sheet Builder
# ---------------------------------------------------------------------------


def _download_thumbnail(url: str, dest: Path) -> bool:
    if not url:
        return False
    try:
        with requests.get(
            url,
            headers={"User-Agent": _USER_AGENT},
            proxies=config.proxy,
            verify=material._get_tls_verify(),
            timeout=(10, 20),
            stream=True,
        ) as resp:
            if resp.status_code >= 400:
                return False
            total = 0
            chunks: list[bytes] = []
            for chunk in resp.iter_content(65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > _MAX_THUMB_DOWNLOAD_BYTES:
                    return False
                chunks.append(chunk)
            if not chunks:
                return False
            dest.write_bytes(b"".join(chunks))
            return True
    except Exception as exc:
        logger.debug(f"thumbnail download skipped ({url}): {exc}")
        return False


def build_contact_sheets(
    candidates: list[StockCandidate],
    session_dir: Path,
    *,
    video_aspect: VideoAspect,
    tiles_per_sheet: int = 12,
) -> list[str]:
    """Build numbered visual contact sheet JPGs so Antigravity can inspect clips/photos."""
    if not candidates:
        return []

    thumbs_dir = session_dir / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    # Download thumbnails in parallel
    def _fetch(cand: StockCandidate) -> None:
        dest = thumbs_dir / f"cand-{cand.candidate_id:02d}.jpg"
        if _download_thumbnail(cand.thumbnail_url, dest):
            cand.thumbnail_path = str(dest)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_fetch, candidates))

    cols = 4
    if video_aspect == VideoAspect.portrait:
        tile_w, tile_h = 270, 420
    elif video_aspect == VideoAspect.square:
        tile_w, tile_h = 320, 320
    else:
        tile_w, tile_h = 400, 250
    label_h = 54
    pad = 12

    sheet_paths: list[str] = []
    for sheet_idx in range(0, len(candidates), tiles_per_sheet):
        batch = candidates[sheet_idx : sheet_idx + tiles_per_sheet]
        batch_rows = max(1, math.ceil(len(batch) / cols))
        sheet_w = cols * tile_w + (cols + 1) * pad
        sheet_h = batch_rows * (tile_h + label_h) + (batch_rows + 1) * pad
        canvas = Image.new("RGB", (sheet_w, sheet_h), (20, 22, 28))
        draw = ImageDraw.Draw(canvas)

        for local_i, cand in enumerate(batch):
            r = local_i // cols
            c = local_i % cols
            x = pad + c * (tile_w + pad)
            y = pad + r * (tile_h + label_h + pad)

            tile_img: Image.Image | None = None
            if cand.thumbnail_path and Path(cand.thumbnail_path).is_file():
                try:
                    with Image.open(cand.thumbnail_path) as raw_img:
                        tile_img = ImageOps.fit(
                            raw_img.convert("RGB"),
                            (tile_w, tile_h),
                            method=Image.Resampling.BILINEAR,
                        )
                except Exception:
                    tile_img = None

            if tile_img is None:
                tile_img = Image.new("RGB", (tile_w, tile_h), (48, 52, 64))
                td = ImageDraw.Draw(tile_img)
                td.text((16, tile_h // 2 - 8), "No preview", fill=(210, 210, 210))

            canvas.paste(tile_img, (x, y))

            # Badge in top-left corner for instant ID spotting
            badge_text = f" #{cand.candidate_id} "
            badge_color = (24, 144, 255) if cand.media_type == "video" else (46, 184, 114)
            draw.rectangle([x + 6, y + 6, x + 56, y + 30], fill=badge_color)
            draw.text((x + 12, y + 12), badge_text, fill=(255, 255, 255))

            # Footer metadata strip
            draw.rectangle(
                [x, y + tile_h, x + tile_w, y + tile_h + label_h],
                fill=(32, 36, 46),
            )
            dur_str = f"{int(cand.duration)}s" if cand.media_type == "video" else "photo"
            line1 = f"#{cand.candidate_id} {cand.source} | {cand.width}x{cand.height} | {dur_str} | sc:{int(cand.quality_score)}"
            line2 = f"q: {cand.search_term} | {', '.join(cand.tags[:4])}"
            draw.text((x + 6, y + tile_h + 6), line1[:46], fill=(240, 244, 255))
            draw.text((x + 6, y + tile_h + 26), line2[:46], fill=(175, 185, 205))

        sheet_num = (sheet_idx // tiles_per_sheet) + 1
        out_path = session_dir / f"contact_sheet_{sheet_num}.jpg"
        canvas.save(out_path, format="JPEG", quality=85, optimize=True)
        sheet_paths.append(str(out_path))

    return sheet_paths


# ---------------------------------------------------------------------------
# Public Search, Session Load & Materialization API
# ---------------------------------------------------------------------------


def search_stock_media(
    *,
    search_terms: Sequence[str],
    video_subject: str = "",
    sources: Sequence[str] | None = None,
    media_types: Sequence[str] | None = None,
    video_aspect: str | VideoAspect = VideoAspect.portrait,
    minimum_duration: int = 5,
    max_candidates: int = 16,
    build_sheets: bool = True,
) -> dict[str, Any]:
    """Search multiple free stock video & photo platforms in parallel and build contact sheets."""
    aspect = VideoAspect(video_aspect)
    cleaned_terms = [str(t).strip() for t in search_terms if str(t).strip()]
    if not cleaned_terms:
        raise ValueError("at least one non-empty search_term is required")

    if not sources or (len(sources) == 1 and str(sources[0]).lower() == "auto"):
        active_sources = get_configured_stock_sources(media_types=media_types)
    else:
        active_sources = []
        for s in sources:
            name = str(s).strip().lower()
            if name in SUPPORTED_STOCK_SOURCES:
                active_sources.append(name)
            elif name == "pixabay":
                active_sources.extend(["pixabay_video", "pixabay_photo"])
            elif name == "pexels":
                active_sources.extend(["pexels_video", "pexels_photo"])
            elif name == "coverr":
                active_sources.append("coverr_video")
        # Deduplicate preserving order
        active_sources = list(dict.fromkeys(active_sources))
        if media_types:
            allowed = {str(t).strip().lower() for t in media_types}
            active_sources = [
                s for s in active_sources if s.rsplit("_", 1)[-1] in allowed
            ]

    if not active_sources:
        raise ValueError(
            "no configured stock media sources found; configure pixabay_api_keys, "
            "pexels_api_keys, or coverr_api_keys in config.toml"
        )

    per_query_limit = max(3, min(10, math.ceil(max_candidates / max(1, len(cleaned_terms)))))
    raw_items: list[dict[str, Any]] = []
    source_counts: dict[str, int] = {s: 0 for s in active_sources}

    jobs = [(src, term) for src in active_sources for term in cleaned_terms]
    with ThreadPoolExecutor(max_workers=min(12, max(1, len(jobs)))) as pool:
        futures = {
            pool.submit(
                _search_single,
                src,
                term,
                video_aspect=aspect,
                minimum_duration=minimum_duration,
                per_source=per_query_limit,
            ): (src, term)
            for src, term in jobs
        }
        for future in as_completed(futures):
            src, _ = futures[future]
            try:
                items = future.result()
            except Exception:
                items = []
            source_counts[src] += len(items)
            raw_items.extend(items)

    # Deduplicate by (source, asset_id) or download_url and score every candidate
    seen: set[tuple[str, str]] = set()
    scored: list[dict[str, Any]] = []
    for item in raw_items:
        key = (item["source"], item["asset_id"] or item["download_url"])
        if key in seen:
            continue
        seen.add(key)
        item["quality_score"] = score_candidate(
            width=item["width"],
            height=item["height"],
            media_type=item["media_type"],
            duration=item["duration"],
            tags=item["tags"],
            description=item["description"],
            search_term=item["search_term"],
            subject=video_subject,
            video_aspect=aspect,
            minimum_duration=minimum_duration,
        )
        scored.append(item)

    # Diversity-aware ranking: round-robin across (source, search_term) buckets by score
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in scored:
        buckets.setdefault((item["source"], item["search_term"]), []).append(item)
    for bucket in buckets.values():
        bucket.sort(key=lambda x: x["quality_score"], reverse=True)

    ordered: list[dict[str, Any]] = []
    bucket_keys = sorted(
        buckets.keys(),
        key=lambda k: buckets[k][0]["quality_score"],
        reverse=True,
    )
    while len(ordered) < max_candidates and bucket_keys:
        next_keys = []
        for k in bucket_keys:
            if buckets[k] and len(ordered) < max_candidates:
                ordered.append(buckets[k].pop(0))
            if buckets[k]:
                next_keys.append(k)
        bucket_keys = next_keys

    candidates = [
        StockCandidate(candidate_id=idx, **item)
        for idx, item in enumerate(ordered, start=1)
    ]

    session_id = f"cur-{uuid4().hex[:10]}"
    session_dir = _curation_root() / session_id
    session_dir.mkdir(parents=True, exist_ok=True)

    contact_sheets = (
        build_contact_sheets(candidates, session_dir, video_aspect=aspect)
        if build_sheets and candidates
        else []
    )

    session_data = {
        "session_id": session_id,
        "video_subject": video_subject,
        "search_terms": cleaned_terms,
        "video_aspect": aspect.value,
        "sources_queried": active_sources,
        "source_counts": source_counts,
        "contact_sheets": contact_sheets,
        "candidates": [c.to_dict() for c in candidates],
        "created_at": time.time(),
    }
    _write_session_atomic(session_dir / "session.json", session_data)
    return session_data


def _write_session_atomic(target: Path, payload: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fp:
            temp_path = Path(fp.name)
            json.dump(payload, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(temp_path, target)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def load_curation_session(session_id: str) -> dict[str, Any] | None:
    cleaned = str(session_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", cleaned):
        return None
    path = _curation_root() / cleaned / "session.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"failed to load curation session {cleaned}: {exc}")
        return None


def _download_stock_photo(url: str, *, max_long_edge: int = 2304) -> str:
    """Download a stock photo and pre-scale oversized 4K/6K images for fast 1080p zoom."""
    cache_dir = _photo_cache_dir()
    digest = hashlib.md5(url.split("#", 1)[0].encode("utf-8")).hexdigest()
    cached_jpg = cache_dir / f"img-{digest}-{max_long_edge}.jpg"
    if cached_jpg.is_file() and cached_jpg.stat().st_size > 0:
        return str(cached_jpg)

    temp_path: Path | None = None
    try:
        with requests.get(
            url,
            headers={"User-Agent": _USER_AGENT},
            proxies=config.proxy,
            verify=material._get_tls_verify(),
            timeout=(20, 60),
            stream=True,
        ) as resp:
            resp.raise_for_status()
            total = 0
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f".img-{digest}-",
                suffix=".tmp",
                dir=cache_dir,
                delete=False,
            ) as fp:
                temp_path = Path(fp.name)
                for chunk in resp.iter_content(262144):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > _MAX_PHOTO_DOWNLOAD_BYTES:
                        raise ValueError("stock photo exceeds 30 MB limit")
                    fp.write(chunk)
        # Validate, normalize to RGB, and cap long edge to ~1.2x 1080p (2304px) so
        # Ken Burns zoom stays razor-sharp at 1080p while encoding 5-8x faster.
        with Image.open(temp_path) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            if max_long_edge > 0 and max(rgb.width, rgb.height) > max_long_edge:
                rgb.thumbnail(
                    (max_long_edge, max_long_edge),
                    Image.Resampling.LANCZOS,
                )
            norm_path = cache_dir / f".norm-{digest}-{uuid4().hex[:6]}.jpg"
            rgb.save(norm_path, format="JPEG", quality=92)
        os.replace(norm_path, cached_jpg)
        return str(cached_jpg)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def materialize_curated_selection(
    *,
    session_id: str,
    selected_ids: Sequence[int] | None = None,
    clip_duration: int = 5,
    image_motion: ImageMotion = ImageMotion.zoom,
    max_items: int = 12,
) -> list[str]:
    """Download approved videos & convert approved photos into local MP4 clips in exact order."""
    session = load_curation_session(session_id)
    if session is None:
        raise KeyError(f"curation session not found: {session_id}")

    candidates_by_id = {
        int(c["candidate_id"]): c for c in (session.get("candidates") or [])
    }
    if not candidates_by_id:
        raise ValueError(f"curation session '{session_id}' contains no candidates")

    if selected_ids:
        chosen = []
        for cid in selected_ids:
            cand = candidates_by_id.get(int(cid))
            if cand is not None:
                chosen.append(cand)
        if not chosen:
            raise ValueError("none of the requested selected_ids exist in this session")
    else:
        chosen = list(candidates_by_id.values())[:max_items]

    local_mp4s: list[str] = []
    for cand in chosen:
        media_type = cand.get("media_type", "video")
        url = str(cand.get("download_url") or "").strip()
        if not url:
            continue
        try:
            if media_type == "photo":
                photo_path = _download_stock_photo(url)
                mp4_path = video_service.render_image_zoom_video(
                    photo_path,
                    clip_duration=clip_duration,
                    image_motion=image_motion,
                )
                if mp4_path and os.path.isfile(mp4_path):
                    local_mp4s.append(mp4_path)
            else:
                saved = material.save_video(video_url=url)
                if saved and os.path.isfile(saved):
                    local_mp4s.append(saved)
        except Exception as exc:
            logger.warning(
                f"skip failed curated candidate #{cand.get('candidate_id')} "
                f"({cand.get('source')}): {exc}"
            )

    if not local_mp4s:
        raise RuntimeError("failed to download/materialize any curated stock media")
    return local_mp4s
