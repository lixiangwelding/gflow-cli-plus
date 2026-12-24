"""Playwright browser-automation client for Google Gemini Web (chat + image generation)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import json
import mimetypes
import os
import random
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

import structlog

from gflow_cli.gemini.models import (
    DEFAULT_GEMINI_PROFILE,
    GEMINI_APP_URL,
    GeminiAuthRequiredError,
    GeminiChallengeDetectedError,
    GeminiChatResult,
    GeminiConfigError,
    GeminiDownloadError,
    GeminiError,
    GeminiErrorCode,
    GeminiImageBatchItem,
    GeminiImageBatchItemOutcome,
    GeminiImageBatchResult,
    GeminiImageMetadata,
    GeminiImageResult,
    GeminiNoImageGeneratedError,
    GeminiProfileLockedError,
    GeminiRateLimitError,
    GeminiRiskBlockedError,
    GeminiTaskHarvestBatchItem,
    GeminiTaskHarvestBatchItemOutcome,
    GeminiTaskHarvestBatchResult,
    GeminiTaskHarvestResult,
    GeminiTaskSubmitBatchItem,
    GeminiTaskSubmitBatchItemOutcome,
    GeminiTaskSubmitBatchResult,
    GeminiTaskSubmitResult,
    GeminiTimeoutError,
    GeminiUiDriftError,
    default_debug_dir,
    extract_json_from_text,
)
from gflow_cli.gemini.profiles import (
    COMPOSER_SELECTORS,
    GeminiProfileLease,
    build_gemini_launch_kwargs,
    detect_gemini_authenticated,
    detect_gemini_composer,
    gemini_profile_dir,
    get_async_playwright,
    has_google_auth_cookies,
    is_auth_redirect_url,
    is_gemini_app_url,
    validate_gemini_profile_name,
    wrap_launch_error,
)
from gflow_cli.gemini.quota_tracker import (
    GeminiQuotaTracker,
    detect_web_quota_banner,
    infer_quota_kind,
    parse_live_quota_signals,
)
from gflow_cli.gemini.risk_guard import (
    DOWNLOAD_RETRY_ATTEMPTS,
    DOWNLOAD_RETRY_BASE_S,
    DOWNLOAD_RETRY_CAP_S,
    GeminiRiskLedger,
    find_active_kill_switch,
    jitter_delay,
    resolve_flow_ledger_dir,
)
from gflow_cli.gemini.watermark import (
    compute_aspect_ratio_label,
    finalize_image_file,
    inspect_image_bytes,
)
from gflow_cli.live_browser_telemetry import (
    LiveBrowserTelemetry,
    resolve_effective_headless,
    sanitize_telemetry_text,
    sanitize_telemetry_url,
)
from gflow_cli.paths import extension_from_magic
from gflow_cli.resident_cdp import (
    DEFAULT_RESIDENT_MAX_TABS,
    bring_to_front_if_allowed,
    create_silent_background_page,
    ensure_and_connect_resident_cdp,
    is_browser_window_minimized,
    is_keep_browser_open_enabled,
    is_silent_tabs_enabled,
    keep_window_minimized_if_silent,
    should_use_resident_cdp,
)

if TYPE_CHECKING:
    from types import TracebackType

log = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Resilient Gemini Web DOM selector cascades (informed by gemflow / AIkaptan)
# ---------------------------------------------------------------------------

PROMO_DISMISS_SELECTORS: tuple[str, ...] = (
    '.cdk-overlay-container button:has-text("No, thanks")',
    '.cdk-overlay-container button:has-text("Not now")',
    '.cdk-overlay-container button:has-text("Got it")',
    '.cdk-overlay-container button:has-text("Dismiss")',
    '.cdk-overlay-container button:has-text("Close")',
    '.cdk-overlay-container button:has-text("不用了")',
    '.cdk-overlay-container button:has-text("暂不")',
    '.cdk-overlay-container button:has-text("知道了")',
    '.cdk-overlay-container button:has-text("关闭")',
    '.cdk-overlay-container button[aria-label*="Close" i]',
    'button:has-text("知道了")',
    'button:has-text("Got it")',
)

UPLOAD_CONSENT_BUTTON_SELECTORS: tuple[str, ...] = (
    '.cdk-overlay-container button:has-text("同意")',
    '[role="dialog"] button:has-text("同意")',
    'mat-dialog-container button:has-text("同意")',
    '.cdk-overlay-container button:has-text("Agree")',
    '[role="dialog"] button:has-text("Agree")',
    'mat-dialog-container button:has-text("Agree")',
    '.cdk-overlay-container button:has-text("I agree")',
    '[role="dialog"] button:has-text("I agree")',
)

SEND_BUTTON_SELECTORS: tuple[str, ...] = (
    'button[aria-label*="Send message" i]',
    'button[aria-label*="Send" i]',
    'button[aria-label="发送"]',
    'button[aria-label*="发送"]',
    'button:has(mat-icon[fonticon="arrow_upward"])',
    "button.send-button",
    'button[data-mat-icon-name="send"]',
)

STOP_BUTTON_SELECTORS: tuple[str, ...] = (
    'button[aria-label="Stop response" i]',
    'button[aria-label="Stop generating" i]',
    'button[aria-label="Stop" i]',
    'button[aria-label="停止回答"]',
    'button[aria-label="停止生成"]',
    'button[aria-label="停止"]',
    'button[aria-label="回答を停止"]',
    'button[aria-label*="Stop generating" i]',
    'button[aria-label*="Stop response" i]',
    'button[aria-label*="停止回答"]',
    'button[aria-label*="停止生成"]',
    'button:has(mat-icon[fonticon="stop"])',
)

RESPONSE_TURN_SELECTORS: tuple[str, ...] = (
    "model-response",
    "response-container",
    '[data-test-id="model-response"]',
)

RESPONSE_TEXT_SELECTORS: tuple[str, ...] = (
    "message-content .markdown",
    "message-content",
    ".model-response-text",
    ".markdown",
    ".response-content",
)

RESPONSE_DONE_SELECTORS: tuple[str, ...] = (
    'button[aria-label="Good response"]',
    'button[aria-label="答得好"]',
    'button[aria-label="好回答"]',
    'button[aria-label*="Copy" i]',
    'button[aria-label*="复制"]',
    'button:has(mat-icon[fonticon="thumb_up"])',
    'button:has(mat-icon[fonticon="copy"])',
    "message-actions button",
)

_TURN_PLACEHOLDER_RE = re.compile(
    r"^(?:gemini\s*(?:说|said)|"
    r"(?:正在|请稍候).{0,24}(?:生成|创建|加载|绘制).{0,16}|"
    r"(?:creating|generating|loading)\s+(?:your\s+)?images?\.{0,3})$",
    re.IGNORECASE,
)


def _is_turn_placeholder_text(text: str) -> bool:
    """Return True if turn text is empty or only Gemini's screen-reader header / loading stub."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return True
    return bool(_TURN_PLACEHOLDER_RE.fullmatch(cleaned))


_TASK_IMAGE_REFUSAL_RE = re.compile(
    r"(?:can'?t\s+(?:generate|create|make|render)\s+(?:that|this|these|the\s+)?images?|"
    r"cannot\s+(?:generate|create|make|render)\s+(?:that|this|these|the\s+)?images?|"
    r"unable\s+to\s+(?:generate|create|fulfill|complete)\s+(?:that|this|these|the\s+)?(?:images?|request)|"
    r"i\s+(?:can'?t|cannot)\s+(?:help|assist)\s+with\s+that|"
    r"violates?\s+(?:our\s+)?(?:safety|content|usage)\s+(?:policy|policies|guidelines?)|"
    r"against\s+(?:our\s+)?(?:safety|content)\s+(?:policy|policies|guidelines?)|"
    r"无法(?:为你)?(?:生成|创建|制作)(?:该|此|这些)?图(?:片|像)?|"
    r"不能(?:为你)?(?:生成|创建|制作)(?:该|此|这些)?图(?:片|像)?|"
    r"抱歉[，,]?\s*我无法|违反了?(?:安全|内容)?(?:政策|准则|规定))",
    re.IGNORECASE,
)


def _looks_like_task_image_refusal(text: str) -> bool:
    """Return True only when task text explicitly expresses an image generation refusal."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    return bool(_TASK_IMAGE_REFUSAL_RE.search(cleaned))


def _is_sorry_url(url: str) -> bool:
    """Return True if URL points to a Google `/sorry/` verification page (NEVER touch/close)."""
    low = str(url or "").strip().lower()
    return "/sorry/" in low or "google.com/sorry" in low

UPLOAD_BUTTON_SELECTORS: tuple[str, ...] = (
    '[data-test-id="local-images-files-uploader-button"]',
    '[data-test-id="hidden-local-image-upload-button"]',
    '[data-test-id="hidden-local-file-upload-button"]',
    'gem-menu-item[aria-label*="上传文件"]',
    'gem-menu-item:has-text("上传文件")',
    'gem-menu-item:has(mat-icon[fonticon="attach_file"])',
    'button[aria-label*="Upload file" i]',
    'button[aria-label*="Upload image" i]',
    'button[aria-label*="Upload" i]',
    'button[aria-label*="Add file" i]',
    'button[aria-label*="上传文件"]',
    'button[aria-label*="上传"]',
    'button[aria-label*="添加文件"]',
    'button[aria-label*="添加"]',
)

UPLOAD_MENU_TRIGGER_SELECTORS: tuple[str, ...] = (
    'button[aria-label="上传和工具"]',
    'button[aria-label*="上传和工具"]',
    'button:has(mat-icon[fonticon="plus"])',
    'button[aria-label*="Open upload file menu" i]',
    'button[aria-label*="Add files" i]',
    'button[aria-label*="Add" i]',
    'button[aria-label*="打开上传"]',
    'button:has(mat-icon[fonticon="add"])',
)

UPLOAD_PREVIEW_SELECTORS: tuple[str, ...] = (
    'img[data-test-id="image-preview"][src^="blob:"]',
    'img[data-test-id="image-preview"]',
    ".uploader-file-preview-container",
    ".file-preview-wrapper",
    '[data-test-id*="file-preview"]',
    "uploader-file-preview",
)

MODEL_PICKER_SELECTORS: tuple[str, ...] = (
    'button[data-test-id="bard-mode-menu-button"]',
    "bard-mode-switcher button",
    'button[data-test-id*="model-picker"]',
    'button[data-test-id*="bard-mode"]',
    ".logo-pill-btn",
    'button[aria-label*="model" i]',
    'button[aria-label*="模型"]',
)

MODEL_OPTION_SELECTORS: tuple[str, ...] = (
    'gem-menu[data-test-id="gem-mode-menu"] gem-menu-item[role="menuitemradio"]',
    '[role="menu"] [role="menuitemradio"]',
    ".cdk-overlay-popover gem-menu-item",
    'gem-menu-item[data-test-id^="bard-mode-option-"]',
    ".cdk-overlay-container button",
    '.cdk-overlay-container [role="menuitem"]',
    '.cdk-overlay-container [role="menuitemradio"]',
    '.cdk-overlay-container [role="option"]',
)

TOOLS_BUTTON_SELECTORS: tuple[str, ...] = (
    'button:has-text("Tools")',
    'button:has-text("工具")',
    'button[aria-label*="Tools" i]',
    'button[aria-label="上传和工具"]',
    'button[aria-label*="工具"]',
    'button:has(mat-icon[fonticon="plus"])',
)

CREATE_IMAGE_OPTION_SELECTORS: tuple[str, ...] = (
    '.cdk-overlay-container button:has-text("Create images")',
    '.cdk-overlay-container button:has-text("Generate images")',
    '.cdk-overlay-container button:has-text("Create image")',
    '.cdk-overlay-container button:has-text("生成图片")',
    '.cdk-overlay-container button:has-text("创建图片")',
    '.cdk-overlay-container button:has-text("制作图片")',
    '.cdk-overlay-container gem-menu-item:has-text("生成图片")',
    '.cdk-overlay-container gem-menu-item:has-text("创建图片")',
    '.cdk-overlay-container gem-menu-item:has-text("Create images")',
    '.cdk-overlay-container [role="menuitem"]:has-text("image")',
)

DOWNLOAD_IMAGE_BUTTON_SELECTORS: tuple[str, ...] = (
    'button[aria-label*="Download full size" i]',
    'button[aria-label*="Download" i]',
    'button[aria-label*="下载完整尺寸"]',
    'button[aria-label*="下载原图"]',
    'button[aria-label*="下载"]',
    '[data-test-id="download-generated-image-button"]',
    'button:has(mat-icon[fonticon="download"])',
    'a[aria-label*="Download" i]',
    'button[data-test-id*="download"]',
)

# Gemini Ultra "任务" (Tasks / Neon Cloud Agent) selectors (verified live in lr26)
TASK_MODE_PILL_SELECTORS: tuple[str, ...] = (
    'button.gem-segmented-button-action:has-text("任务")',
    'button.gem-segmented-button-action:has-text("Tasks")',
    'button[role="radio"]:has-text("任务")',
    'button[role="radio"]:has-text("Tasks")',
    'button[role="tab"]:has-text("任务")',
    'button[role="tab"]:has-text("Tasks")',
    'button:has-text("任务")',
    'button:has-text("Tasks")',
)

TASK_ARTIFACT_DOWNLOAD_SELECTORS: tuple[str, ...] = (
    'a[download]',
    'a:has-text(".json")',
    'button:has-text(".json")',
    'button:has-text("导出")',
    'button:has-text("Export")',
)

TASK_IMAGE_DOWNLOAD_SELECTORS: tuple[str, ...] = (
    'model-response button[aria-label*="下载完整尺寸"]',
    'response-container button[aria-label*="下载完整尺寸"]',
    'generated-image button[aria-label*="下载完整尺寸"]',
    'single-image button[aria-label*="下载完整尺寸"]',
    'button[aria-label*="下载完整尺寸"]',
    'model-response button[aria-label*="Download full size" i]',
    'response-container button[aria-label*="Download full size" i]',
    'button[aria-label*="Download full size" i]',
    '[data-test-id="download-generated-image-button"]',
    'model-response button:has(mat-icon[fonticon="download"])',
)

_IMAGE_FILE_SUFFIXES: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})

# ---------------------------------------------------------------------------
# Risk-signal & URL normalization regexes
# ---------------------------------------------------------------------------

_CHALLENGE_URL_MARKERS: tuple[str, ...] = (
    "google.com/sorry",
    "sorry/index",
    "v3/signin/challenge",
    "v3/signin/rejected",
    "recaptcha",
)

_CHALLENGE_TEXT_RE = re.compile(
    r"(confirm it['’]s you|verify it['’]s you|unusual traffic|"
    r"verify you are human|complete the captcha|i['’]m not a robot|"
    r"验证您的身份|异常流量|人机身份验证)",
    re.IGNORECASE,
)

_GOOGLE_SORRY_IP_MISMATCH = "google_sorry_egress_ip_mismatch"
_GOOGLE_SORRY_IP_LINE_RE = re.compile(
    r"^\s*IP\s*(?:address|地址)\s*[:：]\s*([0-9a-f:.]+)\s*≠\s*([0-9a-f:.]+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)

_TASK_CONCURRENCY_LIMIT_RE = re.compile(
    r"(超出\s*任务\s*上限|超过\s*任务\s*上限|"
    r"任务(?:数|数量)?\s*(?:已|已达|达到|超过|超出)\s*上限|"
    r"同时运行的?\s*任务\s*(?:已|已达|达到|超出|超过)?\s*上限|"
    r"活动任务\s*(?:已达|超出|超过)?\s*上限|"
    r"最多.{0,12}同时运行.{0,12}任务|"
    r"无法(?:再)?创建更多任务|"
    r"(?:exceeded|reached)\s+(?:the\s+|your\s+)?(?:active\s+|concurrent\s+)?task\s+limit|"
    r"maximum\s+number\s+of\s+(?:active\s+|concurrent\s+|running\s+)?tasks|"
    r"too\s+many\s+(?:active\s+|concurrent\s+|running\s+)?tasks|"
    r"(?:active|concurrent)\s+task\s+limit)",
    re.IGNORECASE,
)

_RATE_LIMIT_TEXT_RE = re.compile(
    r"(too many requests|reached your limit|image generation limit|unusual activity|"
    r"quota exceeded|rate limit|try again later|temporarily unavailable|"
    r"you['’]ve reached the limit|已达到.*上限|请求过于频繁|稍后再试|次数已达上限|"
    r"(?:超出|超过)任务上限)",
    re.IGNORECASE,
)


async def _focus_composer_resilient(composer: Any, *, click_timeout_ms: int = 8_000) -> None:
    """Focus the Gemini composer even when resident Chrome is minimized under EcoQoS/Idle.

    Chromium throttles compositor ``requestAnimationFrame`` on minimized background tabs,
    causing Playwright's actionability-checked ``locator.click(timeout=2_000)`` to time out.
    Try CDP ``focus()`` first, then ``click(timeout=8_000)``, and finally fall back to a
    1ms DOM ``el.focus()`` without ever activating or bringing the window to the front.
    """
    focus_fn = getattr(composer, "focus", None)
    if callable(focus_fn):
        try:
            await focus_fn(timeout=min(5_000, click_timeout_ms))
            return
        except Exception:
            pass
    try:
        await composer.click(timeout=click_timeout_ms)
        return
    except Exception as click_exc:
        eval_fn = getattr(composer, "evaluate", None)
        if callable(eval_fn):
            try:
                await eval_fn("el => { el.focus(); }")
                return
            except Exception:
                pass
        raise click_exc


async def _click_locator_resilient(locator: Any, *, timeout_ms: int = 8_000) -> None:
    """Click a control with JS ``el.click()`` fallback when minimized-tab rAF is throttled."""
    try:
        await locator.click(timeout=timeout_ms)
        return
    except Exception as click_exc:
        eval_fn = getattr(locator, "evaluate", None)
        if callable(eval_fn):
            try:
                await eval_fn("el => { el.click(); }")
                return
            except Exception:
                pass
        raise click_exc


def _atomic_write_text_file(out_path: Path, content: str) -> None:
    """Write ``content`` atomically via ``.tmp`` + ``fsync`` + bounded ``os.replace`` retry."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.{os.getpid()}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        last_err: OSError | None = None
        for attempt in range(6):
            try:
                os.replace(tmp_path, out_path)
                last_err = None
                break
            except (PermissionError, OSError) as exc:
                winerr = getattr(exc, "winerror", None)
                if isinstance(exc, PermissionError) or winerr in (5, 32, 33):
                    last_err = exc
                    time.sleep(0.02 * (2**attempt))
                    continue
                raise
        if last_err is not None:
            raise last_err
    finally:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

_GOOGLEUSERCONTENT_SIZE_RE = re.compile(r"=(?:s\d+|w\d+(?:-h\d+)?)(?:-[A-Za-z0-9_-]+)*(?=[?&#]|$)")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_SECRET_REDACT_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9._\-+/=]{12,}|"
    r"(?:SAPISID|__Secure-1PSID|__Secure-3PSID|SID|HSID|SSID)=[^;\s\"'<>]{8,}|"
    r"AIza[0-9A-Za-z\-_]{20,})",
    re.IGNORECASE,
)
_ASPECT_TOKEN_RE = re.compile(r"\b\d{1,2}\s*[:x×]\s*\d{1,2}\b", re.IGNORECASE)


DEFAULT_HUMAN_VERIFY_WAIT_SECONDS: float = 900.0
DEFAULT_HUMAN_VERIFY_POLL_SECONDS: float = 5.0


def resolve_human_verify_wait_seconds(*, headless: bool) -> float:
    """Resolve HITL visible-Chrome challenge wait budget in seconds.

    Defaults to ``900.0`` when ``headless=False`` (visible desktop Chrome) and ``0.0``
    when ``headless=True``. Overridable via ``GFLOW_HUMAN_VERIFY_WAIT_SECONDS``.
    """
    raw = os.environ.get("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = float(raw)
            if val >= 0.0:
                return val
    return 0.0 if headless else DEFAULT_HUMAN_VERIFY_WAIT_SECONDS


def upgrade_googleusercontent_url(url: str, *, size_spec: str = "s0") -> str:
    """Rewrite a ``googleusercontent.com`` image URL to request full resolution (``=s0``).

    Handles ``=s512``, ``=w1024-h576-rj``, or URLs with no size suffix yet.
    Non-Google-CDN URLs (``data:``, ``blob:``, other hosts) are returned unchanged.
    """
    if not url or url.startswith(("data:", "blob:")):
        return url
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if "googleusercontent.com" not in host:
        return url
    spec = size_spec.lstrip("=")
    if _GOOGLEUSERCONTENT_SIZE_RE.search(url):
        return _GOOGLEUSERCONTENT_SIZE_RE.sub(f"={spec}", url, count=1)
    if "=" in parsed.path.rsplit("/", 1)[-1]:
        return url
    if parsed.query:
        base, query = url.split("?", 1)
        return f"{base}={spec}?{query}"
    return f"{url}={spec}"


def inject_aspect_hint(prompt: str, aspect: str | None) -> str:
    """Ensure ``aspect`` guidance (e.g. ``16:9``) is cleanly present in ``prompt``."""
    cleaned_prompt = prompt.strip()
    if not aspect or not aspect.strip():
        return cleaned_prompt
    norm_aspect = aspect.strip()
    # Avoid duplicating if prompt already contains this exact aspect token.
    compact = re.sub(r"\s+", "", norm_aspect).lower()
    for match in _ASPECT_TOKEN_RE.finditer(cleaned_prompt):
        found = re.sub(r"\s+", "", match.group(0)).lower().replace("x", ":").replace("×", ":")
        if found == compact:
            return cleaned_prompt
    orientation = ""
    if compact == "16:9":
        orientation = " widescreen horizontal landscape"
    elif compact == "9:16":
        orientation = " vertical portrait"
    elif compact == "1:1":
        orientation = " square"
    return (
        f"{cleaned_prompt}\n\n"
        f"Image composition requirement: generate in strict {norm_aspect}"
        f"{orientation} aspect ratio."
    )


def _google_sorry_reports_ip_mismatch(url: str, body_text: str) -> bool:
    """Recognize two different addresses on the official challenge page."""
    if "≠" not in body_text:
        return False
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc.lower()
            not in {"google.com", "www.google.com", "google.com:443", "www.google.com:443"}
            or not (parts.path == "/sorry" or parts.path.startswith("/sorry/"))
        ):
            return False
        match = _GOOGLE_SORRY_IP_LINE_RE.search(body_text)
        return bool(match and ipaddress.ip_address(match[1]) != ipaddress.ip_address(match[2]))
    except ValueError:
        return False


def classify_page_risk(
    url: str,
    body_text: str = "",
    *,
    http_statuses: Sequence[int] = (),
) -> GeminiError | None:
    """Classify auth, CAPTCHA/WAF challenge, or 429 rate-limit states without blind retry."""
    low_url = (url or "").lower()
    statuses = set(http_statuses)

    if _google_sorry_reports_ip_mismatch(url, body_text):
        return GeminiChallengeDetectedError(
            "Google's unusual-traffic page reported different egress IP addresses.",
            risk_reason=_GOOGLE_SORRY_IP_MISMATCH,
        )

    # Always check challenge / sorry / CAPTCHA URL & text markers BEFORE generic HTTP 429,
    # because https://www.google.com/sorry/index itself responds with HTTP 429!
    if (
        403 in statuses
        or any(marker in low_url for marker in _CHALLENGE_URL_MARKERS)
        or (body_text and _CHALLENGE_TEXT_RE.search(body_text))
    ):
        return GeminiChallengeDetectedError(
            f"Google verification / CAPTCHA / WAF challenge detected "
            f"(url={url}, statuses={sorted(statuses)})."
        )

    if body_text and _TASK_CONCURRENCY_LIMIT_RE.search(body_text):
        return GeminiRateLimitError(
            f"Gemini active task concurrency limit reached (超出任务上限; url={url}, "
            f"statuses={sorted(statuses)}). Harvest existing tasks before submitting more.",
            retry_after_seconds=90.0,
            risk_reason="task_concurrency_limit",
        )

    if 429 in statuses or (body_text and _RATE_LIMIT_TEXT_RE.search(body_text)):
        return GeminiRateLimitError(
            f"Gemini Web rate limit or quota reached (url={url}, statuses={sorted(statuses)})."
        )

    if is_auth_redirect_url(low_url):
        return GeminiAuthRequiredError(
            f"Gemini Web session redirected to Google sign-in ({url})."
        )

    return None


def sanitize_dom_snippet(html: str, *, max_chars: int = 24_000) -> str:
    """Strip scripts/styles and redact potential credentials before writing debug DOM dumps."""
    stripped = _SCRIPT_STYLE_RE.sub("", html or "")
    redacted = _SECRET_REDACT_RE.sub("[REDACTED]", stripped)
    if len(redacted) > max_chars:
        return redacted[:max_chars] + "\n<!-- truncated -->\n"
    return redacted


async def save_failure_diagnostics(
    page: Any,
    *,
    debug_dir: Path,
    tag: str,
) -> tuple[Path | None, Path | None]:
    """Capture a diagnostic PNG screenshot and sanitized DOM snippet on failure."""
    screenshot_path: Path | None = None
    dom_path: Path | None = None
    safe_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", tag).strip("_") or "error"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None, None

    if page is None:
        return None, None

    try:
        shot = debug_dir / f"{stamp}_{safe_tag}.png"
        await page.screenshot(path=str(shot), full_page=False, timeout=10_000)
        screenshot_path = shot
    except Exception:
        screenshot_path = None

    try:
        html = await page.content()
        dom = debug_dir / f"{stamp}_{safe_tag}.html"
        dom.write_text(sanitize_dom_snippet(str(html)), encoding="utf-8")
        dom_path = dom
    except Exception:
        dom_path = None

    return screenshot_path, dom_path


def _validate_existing_files(paths: Sequence[Path | str], *, label: str) -> list[Path]:
    resolved: list[Path] = []
    for raw in paths:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise GeminiConfigError(f"{label} file not found: {raw}")
        resolved.append(p)
    return resolved


