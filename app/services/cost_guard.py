"""Zero-cost and stock-only provider guardrails for local workflows and MCP.

Enforces `cost_policy` before any external LLM, TTS, BGM, or media provider runs:
- `free_only` (default): Permits only real stock / local footage (`pexels`,
  `pixabay`, `coverr`, `local`), free/local TTS (`edge`, `kokoro`, `chatterbox`,
  custom audio, or `no-voice`), free/local BGM (`none`, `random`, `custom`), and
  bypassed/local/subscription LLMs. Blocks all paid APIs and AI video/image
  generators so runs stay $0 and avoid AI-content flags.
- `confirm_paid`: Flags paid/AI stages so the workflow engine pauses at an
  approval gate before executing them.
- `allow_all`: Explicit opt-in for paid/AI providers (still bounded by daily
  run and batch limits).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping
from urllib.parse import urlsplit

from app.config import config
from app.models.workflow_schema import CostPolicy

FREE_STOCK_VIDEO_SOURCES = frozenset({"pexels", "pixabay", "coverr", "local", "multi_stock"})
PAID_OR_AI_VIDEO_SOURCES = frozenset(
    {
        "aigei",
        "wavespeed",
        "volcengine_seedance",
        "ofox",
        "metaso_minimax",
        "muapi",
        "useapi",
        "loomloom",
        "openai_image",
        "codex_image",
        "useapi_image",
        "infistar",
        "jalapeno",
    }
)

FREE_BGM_TYPES = frozenset({"", "none", "random", "custom"})
PAID_BGM_TYPES = frozenset({"sonilo", "elevenlabs"})

FREE_OR_LOCAL_LLM_PROVIDERS = frozenset(
    {
        "ollama",
        "claude_code",
        "mcp",
        "openai_codex",
        "openai_chatgpt",
        "kimi_code",
    }
)

FREE_LOCAL_TTS_PREFIXES = ("kokoro:", "chatterbox:")
PAID_TTS_PREFIXES = (
    "azure_v2:",
    "siliconflow:",
    "gemini:",
    "mimo:",
    "minimax:",
    "elevenlabs:",
    "fish_audio:",
    "voxcpm:",
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


class CostPolicyViolation(ValueError):
    """Raised when a workflow or MCP request violates its configured cost policy."""

    def __init__(self, message: str, report: dict[str, Any] | None = None):
        super().__init__(message)
        self.report = report or {}


@dataclass(frozen=True)
class StageCostCheck:
    stage: str
    provider: str
    tier: str  # "bypassed" | "free_local" | "free_stock" | "paid_or_ai"
    reason: str
    blocked: bool = False
    requires_approval: bool = False


@dataclass
class CostEvaluation:
    cost_policy: CostPolicy
    allowed: bool
    requires_approval: bool
    stages: list[StageCostCheck] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cost_policy": self.cost_policy,
            "allowed": self.allowed,
            "requires_approval": self.requires_approval,
            "stages": [asdict(stage) for stage in self.stages],
            "violations": list(self.violations),
        }


def _is_loopback_url(url: str | None) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        host = (urlsplit(raw).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def _llm_provider_tier(settings: Mapping[str, Any]) -> tuple[str, str, str]:
    provider = str(settings.get("llm_provider", "openai") or "openai").strip().lower()
    if provider in FREE_OR_LOCAL_LLM_PROVIDERS:
        return provider, "free_local", f"local or flat-rate subscription LLM ({provider})"

    base_url = str(settings.get(f"{provider}_base_url", "") or "").strip()
    if _is_loopback_url(base_url):
        return provider, "free_local", f"local loopback LLM gateway ({base_url})"

    return provider, "paid_or_ai", f"external LLM API provider ({provider}) may incur token charges"


def _tts_provider_tier(
    params: Mapping[str, Any], settings: Mapping[str, Any]
) -> tuple[str, str, str]:
    custom_audio = str(params.get("custom_audio_file") or "").strip()
    if custom_audio:
        return "custom_audio", "free_local", "uses existing local audio file"

    voice_name = str(params.get("voice_name") or "").strip()
    lowered = voice_name.lower()
    if lowered in ("", "no-voice", "none"):
        return "no-voice", "free_local", "no TTS call required"

    if lowered.startswith(FREE_LOCAL_TTS_PREFIXES):
        prefix = lowered.split(":", 1)[0]
        return prefix, "free_local", f"local TTS server ({prefix})"

    if lowered.startswith("voxcpm:"):
        vox_base = str(config.voxcpm.get("base_url", "") or "").strip()
        if _is_loopback_url(vox_base):
            return "voxcpm", "free_local", f"local loopback VoxCPM ({vox_base})"
        return "voxcpm", "paid_or_ai", "remote VoxCPM API may incur charges"

    for paid_prefix in PAID_TTS_PREFIXES:
        if lowered.startswith(paid_prefix):
            provider = paid_prefix.rstrip(":")
            return provider, "paid_or_ai", f"paid cloud TTS provider ({provider})"

    # Standard Edge TTS voices (e.g., en-US-AriaNeural-Female, zh-CN-XiaoxiaoNeural-Female)
    return "edge", "free_local", "free Edge TTS"


def _video_source_tier(params: Mapping[str, Any]) -> tuple[str, str, str]:
    source = str(params.get("video_source") or "pexels").strip().lower()
    if source == "local":
        return source, "free_local", "local footage folder (no external API, non-AI)"
    if source in FREE_STOCK_VIDEO_SOURCES:
        return (
            source,
            "free_stock",
            f"free real stock media ({source}); avoids AI-generated footage flags",
        )
    if source in PAID_OR_AI_VIDEO_SOURCES:
        return (
            source,
            "paid_or_ai",
            f"paid or AI-generated visual source ({source}) is blocked in free_only/stock-only mode",
        )
    return source, "paid_or_ai", f"unrecognized video source ({source}) treated as non-free"


def _bgm_tier(params: Mapping[str, Any]) -> tuple[str, str, str]:
    bgm_type = str(params.get("bgm_type") or "random").strip().lower()
    try:
        bgm_volume = float(params.get("bgm_volume", 0.2) or 0.0)
    except (TypeError, ValueError):
        bgm_volume = 0.0
    if bgm_volume <= 0 or bgm_type in ("", "none"):
        return "none", "bypassed", "background music disabled"
    if bgm_type in FREE_BGM_TYPES:
        return bgm_type, "free_local", f"local/bundled BGM ({bgm_type})"
    if bgm_type in PAID_BGM_TYPES:
        return bgm_type, "paid_or_ai", f"paid AI music generator ({bgm_type})"
    return bgm_type, "paid_or_ai", f"unknown BGM source ({bgm_type})"


def evaluate_cost(
    params: Mapping[str, Any],
    *,
    cost_policy: CostPolicy = "free_only",
    active_step_types: set[str] | None = None,
    app_settings: Mapping[str, Any] | None = None,
) -> CostEvaluation:
    """Evaluate every active pipeline stage against `cost_policy`."""
    settings = (
        app_settings
        if app_settings is not None
        else config.snapshot_config_with_pending(config.app)
    )
    steps = active_step_types or {
        "script",
        "terms",
        "audio",
        "subtitle",
        "materials",
        "render",
    }

    checks: list[StageCostCheck] = []
    violations: list[str] = []

    def _record(stage: str, provider: str, tier: str, reason: str) -> None:
        is_paid = tier == "paid_or_ai"
        blocked = is_paid and cost_policy == "free_only"
        needs_approval = is_paid and cost_policy == "confirm_paid"
        checks.append(
            StageCostCheck(
                stage=stage,
                provider=provider,
                tier=tier,
                reason=reason,
                blocked=blocked,
                requires_approval=needs_approval,
            )
        )
        if blocked:
            violations.append(f"[{stage}] {reason}")

    # 1. Script stage
    if "script" in steps:
        if str(params.get("video_script") or "").strip():
            _record(
                "script",
                "caller",
                "bypassed",
                "video_script already provided (e.g. by Antigravity MCP); LLM skipped",
            )
        else:
            provider, tier, reason = _llm_provider_tier(settings)
            _record("script", provider, tier, reason)

    # 2. Terms stage
    video_source = str(params.get("video_source") or "pexels").strip().lower()
    if "terms" in steps:
        raw_terms = params.get("video_terms")
        has_terms = (
            bool([t for t in raw_terms if str(t).strip()])
            if isinstance(raw_terms, list)
            else bool(str(raw_terms or "").strip())
        )
        if video_source == "local":
            _record("terms", "none", "bypassed", "local video_source skips search terms")
        elif has_terms:
            _record(
                "terms",
                "caller",
                "bypassed",
                "video_terms already provided (e.g. by Antigravity MCP); LLM skipped",
            )
        else:
            provider, tier, reason = _llm_provider_tier(settings)
            _record("terms", provider, tier, reason)

    # 3. Audio stage
    if "audio" in steps:
        provider, tier, reason = _tts_provider_tier(params, settings)
        _record("audio", provider, tier, reason)

    # 4. Subtitle stage
    if "subtitle" in steps:
        subtitle_enabled = params.get("subtitle_enabled", True)
        if not subtitle_enabled:
            _record("subtitle", "none", "bypassed", "subtitles disabled")
        else:
            sub_provider = str(settings.get("subtitle_provider", "edge") or "edge")
            _record("subtitle", sub_provider, "free_local", f"local/free subtitles ({sub_provider})")

    # 5. Materials stage
    if "materials" in steps:
        provider, tier, reason = _video_source_tier(params)
        _record("materials", provider, tier, reason)

    # 6. Render & BGM stage
    if "render" in steps:
        provider, tier, reason = _bgm_tier(params)
        _record("bgm", provider, tier, reason)
        _record("render", "ffmpeg", "free_local", "local FFmpeg/MoviePy rendering")

    requires_approval = any(check.requires_approval for check in checks)
    return CostEvaluation(
        cost_policy=cost_policy,
        allowed=not violations,
        requires_approval=requires_approval,
        stages=checks,
        violations=violations,
    )


def enforce_cost_policy(
    params: Mapping[str, Any],
    *,
    cost_policy: CostPolicy = "free_only",
    active_step_types: set[str] | None = None,
    app_settings: Mapping[str, Any] | None = None,
) -> CostEvaluation:
    """Evaluate and raise CostPolicyViolation when blocked by `free_only`."""
    evaluation = evaluate_cost(
        params,
        cost_policy=cost_policy,
        active_step_types=active_step_types,
        app_settings=app_settings,
    )
    if not evaluation.allowed:
        summary = "; ".join(evaluation.violations)
        raise CostPolicyViolation(
            f"blocked by cost_policy={cost_policy}: {summary}",
            report=evaluation.to_dict(),
        )
    return evaluation