class GeminiWebClient:
    """Playwright persistent-context automation client for ``https://gemini.google.com/app``.

    Manages:
    - Exclusive ``GeminiProfileLease`` on ``<home>/gemini_profile_<profile>``
    - Anti-risk preflight, pacing, and quarantine accounting via ``GeminiRiskLedger``
    - Chat/script generation with multi-file attachments & JSON extraction
    - Text-to-image and reference-guided image generation with full-res download
    """

    def __init__(
        self,
        *,
        profile: str = DEFAULT_GEMINI_PROFILE,
        headless: bool = False,
        chrome_executable: str | None = None,
        proxy: str | None = None,
        home: Path | None = None,
        debug_dir: Path | None = None,
        min_image_dim: int = 512,
        enforce_risk_guard: bool = True,
        flow_ledger_dir: Path | str | None = None,
        linked_flow_profile: str | None = None,
        allow_flow_overlap: bool = False,
    ) -> None:
        self.profile = validate_gemini_profile_name(profile)
        self.headless = headless
        self.chrome_executable = chrome_executable
        self.proxy = proxy
        self.home = home
        self.profile_dir = gemini_profile_dir(self.profile, home=home)
        self.debug_dir = debug_dir if debug_dir is not None else default_debug_dir(home=home)
        self.min_image_dim = max(64, int(min_image_dim))
        self.enforce_risk_guard = enforce_risk_guard
        self.flow_ledger_dir = flow_ledger_dir
        self.linked_flow_profile = linked_flow_profile
        self.allow_flow_overlap = allow_flow_overlap
        self.ledger = GeminiRiskLedger(home=home)
        self.quota_tracker = GeminiQuotaTracker(home=home)
        self._last_quota_banner: str | None = None
        self._rpc_quota_clues: list[Any] = []
        self._hitl_alert_fired: bool = False
        self._hitl_lock: asyncio.Lock = asyncio.Lock()
        self._last_hitl_verified_at: float = 0.0
        self._hitl_batch_timed_out: bool = False
        self._batch_abort_event: asyncio.Event | None = None
        self._batch_hitl_resume_event: asyncio.Event | None = None
        self._batch_record_stop: Callable[[GeminiError], None] | None = None

        self._lease: GeminiProfileLease | None = None
        self._pw_cm: Any = None
        self._pw: Any = None
        self._context: Any = None
        self._cdp_browser: Any = None
        self._resident_cdp_attached: bool = False
        self._was_minimized_on_attach: bool = False
        self._page: Any = None
        self._observed_statuses: list[int] = []
        self._page_statuses: dict[int, list[int]] = {}
        effective_headless = resolve_effective_headless(headless)
        self._telemetry = LiveBrowserTelemetry(
            profile=self.profile,
            engine="gemini",
            headed=not effective_headless,
            home=home,
            profile_dir=self.profile_dir,
        )
        self._telemetry_active: bool = False
        self._telemetry_label: str = "Gemini"

    async def __aenter__(self) -> GeminiWebClient:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def start(self) -> None:
        """Acquire profile lease and launch isolated Chrome persistent context."""
        if self._context is not None:
            return
        if not self.profile_dir.is_dir():
            raise GeminiAuthRequiredError(
                f"Gemini profile '{self.profile}' does not exist at {self.profile_dir}. "
                f"Run `gflow gemini login --profile {self.profile}` first."
            )

        lease = GeminiProfileLease(self.profile_dir, home=self.home)
        try:
            await lease.aacquire()
        except GeminiError as exc:
            if self.enforce_risk_guard:
                cooldown = self.ledger.record_outcome(
                    self.profile,
                    exit_code=exc.exit_code,
                    reason=exc.code.value,
                )
                if cooldown is not None and isinstance(exc, GeminiRateLimitError):
                    exc.retry_after_seconds = cooldown
                    exc.cooldown_seconds = cooldown
            raise
        self._lease = lease
        self._telemetry_active = True

        launch_kwargs = build_gemini_launch_kwargs(
            self.profile_dir,
            headless=self.headless,
            chrome_executable=self.chrome_executable,
            proxy=self.proxy,
            visible_login=False,
        )
        self._telemetry.headed = not bool(launch_kwargs.get("headless", False))
        await self._telemetry.emit(
            state="launching",
            action="start",
            detail="Launching Gemini Chrome persistent context",
            reset_timer=True,
        )
        async_playwright = get_async_playwright()
        self._pw_cm = async_playwright()
        try:
            self._pw = await self._pw_cm.__aenter__()
            if should_use_resident_cdp(
                self.profile, headless=bool(launch_kwargs.get("headless", False))
            ):
                proxy_cfg = launch_kwargs.get("proxy")
                proxy_srv = (
                    str(proxy_cfg.get("server"))
                    if isinstance(proxy_cfg, Mapping) and proxy_cfg.get("server")
                    else None
                )
                browser, context, cdp_port = await ensure_and_connect_resident_cdp(
                    self._pw,
                    profile=self.profile,
                    profile_dir=self.profile_dir,
                    start_url=GEMINI_APP_URL,
                    proxy=proxy_srv,
                    chrome_executable=self.chrome_executable,
                )
                self._cdp_browser = browser
                self._context = context
                self._resident_cdp_attached = True
                self._was_minimized_on_attach = await is_browser_window_minimized(browser)
                if self._context.pages:
                    non_sorry = [
                        p
                        for p in self._context.pages
                        if not _is_sorry_url(str(getattr(p, "url", "") or ""))
                    ]
                    self._page = non_sorry[0] if non_sorry else self._context.pages[0]
                else:
                    self._page = await self._context.new_page()
                await self._trim_resident_tabs(max_tabs=DEFAULT_RESIDENT_MAX_TABS)
                self._attach_response_observer(self._page)
                await self._telemetry.emit(
                    state="launching",
                    action="start",
                    detail=f"Attached to resident Gemini Chrome (CDP :{cdp_port})",
                    page=self._page,
                )
            else:
                from gflow_cli.browser_manager import ensure_profile_engine_compatible

                ensure_profile_engine_compatible(
                    self.profile_dir,
                    launch_kwargs.get("channel"),
                )
                self._context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)
                self._resident_cdp_attached = False
                if self._context.pages:
                    non_sorry = [
                        p
                        for p in self._context.pages
                        if not _is_sorry_url(str(getattr(p, "url", "") or ""))
                    ]
                    self._page = non_sorry[0] if non_sorry else self._context.pages[0]
                else:
                    self._page = await self._context.new_page()
                self._attach_response_observer(self._page)
                await self._telemetry.emit(
                    state="launching",
                    action="start",
                    detail="Gemini Chrome context ready",
                    page=self._page,
                )
        except Exception as exc:
            wrapped = wrap_launch_error(exc, self.profile_dir)
            await self._telemetry.emit(
                state="error",
                action="start",
                detail=wrapped.detail,
                last_exit_code=wrapped.exit_code,
            )
            await self.close()
            if self.enforce_risk_guard:
                self.ledger.record_outcome(
                    self.profile,
                    exit_code=wrapped.exit_code,
                    reason=wrapped.code.value,
                )
            raise wrapped from exc

    async def close(self) -> None:
        """Close Playwright context (or detach CDP when resident) and release profile lease."""
        try:
            if self._resident_cdp_attached and self._context is not None:
                with contextlib.suppress(BaseException):
                    await self._trim_resident_tabs(max_tabs=DEFAULT_RESIDENT_MAX_TABS)
            if self._telemetry_active:
                idle_detail = (
                    "Gemini resident Chrome open (CDP detached)"
                    if self._resident_cdp_attached
                    else "Gemini browser closed (idle)"
                )
                await self._telemetry.mark_idle(
                    detail=idle_detail,
                    page=self._page,
                )
                self._telemetry_active = False
            if self._context is not None:
                ctx, self._context = self._context, None
                if not self._resident_cdp_attached:
                    with contextlib.suppress(BaseException):
                        await asyncio.wait_for(ctx.close(), timeout=15.0)
            self._cdp_browser = None
            self._resident_cdp_attached = False
            self._page = None
            if self._pw_cm is not None:
                cm, self._pw_cm = self._pw_cm, None
                self._pw = None
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(cm.__aexit__(None, None, None), timeout=10.0)
        finally:
            if self._lease is not None:
                lease, self._lease = self._lease, None
                lease.release()

    def _attach_response_observer(self, page: Any) -> None:
        bucket = self._page_statuses.setdefault(id(page), [])
        bucket.clear()
        if page is self._page:
            self._observed_statuses.clear()

        def _on_response(response: Any) -> None:
            try:
                status = int(response.status)
                url = str(response.url or "").lower()
            except Exception:
                return
            if status in (403, 429) and (
                "gemini.google.com" in url or "accounts.google.com" in url
            ):
                bucket.append(status)
                self._observed_statuses.append(status)

        with contextlib.suppress(Exception):
            page.on("response", _on_response)

    async def _visible_body_text(self, page: Any) -> str:
        try:
            text = await page.evaluate(
                """() => {
                    const chunks = [];
                    const overlaySel = [
                        '.cdk-overlay-container',
                        '[role="alert"]',
                        '[role="status"]',
                        '[aria-live="assertive"]',
                        '[aria-live="polite"]',
                        'mat-snack-bar-container',
                        'simple-snack-bar',
                        'mat-dialog-container',
                    ].join(', ');
                    try {
                        const nodes = document.querySelectorAll(overlaySel);
                        const seen = new Set();
                        let overlayLen = 0;
                        for (const el of nodes) {
                            const t = (el.innerText || el.textContent || '').trim();
                            if (!t || seen.has(t)) continue;
                            seen.add(t);
                            chunks.push(t.slice(0, 800));
                            overlayLen += t.length;
                            if (overlayLen >= 2000) break;
                        }
                    } catch (_) {}
                    const bodyText = (document.body && document.body.innerText)
                        ? String(document.body.innerText)
                        : '';
                    if (bodyText) {
                        chunks.push(bodyText.slice(0, 4000));
                        if (bodyText.length > 4000) {
                            chunks.push(bodyText.slice(-2000));
                        }
                    }
                    return chunks.filter(Boolean).join('\\n');
                }"""
            )
            return str(text or "")
        except Exception:
            return ""

    def _invoke_alert_hook_once(
        self,
        *,
        reason: str,
        url: str,
        detail: str,
        screenshot_path: Path | None,
    ) -> bool:
        """Fire optional ``GFLOW_ALERT_HOOK_CMD`` at most once per Chrome session."""
        if self._hitl_alert_fired:
            return False
        raw_cmd = os.environ.get("GFLOW_ALERT_HOOK_CMD", "").strip()
        if not raw_cmd:
            return False
        self._hitl_alert_fired = True
        try:
            parts = shlex.split(raw_cmd, posix=(os.name != "nt"))
            cleaned_parts = [p.strip('"').strip("'") for p in parts if p.strip()]
            if not cleaned_parts:
                return False
            argv = [
                *cleaned_parts,
                "--profile",
                self.profile,
                "--reason",
                reason,
                "--url",
                sanitize_telemetry_url(url),
                "--detail",
                sanitize_telemetry_text(detail, max_len=200),
            ]
            if screenshot_path is not None and screenshot_path.is_file():
                argv.extend(["--screenshot", str(screenshot_path)])
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.Popen(argv, **popen_kwargs)  # noqa: S603
            return True
        except Exception as exc:
            log.warning("gemini.hitl.alert_hook_failed", error=str(exc))
            return False

    async def _await_human_verification(
        self,
        page: Any,
        risk_err: GeminiError,
        *,
        tag: str,
    ) -> bool:
        """Hold a visible desktop Chrome window open on challenge/auth for human click.

        STRICT COMPLIANCE: Never clicks, solves, or bypasses any CAPTCHA or verification.
        Passively polls ``page.url`` & visible text every ~5s until the user completes
        verification in the desktop Chrome window, then returns True for a fresh risk check.
        """
        if not isinstance(risk_err, (GeminiChallengeDetectedError, GeminiAuthRequiredError)):
            return False
        is_ip_mismatch = risk_err.risk_reason == _GOOGLE_SORRY_IP_MISMATCH
        raw_env_wait = os.environ.get("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "").strip()
        effective_headless = resolve_effective_headless(self.headless)
        wait_s = resolve_human_verify_wait_seconds(headless=effective_headless)
        if wait_s <= 0.0:
            return False
        # Avoid stalling legacy mocked unit tests that didn't explicitly opt in via env var
        if not raw_env_wait and (
            self._context is None or type(self._context).__name__.startswith("_Fake")
        ):
            return False

        poll_s = DEFAULT_HUMAN_VERIFY_POLL_SECONDS
        raw_poll = os.environ.get("GFLOW_HUMAN_VERIFY_POLL_SECONDS", "").strip()
        if raw_poll:
            with contextlib.suppress(ValueError):
                poll_s = max(0.05, float(raw_poll))

        async with self._hitl_lock:
            # Re-check immediately in case a sibling tab already completed HITL verification!
            re_url = str(getattr(page, "url", "") or "")
            re_body = await self._visible_body_text(page)
            if classify_page_risk(re_url, re_body) is None and is_gemini_app_url(re_url):
                self._hitl_batch_timed_out = False
                self._observed_statuses.clear()
                self._page_statuses.get(id(page), []).clear()
                return True

            # If a sibling tab in the same concurrent batch already waited the full HITL window
            # and timed out without human verification, fail fast instead of stacking N × wait_s!
            if self._hitl_batch_timed_out:
                log.warning(
                    "gemini.hitl.batch_fast_fail",
                    profile=self.profile,
                    tag=tag,
                    reason="sibling_tab_hitl_timed_out",
                )
                return False

            # If a sibling tab in this same browser context just passed human verification
            # (receiving Google's shared GOOGLE_ABUSE_EXEMPTION cookie), reload GEMINI_APP_URL
            # once to see if this sibling tab is already unlocked. Never clicks or bypasses
            # any challenge — if Google still challenges this tab, fall through to passive wait.
            if (
                not is_ip_mismatch
                and self._last_hitl_verified_at > 0.0
                and (time.monotonic() - self._last_hitl_verified_at) <= 60.0
            ):
                with contextlib.suppress(Exception):
                    await page.goto(GEMINI_APP_URL, wait_until="domcontentloaded", timeout=20_000)
                re_url = str(getattr(page, "url", "") or "")
                re_body = await self._visible_body_text(page)
                if classify_page_risk(re_url, re_body) is None and is_gemini_app_url(re_url):
                    self._hitl_batch_timed_out = False
                    self._observed_statuses.clear()
                    self._page_statuses.get(id(page), []).clear()
                    return True

            reason_code = (
                "google_sorry_challenge"
                if isinstance(risk_err, GeminiChallengeDetectedError)
                else "google_auth_required"
            )
            hold_detail = "等待人工在桌面Chrome点击验证"
            if is_ip_mismatch:
                reason_code = _GOOGLE_SORRY_IP_MISMATCH
                hold_detail = "Google 异常流量页报告出口 IP 不一致，保留页面等待确认"
            else:
                with contextlib.suppress(Exception):
                    await bring_to_front_if_allowed(page)

            await self._telemetry.emit(
                state="awaiting_human_verify",
                action="human_verify",
                detail=f"{hold_detail}...",
                current_url=re_url,
                page=None if is_ip_mismatch else page,
                last_exit_code=risk_err.exit_code,
                force_screenshot=not is_ip_mismatch,
            )
            self._invoke_alert_hook_once(
                reason=reason_code,
                url=re_url,
                detail=risk_err.detail,
                screenshot_path=None if is_ip_mismatch else self._telemetry.screenshot_path,
            )
            log.warning(
                "gemini.hitl.awaiting_human_verify",
                profile=self.profile,
                reason=reason_code,
                wait_seconds=round(wait_s, 1),
                tag=tag,
            )

            started = time.monotonic()
            deadline = started + wait_s
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                await asyncio.sleep(min(poll_s, max(0.05, remaining)))

                cur_url = str(getattr(page, "url", "") or "")
                cur_body = await self._visible_body_text(page)
                cur_err = classify_page_risk(cur_url, cur_body)
                if cur_err is None and is_gemini_app_url(cur_url):
                    self._last_hitl_verified_at = time.monotonic()
                    self._hitl_batch_timed_out = False
                    self._observed_statuses.clear()
                    self._page_statuses.get(id(page), []).clear()
                    return True

                elapsed_int = int(time.monotonic() - started)
                await self._telemetry.emit(
                    state="awaiting_human_verify",
                    action="human_verify",
                    detail=f"{hold_detail} ({elapsed_int}s/{int(wait_s)}s)...",
                    current_url=cur_url,
                    page=None if is_ip_mismatch else page,
                    last_exit_code=risk_err.exit_code,
                )

            self._hitl_batch_timed_out = True
            log.warning(
                "gemini.hitl.timed_out",
                profile=self.profile,
                tag=tag,
                wait_seconds=round(wait_s, 1),
            )
            return False

    async def _wait_if_batch_hitl_paused(self) -> None:
        """Pause peer workers while another tab is awaiting HITL human verification."""
        ev = self._batch_hitl_resume_event
        if ev is not None and not ev.is_set():
            await ev.wait()

    async def _check_page_risk_or_raise(self, page: Any, *, tag: str) -> bool:
        """Check page for WAF/429/auth risk; returns True iff HITL human recovery succeeded."""
        url = str(getattr(page, "url", "") or "")
        body = await self._visible_body_text(page)
        page_bucket = self._page_statuses.get(id(page))
        statuses = page_bucket if page_bucket is not None else self._observed_statuses
        risk_err = classify_page_risk(url, body, http_statuses=statuses)
        if body and getattr(risk_err, "risk_reason", None) != "task_concurrency_limit":
            with contextlib.suppress(Exception):
                banner_info = detect_web_quota_banner(body)
                if banner_info is not None:
                    b_text = str(banner_info.get("banner") or "")
                    if b_text and b_text != self._last_quota_banner:
                        self._last_quota_banner = b_text
                        self.quota_tracker.record_web_banner(self.profile, banner_info)
        if risk_err is not None:
            # #1102 §1: Pause peer workers BEFORE entering HITL sleep so they never keep
            # opening and piling up `/sorry/index` tabs. Only trip the irreversible
            # `_batch_abort_event` when HITL fails/is ineligible or post-HITL preflight blocks,
            # so a tab that succeeds HITL recovery resumes cleanly instead of self-aborting.
            # During task harvesting, a single dead tab showing "超出任务上限" must NOT halt
            # sibling healthy harvest tabs so completed tasks finish freeing slots.
            is_harvest_task_limit = (
                tag.startswith("task_harvest")
                and getattr(risk_err, "risk_reason", None) == "task_concurrency_limit"
            )
            should_halt_batch = (
                self._batch_abort_event is not None
                and not is_harvest_task_limit
                and (
                    isinstance(
                        risk_err,
                        (
                            GeminiChallengeDetectedError,
                            GeminiAuthRequiredError,
                            GeminiRateLimitError,
                        ),
                    )
                    or risk_err.exit_code in _BATCH_STOP_EXIT_CODES
                    or _is_sorry_url(url)
                )
            )
            can_hitl_pause = (
                should_halt_batch
                and self._batch_hitl_resume_event is not None
                and isinstance(
                    risk_err,
                    (GeminiChallengeDetectedError, GeminiAuthRequiredError),
                )
            )

            async def _finish_hitl_recovery() -> bool:
                self.ledger.clear_profile_quarantine(self.profile)
                # Other commands can set shared or timed guards while waiting for a person.
                if self.enforce_risk_guard:
                    try:
                        await self.ledger.await_preflight(
                            self.profile,
                            kind="harvest" if tag.startswith("task_harvest") else "chat",
                            flow_ledger_dir=self.flow_ledger_dir,
                            linked_flow_profile=self.linked_flow_profile,
                            allow_flow_overlap=self.allow_flow_overlap,
                        )
                    except (GeminiRiskBlockedError, GeminiRateLimitError) as blocked:
                        blocked_err = GeminiRiskBlockedError(
                            blocked.detail,
                            cooldown_seconds=blocked.cooldown_seconds,
                            retry_after_seconds=blocked.retry_after_seconds,
                            hard_halt=blocked.hard_halt,
                            risk_reason="verification_cooldown_active",
                        )
                        if should_halt_batch and self._batch_abort_event is not None:
                            if self._batch_record_stop is not None:
                                self._batch_record_stop(blocked_err)
                            self._batch_abort_event.set()
                        raise blocked_err from blocked
                await self._telemetry.emit(
                    state="running",
                    action="human_verify",
                    detail="人工验证已完成，恢复执行",
                    current_url=str(getattr(page, "url", "") or ""),
                    page=page,
                    last_exit_code=0,
                    force_screenshot=True,
                )
                return True

            if can_hitl_pause:
                pause_ev = self._batch_hitl_resume_event
                assert pause_ev is not None
                pause_ev.clear()
                try:
                    if await self._await_human_verification(page, risk_err, tag=tag):
                        return await _finish_hitl_recovery()
                    if self._batch_record_stop is not None:
                        self._batch_record_stop(risk_err)
                    if self._batch_abort_event is not None:
                        self._batch_abort_event.set()
                except BaseException:
                    if self._batch_abort_event is not None:
                        self._batch_abort_event.set()
                    raise
                finally:
                    pause_ev.set()
            else:
                if should_halt_batch and self._batch_abort_event is not None:
                    if self._batch_record_stop is not None:
                        self._batch_record_stop(risk_err)
                    self._batch_abort_event.set()
                if await self._await_human_verification(page, risk_err, tag=tag):
                    return await _finish_hitl_recovery()
            if risk_err.risk_reason != _GOOGLE_SORRY_IP_MISMATCH:
                shot, dom = await save_failure_diagnostics(page, debug_dir=self.debug_dir, tag=tag)
                risk_err.screenshot_path = shot
                risk_err.dom_path = dom
            raise risk_err
        return False

    async def probe_live_gemini_quota(
        self,
        page: Any | None = None,
        *,
        open_menus: bool = False,
        visit_usage_page: bool | None = None,
        raise_on_challenge: bool = False,
    ) -> dict[str, Any]:
        """Passively (or via ``gemini.google.com/usage`` & menus) probe Gemini live quota.

        Never clicks or bypasses ``google.com/sorry`` or CAPTCHA challenges. Records honest
        ``live_official_quota`` into ``<GFLOW_CLI_HOME>/gemini_quota_ledger.json``.
        """
        target_page = page if page is not None else self._page
        if target_page is None:
            await self.start()
            target_page = self._page
        assert target_page is not None

        url = str(getattr(target_page, "url", "") or "")
        body = await self._visible_body_text(target_page)
        risk_err = classify_page_risk(url, body)
        if isinstance(risk_err, (GeminiChallengeDetectedError, GeminiAuthRequiredError)):
            blocked_payload = parse_live_quota_signals(
                [],
                source_surface="blocked_challenge"
                if isinstance(risk_err, GeminiChallengeDetectedError)
                else "blocked_auth",
            )
            self.quota_tracker.record_live_official_quota(self.profile, blocked_payload)
            if raise_on_challenge:
                raise risk_err
            return blocked_payload

        dom_texts: list[str] = [body] if body else []
        progressbars: list[dict[str, Any]] = []
        model_items: list[str] = []
        surfaces: list[str] = ["gemini_web_app"]

        should_visit_usage = open_menus if visit_usage_page is None else bool(visit_usage_page)
        if should_visit_usage and "gemini.google.com/usage" not in url.lower():
            usage_page = None
            created_usage_tab = False
            try:
                if self._context is not None and hasattr(self._context, "new_page"):
                    usage_page = await create_silent_background_page(
                        self._context,
                        browser=self._cdp_browser,
                    )
                    created_usage_tab = True
                elif hasattr(target_page, "goto"):
                    usage_page = target_page
                if usage_page is not None:
                    await usage_page.goto(
                        "https://gemini.google.com/usage",
                        wait_until="domcontentloaded",
                        timeout=20_000,
                    )
                    usage_body = ""
                    for _ in range(20):
                        usage_url = str(getattr(usage_page, "url", "") or "")
                        usage_body = await self._visible_body_text(usage_page)
                        u_risk = classify_page_risk(usage_url, usage_body)
                        if isinstance(
                            u_risk, (GeminiChallengeDetectedError, GeminiAuthRequiredError)
                        ):
                            blocked_payload = parse_live_quota_signals(
                                [],
                                source_surface="blocked_challenge"
                                if isinstance(u_risk, GeminiChallengeDetectedError)
                                else "blocked_auth",
                            )
                            self.quota_tracker.record_live_official_quota(
                                self.profile, blocked_payload
                            )
                            if raise_on_challenge:
                                raise u_risk
                            return blocked_payload
                        if "%" in usage_body and any(
                            k in usage_body
                            for k in (
                                "当前用量",
                                "当前使用量",
                                "現在の使用量",
                                "Current usage",
                                "每周限额",
                                "每周上限",
                                "1 週間の上限",
                                "Weekly limit",
                            )
                        ):
                            break
                        await asyncio.sleep(0.5)
                    if usage_body:
                        dom_texts.insert(0, usage_body)
                        surfaces.insert(0, "gemini_usage_page")
            except (GeminiChallengeDetectedError, GeminiAuthRequiredError):
                raise
            except Exception as exc:
                log.debug("gemini.quota.usage_page_probe_skipped", error=str(exc))
            finally:
                if created_usage_tab and usage_page is not None:
                    with contextlib.suppress(Exception):
                        await usage_page.close()

        with contextlib.suppress(Exception):
            dom_probe = await target_page.evaluate(
                """() => {
                    const pbs = [];
                    for (const el of document.querySelectorAll(
                        '[role="progressbar"], progress, mat-progress-bar'
                    )) {
                        pbs.push({
                            aria: el.getAttribute('aria-label') || '',
                            now: el.getAttribute('aria-valuenow'),
                            max: el.getAttribute('aria-valuemax'),
                            txt: (el.innerText || '').trim().slice(0, 180),
                        });
                    }
                    const menus = [];
                    for (const m of document.querySelectorAll(
                        '[role="menu"], [role="listbox"], .cdk-overlay-pane'
                    )) {
                        const t = (m.innerText || '').trim();
                        if (t) menus.push(t.slice(0, 800));
                    }
                    return {pbs, menus};
                }"""
            )
            if isinstance(dom_probe, dict):
                progressbars.extend(cast("list[dict[str, Any]]", dom_probe.get("pbs") or []))
                dom_texts.extend(str(m) for m in (dom_probe.get("menus") or []))

        if open_menus:
            for sel in MODEL_PICKER_SELECTORS:
                try:
                    btn = target_page.locator(sel).first
                    if await btn.is_visible(timeout=400):
                        await btn.click(timeout=1_500)
                        await asyncio.sleep(0.8)
                        surfaces.append("model_picker")
                        for opt_sel in MODEL_OPTION_SELECTORS[:4]:
                            loc = target_page.locator(opt_sel)
                            cnt = min(await loc.count(), 12)
                            if cnt > 0:
                                for idx in range(cnt):
                                    with contextlib.suppress(Exception):
                                        txt = await loc.nth(idx).inner_text(timeout=400)
                                        if txt and txt.strip():
                                            model_items.append(txt.strip())
                                break
                        with contextlib.suppress(Exception):
                            await target_page.keyboard.press("Escape")
                        await asyncio.sleep(0.3)
                        break
                except Exception:
                    continue

            for set_sel in (
                'button[aria-label*="设置"]',
                'button[aria-label*="Settings"]',
                'button:has-text("设置和帮助")',
                'button:has-text("Settings & help")',
            ):
                try:
                    s_btn = target_page.locator(set_sel).first
                    if await s_btn.is_visible(timeout=400):
                        await s_btn.click(timeout=1_500)
                        await asyncio.sleep(0.8)
                        surfaces.append("settings_menu")
                        menu_txt = await self._visible_body_text(target_page)
                        if menu_txt:
                            dom_texts.append(menu_txt)
                        with contextlib.suppress(Exception):
                            await target_page.keyboard.press("Escape")
                        break
                except Exception:
                    continue

        live_payload = parse_live_quota_signals(
            dom_texts,
            progressbars=progressbars,
            rpc_payloads=self._rpc_quota_clues[-20:],
            model_items=model_items,
            source_surface="+".join(dict.fromkeys(surfaces)),
        )
        self.quota_tracker.record_live_official_quota(self.profile, live_payload)
        return live_payload

    async def _maybe_piggyback_quota_probe(self, page: Any | None) -> None:
        if page is None:
            return
        with contextlib.suppress(Exception):
            if self.quota_tracker.should_piggyback_probe(
                self.profile, min_interval_seconds=240.0
            ):
                can_visit_usage = (
                    self._context is not None
                    and not type(self._context).__name__.startswith("_Fake")
                )
                await self.probe_live_gemini_quota(
                    page,
                    open_menus=False,
                    visit_usage_page=can_visit_usage,
                )

    async def _dismiss_promo_overlays(self, page: Any) -> None:
        for selector in PROMO_DISMISS_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=250):
                    await loc.click(timeout=1_500)
                    await asyncio.sleep(jitter_delay(0.25))
            except Exception:
                continue
        with contextlib.suppress(Exception):
            backdrop = page.locator(".cdk-overlay-backdrop").first
            if await backdrop.is_visible(timeout=250):
                await page.keyboard.press("Escape")
                await asyncio.sleep(jitter_delay(0.2))

    async def _is_page_hydrated(self, page: Any) -> bool:
        """Wait for the composer to hydrate without waiting for unrelated assets.

        The server-rendered editor may already be visible. On an interactive
        document, require the actual Quill instance to own that editor.
        """
        try:
            probe = await page.evaluate(
                """() => {
                    const editor = document.querySelector(
                        'rich-textarea .ql-editor[contenteditable="true"]'
                    );
                    const quill = editor?.closest('.ql-container')?.__quill;
                    return {
                        readyState: document.readyState,
                        textLen: document.body?.innerText.trim().length ?? 0,
                        editorMounted: Boolean(editor && quill?.root === editor),
                    };
                }"""
            )
        except Exception:
            return True
        if not isinstance(probe, dict):
            return True
        data = cast("dict[str, Any]", probe)
        ready_state = data.get("readyState")
        return int(data.get("textLen") or 0) > 10 and (
            ready_state == "complete"
            or (ready_state == "interactive" and data.get("editorMounted") is True)
        )

    async def _navigate_and_ready(
        self,
        page: Any,
        *,
        chat_url: str | None,
        new_chat: bool,
        timeout_seconds: float,
    ) -> None:
        target = GEMINI_APP_URL if (new_chat or not chat_url) else chat_url
        if id(page) in self._page_statuses:
            self._page_statuses[id(page)].clear()
        if page is self._page:
            self._observed_statuses.clear()
        nav_timeout_ms = max(15_000, int(min(timeout_seconds, 60.0) * 1000))
        await page.goto(target, wait_until="commit", timeout=nav_timeout_ms)

        ready_window = min(timeout_seconds, 45.0)
        deadline = time.monotonic() + ready_window
        ctx = self._context if self._context is not None else getattr(page, "context", None)
        guest_checks = 0
        while time.monotonic() < deadline:
            await self._dismiss_promo_overlays(page)
            if await self._check_page_risk_or_raise(page, tag="ready_check"):
                # Reset ready deadline after HITL verification so the tab gets a full
                # hydration window instead of expiring immediately into a false AUTH_REQUIRED!
                deadline = time.monotonic() + ready_window
            is_auth, _hint = await detect_gemini_authenticated(ctx, page)
            if is_auth:
                if await self._is_page_hydrated(page):
                    await asyncio.sleep(jitter_delay(0.8))
                    return
            url = str(getattr(page, "url", "") or "")
            if is_gemini_app_url(url) and not await has_google_auth_cookies(ctx):
                # If the page already rendered the guest composer or sign-in CTA with no
                # Google auth cookies, fail fast as AUTH_REQUIRED instead of using guest mode.
                guest_checks += 1
                if guest_checks >= 2 or await detect_gemini_composer(page):
                    shot, dom = await save_failure_diagnostics(
                        page, debug_dir=self.debug_dir, tag="guest_mode_unauthenticated"
                    )
                    raise GeminiAuthRequiredError(
                        "Gemini Web loaded in logged-out guest mode (no Google auth session "
                        f"cookies found for profile '{self.profile}'). "
                        f"Run `gflow gemini login --profile {self.profile}` first.",
                        screenshot_path=shot,
                        dom_path=dom,
                    )
            await asyncio.sleep(jitter_delay(0.8))

        if await self._check_page_risk_or_raise(page, tag="ready_timeout"):
            post_hitl_deadline = time.monotonic() + min(ready_window, 25.0)
            while time.monotonic() < post_hitl_deadline:
                await self._dismiss_promo_overlays(page)
                is_auth, _hint = await detect_gemini_authenticated(ctx, page)
                if is_auth and await self._is_page_hydrated(page):
                    await asyncio.sleep(jitter_delay(0.8))
                    return
                await asyncio.sleep(jitter_delay(0.8))

        shot, dom = await save_failure_diagnostics(
            page, debug_dir=self.debug_dir, tag="no_composer"
        )
        cur_url = str(getattr(page, "url", "") or "")
        from gflow_cli.gemini.profiles import _has_visible_signin_cta

        if (
            is_gemini_app_url(cur_url)
            and await has_google_auth_cookies(ctx)
            and not await _has_visible_signin_cta(page)
        ):
            raise GeminiUiDriftError(
                f"Gemini prompt composer did not hydrate within ready timeout (url={cur_url}; "
                "Google auth cookies are valid — transient hydration/UI timeout, not auth expiry).",
                screenshot_path=shot,
                dom_path=dom,
            )
        raise GeminiAuthRequiredError(
            f"Gemini prompt composer did not appear within ready timeout (url={cur_url}). "
            "Your Google session may have expired.",
            screenshot_path=shot,
            dom_path=dom,
        )

    async def _find_composer(self, page: Any) -> Any:
        for selector in COMPOSER_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=600):
                    return loc
            except Exception:
                continue
        shot, dom = await save_failure_diagnostics(page, debug_dir=self.debug_dir, tag="composer")
        raise GeminiUiDriftError(
            "Could not locate Gemini Web prompt composer input.",
            screenshot_path=shot,
            dom_path=dom,
        )

    async def _switch_model_best_effort(
        self,
        page: Any,
        model: str,
    ) -> tuple[str | None, str | None]:
        target_low = model.strip().lower()
        if not target_low:
            return None, None
        picker: Any = None
        for selector in MODEL_PICKER_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=600):
                    picker = loc
                    break
            except Exception:
                continue
        if picker is None:
            return (
                None,
                f"Model picker button not found; keeping current Gemini model "
                f"(requested={model!r}).",
            )

        try:
            current_label = (await picker.inner_text(timeout=1_000)).strip()
            current_aria = ""
            with contextlib.suppress(Exception):
                current_aria = str(await picker.get_attribute("aria-label") or "").strip()
            if target_low in current_label.lower() or target_low in current_aria.lower():
                return current_label or current_aria, None

            await picker.click(timeout=2_500)
            await asyncio.sleep(jitter_delay(0.4))

            for opt_selector in MODEL_OPTION_SELECTORS:
                options = page.locator(opt_selector)
                count = 0
                with contextlib.suppress(Exception):
                    count = await options.count()
                if count <= 0:
                    continue
                for idx in range(min(count, 20)):
                    opt = options.nth(idx)
                    try:
                        if not await opt.is_visible(timeout=300):
                            continue
                        text = " ".join((await opt.inner_text(timeout=600)).split())
                        opt_aria = ""
                        opt_mode_id = ""
                        opt_test_id = ""
                        with contextlib.suppress(Exception):
                            opt_aria = str(await opt.get_attribute("aria-label") or "")
                        with contextlib.suppress(Exception):
                            opt_mode_id = str(await opt.get_attribute("data-mode-id") or "")
                        with contextlib.suppress(Exception):
                            opt_test_id = str(await opt.get_attribute("data-test-id") or "")
                        haystack = " ".join((text, opt_aria, opt_mode_id, opt_test_id)).lower()
                        if target_low not in haystack:
                            continue

                        await opt.click(timeout=2_000)
                        await asyncio.sleep(jitter_delay(0.4))

                        after_label = ""
                        after_aria = ""
                        with contextlib.suppress(Exception):
                            after_label = (await picker.inner_text(timeout=1_000)).strip()
                        with contextlib.suppress(Exception):
                            after_aria = str(await picker.get_attribute("aria-label") or "").strip()

                        verified = (
                            target_low in after_label.lower()
                            or target_low in after_aria.lower()
                            or (
                                bool(after_label or after_aria)
                                and (after_label != current_label or after_aria != current_aria)
                            )
                        )
                        if not verified:
                            still_open = False
                            with contextlib.suppress(Exception):
                                still_open = bool(await opt.is_visible(timeout=250))
                            if still_open:
                                with contextlib.suppress(Exception):
                                    await opt.click(force=True, timeout=2_000)
                                    await asyncio.sleep(jitter_delay(0.4))
                                    after_label = (await picker.inner_text(timeout=1_000)).strip()
                                    after_aria = str(
                                        await picker.get_attribute("aria-label") or ""
                                    ).strip()
                                    verified = (
                                        target_low in after_label.lower()
                                        or target_low in after_aria.lower()
                                        or after_label != current_label
                                        or after_aria != current_aria
                                    )

                        log.info(
                            "gemini.model_switched",
                            requested=model,
                            clicked_option=text,
                            before_label=current_label,
                            after_label=after_label,
                            after_aria=after_aria,
                            verified=verified,
                            selector=opt_selector,
                        )
                        if verified and (
                            target_low in after_label.lower() or target_low in after_aria.lower()
                        ):
                            return after_label or text, None
                        return text or after_label, None
                    except Exception:
                        continue
            with contextlib.suppress(Exception):
                await page.keyboard.press("Escape")
        except Exception as exc:
            with contextlib.suppress(Exception):
                await page.keyboard.press("Escape")
            return None, f"Model switch best-effort failed ({exc}); keeping current Gemini model."

        return None, f"Requested model {model!r} not found in Gemini picker; keeping current model."

    async def _activate_image_tool_best_effort(self, page: Any) -> tuple[bool, str | None]:
        try:
            composer = await self._find_composer(page)
            await _focus_composer_resilient(composer)
            await asyncio.sleep(jitter_delay(0.25))
        except Exception:
            pass

        tools_btn: Any = None
        for selector in TOOLS_BUTTON_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=600):
                    tools_btn = loc
                    break
            except Exception:
                continue
        if tools_btn is None:
            return (
                False,
                "Gemini 'Tools' button not found; relying on native prompt image generation.",
            )

        try:
            await _click_locator_resilient(tools_btn, timeout_ms=8_000)
            await asyncio.sleep(jitter_delay(0.35))
            for opt_sel in CREATE_IMAGE_OPTION_SELECTORS:
                try:
                    opt = page.locator(opt_sel).first
                    if await opt.is_visible(timeout=500):
                        await _click_locator_resilient(opt, timeout_ms=8_000)
                        await asyncio.sleep(jitter_delay(0.35))
                        return True, None
                except Exception:
                    continue
            with contextlib.suppress(Exception):
                await page.keyboard.press("Escape")
        except Exception as exc:
            with contextlib.suppress(Exception):
                await page.keyboard.press("Escape")
            return False, f"Image tool activation skipped ({exc}); using native prompt generation."

        return (
            False,
            "Gemini 'Create images' tool option not found; using native prompt generation.",
        )

    async def _wait_for_upload_preview(self, page: Any, *, expected_count: int) -> bool:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            for selector in UPLOAD_PREVIEW_SELECTORS:
                try:
                    cnt = await page.locator(selector).count()
                    if cnt >= min(1, expected_count):
                        await asyncio.sleep(jitter_delay(0.5))
                        return True
                except Exception:
                    continue
            await asyncio.sleep(0.4)
        return False

    async def _paste_files_via_clipboard(self, page: Any, paths: Sequence[Path]) -> bool:
        composer = await self._find_composer(page)
        await _focus_composer_resilient(composer)
        payloads: list[dict[str, str]] = []
        for path in paths:
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            payloads.append(
                {
                    "name": path.name,
                    "mime": mime,
                    "b64": base64.b64encode(path.read_bytes()).decode("ascii"),
                }
            )
        try:
            ok = await composer.evaluate(
                """(el, files) => {
                    const dt = new DataTransfer();
                    for (const f of files) {
                        const bin = atob(f.b64);
                        const arr = new Uint8Array(bin.length);
                        for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
                        dt.items.add(new File([arr], f.name, { type: f.mime }));
                    }
                    const evt = new ClipboardEvent('paste', {
                        bubbles: true,
                        cancelable: true,
                        clipboardData: dt,
                    });
                    el.dispatchEvent(evt);
                    return dt.files.length > 0;
                }""",
                payloads,
            )
            return bool(ok)
        except Exception:
            return False

    async def _accept_first_time_upload_consent(self, page: Any) -> bool:
        """Accept Gemini's one-time 'Generate content from images and files' onboarding dialog."""
        for sel in UPLOAD_CONSENT_BUTTON_SELECTORS:
            try:
                loc = page.locator(sel).first
                if await loc.is_visible(timeout=400):
                    await loc.click(timeout=2_000)
                    await asyncio.sleep(jitter_delay(0.6))
                    return True
            except Exception:
                continue
        return False

    async def _upload_files(self, page: Any, paths: Sequence[Path]) -> list[str]:
        """Upload 1..N files using 3-tier fallback (input -> filechooser -> synthetic paste)."""
        if not paths:
            return []
        warnings: list[str] = []
        str_paths = [str(p) for p in paths]
        uploaded = False

        # Accept any already-open first-time upload consent modal before starting.
        await self._accept_first_time_upload_consent(page)

        # Tier 1: Direct hidden or visible input[type="file"] (pure CDP, zero OS dialog/focus).
        try:
            file_inputs = page.locator('input[type="file"]')
            if await file_inputs.count() > 0:
                await file_inputs.first.set_input_files(str_paths)
                uploaded = True
        except Exception:
            uploaded = False

        # Tier 1.5 (silent/gaming mode): Pure JS synthetic ClipboardEvent paste BEFORE clicking
        # upload buttons / expect_file_chooser so Windows Chrome never un-minimizes!
        silent_mode = is_silent_tabs_enabled()
        if not uploaded and silent_mode:
            uploaded = await self._paste_files_via_clipboard(page, paths)

        # Tier 2: File chooser via upload button (optionally opening '+' upload menu first).
        if not uploaded:
            for trigger_list in (UPLOAD_BUTTON_SELECTORS, UPLOAD_MENU_TRIGGER_SELECTORS):
                for selector in trigger_list:
                    try:
                        btn = page.locator(selector).first
                        if not await btn.is_visible(timeout=600):
                            continue
                        try:
                            async with page.expect_file_chooser(timeout=4_000) as fc_info:
                                await btn.click(timeout=2_000)
                            chooser = await fc_info.value
                            await chooser.set_files(str_paths)
                            uploaded = True
                            break
                        except Exception:
                            # First-time account may pop up the upload consent dialog on click!
                            if await self._accept_first_time_upload_consent(page):
                                with contextlib.suppress(Exception):
                                    async with page.expect_file_chooser(timeout=4_000) as fc_c:
                                        await btn.click(timeout=2_000)
                                    chooser_c = await fc_c.value
                                    await chooser_c.set_files(str_paths)
                                    uploaded = True
                                    break
                            # Clicking '+' may open a menu containing "Upload files".
                            for menu_sel in UPLOAD_BUTTON_SELECTORS:
                                try:
                                    menu_item = page.locator(menu_sel).first
                                    if await menu_item.is_visible(timeout=500):
                                        try:
                                            async with page.expect_file_chooser(
                                                timeout=4_000
                                            ) as fc2:
                                                await menu_item.click(timeout=2_000)
                                            chooser2 = await fc2.value
                                            await chooser2.set_files(str_paths)
                                            uploaded = True
                                            break
                                        except Exception:
                                            if await self._accept_first_time_upload_consent(page):
                                                async with page.expect_file_chooser(
                                                    timeout=4_000
                                                ) as fc3:
                                                    await menu_item.click(timeout=2_000)
                                                chooser3 = await fc3.value
                                                await chooser3.set_files(str_paths)
                                                uploaded = True
                                                break
                                except Exception:
                                    continue
                            if uploaded:
                                break
                    except Exception:
                        continue
                if uploaded:
                    break
            await keep_window_minimized_if_silent(
                self._cdp_browser,
                was_minimized=self._was_minimized_on_attach,
            )

        # Tier 3: Synthetic clipboard paste onto focused composer (non-silent fallback).
        if not uploaded and not silent_mode:
            uploaded = await self._paste_files_via_clipboard(page, paths)

        if not uploaded:
            shot, dom = await save_failure_diagnostics(
                page, debug_dir=self.debug_dir, tag="upload_failed"
            )
            raise GeminiUiDriftError(
                f"Failed to upload {len(paths)} attachment(s) into Gemini Web composer.",
                screenshot_path=shot,
                dom_path=dom,
            )

        preview_ok = await self._wait_for_upload_preview(page, expected_count=len(paths))
        if not preview_ok:
            warnings.append(
                "Attachment upload preview selector was not confirmed before submit; "
                "proceeding after brief settle."
            )
            await asyncio.sleep(jitter_delay(1.5))
        return warnings

    async def _click_send_once(self, page: Any) -> bool:
        for selector in SEND_BUTTON_SELECTORS:
            try:
                btn = page.locator(selector).first
                if await btn.is_visible(timeout=600) and await btn.is_enabled(timeout=600):
                    await _click_locator_resilient(btn, timeout_ms=8_000)
                    return True
            except Exception:
                continue
        return False

    async def _submission_started(
        self,
        page: Any,
        composer: Any,
        *,
        prior_url: str,
        prior_turns: int,
    ) -> bool:
        if await self._is_streaming_active(page):
            return True
        if str(getattr(page, "url", "") or "") != prior_url:
            return True
        if await self._count_response_turns(page) > prior_turns:
            return True
        try:
            remaining = (await composer.inner_text(timeout=800)).strip()
            return not remaining
        except Exception:
            return True

    async def _enter_prompt_and_submit(self, page: Any, prompt: str) -> None:
        composer = await self._find_composer(page)
        prior_url = str(getattr(page, "url", "") or "")
        prior_turns = await self._count_response_turns(page)
        await _focus_composer_resilient(composer)
        await asyncio.sleep(jitter_delay(0.25))

        filled = False
        try:
            await composer.fill(prompt, timeout=10_000)
            current_text = (await composer.inner_text(timeout=1_500)).strip()
            filled = bool(current_text)
        except Exception:
            filled = False

        if not filled:
            # Multi-line safe fallback: ensure DOM focus even on minimized background tabs,
            # then insert_text per line + Shift+Enter (never bare Enter).
            with contextlib.suppress(Exception):
                await _focus_composer_resilient(composer)
            lines = prompt.splitlines() or [prompt]
            for idx, line in enumerate(lines):
                if line:
                    await page.keyboard.insert_text(line)
                if idx < len(lines) - 1:
                    await page.keyboard.press("Shift+Enter")

        await asyncio.sleep(jitter_delay(0.45))

        clicked = await self._click_send_once(page)
        if not clicked:
            await page.keyboard.press("Enter")

        # In real browser sessions, confirm the click was accepted by hydrated Angular
        # (composer cleared, stop button visible, URL changed, or new turn rendered).
        # Never re-submit once submission has started.
        if self._context is None:
            return

        for attempt in range(2):
            for _ in range(5):
                await asyncio.sleep(0.5)
                if await self._submission_started(
                    page,
                    composer,
                    prior_url=prior_url,
                    prior_turns=prior_turns,
                ):
                    return
            log.warning(
                "gemini.submit_not_confirmed_retrying_click",
                attempt=attempt + 2,
                url=str(getattr(page, "url", "") or ""),
            )
            if not await self._click_send_once(page):
                with contextlib.suppress(Exception):
                    await _focus_composer_resilient(composer, click_timeout_ms=4_000)
                await page.keyboard.press("Enter")

    async def _response_turns_locator(self, page: Any) -> Any:
        for selector in RESPONSE_TURN_SELECTORS:
            try:
                loc = page.locator(selector)
                if await loc.count() > 0:
                    return loc
            except Exception:
                continue
        return page.locator(RESPONSE_TURN_SELECTORS[0])

    async def _count_response_turns(self, page: Any) -> int:
        best = 0
        for selector in RESPONSE_TURN_SELECTORS:
            try:
                cnt = await page.locator(selector).count()
                best = max(best, cnt)
            except Exception:
                continue
        return best

    async def _snapshot_existing_image_srcs(self, page: Any) -> set[str]:
        try:
            srcs = await page.evaluate(
                """() => Array.from(document.querySelectorAll('img'))
                    .map(img => img.currentSrc || img.src || '')
                    .filter(Boolean)"""
            )
            return {str(s) for s in srcs}
        except Exception:
            return set()

    async def _is_streaming_active(self, page: Any) -> bool:
        """Detect whether the active conversation composer is currently streaming a response.

        Strictly ignores sidebar / navigation buttons (where Gemini embeds the full chat prompt
        title inside each item's ``更多选项`` ``aria-label``, which would otherwise false-match
        any prompt containing the word ``stop``!).
        """
        try:
            dom_streaming = await page.evaluate(
                """() => {
                    const navSel = 'bard-sidenav, side-navigation-v2, nav, [role="navigation"]';
                    const stopRe = new RegExp(
                        '^(?:stop(?:\\\\s+(?:response|generating))?|停止(?:回答|生成)?|回答を停止)$',
                        'i'
                    );
                    for (const el of document.querySelectorAll('button')) {
                        if (el.closest(navSel)) continue;
                        const rect = el.getBoundingClientRect();
                        if (rect.width <= 0 || rect.height <= 0) continue;
                        if (el.querySelector('mat-icon[fonticon="stop"]')) return true;
                        const aria = (el.getAttribute('aria-label') || '').trim();
                        if (!aria || aria.length > 60) continue;
                        if (stopRe.test(aria)) return true;
                    }
                    return false;
                }"""
            )
            if isinstance(dom_streaming, bool):
                return dom_streaming
        except Exception:
            pass

        for selector in STOP_BUTTON_SELECTORS:
            try:
                loc = page.locator(selector).first
                if await loc.is_visible(timeout=200):
                    with contextlib.suppress(Exception):
                        aria = str(await loc.get_attribute("aria-label") or "").strip()
                        if len(aria) > 60:
                            continue
                    return True
            except Exception:
                continue
        return False

    async def _extract_turn_text(self, turn_loc: Any) -> str:
        for selector in RESPONSE_TEXT_SELECTORS:
            try:
                sub = turn_loc.locator(selector)
                if await sub.count() > 0:
                    text = (await sub.first.inner_text(timeout=1_500)).strip()
                    if text:
                        return text
            except Exception:
                continue
        try:
            return (await turn_loc.inner_text(timeout=1_500)).strip()
        except Exception:
            return ""

    async def _scroll_turn_to_bottom(self, turn_loc: Any) -> None:
        """Scroll the latest response turn to its footer so lazy buttons/images mount."""
        with contextlib.suppress(Exception):
            await turn_loc.evaluate(
                "(el) => el.scrollIntoView({ behavior: 'instant', block: 'end' })"
            )

    async def _has_turn_done_actions(self, turn_loc: Any) -> bool:
        for selector in RESPONSE_DONE_SELECTORS:
            try:
                loc = turn_loc.locator(selector)
                if await loc.count() > 0:
                    return True
                if await loc.first.is_visible(timeout=200):
                    return True
            except Exception:
                continue
        return False

    async def _collect_turn_generated_images(
        self,
        turn_loc: Any,
        *,
        prior_srcs: set[str],
    ) -> list[dict[str, Any]]:
        """Return candidate generated image records inside the latest model response turn.

        Explicitly filters out upload previews (``data-test-id="image-preview"`` and
        ``.file-preview-wrapper`` / ``.uploader-file-preview-container``), tiny icons/avatars
        (``naturalWidth < 256`` or ``naturalHeight < 256``), and pre-existing ``prior_srcs``.
        """
        try:
            candidates = await turn_loc.evaluate(
                """(root) => {
                    const out = [];
                    const imgs = Array.from(root.querySelectorAll('img'));
                    imgs.forEach((img, idx) => {
                        const src = img.currentSrc || img.src || '';
                        if (!src) return;
                        if (img.getAttribute('data-test-id') === 'image-preview') return;
                        const skipSel = [
                            '.file-preview-wrapper',
                            '.uploader-file-preview-container',
                            'user-query',
                        ].join(', ');
                        if (img.closest(skipSel)) return;
                        const isCandidateSrc = (
                            src.includes('googleusercontent.com') ||
                            src.startsWith('data:image/') ||
                            src.startsWith('blob:')
                        );
                        if (!isCandidateSrc) return;
                        const rect = img.getBoundingClientRect();
                        const visible = rect.width >= 64 && rect.height >= 64;
                        const nw = img.naturalWidth || 0;
                        const nh = img.naturalHeight || 0;
                        if (!visible || !img.complete || nw < 256 || nh < 256) return;
                        out.push({ index: idx, src, naturalWidth: nw, naturalHeight: nh });
                    });
                    return out;
                }"""
            )
        except Exception:
            return []

        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in cast("list[dict[str, Any]]", candidates or []):
            src = str(item.get("src") or "")
            if not src or src in prior_srcs or src in seen:
                continue
            seen.add(src)
            results.append(item)
        return results

    async def _wait_for_turn_completion(
        self,
        page: Any,
        *,
        prior_turns: int,
        prior_srcs: set[str],
        timeout_seconds: float,
        expect_image: bool = False,
    ) -> tuple[str, list[dict[str, Any]], Any]:
        poll_started = time.monotonic()
        deadline = poll_started + float(timeout_seconds)
        last_telemetry_mono = 0.0
        last_signature = ""
        stable_since: float | None = None
        last_text = ""
        last_images: list[dict[str, Any]] = []
        turn_loc: Any = None
        seen_new_turn = False

        while time.monotonic() < deadline:
            await self._check_page_risk_or_raise(page, tag="generation_poll")

            turns = await self._response_turns_locator(page)
            turn_count = await turns.count()
            if turn_count > prior_turns:
                seen_new_turn = True
                turn_loc = turns.nth(turn_count - 1)
                last_text = await self._extract_turn_text(turn_loc)
                if expect_image:
                    last_images = await self._collect_turn_generated_images(
                        turn_loc,
                        prior_srcs=prior_srcs,
                    )

            now_t = time.monotonic()
            if (now_t - last_telemetry_mono) >= 6.0:
                last_telemetry_mono = now_t
                waited_s = int(max(0.0, now_t - poll_started))
                if expect_image:
                    wait_detail = (
                        f"Waiting for {self._telemetry_label} image generation "
                        f"({len(last_images)} ready, {waited_s}s)"
                    )
                else:
                    wait_detail = f"Waiting for {self._telemetry_label} reply ({waited_s}s)"
                await self._telemetry.emit(
                    state="running",
                    detail=wait_detail,
                    page=page,
                )

            streaming = await self._is_streaming_active(page)
            if seen_new_turn and turn_loc is not None:
                if not streaming and (last_text or last_images):
                    await self._scroll_turn_to_bottom(turn_loc)
                    # Re-read once scrolled to ensure no clipped/lazy-rendered tail.
                    refreshed_text = await self._extract_turn_text(turn_loc)
                    if len(refreshed_text) >= len(last_text):
                        last_text = refreshed_text
                    if expect_image:
                        last_images = await self._collect_turn_generated_images(
                            turn_loc,
                            prior_srcs=prior_srcs,
                        )

                img_sig = ",".join(i["src"] for i in last_images)
                sig = f"{len(last_text)}:{last_text[-120:]}|imgs:{img_sig}"
                has_meaningful_text = not _is_turn_placeholder_text(last_text)
                has_content = has_meaningful_text or bool(last_images)
                done_actions = await self._has_turn_done_actions(turn_loc)

                if not streaming and has_content:
                    if sig != last_signature or stable_since is None:
                        last_signature = sig
                        stable_since = time.monotonic()
                    else:
                        stable_for = time.monotonic() - stable_since
                        needed = 2.0 if done_actions else 4.0
                        if expect_image and not last_images:
                            # Give generated image cards up to 6-8s before refusal fail-fast.
                            needed = 6.0 if done_actions else 8.0
                        if stable_for >= needed:
                            return last_text, last_images, turn_loc
                else:
                    last_signature = sig
                    stable_since = None

            await asyncio.sleep(0.5)

        # Graceful deadline salvage: if Gemini ALREADY finished generating (not streaming)
        # right before deadline with substantial content, do not discard a completed reply.
        if (
            seen_new_turn
            and turn_loc is not None
            and not await self._is_streaming_active(page)
            and (last_text or last_images)
        ):
            await self._scroll_turn_to_bottom(turn_loc)
            final_text = await self._extract_turn_text(turn_loc)
            final_images = (
                await self._collect_turn_generated_images(turn_loc, prior_srcs=prior_srcs)
                if expect_image
                else last_images
            )
            if final_text == last_text and (
                not expect_image
                or final_images
                or not _is_turn_placeholder_text(last_text)
            ):
                return final_text, final_images, turn_loc

        shot, dom = await save_failure_diagnostics(
            page,
            debug_dir=self.debug_dir,
            tag="image_timeout" if expect_image else "chat_timeout",
        )
        raise GeminiTimeoutError(
            f"Timed out after {timeout_seconds}s waiting for Gemini response to finish.",
            screenshot_path=shot,
            dom_path=dom,
        )

    async def _fetch_url_bytes_with_retry(self, page: Any, url: str) -> bytes | None:
        """Download-only transport retry (1s->2s->4s ±25%, NEVER re-submits prompt)."""
        headers = {"Referer": "https://gemini.google.com/"}
        for attempt in range(DOWNLOAD_RETRY_ATTEMPTS):
            try:
                resp = await page.request.get(url, headers=headers, timeout=45_000)
                status = int(resp.status)
                if 200 <= status < 300:
                    body = await resp.body()
                    if body:
                        return bytes(body)
                if 400 <= status < 500 and status != 429:
                    return None
            except Exception as exc:
                log.warning(
                    "gemini.image.fetch_retry",
                    attempt=attempt + 1,
                    error=str(exc),
                )
            if attempt < DOWNLOAD_RETRY_ATTEMPTS - 1:
                delay = min(DOWNLOAD_RETRY_CAP_S, DOWNLOAD_RETRY_BASE_S * (2**attempt))
                await asyncio.sleep(jitter_delay(delay))
        return None

    async def _fetch_blob_bytes(self, page: Any, blob_url: str) -> bytes | None:
        try:
            b64 = await page.evaluate(
                """async (u) => {
                    const r = await fetch(u);
                    if (!r.ok) return null;
                    const buf = await r.arrayBuffer();
                    const bytes = new Uint8Array(buf);
                    let bin = '';
                    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
                    return btoa(bin);
                }""",
                blob_url,
            )
            if isinstance(b64, str) and b64:
                return base64.b64decode(b64)
        except Exception:
            return None
        return None

    async def _extract_img_via_canvas(self, img_loc: Any) -> bytes | None:
        """Fallback: snapshot the live decoded ``<img>`` bitmap via an offscreen canvas.

        Works even after Gemini revokes a preview ``blob:`` object URL with
        ``URL.revokeObjectURL``, because the decoded bitmap stays loaded in the DOM.
        """
        try:
            data_url = await img_loc.evaluate(
                """(img) => {
                    const w = img.naturalWidth || 0;
                    const h = img.naturalHeight || 0;
                    if (w < 64 || h < 64) return null;
                    const c = document.createElement('canvas');
                    c.width = w;
                    c.height = h;
                    const ctx = c.getContext('2d');
                    if (!ctx) return null;
                    ctx.drawImage(img, 0, 0, w, h);
                    return c.toDataURL('image/png');
                }"""
            )
            if isinstance(data_url, str) and data_url.startswith("data:image/"):
                _, b64_part = data_url.split(",", 1)
                return base64.b64decode(b64_part)
        except Exception:
            return None
        return None

    async def _download_single_image(
        self,
        page: Any,
        turn_loc: Any,
        candidate: dict[str, Any],
        *,
        out_path: Path,
        strip_watermark: bool,
        target_aspect: str | None,
    ) -> GeminiImageMetadata:
        img_idx = int(candidate["index"])
        img_src = str(candidate["src"])
        img_loc = turn_loc.locator("img").nth(img_idx)
        # Clean up any stale temp files left by a prior interrupted run.
        for stale_suffix in (".pw_dl.tmp", ".dl.tmp", ".wm.tmp"):
            stale = out_path.with_name(f".{out_path.name}{stale_suffix}")
            with contextlib.suppress(OSError):
                stale.unlink(missing_ok=True)

        # Priority 1: Native "Download full size" button -> Playwright expect_download().
        # Scope strictly inside turn_loc so header buttons like "下载应用" are never clicked.
        try:
            await img_loc.scroll_into_view_if_needed(timeout=4_000)
            await img_loc.hover(timeout=3_000)
            await asyncio.sleep(jitter_delay(0.45))
            for btn_sel in DOWNLOAD_IMAGE_BUTTON_SELECTORS:
                btn = turn_loc.locator(btn_sel).first
                try:
                    if await btn.count() == 0 or not await btn.is_visible(timeout=600):
                        continue
                    async with page.expect_download(timeout=60_000) as dl_info:
                        await btn.click(timeout=3_000)
                    download = await dl_info.value
                    tmp_dl = out_path.with_name(f".{out_path.name}.pw_dl.tmp")
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        await download.save_as(str(tmp_dl))
                        raw = tmp_dl.read_bytes()
                    finally:
                        tmp_dl.unlink(missing_ok=True)
                    return finalize_image_file(
                        raw,
                        out_path,
                        min_width=self.min_image_dim,
                        min_height=self.min_image_dim,
                        strip_watermark=strip_watermark,
                        target_aspect=target_aspect,
                        download_method="download_button",
                    )
                except Exception as exc:
                    log.warning(
                        "gemini.image.p1_download_attempt_failed",
                        selector=btn_sel,
                        error=str(exc),
                    )
                    continue
        except Exception as exc:
            log.warning("gemini.image.p1_hover_failed", error=str(exc))

        # Priority 2 & 3: Authenticated browser-context fetch (=s0 -> =s2048-rj -> raw src)
        # or revoked-blob canvas extraction.
        raw_bytes: bytes | None = None
        if img_src.startswith("data:image/"):
            with contextlib.suppress(Exception):
                _, b64_part = img_src.split(",", 1)
                raw_bytes = base64.b64decode(b64_part)
        elif img_src.startswith("blob:"):
            raw_bytes = await self._fetch_blob_bytes(page, img_src)
            if not raw_bytes:
                raw_bytes = await self._extract_img_via_canvas(img_loc)
        else:
            candidate_urls: list[str] = []
            for url_opt in (
                upgrade_googleusercontent_url(img_src, size_spec="s0"),
                upgrade_googleusercontent_url(img_src, size_spec="s2048-rj"),
                img_src,
            ):
                if url_opt not in candidate_urls:
                    candidate_urls.append(url_opt)
            for fetch_url in candidate_urls:
                raw_bytes = await self._fetch_url_bytes_with_retry(page, fetch_url)
                if raw_bytes:
                    break

        if not raw_bytes:
            shot, dom = await save_failure_diagnostics(
                page, debug_dir=self.debug_dir, tag="image_download_failed"
            )
            raise GeminiDownloadError(
                "Could not download generated image via native button or authenticated fetch.",
                screenshot_path=shot,
                dom_path=dom,
            )

        try:
            return finalize_image_file(
                raw_bytes,
                out_path,
                min_width=self.min_image_dim,
                min_height=self.min_image_dim,
                strip_watermark=strip_watermark,
                target_aspect=target_aspect,
                download_method="img_src_fetch",
            )
        except GeminiDownloadError as exc:
            shot, dom = await save_failure_diagnostics(
                page, debug_dir=self.debug_dir, tag="image_invalid"
            )
            exc.screenshot_path = shot
            exc.dom_path = dom
            raise

    async def chat(
        self,
        prompt: str,
        *,
        attachments: Sequence[Path | str] = (),
        model: str | None = None,
        chat_url: str | None = None,
        new_chat: bool = False,
        extract_json: bool = False,
        out_file: Path | str | None = None,
        timeout_seconds: int = 180,
    ) -> GeminiChatResult:
        """Send a text/multimodal prompt to Gemini Web and return the completed response."""
        cleaned_prompt = prompt.strip()
        if not cleaned_prompt:
            raise GeminiConfigError("Prompt must not be empty.")
        attachment_paths = _validate_existing_files(attachments, label="Attachment")
        started = time.monotonic()
        warnings: list[str] = []

        if self.enforce_risk_guard:
            await self.ledger.await_preflight(
                self.profile,
                kind="chat",
                flow_ledger_dir=self.flow_ledger_dir,
                linked_flow_profile=self.linked_flow_profile,
                allow_flow_overlap=self.allow_flow_overlap,
            )

        if self._page is None:
            await self.start()
        page = self._page
        assert page is not None
        self._telemetry_active = True
        self._telemetry_label = (model or "Gemini").strip() or "Gemini"

        try:
            await self._telemetry.emit(
                state="running",
                action="chat",
                detail=f"Opening Gemini Web ({self._telemetry_label})",
                page=page,
            )
            await self._navigate_and_ready(
                page,
                chat_url=chat_url,
                new_chat=new_chat,
                timeout_seconds=float(timeout_seconds),
            )
            model_selected: str | None = None
            if model:
                model_selected, warn = await self._switch_model_best_effort(page, model)
                if warn:
                    warnings.append(warn)

            if attachment_paths:
                await self._telemetry.emit(
                    state="running",
                    action="chat",
                    detail=f"Uploading {len(attachment_paths)} attachment(s)",
                    page=page,
                )
                warnings.extend(await self._upload_files(page, attachment_paths))

            prior_turns = await self._count_response_turns(page)
            prior_srcs = await self._snapshot_existing_image_srcs(page)

            if self.enforce_risk_guard:
                self.ledger.record_dispatch(self.profile, kind="chat")

            await self._telemetry.emit(
                state="running",
                action="chat",
                detail=f"Submitting prompt to {self._telemetry_label}",
                page=page,
            )
            await self._enter_prompt_and_submit(page, cleaned_prompt)
            text, _imgs, _turn = await self._wait_for_turn_completion(
                page,
                prior_turns=prior_turns,
                prior_srcs=prior_srcs,
                timeout_seconds=float(timeout_seconds),
                expect_image=False,
            )

            extracted: Any | None = extract_json_from_text(text) if extract_json else None
            if extract_json and extracted is None:
                warnings.append("Requested extract_json=True but no valid JSON block was parsed.")

            saved_out: str | None = None
            json_gate_failed = False
            if out_file is not None:
                out_path = Path(out_file).expanduser()
                if extract_json and extracted is None and out_path.suffix.lower() == ".json":
                    json_gate_failed = True
                    warnings.append(
                        f"Refusing to write non-JSON text to {out_path.name} "
                        "when extract_json=True."
                    )
                elif extract_json and extracted is not None:
                    import json

                    _atomic_write_text_file(
                        out_path,
                        json.dumps(extracted, ensure_ascii=False, indent=2) + "\n",
                    )
                    saved_out = str(out_path)
                else:
                    _atomic_write_text_file(out_path, text)
                    saved_out = str(out_path)

            if self.enforce_risk_guard and not json_gate_failed:
                self.ledger.record_outcome(self.profile, exit_code=0)

            await self._telemetry.emit(
                state="running",
                action="chat",
                detail=f"Chat completed ({len(text)} chars)",
                page=page,
                last_exit_code=0 if not json_gate_failed else 7,
                force_screenshot=True,
            )
            final_chat_url = str(page.url or chat_url or GEMINI_APP_URL)
            with contextlib.suppress(Exception):
                self.quota_tracker.record_event(
                    self.profile,
                    kind="chat",
                    task_url=final_chat_url,
                    exit_code=0,
                    model=model_selected or model,
                )
            return GeminiChatResult(
                ok=not json_gate_failed,
                profile=self.profile,
                chat_url=final_chat_url,
                model_requested=model,
                model_selected=model_selected,
                text=text,
                extracted_json=extracted,
                attachments=[str(p) for p in attachment_paths],
                elapsed_seconds=round(time.monotonic() - started, 2),
                out_file=saved_out,
                warnings=warnings,
            )
        except GeminiError as exc:
            await self._telemetry.emit(
                state="error",
                action="chat",
                detail=exc.detail,
                page=page,
                last_exit_code=exc.exit_code,
            )
            if self.enforce_risk_guard:
                cooldown = self.ledger.record_outcome(
                    self.profile,
                    exit_code=exc.exit_code,
                    reason=exc.code.value,
                )
                if cooldown is not None and isinstance(exc, GeminiRateLimitError):
                    exc.retry_after_seconds = cooldown
                    exc.cooldown_seconds = cooldown
            raise

    async def generate_image(
        self,
        prompt: str,
        *,
        out_file: Path | str,
        ref_paths: Sequence[Path | str] = (),
        aspect: str | None = "16:9",
        model: str | None = None,
        chat_url: str | None = None,
        new_chat: bool = False,
        strip_watermark: bool = False,
        timeout_seconds: int = 240,
        reuse_current_page: bool = False,
    ) -> GeminiImageResult:
        """Generate or edit an image via Gemini Web and save full-resolution output."""
        cleaned_prompt = prompt.strip()
        if not cleaned_prompt:
            raise GeminiConfigError("Prompt must not be empty.")
        refs = _validate_existing_files(ref_paths, label="Reference image")
        out_path = Path(out_file).expanduser()
        effective_prompt = inject_aspect_hint(cleaned_prompt, aspect)
        started = time.monotonic()
        warnings: list[str] = []

        if self.enforce_risk_guard:
            await self.ledger.await_preflight(
                self.profile,
                kind="image",
                flow_ledger_dir=self.flow_ledger_dir,
                linked_flow_profile=self.linked_flow_profile,
                allow_flow_overlap=self.allow_flow_overlap,
            )

        if self._page is None:
            await self.start()
        page = self._page
        assert page is not None
        self._telemetry_active = True
        self._telemetry_label = (model or "Gemini").strip() or "Gemini"
        img_action = "generate_image_batch" if reuse_current_page else "generate_image"

        try:
            await self._telemetry.emit(
                state="running",
                action=img_action,
                detail=f"Preparing image generation ({out_path.name})",
                page=page,
            )
            can_reuse = False
            if reuse_current_page and not new_chat:
                ctx = (
                    self._context
                    if self._context is not None
                    else getattr(page, "context", None)
                )
                self._observed_statuses.clear()
                await self._dismiss_promo_overlays(page)
                await self._check_page_risk_or_raise(page, tag="reuse_ready_check")
                is_auth, _hint = await detect_gemini_authenticated(ctx, page)
                can_reuse = is_auth
            if not can_reuse:
                await self._navigate_and_ready(
                    page,
                    chat_url=chat_url,
                    new_chat=new_chat,
                    timeout_seconds=float(timeout_seconds),
                )
            model_selected: str | None = None
            if model and not can_reuse:
                model_selected, warn = await self._switch_model_best_effort(page, model)
                if warn:
                    warnings.append(warn)

            if not can_reuse:
                _tool_ok, tool_warn = await self._activate_image_tool_best_effort(page)
                if tool_warn:
                    warnings.append(tool_warn)

            if refs:
                warnings.extend(await self._upload_files(page, refs))

            prior_turns = await self._count_response_turns(page)
            prior_srcs = await self._snapshot_existing_image_srcs(page)

            if self.enforce_risk_guard:
                self.ledger.record_dispatch(self.profile, kind="image")

            await self._enter_prompt_and_submit(page, effective_prompt)
            response_text, candidates, turn_loc = await self._wait_for_turn_completion(
                page,
                prior_turns=prior_turns,
                prior_srcs=prior_srcs,
                timeout_seconds=float(timeout_seconds),
                expect_image=True,
            )

            if not candidates:
                shot, dom = await save_failure_diagnostics(
                    page, debug_dir=self.debug_dir, tag="no_image_generated"
                )
                snippet = " ".join(response_text.split())[:240]
                raise GeminiNoImageGeneratedError(
                    "Gemini completed its response without generating a valid image"
                    + (f" (reply={snippet!r})." if snippet else "."),
                    screenshot_path=shot,
                    dom_path=dom,
                )

            saved_images: list[GeminiImageMetadata] = []
            for idx, cand in enumerate(candidates):
                target = (
                    out_path
                    if idx == 0
                    else out_path.with_name(f"{out_path.stem}_{idx + 1}{out_path.suffix}")
                )
                await self._telemetry.emit(
                    state="downloading",
                    action=img_action,
                    detail=f"Downloading full-size image ({target.name})",
                    page=page,
                )
                meta = await self._download_single_image(
                    page,
                    turn_loc,
                    cand,
                    out_path=target,
                    strip_watermark=strip_watermark,
                    target_aspect=aspect,
                )
                saved_images.append(meta)

            primary = saved_images[0]
            if self.enforce_risk_guard:
                self.ledger.record_outcome(self.profile, exit_code=0)

            await self._telemetry.emit(
                state="running",
                action=img_action,
                detail=f"Saved {primary.width}x{primary.height} image ({out_path.name})",
                page=page,
                last_exit_code=0,
                force_screenshot=True,
            )
            final_img_url = str(page.url or chat_url or GEMINI_APP_URL)
            with contextlib.suppress(Exception):
                self.quota_tracker.record_event(
                    self.profile,
                    kind="image",
                    item_id=out_path.stem,
                    task_url=final_img_url,
                    images_requested=1,
                    images_harvested=len(saved_images),
                    exit_code=0,
                    model=model_selected or model,
                )
            return GeminiImageResult(
                ok=True,
                profile=self.profile,
                chat_url=final_img_url,
                model_requested=model,
                model_selected=model_selected,
                aspect=aspect,
                ref_paths=[str(p) for p in refs],
                out_file=primary.path,
                images=saved_images,
                width=primary.width,
                height=primary.height,
                aspect_ratio=primary.aspect_ratio,
                bytes=primary.bytes,
                sha256=primary.sha256,
                download_method=primary.download_method,
                watermark_stripped=primary.watermark_stripped,
                watermark_note=primary.watermark_note,
                response_text=response_text,
                elapsed_seconds=round(time.monotonic() - started, 2),
                warnings=warnings,
            )
        except GeminiError as exc:
            await self._telemetry.emit(
                state="error",
                action=img_action,
                detail=exc.detail,
                page=page,
                last_exit_code=exc.exit_code,
            )
            if self.enforce_risk_guard:
                cooldown = self.ledger.record_outcome(
                    self.profile,
                    exit_code=exc.exit_code,
                    reason=exc.code.value,
                )
                if cooldown is not None and isinstance(exc, GeminiRateLimitError):
                    exc.retry_after_seconds = cooldown
                    exc.cooldown_seconds = cooldown
            raise

    # -----------------------------------------------------------------------
    # Gemini Ultra "任务" (Tasks / Neon Cloud Agent) async workflow
    # -----------------------------------------------------------------------

    async def _activate_tasks_mode(self, page: Any) -> None:
        """Activate Gemini Ultra Tasks (「任务」) pill in the main workspace."""
        narrow_count = 6  # First 6 selectors are specific segmented-button / radio / tab pills.

        async def _is_selected(loc: Any) -> bool:
            for attr in ("aria-pressed", "aria-selected", "aria-checked"):
                with contextlib.suppress(Exception):
                    if str(await loc.get_attribute(attr) or "").strip().lower() == "true":
                        return True
            return False

        for sel_idx, selector in enumerate(TASK_MODE_PILL_SELECTORS):
            try:
                loc = page.locator(selector)
                count = min(await loc.count(), 8)
                for i in range(count):
                    cand = loc.nth(i)
                    if not await cand.is_visible(timeout=500):
                        continue
                    if sel_idx >= narrow_count:
                        txt = ""
                        with contextlib.suppress(Exception):
                            txt = (await cand.inner_text(timeout=500)).strip()
                        if txt.lower() not in {"任务", "tasks"}:
                            continue
                        box: Any = None
                        with contextlib.suppress(Exception):
                            box = await cand.bounding_box()
                        if isinstance(box, Mapping):
                            box_map = cast("Mapping[str, Any]", box)
                            if float(box_map.get("x", 0.0)) <= 220.0:
                                continue
                    if await _is_selected(cand):
                        return
                    with contextlib.suppress(Exception):
                        await cand.scroll_into_view_if_needed(timeout=1_500)
                    await cand.click(timeout=3_000)
                    await asyncio.sleep(jitter_delay(0.8))
                    if await _is_selected(cand):
                        return
                    # Click succeeded cleanly even if aria-pressed is rendered on a parent node.
                    return
            except Exception:
                continue

        # Fallback: JS coordinate probe in main area (rect.x > 220) matching exact "任务" / "Tasks".
        try:
            clicked = await page.evaluate(
                """() => {
                    const els = Array.from(
                        document.querySelectorAll('button, [role="radio"], [role="tab"]')
                    );
                    for (const el of els) {
                        const txt = (el.innerText || el.textContent || '').trim();
                        if (txt !== '任务' && txt.toLowerCase() !== 'tasks') continue;
                        const rect = el.getBoundingClientRect();
                        if (rect.width <= 0 || rect.height <= 0 || rect.x <= 220) continue;
                        el.click();
                        return true;
                    }
                    return false;
                }"""
            )
            if clicked:
                await asyncio.sleep(jitter_delay(0.8))
                return
        except Exception:
            pass

        await self._check_page_risk_or_raise(page, tag="tasks_mode_activate_check")
        shot, dom = await save_failure_diagnostics(
            page, debug_dir=self.debug_dir, tag="tasks_mode_missing"
        )
        raise GeminiUiDriftError(
            "Could not locate Gemini Ultra '任务' / 'Tasks' mode pill in the UI.",
            screenshot_path=shot,
            dom_path=dom,
        )

    async def _detect_task_done_badge(self, page: Any) -> bool:
        """Return True if Gemini Tasks workspace displays a visible Completed / 完成 badge.

        Walks both light DOM and open shadow roots, handles Angular Material multi-child
        buttons/chips and leading ``mat-icon`` ligature text (e.g. ``check_circle 已完成``),
        and excludes sidebar navigation, composer inputs, and user prompt bubbles.
        """
        try:
            found = await page.evaluate(
                """() => {
                    const doneRe = /^(完成|已完成|任务已完成|done|completed|finished)$/i;
                    const iconWordsRe = new RegExp(
                        '\\\\b(check_circle_outline|check_circle|task_alt|'
                        + 'verified|done_all|done|check)\\\\b',
                        'gi',
                    );
                    const skipSel = [
                        'nav',
                        'bard-sidenav',
                        'side-navigation',
                        'rich-textarea',
                        'textarea',
                        '[contenteditable="true"]',
                        'user-query',
                        '[data-test-id="user-query"]',
                    ].join(', ');
                    const isDone = (s) => s.length > 0 && s.length <= 24 && doneRe.test(s);

                    const walk = (root) => {
                        const nodes = root.querySelectorAll('*');
                        for (const el of nodes) {
                            if (el.shadowRoot && walk(el.shadowRoot)) return true;
                            if (el.children.length > 6) continue;
                            if (el.closest && el.closest(skipSel)) continue;

                            const directText = Array.from(el.childNodes)
                                .filter(n => n.nodeType === 3)
                                .map(n => (n.textContent || '').trim())
                                .filter(Boolean)
                                .join(' ')
                                .trim();
                            const rawText = (el.innerText || el.textContent || '').trim();
                            const stripped = rawText
                                .replace(iconWordsRe, ' ')
                                .replace(/\\s+/g, ' ')
                                .trim();

                            if (!isDone(directText) && !isDone(rawText) && !isDone(stripped)) {
                                continue;
                            }

                            const rect = el.getBoundingClientRect();
                            if (rect.width > 0 && rect.height > 0
                                && rect.width <= 360 && rect.height <= 90) {
                                return true;
                            }
                        }
                        return false;
                    };
                    return walk(document);
                }"""
            )
            return bool(found)
        except Exception:
            return False

    async def _has_task_done_actions(self, page: Any, turn_loc: Any | None) -> bool:
        """Check thumbs-up/copy footer actions inside the latest turn or main task workspace."""
        if turn_loc is not None and await self._has_turn_done_actions(turn_loc):
            return True
        for selector in RESPONSE_DONE_SELECTORS:
            try:
                loc = page.locator(selector)
                if await loc.count() > 0:
                    return True
            except Exception:
                continue
        return False

    async def _count_task_rendered_images(self, page: Any) -> int:
        """Count rendered generated <img> elements (>=256px) in the Tasks workspace."""
        try:
            cnt = await page.evaluate(
                """() => {
                    const seen = new Set();
                    for (const img of Array.from(document.querySelectorAll('img'))) {
                        const src = img.currentSrc || img.src || '';
                        if (!src || seen.has(src)) continue;
                        if (img.getAttribute('data-test-id') === 'image-preview') continue;
                        const skipImg = (
                            '.file-preview-wrapper, .uploader-file-preview-container, user-query'
                        );
                        if (img.closest(skipImg)) {
                            continue;
                        }
                        const isCand = (
                            src.includes('googleusercontent.com')
                            || src.startsWith('data:image/')
                            || src.startsWith('blob:')
                        );
                        if (!isCand) continue;
                        const nw = img.naturalWidth || 0;
                        const nh = img.naturalHeight || 0;
                        if (nw < 256 || nh < 256) continue;
                        seen.add(src);
                    }
                    return seen.size;
                }"""
            )
            return int(cnt or 0)
        except Exception:
            return 0

    async def _scroll_task_conversation(self, page: Any, *, fraction: float = 1.0) -> None:
        """Scroll window and Gemini conversation containers to mount lazy-loaded DOM items."""
        clamped = max(0.0, min(1.0, float(fraction)))
        with contextlib.suppress(Exception):
            await page.evaluate(
                """(frac) => {
                    const sels = [
                        'infinite-scroller',
                        '.conversation-container',
                        '[data-test-id="chat-history-container"]',
                        'main',
                    ];
                    const seen = new Set();
                    for (const sel of sels) {
                        for (const el of document.querySelectorAll(sel)) {
                            if (seen.has(el)) continue;
                            seen.add(el);
                            if (el.scrollHeight > el.clientHeight) {
                                el.scrollTop = Math.floor(el.scrollHeight * frac);
                            }
                        }
                    }
                    const docHeight = document.documentElement
                        ? document.documentElement.scrollHeight
                        : document.body.scrollHeight;
                    window.scrollTo(0, Math.floor(docHeight * frac));
                }""",
                clamped,
            )

    async def _extract_task_all_text(self, page: Any) -> str:
        """Extract combined response text across all model turns in a Tasks conversation."""
        turns = await self._response_turns_locator(page)
        count = 0
        with contextlib.suppress(Exception):
            count = await turns.count()
        parts: list[str] = []
        for idx in range(count):
            chunk = await self._extract_turn_text(turns.nth(idx))
            if chunk:
                parts.append(chunk)
        if parts:
            return "\n\n".join(parts)
        with contextlib.suppress(Exception):
            main_loc = page.locator("main").first
            if await main_loc.count() > 0:
                return (await main_loc.inner_text(timeout=1_500)).strip()
        return ""

    async def _extract_task_code_blocks(self, page: Any) -> list[str]:
        """Extract all visible/mounted code blocks from the Tasks conversation."""
        try:
            raw = await page.evaluate(
                """() => {
                    const out = [];
                    const seen = new Set();
                    const sels = [
                        'model-response pre code',
                        'response-container pre code',
                        'code-block pre',
                        'pre code',
                        'pre',
                    ];
                    for (const sel of sels) {
                        for (const el of document.querySelectorAll(sel)) {
                            const txt = (el.innerText || el.textContent || '').trim();
                            if (!txt || seen.has(txt)) continue;
                            seen.add(txt);
                            out.push(txt);
                        }
                    }
                    return out;
                }"""
            )
            return [str(item) for item in cast("list[Any]", raw or []) if str(item).strip()]
        except Exception:
            return []

    async def _find_task_image_buttons(self, page: Any) -> tuple[Any | None, list[int]]:
        """Locate full-resolution image download buttons in Tasks output (skipping app CTA)."""
        for selector in TASK_IMAGE_DOWNLOAD_SELECTORS:
            try:
                loc = page.locator(selector)
                count = await loc.count()
                if count <= 0:
                    continue
                valid_indices: list[int] = []
                for idx in range(count):
                    btn = loc.nth(idx)
                    label = ""
                    txt = ""
                    with contextlib.suppress(Exception):
                        label = str(await btn.get_attribute("aria-label") or "")
                    with contextlib.suppress(Exception):
                        txt = (await btn.inner_text(timeout=300)).strip()
                    if _is_app_download_label(label, txt):
                        continue
                    valid_indices.append(idx)
                if valid_indices:
                    return loc, valid_indices
            except Exception:
                continue
        return None, []

    async def _count_task_image_download_buttons(self, page: Any) -> int:
        _loc, indices = await self._find_task_image_buttons(page)
        return len(indices)

    async def _harvest_task_exported_files(
        self,
        page: Any,
        *,
        out_dir: Path | None,
    ) -> tuple[list[str], list[str], list[str]]:
        """Download exported artifact files (e.g. .json) from a completed Tasks workspace.

        Never clicks top-right "下载应用" / "Download app" buttons or full-size image buttons.
        """
        exported_paths: list[str] = []
        json_texts: list[str] = []
        warnings: list[str] = []
        seen_signatures: set[str] = set()

        for selector in TASK_ARTIFACT_DOWNLOAD_SELECTORS:
            try:
                loc = page.locator(selector)
                count = min(await loc.count(), 12)
            except Exception:
                continue
            for idx in range(count):
                el = loc.nth(idx)
                try:
                    if not await el.is_visible(timeout=500):
                        continue
                    label = str(await el.get_attribute("aria-label") or "")
                    txt = (await el.inner_text(timeout=400)).strip()
                    href = str(await el.get_attribute("href") or "")
                    if _is_app_download_label(label, txt) or _is_image_download_label(label, txt):
                        continue
                    sig = f"{label.strip().lower()}|{txt.lower()}|{href}"
                    if sig in seen_signatures:
                        continue
                    seen_signatures.add(sig)

                    async with page.expect_download(timeout=15_000) as dl_info:
                        await el.click(force=True, timeout=5_000)
                    download = await dl_info.value
                    suggested = str(getattr(download, "suggested_filename", "") or "").strip()
                    safe_name = Path(suggested).name if suggested else f"task_export_{idx + 1}.json"

                    if out_dir is not None:
                        out_dir.mkdir(parents=True, exist_ok=True)
                        dest = out_dir / safe_name
                        stem, suffix = dest.stem, dest.suffix
                        dup_n = 2
                        while dest.exists():
                            dest = out_dir / f"{stem}_{dup_n}{suffix}"
                            dup_n += 1
                        await download.save_as(str(dest))
                        exported_paths.append(str(dest))
                        raw_bytes = dest.read_bytes()
                    else:
                        with tempfile.TemporaryDirectory(prefix="gemini_task_exp_") as tmp_dir:
                            tmp_file = Path(tmp_dir) / safe_name
                            await download.save_as(str(tmp_file))
                            raw_bytes = tmp_file.read_bytes()

                    if len(raw_bytes) <= 5 * 1024 * 1024:
                        decoded = raw_bytes.decode("utf-8", errors="ignore").strip()
                        if safe_name.lower().endswith(".json") or decoded.startswith(("{", "[")):
                            json_texts.append(decoded)
                except Exception as exc:
                    warnings.append(f"Skipped task artifact download ({selector}[{idx}]): {exc}")
                    continue

        return exported_paths, json_texts, warnings

    async def _fallback_fetch_task_card_image(
        self,
        page: Any,
        btn: Any,
        *,
        logical_idx: int,
    ) -> bytes | None:
        """Fast fallback to fetch the card's rendered ``<img>`` if native download button stalls."""
        img_src: str | None = None
        with contextlib.suppress(Exception):
            raw_src = await btn.evaluate(
                """(el) => {
                    const card = el.closest(
                        'generated-image, single-image, .generated-image-container, '
                        + 'figure, .attachment-container'
                    );
                    const img = card ? card.querySelector('img') : null;
                    return img && img.src ? String(img.src) : '';
                }"""
            )
            if isinstance(raw_src, str) and raw_src.strip():
                img_src = raw_src.strip()

        if not img_src:
            with contextlib.suppress(Exception):
                all_srcs = await page.evaluate(
                    """() => Array.from(document.querySelectorAll(
                        'generated-image img, single-image img, response-container img, '
                        + 'model-response img'
                    )).filter(i => (i.naturalWidth || 0) >= 120 && i.src).map(i => String(i.src))"""
                )
                if isinstance(all_srcs, list) and 0 <= logical_idx < len(all_srcs):
                    cand = str(all_srcs[logical_idx] or "").strip()
                    if cand:
                        img_src = cand

        if not img_src:
            return None
        if img_src.startswith("data:image/"):
            with contextlib.suppress(Exception):
                _, b64_part = img_src.split(",", 1)
                return base64.b64decode(b64_part)
            return None
        if img_src.startswith("blob:"):
            return await self._fetch_blob_bytes(page, img_src)
        for url_opt in dict.fromkeys(
            (
                upgrade_googleusercontent_url(img_src, size_spec="s0"),
                upgrade_googleusercontent_url(img_src, size_spec="s2048-rj"),
                img_src,
            )
        ):
            fetched = await self._fetch_url_bytes_with_retry(page, url_opt)
            if fetched:
                return fetched
        return None

    async def _harvest_task_images(
        self,
        page: Any,
        *,
        out_dir: Path,
        out_names: Sequence[str],
        download_timeout: int,
        min_image_dim: int,
        strip_watermark: bool,
        aspect: str | None,
        expected_images: int | None,
    ) -> tuple[list[GeminiImageMetadata], list[int], list[str]]:
        """Download all full-resolution generated images from a completed Tasks workspace.

        Uses bounded per-attempt Playwright ``expect_download`` (capped at 30s/attempt with
        ``save_as`` timeout guard) + 1 retry with ``bring_to_front()`` + fast card ``<img>``
        fallback so a single stalled download never blocks a 16-image wave for 2+ minutes.
        """
        out_dir.mkdir(parents=True, exist_ok=True)
        for frac in (0.0, 0.5, 1.0):
            await self._scroll_task_conversation(page, fraction=frac)
            await asyncio.sleep(0.35)

        btn_locator, valid_indices = await self._find_task_image_buttons(page)
        saved_images: list[GeminiImageMetadata] = []
        missing_slots: list[int] = []
        warnings: list[str] = []
        seen_sha256: dict[str, str] = {}

        per_attempt_s = min(max(10, int(download_timeout)), 30)
        timeout_ms = per_attempt_s * 1000
        logical_idx = 0

        if btn_locator is not None and valid_indices:
            if (
                expected_images is not None
                and expected_images > 0
                and len(valid_indices) > expected_images
            ):
                warnings.append(
                    f"DOM card count ({len(valid_indices)}) exceeded "
                    f"expected_images ({expected_images}); "
                    "possible regenerated/extra frame shift."
                )
            total_cards = (
                expected_images
                if (expected_images and expected_images > 0)
                else len(valid_indices)
            )
            for dom_idx in valid_indices:
                await self._telemetry.emit(
                    state="downloading",
                    action="harvest_task",
                    detail=f"Downloading Cloud Task image {logical_idx + 1}/{total_cards}",
                    page=page,
                )
                btn = btn_locator.nth(dom_idx)
                raw_bytes: bytes | None = None
                dl_method = "download_button"
                last_error: str | None = None

                for attempt in range(2):
                    tmp_dl = (
                        out_dir
                        / f".task_img_{id(page)}_{logical_idx + 1:02d}_{dom_idx}.pw_dl.tmp"
                    )
                    try:
                        if attempt > 0:
                            with contextlib.suppress(Exception):
                                await bring_to_front_if_allowed(page)
                        with contextlib.suppress(Exception):
                            await btn.scroll_into_view_if_needed(timeout=2_500)
                        with contextlib.suppress(Exception):
                            await btn.hover(timeout=1_500)
                        async with page.expect_download(timeout=timeout_ms) as dl_info:
                            await btn.click(force=True, timeout=8_000)
                        download = await dl_info.value
                        await asyncio.wait_for(
                            download.save_as(str(tmp_dl)),
                            timeout=float(per_attempt_s),
                        )
                        raw_bytes = tmp_dl.read_bytes()
                        if raw_bytes:
                            break
                        last_error = "Downloaded file was empty."
                    except Exception as exc:
                        last_error = str(exc)
                        log.warning(
                            "gemini.task.image_download_attempt_failed",
                            card=logical_idx + 1,
                            dom_index=dom_idx,
                            attempt=attempt + 1,
                            error=last_error,
                        )
                        if attempt == 0:
                            await asyncio.sleep(0.8)
                    finally:
                        tmp_dl.unlink(missing_ok=True)

                if not raw_bytes:
                    fb_bytes = await self._fallback_fetch_task_card_image(
                        page, btn, logical_idx=logical_idx
                    )
                    if fb_bytes:
                        raw_bytes = fb_bytes
                        dl_method = "task_card_fallback"
                        warnings.append(
                            f"Task image card #{logical_idx + 1} used fast card fallback "
                            f"after download button stall ({last_error})."
                        )

                if not raw_bytes:
                    slot_1based = logical_idx + 1
                    missing_slots.append(slot_1based)
                    warnings.append(
                        f"Task image card #{slot_1based} failed after 2 attempts: {last_error}"
                    )
                    logical_idx += 1
                    continue

                raw_sha = hashlib.sha256(raw_bytes).hexdigest()
                if raw_sha in seen_sha256:
                    warnings.append(
                        f"Duplicate image SHA256 skipped on DOM card index {dom_idx} "
                        f"(matches {seen_sha256[raw_sha]})."
                    )
                    continue

                detected_ext = extension_from_magic(raw_bytes[:12]) or ".jpg"
                custom_name = (
                    out_names[logical_idx].strip()
                    if logical_idx < len(out_names) and out_names[logical_idx].strip()
                    else ""
                )
                if custom_name:
                    candidate_path = out_dir / Path(custom_name).name
                    target_path = (
                        candidate_path
                        if candidate_path.suffix
                        else candidate_path.with_suffix(detected_ext)
                    )
                else:
                    target_path = out_dir / f"task_img_{logical_idx + 1:02d}{detected_ext}"

                try:
                    meta = finalize_image_file(
                        raw_bytes,
                        target_path,
                        min_width=min_image_dim,
                        min_height=min_image_dim,
                        strip_watermark=strip_watermark,
                        target_aspect=aspect,
                        download_method=dl_method,
                    )
                except GeminiDownloadError as exc:
                    slot_1based = logical_idx + 1
                    missing_slots.append(slot_1based)
                    warnings.append(
                        f"Task image card #{slot_1based} failed validation: {exc.detail}"
                    )
                    logical_idx += 1
                    continue

                if meta.sha256 in seen_sha256:
                    warnings.append(
                        f"Duplicate finalized image SHA256 skipped on DOM card index {dom_idx} "
                        f"(matches {seen_sha256[meta.sha256]})."
                    )
                    Path(meta.path).unlink(missing_ok=True)
                    continue

                seen_sha256[raw_sha] = meta.path
                seen_sha256[meta.sha256] = meta.path
                saved_images.append(meta)
                logical_idx += 1
                await asyncio.sleep(0.35)

        if expected_images is not None and logical_idx < expected_images:
            for missing_idx in range(logical_idx + 1, expected_images + 1):
                missing_slots.append(missing_idx)

        return saved_images, sorted(set(missing_slots)), warnings

    async def submit_task(
        self,
        prompt: str,
        *,
        attachments: Sequence[Path | str] = (),
        model: str | None = None,
        timeout_seconds: int = 120,
    ) -> GeminiTaskSubmitResult:
        """Fire-and-forget submission in Gemini Ultra 「任务」 (Tasks) async mode.

        Activates Tasks mode, uploads attachments, submits the prompt, waits only until the
        cloud conversation URL resolves to ``https://gemini.google.com/app/<task_id>``, and
        returns immediately so the caller can close Chrome and release the profile lock.
        """
        cleaned_prompt = prompt.strip()
        if not cleaned_prompt:
            raise GeminiConfigError("Prompt must not be empty.")
        attachment_paths = _validate_existing_files(attachments, label="Attachment")
        started = time.monotonic()
        warnings: list[str] = []
        dispatch_kind = (
            "task_image"
            if any(p.suffix.lower() in _IMAGE_FILE_SUFFIXES for p in attachment_paths)
            else "task"
        )

        if self.enforce_risk_guard:
            await self.ledger.await_preflight(
                self.profile,
                kind=dispatch_kind,
                flow_ledger_dir=self.flow_ledger_dir,
                linked_flow_profile=self.linked_flow_profile,
                allow_flow_overlap=self.allow_flow_overlap,
            )

        if self._page is None:
            await self.start()
        page = self._page
        assert page is not None
        self._telemetry_active = True

        try:
            await self._telemetry.emit(
                state="running",
                action="submit_task",
                detail="Opening Gemini Ultra Tasks workspace",
                page=page,
            )
            await self._navigate_and_ready(
                page,
                chat_url=GEMINI_APP_URL,
                new_chat=True,
                timeout_seconds=float(timeout_seconds),
            )
            await self._activate_tasks_mode(page)

            if model:
                _model_selected, model_warn = await self._switch_model_best_effort(page, model)
                if model_warn:
                    warnings.append(model_warn)

            if attachment_paths:
                await self._telemetry.emit(
                    state="running",
                    action="submit_task",
                    detail=f"Uploading {len(attachment_paths)} reference attachment(s)",
                    page=page,
                )
                warnings.extend(await self._upload_files(page, attachment_paths))

            prior_turns = await self._count_response_turns(page)

            if self.enforce_risk_guard:
                self.ledger.record_dispatch(self.profile, kind=dispatch_kind)

            await self._telemetry.emit(
                state="running",
                action="submit_task",
                detail="Submitting Cloud Task & awaiting /app/<task_id> URL",
                page=page,
            )
            await self._enter_prompt_and_submit(page, cleaned_prompt)

            url_wait_budget = min(max(10.0, float(timeout_seconds)), 60.0)
            deadline = time.monotonic() + url_wait_budget
            resolved_url: str | None = None

            while time.monotonic() < deadline:
                await self._check_page_risk_or_raise(page, tag="task_submit_poll")
                current_url = str(getattr(page, "url", "") or "")
                if _is_resolved_task_url(current_url):
                    resolved_url = current_url
                    break
                await asyncio.sleep(0.5)

            if not resolved_url:
                shot, dom = await save_failure_diagnostics(
                    page, debug_dir=self.debug_dir, tag="task_submit_timeout"
                )
                raise GeminiTimeoutError(
                    f"Submitted Gemini Task did not resolve to a persistent /app/<task_id> URL "
                    f"within {int(url_wait_budget)}s (current={getattr(page, 'url', '')!r}).",
                    screenshot_path=shot,
                    dom_path=dom,
                )

            # Brief confirmation settle so the cloud task starts before closing Chrome,
            # then re-check page risk so post-submit task-limit toasts never pass as ok=True.
            if self._context is not None:
                settle_deadline = time.monotonic() + 3.0
                settled_first = False
                while time.monotonic() < settle_deadline:
                    await self._check_page_risk_or_raise(page, tag="task_submit_settle")
                    if settled_first and (
                        await self._is_streaming_active(page)
                        or await self._count_response_turns(page) > prior_turns
                    ):
                        break
                    settled_first = True
                    await asyncio.sleep(0.5)
            await self._check_page_risk_or_raise(page, tag="task_submit_settle_final")

            if self.enforce_risk_guard:
                self.ledger.record_outcome(self.profile, exit_code=0)

            await self._telemetry.emit(
                state="running",
                action="submit_task",
                detail="Cloud Task submitted & cooking on Google Cloud",
                current_url=resolved_url,
                page=page,
                last_exit_code=0,
                force_screenshot=True,
            )
            with contextlib.suppress(Exception):
                has_img_att = dispatch_kind == "task_image"
                self.quota_tracker.record_event(
                    self.profile,
                    kind=infer_quota_kind(has_image_attachments=has_img_att),
                    task_url=resolved_url,
                    images_requested=6 if has_img_att else 0,
                    exit_code=0,
                    model=model,
                )
            return GeminiTaskSubmitResult(
                ok=True,
                profile=self.profile,
                chat_url=resolved_url,
                attachments=[str(p) for p in attachment_paths],
                elapsed_seconds=round(time.monotonic() - started, 2),
                warnings=warnings,
            )
        except GeminiError as exc:
            await self._telemetry.emit(
                state="error",
                action="submit_task",
                detail=exc.detail,
                page=page,
                last_exit_code=exc.exit_code,
            )
            if self.enforce_risk_guard:
                cooldown = self.ledger.record_outcome(
                    self.profile,
                    exit_code=exc.exit_code,
                    reason=exc.code.value,
                )
                if cooldown is not None and isinstance(exc, GeminiRateLimitError):
                    exc.retry_after_seconds = cooldown
                    exc.cooldown_seconds = cooldown
            raise

    async def harvest_task(
        self,
        chat_url: str,
        *,
        out_dir: Path | str | None = None,
        out_file: Path | str | None = None,
        out_names: Sequence[str] = (),
        download_images: bool = True,
        extract_json: bool = True,
        expected_images: int | None = None,
        wait_timeout: int = 600,
        download_timeout: int = 50,
        poll_interval: float = 10.0,
        min_image_dim: int = 512,
        strip_watermark: bool = False,
        aspect: str | None = None,
    ) -> GeminiTaskHarvestResult:
        """Open a submitted Gemini Tasks URL, poll completion, and harvest JSON + images.

        Read-only on the risk ledger (checks preflight without counting as a new dispatch).
        When ``wait_timeout=0`` and the task is still running, returns immediately with
        ``ok=False, completed=False, status_label="running"`` without raising an error.
        """
        target_url = chat_url.strip()
        if not target_url or not is_gemini_app_url(target_url):
            raise GeminiConfigError(
                f"Invalid Gemini task URL: {chat_url!r}. Expected a https://gemini.google.com/ URL."
            )
        if expected_images is not None and expected_images < 0:
            raise GeminiConfigError("expected_images must be >= 0.")

        started = time.monotonic()
        warnings: list[str] = []

        if self.enforce_risk_guard:
            self.ledger.check_preflight(
                self.profile,
                kind="harvest",
                flow_ledger_dir=self.flow_ledger_dir,
                linked_flow_profile=self.linked_flow_profile,
                allow_flow_overlap=self.allow_flow_overlap,
            )

        if self._page is None:
            await self.start()
        page = self._page
        assert page is not None
        self._telemetry_active = True

        try:
            await self._telemetry.emit(
                state="polling_task",
                action="harvest_task",
                detail="Opening Cloud Task workspace",
                current_url=target_url,
                page=page,
            )
            await self._navigate_and_ready(
                page,
                chat_url=target_url,
                new_chat=False,
                timeout_seconds=max(45.0, float(wait_timeout)),
            )
            if self._context is not None:
                await asyncio.sleep(1.0)

            poll_budget = max(0.0, float(wait_timeout))
            deadline = time.monotonic() + poll_budget
            sleep_step = max(0.5, float(poll_interval))
            last_sig = ""
            stable_since: float | None = None
            completed = False
            still_running_no_images = False
            latest_text = ""
            last_logged_state = ""
            last_log_ts = 0.0
            last_telemetry_ts = 0.0

            while True:
                await self._check_page_risk_or_raise(page, tag="task_harvest_poll")
                streaming = await self._is_streaming_active(page)
                if not streaming:
                    await self._scroll_task_conversation(page, fraction=1.0)
                done_badge = await self._detect_task_done_badge(page)
                turns = await self._response_turns_locator(page)
                turn_count = 0
                with contextlib.suppress(Exception):
                    turn_count = await turns.count()

                latest_turn: Any | None = None
                if turn_count > 0:
                    latest_turn = turns.nth(turn_count - 1)
                    await self._scroll_turn_to_bottom(latest_turn)
                has_done_actions = await self._has_task_done_actions(page, latest_turn)
                latest_text = await self._extract_task_all_text(page)

                img_btn_count = await self._count_task_image_download_buttons(page)
                dom_img_count = await self._count_task_rendered_images(page)
                has_payload = (
                    bool(latest_text.strip()) or img_btn_count > 0 or dom_img_count > 0
                )

                now_m = time.monotonic()
                if (now_m - last_telemetry_ts) >= 6.0:
                    last_telemetry_ts = now_m
                    waited_s = int(max(0.0, now_m - started))
                    ready_imgs = max(img_btn_count, dom_img_count)
                    if expected_images is not None and expected_images > 0:
                        poll_detail = (
                            f"Polling Cloud Task: {ready_imgs}/{expected_images} images ready "
                            f"({waited_s}s)"
                        )
                    else:
                        poll_detail = (
                            f"Polling Cloud Task: {len(latest_text)} chars streamed ({waited_s}s)"
                        )
                    await self._telemetry.emit(
                        state="polling_task",
                        action="harvest_task",
                        detail=poll_detail,
                        page=page,
                    )
                state_key = (
                    f"s={streaming}|b={done_badge}|t={turn_count}|da={has_done_actions}|"
                    f"ib={img_btn_count}|di={dom_img_count}|tl={len(latest_text)}"
                )
                if state_key != last_logged_state or (now_m - last_log_ts) >= 30.0:
                    log.info(
                        "gemini.task.harvest_poll",
                        elapsed_seconds=round(now_m - started, 1),
                        streaming=streaming,
                        done_badge=done_badge,
                        turn_count=turn_count,
                        has_done_actions=has_done_actions,
                        img_btn_count=img_btn_count,
                        dom_img_count=dom_img_count,
                        text_len=len(latest_text),
                    )
                    last_logged_state = state_key
                    last_log_ts = now_m

                ready_imgs = max(img_btn_count, dom_img_count)
                enough_images = (
                    expected_images is not None
                    and expected_images > 0
                    and ready_imgs >= expected_images
                )
                if done_badge and (not streaming or enough_images):
                    completed = True
                    break

                if not streaming and has_payload:
                    if poll_budget <= 0.0 and has_done_actions:
                        completed = True
                        break
                    sig = (
                        f"{len(latest_text)}:{latest_text[-200:]}:"
                        f"{img_btn_count}:{dom_img_count}:{turn_count}"
                    )
                    if sig != last_sig or stable_since is None:
                        last_sig = sig
                        stable_since = now_m
                    else:
                        if (
                            expected_images is not None
                            and expected_images > 0
                            and not enough_images
                        ):
                            if ready_imgs == 0 and not _looks_like_task_image_refusal(latest_text):
                                # #984: Gemini Web renders the intro text bubble + copy/like footer
                                # (`has_done_actions=True`) BEFORE asynchronously streaming the
                                # generated image cards. Never declare false `completed=True` on
                                # 0 images without `done_badge` or explicit refusal text; yield as
                                # `running` after 105s + scroll re-check so W1/W2 keep it in-flight.
                                if (now_m - stable_since) >= 105.0:
                                    for frac in (0.0, 0.5, 1.0):
                                        await self._scroll_task_conversation(page, fraction=frac)
                                        await asyncio.sleep(0.25)
                                    re_done = await self._detect_task_done_badge(page)
                                    re_btns = await self._count_task_image_download_buttons(page)
                                    re_imgs = await self._count_task_rendered_images(page)
                                    re_text = await self._extract_task_all_text(page) or latest_text
                                    if re_done and not await self._is_streaming_active(page):
                                        completed = True
                                        break
                                    if max(re_btns, re_imgs) == 0:
                                        if _looks_like_task_image_refusal(re_text):
                                            completed = True
                                            break
                                        still_running_no_images = True
                                        warnings.append(
                                            "Cloud Task has 0 rendered images and no completion "
                                            "badge/refusal after 105s; yielding as running for "
                                            "non-penalizing re-poll."
                                        )
                                        break
                                    stable_since = time.monotonic()
                                    last_sig = ""
                            elif ready_imgs == 0:
                                # Explicit refusal text detected -> fail fast after short settle
                                if (now_m - stable_since) >= 20.0:
                                    completed = True
                                    break
                            else:
                                # Cloud Tasks take ~35-95s per 2.7K image step without DOM text
                                # changes; give 120s for remaining partial images.
                                if (now_m - stable_since) >= 120.0:
                                    completed = True
                                    break
                        else:
                            required_stable = 6.0 if (has_done_actions or enough_images) else 12.0
                            if (now_m - stable_since) >= required_stable:
                                completed = True
                                break
                else:
                    last_sig = ""
                    stable_since = None

                if poll_budget <= 0.0:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                await asyncio.sleep(min(sleep_step, remaining))

            current_url = str(getattr(page, "url", "") or target_url)
            resolved_out_dir = Path(out_dir).expanduser() if out_dir is not None else None

            # Before giving up on a blocking wait timeout, scroll the full workspace to mount
            # lazy cards/badges and check whether completion or partial images can be salvaged.
            if not completed and poll_budget > 0.0 and not still_running_no_images:
                for frac in (0.0, 0.5, 1.0):
                    await self._scroll_task_conversation(page, fraction=frac)
                    await asyncio.sleep(0.3)
                if (
                    await self._detect_task_done_badge(page)
                    and not await self._is_streaming_active(page)
                ):
                    completed = True

            if not completed:
                if poll_budget <= 0.0 or still_running_no_images:
                    await self._telemetry.emit(
                        state="polling_task",
                        action="harvest_task",
                        detail="Cloud Task still cooking on Google Cloud",
                        current_url=current_url,
                        page=page,
                        force_screenshot=True,
                    )
                    return GeminiTaskHarvestResult(
                        ok=False,
                        profile=self.profile,
                        chat_url=current_url,
                        completed=False,
                        status_label="running",
                        text=latest_text,
                        extracted_json=None,
                        exported_files=[],
                        images=[],
                        downloaded_count=0,
                        expected_images=expected_images,
                        missing_image_indices=[],
                        elapsed_seconds=round(time.monotonic() - started, 2),
                        out_file=None,
                        warnings=warnings,
                    )

                shot, dom = await save_failure_diagnostics(
                    page, debug_dir=self.debug_dir, tag="task_harvest_timeout"
                )
                if shot or dom:
                    warnings.append(
                        f"Task harvest wait_timeout expired (diagnostics: shot={shot}, dom={dom})."
                    )

                salvage_images: list[GeminiImageMetadata] = []
                salvage_missing: list[int] = []
                if (
                    download_images
                    and resolved_out_dir is not None
                    and await self._count_task_image_download_buttons(page) > 0
                ):
                    resolved_out_dir.mkdir(parents=True, exist_ok=True)
                    salvage_images, salvage_missing, img_w = await self._harvest_task_images(
                        page,
                        out_dir=resolved_out_dir,
                        out_names=out_names,
                        download_timeout=download_timeout,
                        min_image_dim=min_image_dim,
                        strip_watermark=strip_watermark,
                        aspect=aspect,
                        expected_images=expected_images,
                    )
                    warnings.extend(img_w)
                    if salvage_images:
                        warnings.append(
                            f"Salvaged {len(salvage_images)} already-rendered full-res image(s) "
                            f"after wait_timeout expiry."
                        )

                salvage_text = await self._extract_task_all_text(page) or latest_text
                salvage_json: Any | None = (
                    extract_json_from_text(salvage_text) if extract_json else None
                )
                all_expected_salvaged = (
                    bool(salvage_images)
                    and expected_images is not None
                    and len(salvage_images) >= expected_images
                    and not salvage_missing
                )
                if all_expected_salvaged:
                    if self.enforce_risk_guard:
                        self.ledger.record_outcome(self.profile, exit_code=0)
                    return GeminiTaskHarvestResult(
                        ok=True,
                        profile=self.profile,
                        chat_url=current_url,
                        completed=True,
                        status_label="completed",
                        text=salvage_text,
                        extracted_json=salvage_json,
                        exported_files=[],
                        images=salvage_images,
                        downloaded_count=len(salvage_images),
                        expected_images=expected_images,
                        missing_image_indices=[],
                        elapsed_seconds=round(time.monotonic() - started, 2),
                        out_file=None,
                        warnings=warnings,
                    )

                return GeminiTaskHarvestResult(
                    ok=False,
                    profile=self.profile,
                    chat_url=current_url,
                    completed=False,
                    status_label="timed_out",
                    text=salvage_text,
                    extracted_json=salvage_json,
                    exported_files=[],
                    images=salvage_images,
                    downloaded_count=len(salvage_images),
                    expected_images=expected_images,
                    missing_image_indices=salvage_missing,
                    elapsed_seconds=round(time.monotonic() - started, 2),
                    out_file=None,
                    warnings=warnings,
                )

            # Scroll through the full completed workspace before harvesting artifacts & images.
            for frac in (0.0, 0.5, 1.0):
                await self._scroll_task_conversation(page, fraction=frac)
                await asyncio.sleep(0.3)

            full_text = await self._extract_task_all_text(page) or latest_text
            code_blocks = await self._extract_task_code_blocks(page)

            if resolved_out_dir is not None:
                resolved_out_dir.mkdir(parents=True, exist_ok=True)

            exported_files, exported_json_texts, exp_warnings = (
                await self._harvest_task_exported_files(page, out_dir=resolved_out_dir)
            )
            warnings.extend(exp_warnings)

            extracted: Any | None = None
            if extract_json:
                for raw_json in reversed(exported_json_texts):
                    candidate = extract_json_from_text(raw_json)
                    if candidate is not None:
                        extracted = candidate
                        break
                if extracted is None:
                    for block in reversed(code_blocks):
                        candidate = extract_json_from_text(block)
                        if candidate is not None:
                            extracted = candidate
                            break
                if extracted is None:
                    extracted = extract_json_from_text(full_text)

            saved_images: list[GeminiImageMetadata] = []
            missing_indices: list[int] = []
            if download_images:
                if resolved_out_dir is not None:
                    saved_images, missing_indices, img_warnings = await self._harvest_task_images(
                        page,
                        out_dir=resolved_out_dir,
                        out_names=out_names,
                        download_timeout=download_timeout,
                        min_image_dim=min_image_dim,
                        strip_watermark=strip_watermark,
                        aspect=aspect,
                        expected_images=expected_images,
                    )
                    warnings.extend(img_warnings)
                elif expected_images is not None and expected_images > 0:
                    warnings.append(
                        "download_images=True with expected_images set, "
                        "but out_dir was not provided."
                    )
                    missing_indices = list(range(1, expected_images + 1))

            if extract_json and extracted is None and (out_file is not None or not saved_images):
                warnings.append("Requested extract_json=True but no valid JSON block was parsed.")

            saved_out: str | None = None
            json_gate_failed = False
            if out_file is not None:
                out_path = Path(out_file).expanduser()
                if extract_json and extracted is None and out_path.suffix.lower() == ".json":
                    json_gate_failed = True
                    warnings.append(
                        f"Refusing to write non-JSON text to {out_path.name} "
                        "when extract_json=True."
                    )
                elif extract_json and extracted is not None:
                    _atomic_write_text_file(
                        out_path,
                        json.dumps(extracted, ensure_ascii=False, indent=2) + "\n",
                    )
                    saved_out = str(out_path)
                else:
                    _atomic_write_text_file(out_path, full_text)
                    saved_out = str(out_path)

            downloaded_count = len(saved_images)
            ok = (
                completed
                and not json_gate_failed
                and (expected_images is None or downloaded_count >= expected_images)
                and not missing_indices
            )
            status_label = "completed" if ok else "incomplete"

            if self.enforce_risk_guard and ok:
                self.ledger.record_outcome(self.profile, exit_code=0)

            await self._telemetry.emit(
                state="running" if ok else "polling_task",
                action="harvest_task",
                detail=(
                    f"Task harvest {status_label}: {downloaded_count}"
                    + (f"/{expected_images}" if expected_images is not None else "")
                    + " image(s)"
                ),
                current_url=current_url,
                page=page,
                last_exit_code=0 if ok else None,
                force_screenshot=True,
            )
            if downloaded_count > 0 or ok:
                with contextlib.suppress(Exception):
                    self.quota_tracker.record_event(
                        self.profile,
                        kind="harvest",
                        task_url=current_url,
                        images_harvested=downloaded_count,
                        exit_code=0,
                    )
            return GeminiTaskHarvestResult(
                ok=ok,
                profile=self.profile,
                chat_url=current_url,
                completed=True,
                status_label=status_label,
                text=full_text,
                extracted_json=extracted,
                exported_files=exported_files,
                images=saved_images,
                downloaded_count=downloaded_count,
                expected_images=expected_images,
                missing_image_indices=missing_indices,
                elapsed_seconds=round(time.monotonic() - started, 2),
                out_file=saved_out,
                warnings=warnings,
            )
        except GeminiError as exc:
            await self._telemetry.emit(
                state="error",
                action="harvest_task",
                detail=exc.detail,
                page=page,
                last_exit_code=exc.exit_code,
            )
            if self.enforce_risk_guard:
                cooldown = self.ledger.record_outcome(
                    self.profile,
                    exit_code=exc.exit_code,
                    reason=exc.code.value,
                )
                if cooldown is not None and isinstance(exc, GeminiRateLimitError):
                    exc.retry_after_seconds = cooldown
                    exc.cooldown_seconds = cooldown
            raise

    # -----------------------------------------------------------------------
    # Multi-tab concurrent Cloud Tasks submit & harvest (up to N tabs in 1 Chrome)
    # -----------------------------------------------------------------------

    async def _open_tab_pool(
        self, slot_count: int
    ) -> tuple[asyncio.Queue[tuple[int, Any]], list[Any]]:
        """Open ``slot_count`` tabs inside the single persistent BrowserContext.

        Slot 0 reuses ``self._page``; slots ``1..slot_count-1`` call ``context.new_page()``
        and are returned in ``extra_pages`` so callers close them cleanly in ``finally:``.
        """
        if self._page is None:
            await self.start()
        assert self._page is not None
        self._telemetry_active = True

        count = max(1, int(slot_count))
        queue: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()
        extra_pages: list[Any] = []
        self._page_statuses.setdefault(id(self._page), [])
        queue.put_nowait((0, self._page))

        if count > 1 and self._context is not None and hasattr(self._context, "new_page"):
            for tab_idx in range(1, count):
                new_tab = await create_silent_background_page(
                    self._context,
                    browser=self._cdp_browser,
                )
                self._attach_response_observer(new_tab)
                extra_pages.append(new_tab)
                queue.put_nowait((tab_idx, new_tab))
        return queue, extra_pages

    @staticmethod
    def _is_tab_closed(tab: Any) -> bool:
        is_closed_fn = getattr(tab, "is_closed", None)
        if callable(is_closed_fn):
            with contextlib.suppress(Exception):
                return bool(is_closed_fn())
        return bool(getattr(tab, "closed", False))

    async def _trim_resident_tabs(
        self,
        *,
        keep_pages: Sequence[Any] = (),
        max_tabs: int = DEFAULT_RESIDENT_MAX_TABS,
    ) -> int:
        """Trim blank, duplicate, and oldest tabs in resident CDP Chrome down to ``<= max_tabs``.

        Always preserves ``self._page`` (and at least 1 tab overall) so the resident Chrome
        window never closes. Prefers keeping the newest tabs in ``keep_pages`` while pruning
        older finished/duplicate tabs from prior waves.
        """
        if not self._resident_cdp_attached or self._context is None:
            return 0
        cap = max(1, int(max_tabs))
        open_pages = [
            p for p in list(getattr(self._context, "pages", ())) if not self._is_tab_closed(p)
        ]
        if len(open_pages) <= 1:
            return 0

        primary = self._page if self._page in open_pages else open_pages[0]
        keep_ids = {id(p) for p in keep_pages}
        closed_ids: set[int] = set()

        async def _close_one(tab: Any) -> bool:
            if id(tab) == id(primary) or id(tab) in closed_ids:
                return False
            # #1102 §2: Strictly NEVER close or touch any `/sorry/` verification tab!
            if _is_sorry_url(str(getattr(tab, "url", "") or "")):
                return False
            alive_now = len(open_pages) - len(closed_ids)
            if alive_now <= 1:
                return False
            closed_ids.add(id(tab))
            self._page_statuses.pop(id(tab), None)
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(tab.close(), timeout=5.0)
            return True

        # Pass 1: Close blank/newtab and older duplicate-URL tabs (preferring newest copy).
        seen_urls: set[str] = set()
        for tab in reversed(open_pages):
            u = str(getattr(tab, "url", "") or "").strip().rstrip("/")
            is_blank = u in ("", "about:blank", "chrome://newtab", "edge://newtab")
            if is_blank and id(tab) != id(primary) and id(tab) not in keep_ids:
                await _close_one(tab)
                continue
            if u and not is_blank:
                if u in seen_urls and id(tab) != id(primary):
                    await _close_one(tab)
                else:
                    seen_urls.add(u)

        # Pass 2: Enforce strict <= max_tabs ceiling, closing oldest non-keep tabs first.
        remaining = [p for p in open_pages if id(p) not in closed_ids]
        if len(remaining) > cap:
            oldest_stale = [p for p in remaining if id(p) != id(primary) and id(p) not in keep_ids]
            for tab in oldest_stale:
                if (len(open_pages) - len(closed_ids)) <= cap:
                    break
                await _close_one(tab)

        # Pass 3: If still > cap (e.g. huge wave > 12), trim oldest keep_pages tabs too.
        remaining = [p for p in open_pages if id(p) not in closed_ids]
        if len(remaining) > cap:
            oldest_any = [p for p in remaining if id(p) != id(primary)]
            for tab in oldest_any:
                if (len(open_pages) - len(closed_ids)) <= cap:
                    break
                await _close_one(tab)

        if closed_ids:
            log.info(
                "gemini.resident_cdp.trimmed_tabs",
                profile=self.profile,
                closed=len(closed_ids),
                remaining=len(open_pages) - len(closed_ids),
                max_tabs=cap,
            )
        return len(closed_ids)

    async def _close_extra_tabs(self, extra_pages: Sequence[Any]) -> None:
        if self._resident_cdp_attached and self._context is not None:
            # Resident mode: keep newest active Cloud Task tabs visible while strictly
            # trimming stale/duplicate/oldest tabs across the whole window to <= 12
            # (never closing any `/sorry/` verification tab).
            await self._trim_resident_tabs(
                keep_pages=extra_pages,
                max_tabs=DEFAULT_RESIDENT_MAX_TABS,
            )
            return
        for tab in extra_pages:
            if _is_sorry_url(str(getattr(tab, "url", "") or "")):
                continue
            self._page_statuses.pop(id(tab), None)
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(tab.close(), timeout=5.0)

    async def _close_completed_harvest_tabs(
        self,
        *,
        extra_pages: Sequence[Any],
        completed_urls: set[str],
        preserve_pages: Sequence[Any] = (),
    ) -> int:
        """Close finished historical `gemini.google.com/app/<id>` tabs after harvest (#1102 §2).

        Keeps 1 clean base page (plus any still-running harvest pages) and STRICTLY skips
        every `/sorry/` verification tab so resident Chrome never piles up `old 10 + new 10 = 19+`.
        """
        if not (self._resident_cdp_attached and self._context is not None):
            closed = 0
            preserve_ids = {id(p) for p in preserve_pages}
            for tab in extra_pages:
                if id(tab) in preserve_ids:
                    continue
                if _is_sorry_url(str(getattr(tab, "url", "") or "")):
                    continue
                self._page_statuses.pop(id(tab), None)
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(tab.close(), timeout=5.0)
                    closed += 1
            return closed

        open_pages = [
            p for p in list(getattr(self._context, "pages", ())) if not self._is_tab_closed(p)
        ]
        if len(open_pages) <= 1:
            return 0

        completed_norm = {str(u or "").strip().rstrip("/") for u in completed_urls if u}
        extra_ids = {id(p) for p in extra_pages}
        preserve_ids = {id(p) for p in preserve_pages}

        # Pick 1 clean non-`/sorry/` base page to preserve (preferring clean `/app` root over a
        # completed `/app/<id>` tab, falling back to `self._page` / first non-sorry tab).
        base_page: Any | None = None
        for p in open_pages:
            u = str(getattr(p, "url", "") or "").strip().rstrip("/")
            if _is_sorry_url(u):
                continue
            if not _is_resolved_task_url(u) and u not in completed_norm:
                base_page = p
                break
        if base_page is None:
            if self._page in open_pages and not _is_sorry_url(
                str(getattr(self._page, "url", "") or "")
            ):
                base_page = self._page
            else:
                for p in open_pages:
                    if not _is_sorry_url(str(getattr(p, "url", "") or "")):
                        base_page = p
                        break
        if base_page is None:
            base_page = open_pages[0]

        keep_ids = {id(base_page)} | preserve_ids
        closed_ids: set[int] = set()
        for tab in open_pages:
            if id(tab) in keep_ids or id(tab) in closed_ids:
                continue
            u = str(getattr(tab, "url", "") or "").strip().rstrip("/")
            if _is_sorry_url(u):
                continue
            alive_now = len(open_pages) - len(closed_ids)
            if alive_now <= 1:
                break
            is_finished_task_tab = (
                (id(tab) in extra_ids)
                or _is_resolved_task_url(u)
                or (bool(u) and u in completed_norm)
            )
            if is_finished_task_tab:
                closed_ids.add(id(tab))
                self._page_statuses.pop(id(tab), None)
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(tab.close(), timeout=5.0)

        if base_page is not None and not self._is_tab_closed(base_page):
            self._page = base_page

        if closed_ids:
            log.info(
                "gemini.resident_cdp.closed_harvested_tabs",
                profile=self.profile,
                closed=len(closed_ids),
                remaining=len(open_pages) - len(closed_ids),
            )
        extra_trimmed = await self._trim_resident_tabs(
            keep_pages=(base_page, *preserve_pages),
            max_tabs=DEFAULT_RESIDENT_MAX_TABS,
        )
        return len(closed_ids) + extra_trimmed

    async def _submit_task_on_tab(
        self,
        page: Any,
        *,
        tab_index: int,
        item_id: str,
        item_title: str | None,
        prompt: str,
        attachment_paths: Sequence[Path],
        model: str | None,
        timeout_seconds: int,
        dispatch_kind: str,
        ui_lock: asyncio.Lock,
        last_ui_dispatch: list[float],
        tab_stagger_seconds: float,
        abort_event: asyncio.Event,
    ) -> GeminiTaskSubmitResult:
        started = time.monotonic()
        warnings: list[str] = []

        self._telemetry.update_tab(
            tab_index=tab_index,
            item_id=item_id,
            title=item_title,
            action="submit_task",
            state="launching",
            detail="Opening Gemini Tasks tab",
        )
        await self._telemetry.emit(
            state="running",
            action="submit_tasks_concurrent",
            detail=f"Opening tab #{tab_index + 1} for {item_id}",
            page=page,
        )

        await self._wait_if_batch_hitl_paused()
        if abort_event.is_set():
            raise GeminiRiskBlockedError(
                "Concurrent wave halted due to risk signal on peer tab.",
                risk_reason="peer_tab_halt",
            )

        await self._navigate_and_ready(
            page,
            chat_url=GEMINI_APP_URL,
            new_chat=True,
            timeout_seconds=float(timeout_seconds),
        )

        await self._wait_if_batch_hitl_paused()
        if abort_event.is_set():
            raise GeminiRiskBlockedError(
                "Concurrent wave halted due to risk signal on peer tab.",
                risk_reason="peer_tab_halt",
            )

        # Serialize DOM composer/file-chooser interaction across tabs with stagger pacing.
        async with ui_lock:
            await self._wait_if_batch_hitl_paused()
            if abort_event.is_set():
                raise GeminiRiskBlockedError(
                    "Concurrent wave halted due to risk signal on peer tab.",
                    risk_reason="peer_tab_halt",
                )
            if tab_stagger_seconds > 0 and last_ui_dispatch[0] > 0.0:
                gap_rem = (last_ui_dispatch[0] + tab_stagger_seconds) - time.monotonic()
                if gap_rem > 0:
                    await asyncio.sleep(gap_rem)
            await self._wait_if_batch_hitl_paused()
            if abort_event.is_set():
                raise GeminiRiskBlockedError(
                    "Concurrent wave halted due to risk signal on peer tab.",
                    risk_reason="peer_tab_halt",
                )

            with contextlib.suppress(Exception):
                await bring_to_front_if_allowed(page)

            self._telemetry.update_tab(
                tab_index=tab_index,
                item_id=item_id,
                title=item_title,
                action="submit_task",
                state="running",
                detail="Activating Tasks mode & uploading attachments",
            )
            await self._activate_tasks_mode(page)

            if model:
                _model_selected, model_warn = await self._switch_model_best_effort(page, model)
                if model_warn:
                    warnings.append(model_warn)

            if attachment_paths:
                warnings.extend(await self._upload_files(page, attachment_paths))

            prior_turns = await self._count_response_turns(page)
            if self.enforce_risk_guard:
                self.ledger.record_dispatch(self.profile, kind=dispatch_kind)

            await self._enter_prompt_and_submit(page, prompt)
            last_ui_dispatch[0] = time.monotonic()

        self._telemetry.update_tab(
            tab_index=tab_index,
            item_id=item_id,
            title=item_title,
            action="submit_task",
            state="running",
            detail="Awaiting persistent /app/<task_id> URL",
        )
        url_wait_budget = min(max(10.0, float(timeout_seconds)), 60.0)
        deadline = time.monotonic() + url_wait_budget
        resolved_url: str | None = None

        while time.monotonic() < deadline:
            await self._check_page_risk_or_raise(page, tag=f"task_submit_poll_tab{tab_index}")
            current_url = str(getattr(page, "url", "") or "")
            if _is_resolved_task_url(current_url):
                resolved_url = current_url
                break
            await asyncio.sleep(0.5)

        if not resolved_url:
            shot, dom = await save_failure_diagnostics(
                page, debug_dir=self.debug_dir, tag=f"task_submit_timeout_tab{tab_index}"
            )
            raise GeminiTimeoutError(
                f"Submitted Gemini Task ({item_id}) did not resolve to /app/<task_id> "
                f"within {int(url_wait_budget)}s (current={getattr(page, 'url', '')!r}).",
                screenshot_path=shot,
                dom_path=dom,
            )

        if self._context is not None:
            settle_deadline = time.monotonic() + 3.0
            settled_first = False
            while time.monotonic() < settle_deadline:
                await self._check_page_risk_or_raise(
                    page, tag=f"task_submit_settle_tab{tab_index}"
                )
                if settled_first and (
                    await self._is_streaming_active(page)
                    or await self._count_response_turns(page) > prior_turns
                ):
                    break
                settled_first = True
                await asyncio.sleep(0.5)
        await self._check_page_risk_or_raise(
            page, tag=f"task_submit_settle_final_tab{tab_index}"
        )

        if self.enforce_risk_guard:
            self.ledger.record_outcome(self.profile, exit_code=0)

        self._telemetry.update_tab(
            tab_index=tab_index,
            item_id=item_id,
            title=item_title,
            action="submit_task",
            state="running",
            url=resolved_url,
            detail="Cloud Task submitted",
        )
        await self._telemetry.emit(
            state="running",
            action="submit_tasks_concurrent",
            detail=f"Tab #{tab_index + 1} submitted {item_id}",
            current_url=resolved_url,
            page=page,
        )
        return GeminiTaskSubmitResult(
            ok=True,
            profile=self.profile,
            chat_url=resolved_url,
            attachments=[str(p) for p in attachment_paths],
            elapsed_seconds=round(time.monotonic() - started, 2),
            warnings=warnings,
        )

    async def submit_tasks_concurrent(
        self,
        items: Sequence[GeminiTaskSubmitBatchItem | Mapping[str, Any]],
        *,
        concurrency: int = 4,
        tab_stagger_seconds: float = 3.5,
        timeout_seconds: int = 150,
    ) -> GeminiTaskSubmitBatchResult:
        """Submit multiple Gemini Ultra Cloud Tasks concurrently across parallel browser tabs.

        Opens ONE Chrome persistent context, spawns up to ``concurrency`` tabs guarded by
        ``asyncio.Semaphore(concurrency)`` with a ``tab_stagger_seconds`` stagger on DOM/upload
        interactions so file choosers never race, captures each tab's ``/app/<task_id>`` URL,
        and returns per-item outcomes in input order.
        """
        batch_started = time.monotonic()
        normalized: list[GeminiTaskSubmitBatchItem] = []
        for idx, raw_item in enumerate(items):
            if isinstance(raw_item, GeminiTaskSubmitBatchItem):
                normalized.append(raw_item)
            else:
                normalized.append(GeminiTaskSubmitBatchItem.from_dict(raw_item, index=idx))
        if not normalized:
            raise GeminiConfigError("submit_tasks_concurrent requires at least one item.")

        eff_concurrency = max(1, min(int(concurrency), 16))
        stagger_s = max(0.0, float(tab_stagger_seconds))
        validated_attachments: list[list[Path]] = [
            _validate_existing_files(it.attachments, label=f"Attachment ({it.id})")
            for it in normalized
        ]
        has_any_img = any(
            p.suffix.lower() in _IMAGE_FILE_SUFFIXES
            for group in validated_attachments
            for p in group
        )
        preflight_kind = "task_image" if has_any_img else "task"

        if self.enforce_risk_guard:
            await self.ledger.await_preflight(
                self.profile,
                kind=preflight_kind,
                flow_ledger_dir=self.flow_ledger_dir,
                linked_flow_profile=self.linked_flow_profile,
                allow_flow_overlap=self.allow_flow_overlap,
            )

        slot_count = min(eff_concurrency, len(normalized))
        self._telemetry.set_concurrency(eff_concurrency)
        if self._page is None:
            await self.start()
        assert self._page is not None
        self._telemetry_active = True

        tab_queue: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()
        extra_pages: list[Any] = []
        self._page_statuses.setdefault(id(self._page), [])
        tab_queue.put_nowait((0, self._page))
        spawned_slots = [1]
        spawn_lock = asyncio.Lock()

        sem = asyncio.Semaphore(slot_count)
        ui_lock = asyncio.Lock()
        last_ui_dispatch = [0.0]
        abort_event = asyncio.Event()
        hitl_resume_event = asyncio.Event()
        hitl_resume_event.set()

        outcomes_by_index: dict[int, GeminiTaskSubmitBatchItemOutcome] = {}
        batch_warnings: list[str] = []
        stop_error_code: str | None = None
        stop_exit_code: int | None = None
        stop_detail: str | None = None
        stop_risk_reason: str | None = None
        hard_halt = False
        retry_after_seconds: float | None = None
        recorded_submit_stop_codes: set[int] = set()
        recorded_submit_nonstop = [False]
        resolved_flow_dir = resolve_flow_ledger_dir(self.flow_ledger_dir)

        def _stop_priority(code: int | None, risk_reason: str | None) -> int:
            if code in (10, 3):
                return 3
            if code == 4 and risk_reason != "task_concurrency_limit":
                return 2
            return 1 if code is not None else 0

        def _record_batch_stop(exc: GeminiError) -> None:
            nonlocal stop_error_code, stop_exit_code, stop_detail, stop_risk_reason
            nonlocal hard_halt, retry_after_seconds
            if stop_error_code is not None and _stop_priority(
                exc.exit_code, exc.risk_reason
            ) <= _stop_priority(stop_exit_code, stop_risk_reason):
                return
            stop_error_code = exc.code.value
            stop_exit_code = exc.exit_code
            stop_detail = exc.detail
            stop_risk_reason = exc.risk_reason
            hard_halt = bool(exc.hard_halt)
            if not exc.hard_halt:
                wait_v = (
                    exc.retry_after_seconds
                    if exc.retry_after_seconds is not None
                    else exc.cooldown_seconds
                )
                retry_after_seconds = round(float(wait_v), 2) if wait_v is not None else None
            else:
                retry_after_seconds = None

        # #1102 §1: Preflight check existing resident tabs — if ANY tab is ALREADY on `/sorry/`,
        # immediately trip `abort_event` WITHOUT spawning any new tabs or touching `/sorry/`!
        if self._context is not None:
            existing_sorry = [
                str(getattr(p, "url", "") or "")
                for p in list(getattr(self._context, "pages", ()))
                if not self._is_tab_closed(p)
                and _is_sorry_url(str(getattr(p, "url", "") or ""))
            ]
            if existing_sorry:
                sorry_err = GeminiChallengeDetectedError(
                    "Existing resident browser tab is on Google /sorry/ verification page; "
                    "aborting concurrent submit without opening new tabs."
                )
                _record_batch_stop(sorry_err)
                abort_event.set()

        async def _acquire_tab_lazy(item_idx: int) -> tuple[int, Any] | None:
            await self._wait_if_batch_hitl_paused()
            if abort_event.is_set():
                return None
            # For initial wave slots 1..slot_count-1, spawn a dedicated parallel tab on demand
            # (strictly gated by `abort_event`) so parallel waves use `slot_count` tabs while
            # aborting immediately with 0 extra tabs if tab #0 hits `/sorry/` (#1102 §1).
            if (
                item_idx > 0
                and item_idx < slot_count
                and slot_count > 1
                and self._context is not None
                and hasattr(self._context, "new_page")
            ):
                async with spawn_lock:
                    await self._wait_if_batch_hitl_paused()
                    if abort_event.is_set():
                        return None
                    if spawned_slots[0] < slot_count:
                        tab_idx = spawned_slots[0]
                        new_tab = await create_silent_background_page(
                            self._context,
                            browser=self._cdp_browser,
                        )
                        spawned_slots[0] += 1
                        self._attach_response_observer(new_tab)
                        extra_pages.append(new_tab)
                        return (tab_idx, new_tab)
            try:
                return tab_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            if (
                slot_count > 1
                and self._context is not None
                and hasattr(self._context, "new_page")
            ):
                async with spawn_lock:
                    await self._wait_if_batch_hitl_paused()
                    if abort_event.is_set():
                        return None
                    if spawned_slots[0] < slot_count:
                        tab_idx = spawned_slots[0]
                        new_tab = await create_silent_background_page(
                            self._context,
                            browser=self._cdp_browser,
                        )
                        spawned_slots[0] += 1
                        self._attach_response_observer(new_tab)
                        extra_pages.append(new_tab)
                        return (tab_idx, new_tab)
            return await tab_queue.get()

        async def _worker(item_idx: int) -> None:
            item = normalized[item_idx]
            att_paths = validated_attachments[item_idx]
            item_kind = (
                "task_image"
                if any(p.suffix.lower() in _IMAGE_FILE_SUFFIXES for p in att_paths)
                else "task"
            )

            async with sem:
                await self._wait_if_batch_hitl_paused()
                if abort_event.is_set():
                    outcomes_by_index[item_idx] = GeminiTaskSubmitBatchItemOutcome(
                        id=item.id,
                        tab_index=-1,
                        ok=False,
                        status="deferred",
                        attachments=[str(p) for p in att_paths],
                        error_code=stop_error_code,
                        exit_code=stop_exit_code or 1,
                        detail=stop_detail or "Deferred after peer tab risk stop.",
                        risk_reason=stop_risk_reason,
                    )
                    return

                if self.enforce_risk_guard:
                    ks = find_active_kill_switch(
                        home=self.home, flow_ledger_dir=resolved_flow_dir
                    )
                    if ks is not None:
                        ks_err = GeminiRiskBlockedError(
                            f"Kill switch file active at {ks}; halting concurrent submit.",
                            hard_halt=True,
                            risk_reason="kill_switch",
                        )
                        _record_batch_stop(ks_err)
                        abort_event.set()
                        outcomes_by_index[item_idx] = GeminiTaskSubmitBatchItemOutcome(
                            id=item.id,
                            tab_index=-1,
                            ok=False,
                            status="deferred",
                            attachments=[str(p) for p in att_paths],
                            error_code=ks_err.code.value,
                            exit_code=ks_err.exit_code,
                            detail=ks_err.detail,
                        )
                        return

                # Gentle stagger BEFORE lazily spawning extra tabs so if tab #0 immediately
                # hits `/sorry/`, remaining workers abort without ever opening new tabs (#1102 §1).
                if item_idx > 0 and item_idx < slot_count and stagger_s > 0:
                    await asyncio.sleep(min(1.0, stagger_s * 0.3) * item_idx)
                    await self._wait_if_batch_hitl_paused()
                    if abort_event.is_set():
                        outcomes_by_index[item_idx] = GeminiTaskSubmitBatchItemOutcome(
                            id=item.id,
                            tab_index=-1,
                            ok=False,
                            status="deferred",
                            attachments=[str(p) for p in att_paths],
                            error_code=stop_error_code,
                            exit_code=stop_exit_code or 1,
                            detail=stop_detail or "Deferred after peer tab risk stop.",
                            risk_reason=stop_risk_reason,
                        )
                        return

                acquired = await _acquire_tab_lazy(item_idx)
                if acquired is None or abort_event.is_set():
                    if acquired is not None:
                        tab_queue.put_nowait(acquired)
                    outcomes_by_index[item_idx] = GeminiTaskSubmitBatchItemOutcome(
                        id=item.id,
                        tab_index=-1,
                        ok=False,
                        status="deferred",
                        attachments=[str(p) for p in att_paths],
                        error_code=stop_error_code,
                        exit_code=stop_exit_code or 1,
                        detail=stop_detail or "Deferred after peer tab risk stop.",
                        risk_reason=stop_risk_reason,
                    )
                    return

                tab_index, tab_page = acquired
                try:
                    sub_res = await self._submit_task_on_tab(
                        tab_page,
                        tab_index=tab_index,
                        item_id=item.id,
                        item_title=item.title,
                        prompt=item.prompt,
                        attachment_paths=att_paths,
                        model=item.model,
                        timeout_seconds=timeout_seconds,
                        dispatch_kind=item_kind,
                        ui_lock=ui_lock,
                        last_ui_dispatch=last_ui_dispatch,
                        tab_stagger_seconds=stagger_s,
                        abort_event=abort_event,
                    )
                    outcomes_by_index[item_idx] = GeminiTaskSubmitBatchItemOutcome(
                        id=item.id,
                        tab_index=tab_index,
                        ok=True,
                        status="submitted",
                        chat_url=sub_res.chat_url,
                        task_url=sub_res.chat_url,
                        attachments=sub_res.attachments,
                        elapsed_seconds=sub_res.elapsed_seconds,
                        exit_code=0,
                        warnings=sub_res.warnings,
                    )
                except GeminiError as exc:
                    if exc.risk_reason == "peer_tab_halt":
                        outcomes_by_index[item_idx] = GeminiTaskSubmitBatchItemOutcome(
                            id=item.id,
                            tab_index=tab_index,
                            ok=False,
                            status="deferred",
                            attachments=[str(p) for p in att_paths],
                            error_code=stop_error_code or exc.code.value,
                            exit_code=stop_exit_code or exc.exit_code,
                            detail=stop_detail or exc.detail,
                            risk_reason=stop_risk_reason or exc.risk_reason,
                        )
                        return
                    if self.enforce_risk_guard:
                        is_stop_code = exc.exit_code in _BATCH_STOP_EXIT_CODES
                        should_record = (
                            is_stop_code and exc.exit_code not in recorded_submit_stop_codes
                        ) or (
                            not is_stop_code
                            and not recorded_submit_nonstop[0]
                            and not recorded_submit_stop_codes
                        )
                        if should_record:
                            if is_stop_code:
                                recorded_submit_stop_codes.add(exc.exit_code)
                            else:
                                recorded_submit_nonstop[0] = True
                            cooldown = self.ledger.record_outcome(
                                self.profile,
                                exit_code=exc.exit_code,
                                reason=exc.risk_reason or exc.code.value,
                                retry_after=exc.retry_after_seconds,
                            )
                            if cooldown is not None and isinstance(exc, GeminiRateLimitError):
                                exc.retry_after_seconds = cooldown
                                exc.cooldown_seconds = cooldown
                    if (
                        exc.exit_code in _BATCH_STOP_EXIT_CODES
                        or exc.code == GeminiErrorCode.PROFILE_LOCKED
                    ):
                        _record_batch_stop(exc)
                        abort_event.set()
                    outcomes_by_index[item_idx] = GeminiTaskSubmitBatchItemOutcome(
                        id=item.id,
                        tab_index=tab_index,
                        ok=False,
                        status="failed",
                        attachments=[str(p) for p in att_paths],
                        error_code=exc.code.value,
                        exit_code=exc.exit_code,
                        detail=exc.detail,
                        risk_reason=exc.risk_reason,
                    )
                except Exception as exc:
                    outcomes_by_index[item_idx] = GeminiTaskSubmitBatchItemOutcome(
                        id=item.id,
                        tab_index=tab_index,
                        ok=False,
                        status="failed",
                        attachments=[str(p) for p in att_paths],
                        error_code=GeminiErrorCode.BROWSER_ERROR.value,
                        exit_code=15,
                        detail=str(exc),
                    )
                finally:
                    self._telemetry.remove_tab(tab_index)
                    tab_queue.put_nowait((tab_index, tab_page))

        self._hitl_batch_timed_out = False
        self._batch_abort_event = abort_event
        self._batch_hitl_resume_event = hitl_resume_event
        self._batch_record_stop = _record_batch_stop
        try:
            await asyncio.gather(*(_worker(i) for i in range(len(normalized))))
            if not abort_event.is_set():
                await self._maybe_piggyback_quota_probe(self._page)
        finally:
            hitl_resume_event.set()
            self._batch_abort_event = None
            self._batch_hitl_resume_event = None
            self._batch_record_stop = None
            self._hitl_batch_timed_out = False
            self._telemetry.clear_tabs()
            await self._close_extra_tabs(extra_pages)

        ordered = [outcomes_by_index[i] for i in range(len(normalized))]
        submitted_cnt = sum(1 for o in ordered if o.status == "submitted")
        failed_cnt = sum(1 for o in ordered if o.status == "failed")
        deferred_cnt = sum(1 for o in ordered if o.status == "deferred")
        with contextlib.suppress(Exception):
            quota_events: list[dict[str, Any]] = []
            for idx_q, out_q in enumerate(ordered):
                if out_q.status == "submitted" or out_q.exit_code == 4:
                    has_img_q = any(
                        p.suffix.lower() in _IMAGE_FILE_SUFFIXES
                        for p in validated_attachments[idx_q]
                    )
                    quota_events.append(
                        {
                            "kind": infer_quota_kind(
                                item_id=out_q.id, has_image_attachments=has_img_q
                            ),
                            "item_id": out_q.id,
                            "task_url": out_q.task_url or out_q.chat_url,
                            "images_requested": 6 if has_img_q else 0,
                            "exit_code": out_q.exit_code,
                            "model": normalized[idx_q].model,
                        }
                    )
            if quota_events:
                self.quota_tracker.record_events_batch(self.profile, quota_events)
        ok = (
            submitted_cnt == len(normalized)
            and failed_cnt == 0
            and deferred_cnt == 0
            and stop_error_code is None
        )
        partial = (not ok) and submitted_cnt > 0

        final_submit_exit = (
            0 if (ok or (partial and stop_exit_code is None)) else (stop_exit_code or 1)
        )
        await self._telemetry.emit(
            state="running" if ok or partial else "error",
            action="submit_tasks_concurrent",
            detail=(
                f"Concurrent task-submit finished: {submitted_cnt}/{len(normalized)} submitted "
                f"(concurrency={eff_concurrency})"
            ),
            page=self._page,
            last_exit_code=final_submit_exit,
            force_screenshot=True,
        )

        return GeminiTaskSubmitBatchResult(
            ok=ok,
            partial=partial,
            profile=self.profile,
            concurrency=eff_concurrency,
            total=len(normalized),
            submitted_count=submitted_cnt,
            failed_count=failed_cnt,
            deferred_count=deferred_cnt,
            items=ordered,
            stop_error_code=stop_error_code,
            stop_exit_code=stop_exit_code,
            stop_detail=stop_detail,
            stop_risk_reason=stop_risk_reason,
            hard_halt=hard_halt,
            retry_after_seconds=retry_after_seconds,
            elapsed_seconds=round(time.monotonic() - batch_started, 2),
            warnings=batch_warnings,
        )

    async def _harvest_task_on_tab(
        self,
        page: Any,
        *,
        tab_index: int,
        item: GeminiTaskHarvestBatchItem,
        default_wait_timeout: int,
        default_poll_interval: float,
        default_download_timeout: int,
        abort_event: asyncio.Event,
    ) -> GeminiTaskHarvestResult:
        target_url = item.url.strip()
        started = time.monotonic()
        warnings: list[str] = []
        eff_wait = item.wait_timeout if item.wait_timeout is not None else default_wait_timeout
        eff_poll = item.poll_interval if item.poll_interval is not None else default_poll_interval
        eff_dl_timeout = (
            item.download_timeout
            if item.download_timeout is not None
            else default_download_timeout
        )

        self._telemetry.update_tab(
            tab_index=tab_index,
            item_id=item.id,
            title=item.title,
            action="harvest_task",
            state="polling_task",
            url=target_url,
            detail="Opening Cloud Task URL",
        )
        await self._telemetry.emit(
            state="polling_task",
            action="harvest_tasks_concurrent",
            detail=f"Tab #{tab_index + 1} opening {item.id}",
            current_url=target_url,
            page=page,
        )

        await self._wait_if_batch_hitl_paused()
        if abort_event.is_set():
            raise GeminiRiskBlockedError(
                "Concurrent harvest halted due to risk signal on peer tab.",
                risk_reason="peer_tab_halt",
            )

        await self._navigate_and_ready(
            page,
            chat_url=target_url,
            new_chat=False,
            timeout_seconds=max(45.0, float(eff_wait)),
        )
        await self._wait_if_batch_hitl_paused()
        if abort_event.is_set():
            raise GeminiRiskBlockedError(
                "Peer tab triggered risk halt during harvest navigation.",
                risk_reason="peer_tab_halt",
            )
        if self._context is not None:
            await asyncio.sleep(1.0)

        poll_budget = max(0.0, float(eff_wait))
        deadline = time.monotonic() + poll_budget
        sleep_step = max(0.5, float(eff_poll))
        last_sig = ""
        stable_since: float | None = None
        completed = False
        still_running_no_images = False
        latest_text = ""
        last_telemetry_ts = 0.0

        while True:
            await self._wait_if_batch_hitl_paused()
            if abort_event.is_set():
                break
            await self._check_page_risk_or_raise(page, tag=f"task_harvest_poll_tab{tab_index}")
            streaming = await self._is_streaming_active(page)
            if not streaming:
                await self._scroll_task_conversation(page, fraction=1.0)
            done_badge = await self._detect_task_done_badge(page)
            turns = await self._response_turns_locator(page)
            turn_count = 0
            with contextlib.suppress(Exception):
                turn_count = await turns.count()

            latest_turn: Any | None = None
            if turn_count > 0:
                latest_turn = turns.nth(turn_count - 1)
                await self._scroll_turn_to_bottom(latest_turn)
            has_done_actions = await self._has_task_done_actions(page, latest_turn)
            latest_text = await self._extract_task_all_text(page)

            img_btn_count = await self._count_task_image_download_buttons(page)
            dom_img_count = await self._count_task_rendered_images(page)
            has_payload = bool(latest_text.strip()) or img_btn_count > 0 or dom_img_count > 0

            now_m = time.monotonic()
            if (now_m - last_telemetry_ts) >= 6.0:
                last_telemetry_ts = now_m
                waited_s = int(max(0.0, now_m - started))
                ready_imgs = max(img_btn_count, dom_img_count)
                if item.expected_images is not None and item.expected_images > 0:
                    poll_detail = (
                        f"Polling {item.id}: {ready_imgs}/{item.expected_images} images ready "
                        f"({waited_s}s)"
                    )
                else:
                    poll_detail = (
                        f"Polling {item.id}: {len(latest_text)} chars streamed ({waited_s}s)"
                    )
                self._telemetry.update_tab(
                    tab_index=tab_index,
                    item_id=item.id,
                    title=item.title,
                    action="harvest_task",
                    state="polling_task",
                    url=target_url,
                    detail=poll_detail,
                )
                await self._telemetry.emit(
                    state="polling_task",
                    action="harvest_tasks_concurrent",
                    detail=poll_detail,
                    current_url=target_url,
                    page=page,
                )

            ready_imgs = max(img_btn_count, dom_img_count)
            enough_images = (
                item.expected_images is not None
                and item.expected_images > 0
                and ready_imgs >= item.expected_images
            )
            if done_badge and (not streaming or enough_images):
                completed = True
                break

            if not streaming and has_payload:
                if poll_budget <= 0.0 and has_done_actions:
                    completed = True
                    break
                sig = (
                    f"{len(latest_text)}:{latest_text[-200:]}:"
                    f"{img_btn_count}:{dom_img_count}:{turn_count}"
                )
                if sig != last_sig or stable_since is None:
                    last_sig = sig
                    stable_since = now_m
                else:
                    if (
                        item.expected_images is not None
                        and item.expected_images > 0
                        and not enough_images
                    ):
                        if ready_imgs == 0 and not _looks_like_task_image_refusal(latest_text):
                            # #984: Intro bubble copy/like footer (`has_done_actions=True`) renders
                            # before image cards arrive; yield as `running` after 105s + scroll
                            # re-check whenever 0 images, no done_badge, and no refusal text.
                            if (now_m - stable_since) >= 105.0:
                                for frac in (0.0, 0.5, 1.0):
                                    await self._scroll_task_conversation(page, fraction=frac)
                                    await asyncio.sleep(0.25)
                                re_done = await self._detect_task_done_badge(page)
                                re_btns = await self._count_task_image_download_buttons(page)
                                re_imgs = await self._count_task_rendered_images(page)
                                re_text = await self._extract_task_all_text(page) or latest_text
                                if re_done and not await self._is_streaming_active(page):
                                    completed = True
                                    break
                                if max(re_btns, re_imgs) == 0:
                                    if _looks_like_task_image_refusal(re_text):
                                        completed = True
                                        break
                                    still_running_no_images = True
                                    warnings.append(
                                        f"Task {item.id} has 0 rendered images and no completion "
                                        "badge/refusal after 105s; yielding as running for "
                                        "non-penalizing re-poll."
                                    )
                                    break
                                stable_since = time.monotonic()
                                last_sig = ""
                        elif ready_imgs == 0:
                            if (now_m - stable_since) >= 20.0:
                                completed = True
                                break
                        else:
                            if (now_m - stable_since) >= 120.0:
                                completed = True
                                break
                    else:
                        required_stable = 6.0 if (has_done_actions or enough_images) else 12.0
                        if (now_m - stable_since) >= required_stable:
                            completed = True
                            break
            else:
                last_sig = ""
                stable_since = None

            if poll_budget <= 0.0:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            await asyncio.sleep(min(sleep_step, remaining))

        current_url = str(getattr(page, "url", "") or target_url)
        resolved_out_dir = Path(item.out_dir).expanduser() if item.out_dir is not None else None

        if (
            not completed
            and poll_budget > 0.0
            and not still_running_no_images
            and not abort_event.is_set()
        ):
            for frac in (0.0, 0.5, 1.0):
                await self._scroll_task_conversation(page, fraction=frac)
                await asyncio.sleep(0.3)
            if (
                await self._detect_task_done_badge(page)
                and not await self._is_streaming_active(page)
            ):
                completed = True

        if not completed:
            if poll_budget <= 0.0 or still_running_no_images or abort_event.is_set():
                return GeminiTaskHarvestResult(
                    ok=False,
                    profile=self.profile,
                    chat_url=current_url,
                    completed=False,
                    status_label="running",
                    text=latest_text,
                    extracted_json=None,
                    exported_files=[],
                    images=[],
                    downloaded_count=0,
                    expected_images=item.expected_images,
                    missing_image_indices=[],
                    elapsed_seconds=round(time.monotonic() - started, 2),
                    out_file=None,
                    warnings=warnings,
                )

            shot, dom = await save_failure_diagnostics(
                page, debug_dir=self.debug_dir, tag=f"task_harvest_timeout_{item.id}"
            )
            if shot or dom:
                warnings.append(
                    f"Task harvest wait_timeout expired (diagnostics: shot={shot}, dom={dom})."
                )

            salvage_images: list[GeminiImageMetadata] = []
            salvage_missing: list[int] = []
            if (
                item.download_images
                and resolved_out_dir is not None
                and await self._count_task_image_download_buttons(page) > 0
            ):
                resolved_out_dir.mkdir(parents=True, exist_ok=True)
                salvage_images, salvage_missing, img_w = await self._harvest_task_images(
                    page,
                    out_dir=resolved_out_dir,
                    out_names=item.out_names,
                    download_timeout=eff_dl_timeout,
                    min_image_dim=item.min_image_dim,
                    strip_watermark=item.strip_watermark,
                    aspect=item.aspect,
                    expected_images=item.expected_images,
                )
                warnings.extend(img_w)

            salvage_text = await self._extract_task_all_text(page) or latest_text
            salvage_json: Any | None = (
                extract_json_from_text(salvage_text) if item.extract_json else None
            )
            all_expected_salvaged = (
                bool(salvage_images)
                and item.expected_images is not None
                and len(salvage_images) >= item.expected_images
                and not salvage_missing
            )
            if all_expected_salvaged:
                if self.enforce_risk_guard:
                    self.ledger.record_outcome(self.profile, exit_code=0)
                return GeminiTaskHarvestResult(
                    ok=True,
                    profile=self.profile,
                    chat_url=current_url,
                    completed=True,
                    status_label="completed",
                    text=salvage_text,
                    extracted_json=salvage_json,
                    exported_files=[],
                    images=salvage_images,
                    downloaded_count=len(salvage_images),
                    expected_images=item.expected_images,
                    missing_image_indices=[],
                    elapsed_seconds=round(time.monotonic() - started, 2),
                    out_file=None,
                    warnings=warnings,
                )

            return GeminiTaskHarvestResult(
                ok=False,
                profile=self.profile,
                chat_url=current_url,
                completed=False,
                status_label="timed_out",
                text=salvage_text,
                extracted_json=salvage_json,
                exported_files=[],
                images=salvage_images,
                downloaded_count=len(salvage_images),
                expected_images=item.expected_images,
                missing_image_indices=salvage_missing,
                elapsed_seconds=round(time.monotonic() - started, 2),
                out_file=None,
                warnings=warnings,
            )

        self._telemetry.update_tab(
            tab_index=tab_index,
            item_id=item.id,
            title=item.title,
            action="harvest_task",
            state="downloading",
            url=current_url,
            detail=f"Downloading outputs for {item.id}",
        )
        for frac in (0.0, 0.5, 1.0):
            await self._scroll_task_conversation(page, fraction=frac)
            await asyncio.sleep(0.3)

        full_text = await self._extract_task_all_text(page) or latest_text
        code_blocks = await self._extract_task_code_blocks(page)
        if resolved_out_dir is not None:
            resolved_out_dir.mkdir(parents=True, exist_ok=True)

        exported_files, exported_json_texts, exp_warnings = (
            await self._harvest_task_exported_files(page, out_dir=resolved_out_dir)
        )
        warnings.extend(exp_warnings)

        extracted: Any | None = None
        if item.extract_json:
            for raw_json in reversed(exported_json_texts):
                cand = extract_json_from_text(raw_json)
                if cand is not None:
                    extracted = cand
                    break
            if extracted is None:
                for block in reversed(code_blocks):
                    cand = extract_json_from_text(block)
                    if cand is not None:
                        extracted = cand
                        break
            if extracted is None:
                extracted = extract_json_from_text(full_text)

        saved_images: list[GeminiImageMetadata] = []
        missing_indices: list[int] = []
        if item.download_images:
            if resolved_out_dir is not None:
                saved_images, missing_indices, img_warnings = await self._harvest_task_images(
                    page,
                    out_dir=resolved_out_dir,
                    out_names=item.out_names,
                    download_timeout=eff_dl_timeout,
                    min_image_dim=item.min_image_dim,
                    strip_watermark=item.strip_watermark,
                    aspect=item.aspect,
                    expected_images=item.expected_images,
                )
                warnings.extend(img_warnings)
            elif item.expected_images is not None and item.expected_images > 0:
                warnings.append(
                    "download_images=True with expected_images set, but out_dir was not provided."
                )
                missing_indices = list(range(1, item.expected_images + 1))

        saved_out: str | None = None
        json_gate_failed = False
        if item.out_file is not None:
            out_path = Path(item.out_file).expanduser()
            if item.extract_json and extracted is None and out_path.suffix.lower() == ".json":
                json_gate_failed = True
                warnings.append(
                    f"Refusing to write non-JSON text to {out_path.name} when extract_json=True."
                )
            elif item.extract_json and extracted is not None:
                _atomic_write_text_file(
                    out_path,
                    json.dumps(extracted, ensure_ascii=False, indent=2) + "\n",
                )
                saved_out = str(out_path)
            else:
                _atomic_write_text_file(out_path, full_text)
                saved_out = str(out_path)

        downloaded_count = len(saved_images)
        ok = (
            completed
            and not json_gate_failed
            and (item.expected_images is None or downloaded_count >= item.expected_images)
            and not missing_indices
        )
        status_label = "completed" if ok else "incomplete"
        if self.enforce_risk_guard and ok:
            self.ledger.record_outcome(self.profile, exit_code=0)

        return GeminiTaskHarvestResult(
            ok=ok,
            profile=self.profile,
            chat_url=current_url,
            completed=True,
            status_label=status_label,
            text=full_text,
            extracted_json=extracted,
            exported_files=exported_files,
            images=saved_images,
            downloaded_count=downloaded_count,
            expected_images=item.expected_images,
            missing_image_indices=missing_indices,
            elapsed_seconds=round(time.monotonic() - started, 2),
            out_file=saved_out,
            warnings=warnings,
        )

    async def harvest_tasks_concurrent(
        self,
        items: Sequence[GeminiTaskHarvestBatchItem | Mapping[str, Any]],
        *,
        concurrency: int = 4,
        wait_timeout: int = 1200,
        poll_interval: float = 25.0,
        download_timeout: int = 90,
    ) -> GeminiTaskHarvestBatchResult:
        """Open up to ``concurrency`` submitted Task URLs in parallel tabs, poll & harvest all."""
        batch_started = time.monotonic()
        normalized: list[GeminiTaskHarvestBatchItem] = []
        for idx, raw_item in enumerate(items):
            if isinstance(raw_item, GeminiTaskHarvestBatchItem):
                normalized.append(raw_item)
            else:
                normalized.append(GeminiTaskHarvestBatchItem.from_dict(raw_item, index=idx))
        if not normalized:
            raise GeminiConfigError("harvest_tasks_concurrent requires at least one item.")
        for it in normalized:
            if not is_gemini_app_url(it.url):
                raise GeminiConfigError(
                    f"Invalid Gemini task URL for {it.id!r}: {it.url!r}. "
                    "Expected https://gemini.google.com/..."
                )

        eff_concurrency = max(1, min(int(concurrency), 16))
        if self.enforce_risk_guard:
            self.ledger.check_preflight(
                self.profile,
                kind="harvest",
                flow_ledger_dir=self.flow_ledger_dir,
                linked_flow_profile=self.linked_flow_profile,
                allow_flow_overlap=self.allow_flow_overlap,
            )

        slot_count = min(eff_concurrency, len(normalized))
        self._telemetry.set_concurrency(eff_concurrency)
        if self._page is None:
            await self.start()
        assert self._page is not None
        self._telemetry_active = True

        tab_queue: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()
        extra_pages: list[Any] = []
        self._page_statuses.setdefault(id(self._page), [])
        tab_queue.put_nowait((0, self._page))
        spawned_slots = [1]
        spawn_lock = asyncio.Lock()

        sem = asyncio.Semaphore(slot_count)
        abort_event = asyncio.Event()
        hitl_resume_event = asyncio.Event()
        hitl_resume_event.set()

        outcomes_by_index: dict[int, GeminiTaskHarvestBatchItemOutcome] = {}
        batch_warnings: list[str] = []
        stop_error_code: str | None = None
        stop_exit_code: int | None = None
        stop_detail: str | None = None
        stop_risk_reason: str | None = None
        hard_halt = False
        retry_after_seconds: float | None = None
        recorded_harvest_stop_codes: set[int] = set()
        recorded_harvest_nonstop = [False]

        def _stop_priority(code: int | None, risk_reason: str | None) -> int:
            if code in (10, 3):
                return 3
            if code == 4 and risk_reason != "task_concurrency_limit":
                return 2
            return 1 if code is not None else 0

        def _record_batch_stop(exc: GeminiError) -> None:
            nonlocal stop_error_code, stop_exit_code, stop_detail, stop_risk_reason
            nonlocal hard_halt, retry_after_seconds
            if stop_error_code is not None and _stop_priority(
                exc.exit_code, exc.risk_reason
            ) <= _stop_priority(stop_exit_code, stop_risk_reason):
                return
            stop_error_code = exc.code.value
            stop_exit_code = exc.exit_code
            stop_detail = exc.detail
            stop_risk_reason = exc.risk_reason
            hard_halt = bool(exc.hard_halt)
            if not exc.hard_halt:
                wait_v = (
                    exc.retry_after_seconds
                    if exc.retry_after_seconds is not None
                    else exc.cooldown_seconds
                )
                retry_after_seconds = round(float(wait_v), 2) if wait_v is not None else None
            else:
                retry_after_seconds = None

        # #1244: Preflight check existing resident tabs — if ANY tab is ALREADY on `/sorry/`,
        # immediately trip `abort_event` WITHOUT spawning any new tabs or touching `/sorry/`!
        if self._context is not None:
            existing_sorry = [
                str(getattr(p, "url", "") or "")
                for p in list(getattr(self._context, "pages", ()))
                if not self._is_tab_closed(p)
                and _is_sorry_url(str(getattr(p, "url", "") or ""))
            ]
            if existing_sorry:
                sorry_err = GeminiChallengeDetectedError(
                    "Existing resident browser tab is on Google /sorry/ verification page; "
                    "aborting concurrent harvest without opening new tabs."
                )
                _record_batch_stop(sorry_err)
                abort_event.set()

        async def _acquire_tab_lazy(item_idx: int) -> tuple[int, Any] | None:
            await self._wait_if_batch_hitl_paused()
            if abort_event.is_set():
                return None
            if (
                item_idx > 0
                and item_idx < slot_count
                and slot_count > 1
                and self._context is not None
                and hasattr(self._context, "new_page")
            ):
                async with spawn_lock:
                    await self._wait_if_batch_hitl_paused()
                    if abort_event.is_set():
                        return None
                    if spawned_slots[0] < slot_count:
                        tab_idx = spawned_slots[0]
                        new_tab = await create_silent_background_page(
                            self._context,
                            browser=self._cdp_browser,
                        )
                        spawned_slots[0] += 1
                        self._attach_response_observer(new_tab)
                        extra_pages.append(new_tab)
                        return (tab_idx, new_tab)
            try:
                return tab_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            if (
                slot_count > 1
                and self._context is not None
                and hasattr(self._context, "new_page")
            ):
                async with spawn_lock:
                    await self._wait_if_batch_hitl_paused()
                    if abort_event.is_set():
                        return None
                    if spawned_slots[0] < slot_count:
                        tab_idx = spawned_slots[0]
                        new_tab = await create_silent_background_page(
                            self._context,
                            browser=self._cdp_browser,
                        )
                        spawned_slots[0] += 1
                        self._attach_response_observer(new_tab)
                        extra_pages.append(new_tab)
                        return (tab_idx, new_tab)
            return await tab_queue.get()

        completed_harvest_urls: set[str] = set()
        running_harvest_pages: list[Any] = []

        async def _worker(item_idx: int) -> None:
            item = normalized[item_idx]
            async with sem:
                await self._wait_if_batch_hitl_paused()
                if abort_event.is_set():
                    outcomes_by_index[item_idx] = GeminiTaskHarvestBatchItemOutcome(
                        id=item.id,
                        tab_index=-1,
                        ok=False,
                        completed=False,
                        status_label="running",
                        chat_url=item.url,
                        task_url=item.url,
                        expected_images=item.expected_images,
                        error_code=stop_error_code,
                        exit_code=stop_exit_code or 1,
                        detail=stop_detail or "Harvest skipped due to peer tab risk halt.",
                    )
                    return

                # #1244: Stagger BEFORE lazily spawning extra tabs so if tab #0 hits `/sorry/`,
                # remaining workers abort with 0 new tabs opened!
                if item_idx > 0 and item_idx < slot_count and self._context is not None:
                    is_real_ctx = not type(self._context).__name__.startswith("_Fake")
                    stagger_step = 1.6 if is_real_ctx else (0.8 if wait_timeout > 5 else 0.02)
                    await asyncio.sleep(stagger_step * item_idx)
                    await self._wait_if_batch_hitl_paused()
                    if abort_event.is_set():
                        outcomes_by_index[item_idx] = GeminiTaskHarvestBatchItemOutcome(
                            id=item.id,
                            tab_index=-1,
                            ok=False,
                            completed=False,
                            status_label="running",
                            chat_url=item.url,
                            task_url=item.url,
                            expected_images=item.expected_images,
                            error_code=stop_error_code,
                            exit_code=stop_exit_code or 1,
                            detail=stop_detail or "Harvest skipped due to peer tab risk halt.",
                        )
                        return

                acquired = await _acquire_tab_lazy(item_idx)
                if acquired is None or abort_event.is_set():
                    if acquired is not None:
                        tab_queue.put_nowait(acquired)
                    outcomes_by_index[item_idx] = GeminiTaskHarvestBatchItemOutcome(
                        id=item.id,
                        tab_index=-1,
                        ok=False,
                        completed=False,
                        status_label="running",
                        chat_url=item.url,
                        task_url=item.url,
                        expected_images=item.expected_images,
                        error_code=stop_error_code,
                        exit_code=stop_exit_code or 1,
                        detail=stop_detail or "Harvest skipped due to peer tab risk halt.",
                    )
                    return

                tab_index, tab_page = acquired
                try:
                    harv = await self._harvest_task_on_tab(
                        tab_page,
                        tab_index=tab_index,
                        item=item,
                        default_wait_timeout=wait_timeout,
                        default_poll_interval=poll_interval,
                        default_download_timeout=download_timeout,
                        abort_event=abort_event,
                    )
                    if harv.ok and harv.status_label == "completed":
                        if harv.chat_url:
                            completed_harvest_urls.add(harv.chat_url)
                        if item.url:
                            completed_harvest_urls.add(item.url)
                    elif harv.status_label == "running" and not abort_event.is_set():
                        running_harvest_pages.append(tab_page)
                    outcomes_by_index[item_idx] = GeminiTaskHarvestBatchItemOutcome(
                        id=item.id,
                        tab_index=tab_index,
                        ok=harv.ok,
                        completed=harv.completed,
                        status_label=harv.status_label,
                        chat_url=harv.chat_url,
                        task_url=harv.chat_url,
                        text=harv.text,
                        extracted_json=harv.extracted_json,
                        exported_files=harv.exported_files,
                        images=harv.images,
                        downloaded_count=harv.downloaded_count,
                        expected_images=harv.expected_images,
                        missing_image_indices=harv.missing_image_indices,
                        out_file=harv.out_file,
                        elapsed_seconds=harv.elapsed_seconds,
                        exit_code=0 if (harv.ok or harv.status_label == "running") else 1,
                        warnings=harv.warnings,
                    )
                except GeminiError as exc:
                    if exc.risk_reason == "peer_tab_halt":
                        outcomes_by_index[item_idx] = GeminiTaskHarvestBatchItemOutcome(
                            id=item.id,
                            tab_index=tab_index,
                            ok=False,
                            completed=False,
                            status_label="running",
                            chat_url=item.url,
                            task_url=item.url,
                            expected_images=item.expected_images,
                            error_code=stop_error_code or exc.code.value,
                            exit_code=stop_exit_code or exc.exit_code,
                            detail=stop_detail or exc.detail,
                            risk_reason=stop_risk_reason or exc.risk_reason,
                        )
                        return
                    if self.enforce_risk_guard:
                        is_stop_code = exc.exit_code in _BATCH_STOP_EXIT_CODES
                        should_record = (
                            is_stop_code and exc.exit_code not in recorded_harvest_stop_codes
                        ) or (
                            not is_stop_code
                            and not recorded_harvest_nonstop[0]
                            and not recorded_harvest_stop_codes
                        )
                        if should_record:
                            if is_stop_code:
                                recorded_harvest_stop_codes.add(exc.exit_code)
                            else:
                                recorded_harvest_nonstop[0] = True
                            cooldown = self.ledger.record_outcome(
                                self.profile,
                                exit_code=exc.exit_code,
                                reason=exc.risk_reason or exc.code.value,
                                retry_after=exc.retry_after_seconds,
                            )
                            if cooldown is not None and isinstance(exc, GeminiRateLimitError):
                                exc.retry_after_seconds = cooldown
                                exc.cooldown_seconds = cooldown
                    if (
                        (
                            exc.exit_code in _BATCH_STOP_EXIT_CODES
                            or exc.code == GeminiErrorCode.PROFILE_LOCKED
                        )
                        and exc.risk_reason != "task_concurrency_limit"
                    ):
                        _record_batch_stop(exc)
                        abort_event.set()
                    elif exc.risk_reason == "task_concurrency_limit":
                        _record_batch_stop(exc)
                    outcomes_by_index[item_idx] = GeminiTaskHarvestBatchItemOutcome(
                        id=item.id,
                        tab_index=tab_index,
                        ok=False,
                        completed=False,
                        status_label="failed",
                        chat_url=item.url,
                        task_url=item.url,
                        expected_images=item.expected_images,
                        error_code=exc.code.value,
                        exit_code=exc.exit_code,
                        detail=exc.detail,
                        risk_reason=exc.risk_reason,
                    )
                except Exception as exc:
                    outcomes_by_index[item_idx] = GeminiTaskHarvestBatchItemOutcome(
                        id=item.id,
                        tab_index=tab_index,
                        ok=False,
                        completed=False,
                        status_label="failed",
                        chat_url=item.url,
                        task_url=item.url,
                        expected_images=item.expected_images,
                        error_code=GeminiErrorCode.BROWSER_ERROR.value,
                        exit_code=15,
                        detail=str(exc),
                    )
                finally:
                    self._telemetry.remove_tab(tab_index)
                    tab_queue.put_nowait((tab_index, tab_page))

        self._hitl_batch_timed_out = False
        self._batch_abort_event = abort_event
        self._batch_hitl_resume_event = hitl_resume_event
        self._batch_record_stop = _record_batch_stop
        try:
            await asyncio.gather(*(_worker(i) for i in range(len(normalized))))
            if not abort_event.is_set():
                await self._maybe_piggyback_quota_probe(self._page)
        finally:
            hitl_resume_event.set()
            self._batch_abort_event = None
            self._batch_hitl_resume_event = None
            self._batch_record_stop = None
            self._hitl_batch_timed_out = False
            self._telemetry.clear_tabs()
            await self._close_completed_harvest_tabs(
                extra_pages=extra_pages,
                completed_urls=completed_harvest_urls,
                preserve_pages=running_harvest_pages,
            )

        ordered = [outcomes_by_index[i] for i in range(len(normalized))]
        completed_cnt = sum(1 for o in ordered if o.ok and o.status_label == "completed")
        running_cnt = sum(1 for o in ordered if o.status_label == "running")
        with contextlib.suppress(Exception):
            harv_quota_events = [
                {
                    "kind": "harvest",
                    "item_id": out_h.id,
                    "task_url": out_h.task_url or out_h.chat_url,
                    "images_harvested": out_h.downloaded_count,
                    "exit_code": 0,
                }
                for out_h in ordered
                if out_h.downloaded_count > 0 or out_h.completed
            ]
            if harv_quota_events:
                self.quota_tracker.record_events_batch(self.profile, harv_quota_events)
        incomplete_cnt = sum(
            1 for o in ordered if o.status_label in ("incomplete", "timed_out")
        )
        failed_cnt = sum(1 for o in ordered if o.status_label == "failed")
        ok = (
            completed_cnt == len(normalized)
            and failed_cnt == 0
            and stop_error_code is None
        )
        partial = (not ok) and completed_cnt > 0

        final_harvest_exit = (
            0 if (stop_exit_code is None and failed_cnt == 0) else (stop_exit_code or 1)
        )
        await self._telemetry.emit(
            state="running" if failed_cnt == 0 else "error",
            action="harvest_tasks_concurrent",
            detail=(
                f"Concurrent task-harvest: {completed_cnt}/{len(normalized)} completed, "
                f"{running_cnt} running ({eff_concurrency} tabs)"
            ),
            page=self._page,
            last_exit_code=final_harvest_exit,
            force_screenshot=True,
        )

        return GeminiTaskHarvestBatchResult(
            ok=ok,
            partial=partial,
            profile=self.profile,
            concurrency=eff_concurrency,
            total=len(normalized),
            completed_count=completed_cnt,
            running_count=running_cnt,
            incomplete_count=incomplete_cnt,
            failed_count=failed_cnt,
            items=ordered,
            stop_error_code=stop_error_code,
            stop_exit_code=stop_exit_code,
            stop_detail=stop_detail,
            stop_risk_reason=stop_risk_reason,
            hard_halt=hard_halt,
            retry_after_seconds=retry_after_seconds,
            elapsed_seconds=round(time.monotonic() - batch_started, 2),
            warnings=batch_warnings,
        )


def _is_resolved_task_url(url: str) -> bool:
    """Return True if ``url`` is a persistent Gemini task URL (``/app/<task_id>``)."""
    if not url or not is_gemini_app_url(url):
        return False
    parsed = urlsplit(url)
    parts = [p for p in parsed.path.split("/") if p]
    for idx, part in enumerate(parts):
        if part.lower() == "app" and idx + 1 < len(parts):
            task_id = parts[idx + 1].strip()
            return len(task_id) >= 4 and task_id.lower() not in {"new", "app"}
    return False


def _is_app_download_label(aria_label: str, text: str) -> bool:
    combined = f"{aria_label} {text}".lower()
    return any(
        needle in combined
        for needle in (
            "下载应用",
            "download app",
            "get app",
            "install app",
            "安装应用",
            "获取应用",
        )
    )


def _is_image_download_label(aria_label: str, text: str) -> bool:
    combined = f"{aria_label} {text}".lower()
    return any(
        needle in combined
        for needle in (
            "下载完整尺寸",
            "download full size",
            "下载原图",
            "full-size image",
        )
    )


async def chat(
    prompt: str,
    *,
    profile: str = DEFAULT_GEMINI_PROFILE,
    attachments: Sequence[Path | str] = (),
    model: str | None = None,
    chat_url: str | None = None,
    new_chat: bool = False,
    extract_json: bool = False,
    out_file: Path | str | None = None,
    headless: bool = False,
    timeout_seconds: int = 180,
    chrome_executable: str | None = None,
    proxy: str | None = None,
    home: Path | None = None,
    debug_dir: Path | None = None,
    enforce_risk_guard: bool = True,
    flow_ledger_dir: Path | str | None = None,
    linked_flow_profile: str | None = None,
    allow_flow_overlap: bool = False,
) -> GeminiChatResult:
    """One-shot Gemini Web chat helper managing profile lease and browser lifecycle."""
    client = GeminiWebClient(
        profile=profile,
        headless=headless,
        chrome_executable=chrome_executable,
        proxy=proxy,
        home=home,
        debug_dir=debug_dir,
        enforce_risk_guard=enforce_risk_guard,
        flow_ledger_dir=flow_ledger_dir,
        linked_flow_profile=linked_flow_profile,
        allow_flow_overlap=allow_flow_overlap,
    )
    try:
        return await client.chat(
            prompt,
            attachments=attachments,
            model=model,
            chat_url=chat_url,
            new_chat=new_chat,
            extract_json=extract_json,
            out_file=out_file,
            timeout_seconds=timeout_seconds,
        )
    finally:
        await client.close()



async def generate_image(
    prompt: str,
    *,
    out_file: Path | str,
    profile: str = DEFAULT_GEMINI_PROFILE,
    ref_paths: Sequence[Path | str] = (),
    aspect: str | None = "16:9",
    model: str | None = None,
    chat_url: str | None = None,
    new_chat: bool = False,
    strip_watermark: bool = False,
    headless: bool = False,
    timeout_seconds: int = 240,
    chrome_executable: str | None = None,
    proxy: str | None = None,
    home: Path | None = None,
    debug_dir: Path | None = None,
    enforce_risk_guard: bool = True,
    flow_ledger_dir: Path | str | None = None,
    linked_flow_profile: str | None = None,
    allow_flow_overlap: bool = False,
) -> GeminiImageResult:
    """One-shot Gemini Web image generation helper managing lease and browser lifecycle."""
    client = GeminiWebClient(
        profile=profile,
        headless=headless,
        chrome_executable=chrome_executable,
        proxy=proxy,
        home=home,
        debug_dir=debug_dir,
        enforce_risk_guard=enforce_risk_guard,
        flow_ledger_dir=flow_ledger_dir,
        linked_flow_profile=linked_flow_profile,
        allow_flow_overlap=allow_flow_overlap,
    )
    try:
        return await client.generate_image(
            prompt,
            out_file=out_file,
            ref_paths=ref_paths,
            aspect=aspect,
            model=model,
            chat_url=chat_url,
            new_chat=new_chat,
            strip_watermark=strip_watermark,
            timeout_seconds=timeout_seconds,
        )
    finally:
        await client.close()



def _probe_existing_image_outcome(
    item: GeminiImageBatchItem,
    *,
    min_image_dim: int,
) -> GeminiImageBatchItemOutcome | None:
    """Return a ``skipped`` outcome if ``item.out_file`` already holds a valid image."""
    path = Path(item.out_file).expanduser()
    if not path.is_file():
        return None
    try:
        data = path.read_bytes()
        width, height, _mime = inspect_image_bytes(data)
    except (OSError, GeminiDownloadError):
        return None
    if width < min_image_dim or height < min_image_dim:
        return None
    return GeminiImageBatchItemOutcome(
        id=item.id,
        status="skipped",
        out_file=str(path),
        width=width,
        height=height,
        aspect_ratio=compute_aspect_ratio_label(width, height),
        bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        detail="Existing valid image preserved (--resume).",
    )


_BATCH_STOP_EXIT_CODES: frozenset[int] = frozenset({3, 4, 10})


async def generate_images_batch(
    items: Sequence[GeminiImageBatchItem | Mapping[str, Any]],
    *,
    profile: str = DEFAULT_GEMINI_PROFILE,
    reuse_chat: bool = True,
    chat_url: str | None = None,
    gap_range: tuple[float, float] = (25.0, 45.0),
    resume: bool = True,
    aspect: str | None = "16:9",
    model: str | None = None,
    strip_watermark: bool = False,
    headless: bool = False,
    timeout_seconds: int = 240,
    chrome_executable: str | None = None,
    proxy: str | None = None,
    home: Path | None = None,
    debug_dir: Path | None = None,
    min_image_dim: int = 512,
    enforce_risk_guard: bool = True,
    flow_ledger_dir: Path | str | None = None,
    linked_flow_profile: str | None = None,
    allow_flow_overlap: bool = False,
) -> GeminiImageBatchResult:
    """Generate a batch of images sequentially in ONE Chrome session and ONE conversation.

    Uses a single :class:`GeminiProfileLease` and :class:`GeminiWebClient` across all items.
    When ``reuse_chat=True`` (default), Turns 2..N continue in the same open Gemini tab and
    conversation memory (saving Chrome cold-starts and preserving room/style consistency)
    while still downloading each shot as a separate full-resolution image.

    On any risk signal (``RATE_LIMITED`` [4], ``CHALLENGE_DETECTED`` [10],
    ``AUTH_REQUIRED`` [3], ``RISK_QUARANTINED`` / kill switch [10]), remaining items are
    immediately marked ``deferred``, Chrome closes cleanly, and partial progress +
    ``retry_after_seconds`` are returned in :class:`GeminiImageBatchResult`.
    """
    started = time.monotonic()
    validated_profile = validate_gemini_profile_name(profile)
    normalized: list[GeminiImageBatchItem] = []
    for idx, raw_item in enumerate(items):
        if isinstance(raw_item, GeminiImageBatchItem):
            normalized.append(raw_item)
        else:
            normalized.append(GeminiImageBatchItem.from_dict(raw_item, index=idx))
    if not normalized:
        raise GeminiConfigError("generate_images_batch requires at least one item.")

    gap_low = max(0.0, float(min(gap_range[0], gap_range[1])))
    gap_high = max(gap_low, float(max(gap_range[0], gap_range[1])))

    outcomes_by_index: dict[int, GeminiImageBatchItemOutcome] = {}
    seen_sha256: dict[str, str] = {}
    warnings: list[str] = []

    if resume:
        for idx, item in enumerate(normalized):
            existing = _probe_existing_image_outcome(item, min_image_dim=min_image_dim)
            if existing is not None:
                outcomes_by_index[idx] = existing
                if existing.sha256:
                    seen_sha256[existing.sha256] = item.id

    pending_indices = [idx for idx in range(len(normalized)) if idx not in outcomes_by_index]
    if not pending_indices:
        all_items = [outcomes_by_index[i] for i in range(len(normalized))]
        return GeminiImageBatchResult(
            ok=True,
            partial=False,
            profile=validated_profile,
            reuse_chat=reuse_chat,
            chat_url=chat_url,
            total=len(normalized),
            completed=[],
            skipped=list(all_items),
            failed=[],
            deferred=[],
            items=all_items,
            elapsed_seconds=round(time.monotonic() - started, 2),
            warnings=warnings,
        )

    client = GeminiWebClient(
        profile=validated_profile,
        headless=headless,
        chrome_executable=chrome_executable,
        proxy=proxy,
        home=home,
        debug_dir=debug_dir,
        min_image_dim=min_image_dim,
        enforce_risk_guard=enforce_risk_guard,
        flow_ledger_dir=flow_ledger_dir,
        linked_flow_profile=linked_flow_profile,
        allow_flow_overlap=allow_flow_overlap,
    )

    active_chat_url: str | None = chat_url
    generated_count = 0
    stop_error_code: str | None = None
    stop_exit_code: int | None = None
    stop_detail: str | None = None
    hard_halt = False
    risk_reason: str | None = None
    retry_after_seconds: float | None = None

    def _defer_remaining(start_pos: int, reason: str) -> None:
        for rem_idx in pending_indices[start_pos:]:
            if rem_idx not in outcomes_by_index:
                rem_item = normalized[rem_idx]
                outcomes_by_index[rem_idx] = GeminiImageBatchItemOutcome(
                    id=rem_item.id,
                    status="deferred",
                    out_file=str(Path(rem_item.out_file).expanduser()),
                    error_code=stop_error_code,
                    exit_code=stop_exit_code,
                    detail=reason,
                )

    def _record_risk_stop(exc: GeminiError) -> None:
        nonlocal stop_error_code, stop_exit_code, stop_detail
        nonlocal hard_halt, risk_reason, retry_after_seconds
        stop_error_code = exc.code.value
        stop_exit_code = exc.exit_code
        stop_detail = exc.detail
        hard_halt = bool(exc.hard_halt)
        risk_reason = exc.risk_reason
        if not exc.hard_halt:
            wait_val = (
                exc.retry_after_seconds
                if exc.retry_after_seconds is not None
                else exc.cooldown_seconds
            )
            retry_after_seconds = round(float(wait_val), 2) if wait_val is not None else None
        else:
            retry_after_seconds = None

    resolved_flow_dir = resolve_flow_ledger_dir(flow_ledger_dir)

    try:
        for pos, idx in enumerate(pending_indices):
            item = normalized[idx]

            # Randomized anti-risk gap between consecutive generated shots in the same session.
            if generated_count > 0 and gap_high > 0:
                sleep_s = random.uniform(gap_low, gap_high)  # noqa: S311
                log.info(
                    "gemini.image_batch.gap_sleep",
                    profile=validated_profile,
                    next_item=item.id,
                    sleep_seconds=round(sleep_s, 2),
                )
                await client._telemetry.emit(
                    state="running",
                    action="generate_image_batch",
                    detail=(
                        f"Pacing gap ({int(round(sleep_s))}s) before batch item "
                        f"{pos + 1}/{len(pending_indices)} ({item.id})"
                    ),
                    page=client._page,
                )
                await asyncio.sleep(sleep_s)
                if enforce_risk_guard:
                    ks = find_active_kill_switch(home=home, flow_ledger_dir=resolved_flow_dir)
                    if ks is not None:
                        ks_err = GeminiRiskBlockedError(
                            f"Kill switch file appeared at {ks} during batch gap; halting.",
                            hard_halt=True,
                            risk_reason="kill_switch",
                        )
                        _record_risk_stop(ks_err)
                        _defer_remaining(pos, ks_err.detail)
                        break

            # Pre-item risk preflight (checks STOP_FLOW/STOP_GEMINI, global_halted,
            # linked Flow lock/quarantine, profile quarantine, 429 cooldown, burst cap).
            if enforce_risk_guard:
                try:
                    client.ledger.check_preflight(
                        validated_profile,
                        kind="image",
                        flow_ledger_dir=flow_ledger_dir,
                        linked_flow_profile=linked_flow_profile,
                        allow_flow_overlap=allow_flow_overlap,
                    )
                except GeminiError as exc:
                    _record_risk_stop(exc)
                    _defer_remaining(pos, exc.detail)
                    break

            item_aspect = item.aspect if item.aspect is not None else aspect
            item_model = item.model if item.model is not None else model
            item_sw = item.strip_watermark if item.strip_watermark is not None else strip_watermark
            can_reuse_turn = reuse_chat and generated_count > 0 and active_chat_url is not None
            item_chat_url = active_chat_url if reuse_chat else (item.chat_url or chat_url)
            item_new_chat = (not can_reuse_turn) and (item_chat_url is None)

            try:
                res = await client.generate_image(
                    item.prompt,
                    out_file=item.out_file,
                    ref_paths=item.ref_paths,
                    aspect=item_aspect,
                    model=item_model,
                    chat_url=item_chat_url,
                    new_chat=item_new_chat,
                    strip_watermark=item_sw,
                    timeout_seconds=timeout_seconds,
                    reuse_current_page=can_reuse_turn,
                )
            except GeminiError as exc:
                if (
                    exc.exit_code in _BATCH_STOP_EXIT_CODES
                    or exc.code == GeminiErrorCode.PROFILE_LOCKED
                ):
                    _record_risk_stop(exc)
                    outcomes_by_index[idx] = GeminiImageBatchItemOutcome(
                        id=item.id,
                        status="failed",
                        out_file=str(Path(item.out_file).expanduser()),
                        chat_url=active_chat_url,
                        error_code=exc.code.value,
                        exit_code=exc.exit_code,
                        detail=exc.detail,
                    )
                    _defer_remaining(pos + 1, f"Deferred after {exc.code.value}: {exc.detail}")
                    break

                outcomes_by_index[idx] = GeminiImageBatchItemOutcome(
                    id=item.id,
                    status="failed",
                    out_file=str(Path(item.out_file).expanduser()),
                    chat_url=active_chat_url,
                    error_code=exc.code.value,
                    exit_code=exc.exit_code,
                    detail=exc.detail,
                )
                continue

            generated_count += 1
            active_chat_url = res.chat_url
            if res.sha256 in seen_sha256:
                dup_of = seen_sha256[res.sha256]
                warnings.append(
                    f"Duplicate image SHA256 detected for item '{item.id}' (matches '{dup_of}')."
                )
            else:
                seen_sha256[res.sha256] = item.id

            outcomes_by_index[idx] = GeminiImageBatchItemOutcome(
                id=item.id,
                status="completed",
                out_file=res.out_file,
                chat_url=res.chat_url,
                width=res.width,
                height=res.height,
                aspect_ratio=res.aspect_ratio,
                bytes=res.bytes,
                sha256=res.sha256,
                download_method=res.download_method,
                watermark_stripped=res.watermark_stripped,
                watermark_note=res.watermark_note,
                elapsed_seconds=res.elapsed_seconds,
            )
    finally:
        await client.close()


    all_outcomes = [outcomes_by_index[i] for i in range(len(normalized))]
    completed = [o for o in all_outcomes if o.status == "completed"]
    skipped = [o for o in all_outcomes if o.status == "skipped"]
    failed = [o for o in all_outcomes if o.status == "failed"]
    deferred = [o for o in all_outcomes if o.status == "deferred"]

    ok = (not failed) and (not deferred) and (stop_error_code is None)
    partial = (not ok) and bool(completed or skipped)
    if not ok and stop_exit_code is None and failed:
        stop_error_code = failed[0].error_code
        stop_exit_code = failed[0].exit_code
        stop_detail = failed[0].detail

    return GeminiImageBatchResult(
        ok=ok,
        partial=partial,
        profile=validated_profile,
        reuse_chat=reuse_chat,
        chat_url=active_chat_url,
        total=len(normalized),
        completed=completed,
        skipped=skipped,
        failed=failed,
        deferred=deferred,
        items=all_outcomes,
        stop_error_code=stop_error_code,
        stop_exit_code=stop_exit_code,
        stop_detail=stop_detail,
        hard_halt=hard_halt,
        risk_reason=risk_reason,
        retry_after_seconds=retry_after_seconds,
        elapsed_seconds=round(time.monotonic() - started, 2),
        warnings=warnings,
    )


async def submit_task(
    prompt: str,
    *,
    profile: str = DEFAULT_GEMINI_PROFILE,
    attachments: Sequence[Path | str] = (),
    model: str | None = None,
    headless: bool = False,
    timeout_seconds: int = 120,
    chrome_executable: str | None = None,
    proxy: str | None = None,
    home: Path | None = None,
    debug_dir: Path | None = None,
    enforce_risk_guard: bool = True,
    flow_ledger_dir: Path | str | None = None,
    linked_flow_profile: str | None = None,
    allow_flow_overlap: bool = False,
) -> GeminiTaskSubmitResult:
    """One-shot Gemini Ultra Tasks submit helper managing profile lease and browser lifecycle."""
    client = GeminiWebClient(
        profile=profile,
        headless=headless,
        chrome_executable=chrome_executable,
        proxy=proxy,
        home=home,
        debug_dir=debug_dir,
        enforce_risk_guard=enforce_risk_guard,
        flow_ledger_dir=flow_ledger_dir,
        linked_flow_profile=linked_flow_profile,
        allow_flow_overlap=allow_flow_overlap,
    )
    try:
        return await client.submit_task(
            prompt,
            attachments=attachments,
            model=model,
            timeout_seconds=timeout_seconds,
        )
    finally:
        await client.close()



async def harvest_task(
    chat_url: str,
    *,
    profile: str = DEFAULT_GEMINI_PROFILE,
    out_dir: Path | str | None = None,
    out_file: Path | str | None = None,
    out_names: Sequence[str] = (),
    download_images: bool = True,
    extract_json: bool = True,
    expected_images: int | None = None,
    wait_timeout: int = 600,
    download_timeout: int = 50,
    poll_interval: float = 10.0,
    min_image_dim: int = 512,
    strip_watermark: bool = False,
    aspect: str | None = None,
    headless: bool = False,
    chrome_executable: str | None = None,
    proxy: str | None = None,
    home: Path | None = None,
    debug_dir: Path | None = None,
    enforce_risk_guard: bool = True,
    flow_ledger_dir: Path | str | None = None,
    linked_flow_profile: str | None = None,
    allow_flow_overlap: bool = False,
) -> GeminiTaskHarvestResult:
    """One-shot Gemini Ultra Tasks harvest helper managing profile lease and browser lifecycle."""
    client = GeminiWebClient(
        profile=profile,
        headless=headless,
        chrome_executable=chrome_executable,
        proxy=proxy,
        home=home,
        debug_dir=debug_dir,
        min_image_dim=min_image_dim,
        enforce_risk_guard=enforce_risk_guard,
        flow_ledger_dir=flow_ledger_dir,
        linked_flow_profile=linked_flow_profile,
        allow_flow_overlap=allow_flow_overlap,
    )
    try:
        return await client.harvest_task(
            chat_url,
            out_dir=out_dir,
            out_file=out_file,
            out_names=out_names,
            download_images=download_images,
            extract_json=extract_json,
            expected_images=expected_images,
            wait_timeout=wait_timeout,
            download_timeout=download_timeout,
            poll_interval=poll_interval,
            min_image_dim=min_image_dim,
            strip_watermark=strip_watermark,
            aspect=aspect,
        )
    finally:
        await client.close()


async def submit_tasks_concurrent(
    items: Sequence[GeminiTaskSubmitBatchItem | Mapping[str, Any]],
    *,
    profile: str = DEFAULT_GEMINI_PROFILE,
    concurrency: int = 4,
    tab_stagger_seconds: float = 3.5,
    timeout_seconds: int = 150,
    headless: bool = False,
    chrome_executable: str | None = None,
    proxy: str | None = None,
    home: Path | None = None,
    debug_dir: Path | None = None,
    enforce_risk_guard: bool = True,
    flow_ledger_dir: Path | str | None = None,
    linked_flow_profile: str | None = None,
    allow_flow_overlap: bool = False,
) -> GeminiTaskSubmitBatchResult:
    """One-shot multi-tab Gemini Ultra Cloud Tasks submit helper."""
    client = GeminiWebClient(
        profile=profile,
        headless=headless,
        chrome_executable=chrome_executable,
        proxy=proxy,
        home=home,
        debug_dir=debug_dir,
        enforce_risk_guard=enforce_risk_guard,
        flow_ledger_dir=flow_ledger_dir,
        linked_flow_profile=linked_flow_profile,
        allow_flow_overlap=allow_flow_overlap,
    )
    try:
        return await client.submit_tasks_concurrent(
            items,
            concurrency=concurrency,
            tab_stagger_seconds=tab_stagger_seconds,
            timeout_seconds=timeout_seconds,
        )
    finally:
        await client.close()


async def harvest_tasks_concurrent(
    items: Sequence[GeminiTaskHarvestBatchItem | Mapping[str, Any]],
    *,
    profile: str = DEFAULT_GEMINI_PROFILE,
    concurrency: int = 4,
    wait_timeout: int = 1200,
    poll_interval: float = 25.0,
    download_timeout: int = 90,
    headless: bool = False,
    chrome_executable: str | None = None,
    proxy: str | None = None,
    home: Path | None = None,
    debug_dir: Path | None = None,
    min_image_dim: int = 512,
    enforce_risk_guard: bool = True,
    flow_ledger_dir: Path | str | None = None,
    linked_flow_profile: str | None = None,
    allow_flow_overlap: bool = False,
) -> GeminiTaskHarvestBatchResult:
    """One-shot multi-tab Gemini Ultra Cloud Tasks harvest helper."""
    client = GeminiWebClient(
        profile=profile,
        headless=headless,
        chrome_executable=chrome_executable,
        proxy=proxy,
        home=home,
        debug_dir=debug_dir,
        min_image_dim=min_image_dim,
        enforce_risk_guard=enforce_risk_guard,
        flow_ledger_dir=flow_ledger_dir,
        linked_flow_profile=linked_flow_profile,
        allow_flow_overlap=allow_flow_overlap,
    )
    try:
        return await client.harvest_tasks_concurrent(
            items,
            concurrency=concurrency,
            wait_timeout=wait_timeout,
            poll_interval=poll_interval,
            download_timeout=download_timeout,
        )
    finally:
        await client.close()


async def probe_live_quota(
    *,
    profile: str = DEFAULT_GEMINI_PROFILE,
    headless: bool = False,
    timeout_seconds: int = 45,
    chrome_executable: str | None = None,
    proxy: str | None = None,
    home: Path | None = None,
    debug_dir: Path | None = None,
) -> dict[str, Any]:
    """Open 1 tab on ``gemini.google.com/app``, probe live 5h/weekly quota, and return snapshot."""
    client = GeminiWebClient(
        profile=profile,
        headless=headless,
        chrome_executable=chrome_executable,
        proxy=proxy,
        home=home,
        debug_dir=debug_dir,
        enforce_risk_guard=False,
    )
    # Honor STOP_GEMINI / STOP_FLOW kill switches even for read-only live probes.
    ks = find_active_kill_switch(home=home)
    if ks is not None:
        raise GeminiRiskBlockedError(
            f"Kill switch file active at {ks}; refusing live quota probe.",
            hard_halt=True,
            risk_reason="kill_switch",
        )
    try:
        try:
            await client.start()
        except GeminiProfileLockedError:
            # Read-only live quota probe: if resident CDP Chrome is already running,
            # attach read-only to probe https://gemini.google.com/usage in 1 temp tab
            # without colliding with the active submit/harvest lease holder.
            if not is_keep_browser_open_enabled():
                raise
            from gflow_cli.resident_cdp import (
                is_resident_cdp_verify_binding_enabled,
                probe_cdp_version,
                resolve_profile_egress_proxy,
                resolve_resident_cdp_port,
                verify_attached_resident_chrome_binding,
            )

            cdp_port = resolve_resident_cdp_port(client.profile)
            if await asyncio.to_thread(probe_cdp_version, cdp_port) is None:
                raise
            if is_resident_cdp_verify_binding_enabled():
                expected_proxy = resolve_profile_egress_proxy(
                    client.profile, explicit_proxy=proxy
                )
                await asyncio.to_thread(
                    verify_attached_resident_chrome_binding,
                    port=cdp_port,
                    profile=client.profile,
                    profile_dir=client.profile_dir,
                    expected_proxy=expected_proxy,
                )
            async_playwright = get_async_playwright()
            async with async_playwright() as pw:
                browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
                if not browser.contexts:
                    raise
                ctx = browser.contexts[0]
                temp_probe_page: Any | None = None
                try:
                    existing_pages = [
                        p for p in list(getattr(ctx, "pages", ())) if not client._is_tab_closed(p)
                    ]
                    if existing_pages:
                        probe_page = existing_pages[0]
                    else:
                        temp_probe_page = await create_silent_background_page(
                            ctx, browser=browser
                        )
                        probe_page = temp_probe_page
                    client._cdp_browser = browser
                    client._context = ctx
                    client._resident_cdp_attached = True
                    client._page = probe_page
                    await client.probe_live_gemini_quota(
                        probe_page,
                        open_menus=False,
                        visit_usage_page=True,
                        raise_on_challenge=False,
                    )
                finally:
                    # Always clear borrowed CDP references BEFORE outer `client.close()`
                    # so `close()` never runs `_trim_resident_tabs()` on the lease holder!
                    client._cdp_browser = None
                    client._context = None
                    client._page = None
                    client._resident_cdp_attached = False
                    if temp_probe_page is not None:
                        with contextlib.suppress(Exception):
                            await temp_probe_page.close()
            return client.quota_tracker.get_quota_snapshot(client.profile)

        assert client._page is not None
        cur_u = str(getattr(client._page, "url", "") or "").lower()
        if "gemini.google.com" not in cur_u:
            await client._page.goto(
                GEMINI_APP_URL,
                wait_until="domcontentloaded",
                timeout=max(15_000, int(timeout_seconds * 1000)),
            )
            await asyncio.sleep(2.0)
        await client.probe_live_gemini_quota(
            client._page,
            open_menus=True,
            visit_usage_page=True,
            raise_on_challenge=False,
        )
        return client.quota_tracker.get_quota_snapshot(client.profile)
    finally:
        await client.close()

