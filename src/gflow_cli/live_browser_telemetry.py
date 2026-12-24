"""Strictly local live browser telemetry & viewport snapshots for Studio Control Center.

Writes per-profile local state under ``<gflow_home>/live_telemetry/``:

* ``<profile>.json`` — atomic JSON state (via ``.tmp`` + ``os.replace``) describing the
  active browser engine (``"gemini"`` | ``"flow"``), lifecycle state, current action/detail,
  sanitized URL, desktop visibility (``headed``), owning process PID, elapsed time, and
  latest screenshot metadata.
* ``<profile>.jpg`` — lightweight Playwright JPEG viewport snapshot (``quality=58``,
  ``timeout=2500`` ms), throttled to at most once every ``6.0`` seconds and wrapped in
  ``contextlib.suppress(Exception)`` so screenshot capture can NEVER crash or slow down
  any generation command.

Security contract:
* Strictly local disk writes only (never uploaded anywhere).
* ``<profile>.json`` NEVER includes cookies, auth headers, tokens, query-string secrets,
  or email addresses.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit, urlunsplit

from gflow_cli import paths
from gflow_cli.redaction import redact_sensitive_text

LiveBrowserEngine = Literal["gemini", "flow"]
LiveBrowserState = Literal[
    "launching",
    "running",
    "polling_task",
    "downloading",
    "awaiting_human_verify",
    "idle",
    "error",
]

LIVE_TELEMETRY_SUBDIR = "live_telemetry"
DEFAULT_SCREENSHOT_INTERVAL_S = 6.0
DEFAULT_JPEG_QUALITY = 58
DEFAULT_SCREENSHOT_TIMEOUT_MS = 2500
OFFSCREEN_WINDOW_POSITION = "-30000,-30000"

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV_VALUES = frozenset({"0", "false", "no", "off"})
_WINDOW_POS_RE = re.compile(r"^(-?\d+,-?\d+)?$")
_SAFE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_UNSAFE_PROFILE_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]+")

_EMAIL_REDACT_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_EXTRA_SECRET_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9._\-+/=]{8,}|"
    r"(?:SAPISID|APISID|HSID|SSID|SID|LSID|__Secure-[A-Za-z0-9_.-]+|"
    r"__Host-[A-Za-z0-9_.-]+|session-token|access_token|refresh_token|id_token)"
    r"\s*[=:]\s*[^\s;\"'&,<>]+|"
    r"\bya29\.[A-Za-z0-9._\-]+|"
    r"\bAIza[0-9A-Za-z\-_]{20,}|"
    r"\b1//[0-9A-Za-z\-_]{20,})",
    re.IGNORECASE,
)

_UNSET: Any = object()

# Optional CLI-level --headed/--headless override (False => --headed, True => --headless).
_cli_headless_override: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "gflow_cli_headless_override",
    default=None,
)

# Active Flow telemetry bound for the current async context so deep transport pollers can emit
# heartbeats without changing existing protocol/mock method signatures.
_active_flow_telemetry: contextvars.ContextVar[LiveBrowserTelemetry | None] = (
    contextvars.ContextVar(
        "gflow_active_flow_telemetry",
        default=None,
    )
)


def set_cli_headless_override(headless: bool | None) -> None:
    """Record a CLI ``--headed`` (``headless=False``) or ``--headless`` (``True``) choice."""
    _cli_headless_override.set(headless)


def get_cli_headless_override() -> bool | None:
    """Return the active CLI ``--headed/--headless`` override, or ``None`` if unset."""
    return _cli_headless_override.get()


def get_active_flow_telemetry() -> LiveBrowserTelemetry | None:
    """Return the currently bound Flow :class:`LiveBrowserTelemetry` instance, if any."""
    return _active_flow_telemetry.get()


async def emit_active_flow_telemetry(
    *,
    state: LiveBrowserState,
    action: str | None = None,
    detail: str = "",
    current_url: str | None = None,
    page: Any = None,
    force_screenshot: bool = False,
) -> None:
    """Best-effort emit on the active Flow telemetry bound in this async context."""
    tel = _active_flow_telemetry.get()
    if tel is None:
        return
    with contextlib.suppress(Exception):
        await tel.emit(
            state=state,
            action=action,
            detail=detail,
            current_url=current_url,
            page=page,
            force_screenshot=force_screenshot,
        )


def _env_str(source: Mapping[str, str], key: str) -> str | None:
    for k, v in source.items():
        if k.lower() == key.lower():
            return v
    return None


def is_force_headed_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when ``GFLOW_FORCE_HEADED`` forces visible desktop Chrome."""
    source = os.environ if env is None else env
    raw = (_env_str(source, "GFLOW_FORCE_HEADED") or "").strip().lower()
    return raw in _TRUTHY_ENV_VALUES


def _is_explicit_headless_zero(env: Mapping[str, str]) -> bool:
    raw = (_env_str(env, "GFLOW_CLI_HEADLESS") or "").strip().lower()
    return raw in _FALSY_ENV_VALUES


def resolve_effective_headless(
    requested_headless: bool,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Resolve effective Playwright ``headless`` flag honoring ``GFLOW_FORCE_HEADED=1``.

    Precedence:
    1. ``GFLOW_FORCE_HEADED=1`` (always headed -> ``headless=False``)
    2. Explicit CLI ``--headed`` / ``--headless`` flag override
    3. Explicit ``GFLOW_CLI_HEADLESS=0`` / ``false`` in environment (``headless=False``)
    4. Caller's ``requested_headless``
    """
    source = os.environ if env is None else env
    if is_force_headed_enabled(source):
        return False
    cli_override = _cli_headless_override.get()
    if cli_override is not None:
        return bool(cli_override)
    if _is_explicit_headless_zero(source):
        return False
    return bool(requested_headless)


def resolve_effective_window_position(
    configured_position: str = OFFSCREEN_WINDOW_POSITION,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve Chrome ``--window-position`` so forced-headed runs open visibly on desktop.

    By default, Flow's ``Settings.browser_window_position`` is ``"-30000,-30000"`` (off-screen).
    When ``GFLOW_FORCE_HEADED=1``, ``--headed``, ``GFLOW_CLI_HEADLESS=0``, or
    ``GFLOW_WINDOW_POSITION=x,y`` is set, Flow's Chrome opens visibly on the user's desktop:

    1. ``GFLOW_WINDOW_POSITION`` env var (``"x,y"`` or ``""``) wins when set and valid.
    2. Explicit ``GFLOW_CLI_BROWSER_WINDOW_POSITION`` env var keeps its exact value.
    3. Non-default ``configured_position`` (caller explicitly passed custom ``Settings``) stays.
    4. When ``configured_position == "-30000,-30000"`` and visible mode was requested via
       ``GFLOW_FORCE_HEADED=1``, ``--headed``, or ``GFLOW_CLI_HEADLESS=0``, returns ``""``
       (native visible OS desktop placement) instead of off-screen ``-30000,-30000``.
    """
    source = os.environ if env is None else env
    raw_win_pos = _env_str(source, "GFLOW_WINDOW_POSITION")
    if raw_win_pos is not None:
        cleaned = raw_win_pos.strip()
        if _WINDOW_POS_RE.fullmatch(cleaned):
            return cleaned

    if _env_str(source, "GFLOW_CLI_BROWSER_WINDOW_POSITION") is not None:
        return configured_position

    if configured_position != OFFSCREEN_WINDOW_POSITION:
        return configured_position

    if (
        is_force_headed_enabled(source)
        or _cli_headless_override.get() is False
        or _is_explicit_headless_zero(source)
    ):
        return ""

    return configured_position


def is_window_desktop_visible(*, headless: bool, window_position: str = "") -> bool:
    """Return True when Chrome is both non-headless and not parked off-screen."""
    if headless:
        return False
    return window_position.strip() != OFFSCREEN_WINDOW_POSITION


def normalize_telemetry_profile_name(raw_name: str) -> str:
    """Normalize a profile name or directory basename to a safe telemetry stem."""
    cleaned = (raw_name or "").strip()
    for prefix in ("gemini_profile_", "profile_"):
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    if _SAFE_PROFILE_RE.fullmatch(cleaned):
        return cleaned
    sanitized = _UNSAFE_PROFILE_CHARS_RE.sub("_", cleaned).strip("_-")[:64]
    return sanitized or "unknown"


def resolve_live_telemetry_dir(
    *,
    home: Path | str | None = None,
    profile_dir: Path | None = None,
) -> Path:
    """Resolve ``<gflow_home>/live_telemetry/``.

    Honors explicit ``home``, ``GFLOW_CLI_HOME``, or ``Settings.home``. When ``profile_dir``
    is an ephemeral test directory outside ``gflow_home`` (and not named ``profile_*`` /
    ``gemini_profile_*``), scopes telemetry under ``profile_dir.parent`` so unit tests never
    pollute the user's live ``%LOCALAPPDATA%\\gflow-cli\\live_telemetry\\``.
    """
    if home is not None:
        return Path(home).expanduser() / LIVE_TELEMETRY_SUBDIR

    env_home = _env_str(os.environ, "GFLOW_CLI_HOME")
    resolved_home: Path | None = (
        Path(env_home.strip()).expanduser() if env_home and env_home.strip() else None
    )
    if resolved_home is None:
        with contextlib.suppress(Exception):
            from gflow_cli.config import get_settings

            resolved_home = get_settings().home
    if resolved_home is None:
        resolved_home = paths.default_home()

    if profile_dir is not None:
        pdir = Path(profile_dir).expanduser()
        is_named_profile = pdir.name.startswith(("profile_", "gemini_profile_"))
        if not is_named_profile:
            try:
                pdir.resolve(strict=False).relative_to(resolved_home.resolve(strict=False))
            except ValueError:
                return pdir.parent / LIVE_TELEMETRY_SUBDIR
        elif env_home is None and pdir.parent != resolved_home:
            # Profile sits inside an explicit custom parent root.
            return pdir.parent / LIVE_TELEMETRY_SUBDIR

    return resolved_home / LIVE_TELEMETRY_SUBDIR


def sanitize_telemetry_text(text: str | None, *, max_len: int = 280) -> str:
    """Strip secrets, tokens, cookies, and email addresses from telemetry text fields."""
    if not text:
        return ""
    collapsed = " ".join(str(text).split())
    redacted = _EMAIL_REDACT_RE.sub("[redacted-email]", collapsed)
    redacted = _EXTRA_SECRET_RE.sub("[redacted]", redacted)
    with contextlib.suppress(Exception):
        redacted = redact_sensitive_text(redacted)
    redacted = _EMAIL_REDACT_RE.sub("[redacted-email]", redacted)
    redacted = _EXTRA_SECRET_RE.sub("[redacted]", redacted)
    if len(redacted) > max_len:
        return redacted[: max_len - 1] + "…"
    return redacted


def sanitize_telemetry_url(url: str | None) -> str:
    """Sanitize browser URL for local telemetry (drops credentials, query params, fragments)."""
    raw = (url or "").strip()
    if not raw or raw.lower().startswith("about:"):
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https"):
        return ""
    host = parts.hostname or ""
    if not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port else host
    clean_path = _EMAIL_REDACT_RE.sub("[redacted-email]", parts.path or "")
    clean_path = _EXTRA_SECRET_RE.sub("[redacted]", clean_path)
    return urlunsplit((parts.scheme, netloc, clean_path, "", ""))


def _atomic_replace(src: Path, dst: Path) -> None:
    """Replace ``dst`` with ``src`` atomically, with brief retry for Windows reader locks."""
    last_exc: OSError | None = None
    for attempt in range(4):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt < 3:
                time.sleep(0.015 * (attempt + 1))
        except OSError as exc:
            last_exc = exc
            break
    if last_exc is not None:
        raise last_exc


class LiveBrowserTelemetry:
    """Per-profile local live browser telemetry writer & throttled JPEG snapshotter."""

    def __init__(
        self,
        *,
        profile: str,
        engine: LiveBrowserEngine,
        headed: bool = True,
        concurrency: int = 1,
        home: Path | str | None = None,
        profile_dir: Path | None = None,
        min_screenshot_interval_s: float = DEFAULT_SCREENSHOT_INTERVAL_S,
        jpeg_quality: int = DEFAULT_JPEG_QUALITY,
        screenshot_timeout_ms: int = DEFAULT_SCREENSHOT_TIMEOUT_MS,
    ) -> None:
        self.profile = normalize_telemetry_profile_name(profile)
        self.engine: LiveBrowserEngine = engine
        self.headed = bool(headed)
        self.concurrency = max(1, int(concurrency))
        self.telemetry_dir = resolve_live_telemetry_dir(home=home, profile_dir=profile_dir)
        self.json_path = self.telemetry_dir / f"{self.profile}.json"
        self.screenshot_file = f"{self.profile}.jpg"
        self.screenshot_path = self.telemetry_dir / self.screenshot_file
        self.min_screenshot_interval_s = max(0.0, float(min_screenshot_interval_s))
        self.jpeg_quality = max(10, min(95, int(jpeg_quality)))
        self.screenshot_timeout_ms = max(250, int(screenshot_timeout_ms))

        now_iso = datetime.now(UTC).isoformat()
        self._started_at_iso = now_iso
        self._started_mono = time.monotonic()
        self._last_shot_mono: float = -1e9
        self._shot_in_progress: bool = False
        self._state: LiveBrowserState = "idle"
        self._action: str = "init"
        self._last_action: str = ""
        self._detail: str = ""
        self._current_url: str = ""
        self._screenshot_updated_at: str | None = None
        self._last_exit_code: int | None = None
        self._active_tabs: dict[int, dict[str, Any]] = {}

        self._seed_from_existing()

    @classmethod
    def for_flow_profile_dir(
        cls,
        profile_dir: Path,
        *,
        headed: bool,
        home: Path | str | None = None,
    ) -> LiveBrowserTelemetry:
        """Construct Flow live telemetry inferring profile name from ``profile_<name>``."""
        return cls(
            profile=normalize_telemetry_profile_name(Path(profile_dir).name),
            engine="flow",
            headed=headed,
            home=home,
            profile_dir=Path(profile_dir),
        )

    def _seed_from_existing(self) -> None:
        """Preserve prior screenshot timestamp, URL, and last_action across CLI runs."""
        with contextlib.suppress(Exception):
            if self.json_path.is_file():
                raw = json.loads(self.json_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = cast("dict[str, Any]", raw)
                    prev_url = sanitize_telemetry_url(str(data.get("current_url") or ""))
                    if prev_url:
                        self._current_url = prev_url
                    prev_action = sanitize_telemetry_text(
                        str(data.get("last_action") or data.get("action") or ""),
                        max_len=120,
                    )
                    if prev_action and prev_action != "idle":
                        self._last_action = prev_action
                    prev_shot_ts = data.get("screenshot_updated_at")
                    if isinstance(prev_shot_ts, str) and prev_shot_ts.strip():
                        self._screenshot_updated_at = prev_shot_ts.strip()
                    prev_exit = data.get("last_exit_code")
                    if isinstance(prev_exit, int) and not isinstance(prev_exit, bool):
                        self._last_exit_code = prev_exit
                    prev_conc = data.get("concurrency")
                    if (
                        isinstance(prev_conc, int)
                        and not isinstance(prev_conc, bool)
                        and prev_conc > 0
                    ):
                        self.concurrency = prev_conc
            if self.screenshot_path.is_file() and not self._screenshot_updated_at:
                mtime = self.screenshot_path.stat().st_mtime
                self._screenshot_updated_at = datetime.fromtimestamp(mtime, tz=UTC).isoformat()
            elif not self.screenshot_path.is_file():
                self._screenshot_updated_at = None

    def set_concurrency(self, concurrency: int) -> None:
        """Update configured tab/worker concurrency for this browser profile."""
        self.concurrency = max(1, int(concurrency))

    def update_tab(
        self,
        *,
        tab_index: int,
        item_id: str,
        action: str,
        state: LiveBrowserState,
        url: str | None = None,
        detail: str = "",
        title: str | None = None,
    ) -> None:
        """Register or update live state for one concurrent browser tab."""
        idx = max(0, int(tab_index))
        clean_id = sanitize_telemetry_text(item_id, max_len=96) or f"tab_{idx}"
        clean_title = sanitize_telemetry_text(title or clean_id, max_len=120) or clean_id
        clean_action = sanitize_telemetry_text(action, max_len=80) or "task"
        clean_detail = sanitize_telemetry_text(detail, max_len=200)
        clean_url = sanitize_telemetry_url(url) if url is not None else ""
        existing = self._active_tabs.get(idx)
        if existing is not None and existing.get("item_id") == clean_id:
            started_mono = float(existing.get("started_mono") or time.monotonic())
            effective_url = clean_url or str(existing.get("url") or "")
        else:
            started_mono = time.monotonic()
            effective_url = clean_url
        self._active_tabs[idx] = {
            "tab_index": idx,
            "item_id": clean_id,
            "title": clean_title,
            "action": clean_action,
            "state": state,
            "url": effective_url,
            "detail": clean_detail,
            "started_mono": started_mono,
        }

    def remove_tab(self, tab_index: int) -> None:
        """Remove a finished or closed tab from ``active_tabs``."""
        self._active_tabs.pop(int(tab_index), None)

    def clear_tabs(self) -> None:
        """Clear all active tab entries (called automatically on ``mark_idle``)."""
        self._active_tabs.clear()

    def _build_payload(self, *, now_iso: str) -> dict[str, Any]:
        now_m = time.monotonic()
        elapsed = round(max(0.0, now_m - self._started_mono), 2)
        active_tabs_out = [
            {
                "tab_index": int(t_idx),
                "item_id": entry["item_id"],
                "title": entry["title"],
                "action": entry["action"],
                "state": entry["state"],
                "url": entry["url"] or None,
                "detail": entry["detail"],
                "elapsed_seconds": round(max(0.0, now_m - float(entry["started_mono"])), 2),
            }
            for t_idx, entry in sorted(self._active_tabs.items())
        ]
        return {
            "profile": self.profile,
            "engine": self.engine,
            "state": self._state,
            "action": self._action,
            "last_action": self._last_action or self._action,
            "detail": self._detail,
            "current_url": self._current_url,
            "headed": self.headed,
            "pid": os.getpid(),
            "concurrency": self.concurrency,
            "active_tab_count": len(active_tabs_out),
            "active_tabs": active_tabs_out,
            "started_at": self._started_at_iso,
            "updated_at": now_iso,
            "elapsed_seconds": elapsed,
            "screenshot_file": self.screenshot_file,
            "screenshot_updated_at": self._screenshot_updated_at,
            "last_exit_code": self._last_exit_code,
        }

    def _write_json_atomic(self, payload: dict[str, Any]) -> None:
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)
        tid = threading.get_ident()
        tmp_json = self.telemetry_dir / f".{self.profile}.{os.getpid()}.{tid}.json.tmp"
        try:
            encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            tmp_json.write_text(encoded, encoding="utf-8")
            _atomic_replace(tmp_json, self.json_path)
        finally:
            with contextlib.suppress(OSError):
                if tmp_json.exists():
                    tmp_json.unlink()

    async def capture_screenshot(
        self,
        page: Any,
        *,
        force: bool = False,
    ) -> bool:
        """Capture ``<profile>.jpg`` if throttle window allows. Never raises."""
        if page is None or self._shot_in_progress:
            return False
        with contextlib.suppress(Exception):
            now_m = time.monotonic()
            if not force and (now_m - self._last_shot_mono) < self.min_screenshot_interval_s:
                return False

            raw_url = str(getattr(page, "url", "") or "").strip()
            # Never clobber an existing real viewport JPEG with an about:blank park/boot page.
            if (
                (not raw_url or raw_url.lower().startswith("about:"))
                and self.screenshot_path.is_file()
            ):
                return False

            self._shot_in_progress = True
            self.telemetry_dir.mkdir(parents=True, exist_ok=True)
            tid = threading.get_ident()
            tmp_jpg = self.telemetry_dir / f".{self.profile}.{os.getpid()}.{tid}.tmp.jpg"
            try:
                await page.screenshot(
                    path=str(tmp_jpg),
                    type="jpeg",
                    quality=self.jpeg_quality,
                    timeout=self.screenshot_timeout_ms,
                )
                if tmp_jpg.is_file() and tmp_jpg.stat().st_size > 0:
                    _atomic_replace(tmp_jpg, self.screenshot_path)
                    self._last_shot_mono = time.monotonic()
                    self._screenshot_updated_at = datetime.now(UTC).isoformat()
                    return True
            finally:
                self._shot_in_progress = False
                with contextlib.suppress(OSError):
                    if tmp_jpg.exists():
                        tmp_jpg.unlink()
        return False

    def write_state(
        self,
        *,
        state: LiveBrowserState,
        action: str | None = None,
        detail: str | None = None,
        current_url: str | None = None,
        headed: bool | None = None,
        last_exit_code: Any = _UNSET,
        reset_timer: bool = False,
    ) -> dict[str, Any] | None:
        """Synchronously update and atomically write ``<profile>.json``. Never raises."""
        with contextlib.suppress(Exception):
            now_iso = datetime.now(UTC).isoformat()
            if reset_timer:
                self._started_at_iso = now_iso
                self._started_mono = time.monotonic()
            self._state = state
            if headed is not None:
                self.headed = bool(headed)
            if action is not None:
                clean_act = sanitize_telemetry_text(action, max_len=120)
                if clean_act:
                    self._action = clean_act
                    if clean_act != "idle":
                        self._last_action = clean_act
            if detail is not None:
                self._detail = sanitize_telemetry_text(detail, max_len=280)
            if current_url is not None:
                clean_u = sanitize_telemetry_url(current_url)
                if clean_u:
                    self._current_url = clean_u
            if last_exit_code is not _UNSET:
                self._last_exit_code = (
                    int(last_exit_code) if isinstance(last_exit_code, int) else None
                )

            payload = self._build_payload(now_iso=now_iso)
            self._write_json_atomic(payload)
            return payload
        return None

    async def emit(
        self,
        *,
        state: LiveBrowserState,
        action: str | None = None,
        detail: str | None = None,
        current_url: str | None = None,
        page: Any = None,
        headed: bool | None = None,
        last_exit_code: Any = _UNSET,
        force_screenshot: bool = False,
        reset_timer: bool = False,
    ) -> dict[str, Any] | None:
        """Update live telemetry state and capture a throttled JPEG viewport snapshot."""
        with contextlib.suppress(Exception):
            observed_url = current_url
            if observed_url is None and page is not None:
                with contextlib.suppress(Exception):
                    observed_url = str(getattr(page, "url", "") or "")
            if page is not None:
                skip_shot = False
                if not force_screenshot:
                    with contextlib.suppress(Exception):
                        from gflow_cli.resident_cdp import is_gaming_mode_active

                        skip_shot = is_gaming_mode_active()
                if not skip_shot:
                    await self.capture_screenshot(page, force=force_screenshot)
            return self.write_state(
                state=state,
                action=action,
                detail=detail,
                current_url=observed_url,
                headed=headed,
                last_exit_code=last_exit_code,
                reset_timer=reset_timer,
            )
        return None

    async def mark_idle(
        self,
        *,
        detail: str = "Browser closed (idle)",
        page: Any = None,
        last_exit_code: Any = _UNSET,
    ) -> dict[str, Any] | None:
        """Mark ``state='idle'`` on teardown, preserving screenshot, URL, and last_action."""
        with contextlib.suppress(Exception):
            if page is not None and not self.screenshot_path.is_file():
                await self.capture_screenshot(page, force=True)
            self.clear_tabs()
            preserved_action = self._last_action or self._action or "idle"
            return self.write_state(
                state="idle",
                action=preserved_action,
                detail=detail,
                current_url=None,
                last_exit_code=last_exit_code,
            )
        return None

    @contextlib.asynccontextmanager
    async def heartbeat(
        self,
        *,
        page: Any,
        state: LiveBrowserState = "polling_task",
        action: str,
        detail_fn: Callable[[float], str] | str,
        interval_s: float = DEFAULT_SCREENSHOT_INTERVAL_S,
    ) -> Any:
        """Emit periodic live telemetry + 6s JPEG snapshots during passive async waits."""
        step = max(1.0, float(interval_s))
        hb_start = time.monotonic()

        def _render_detail() -> str:
            if callable(detail_fn):
                with contextlib.suppress(Exception):
                    return str(detail_fn(max(0.0, time.monotonic() - hb_start)))
                return action
            return str(detail_fn)

        async def _loop() -> None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.emit(
                    state=state,
                    action=action,
                    detail=_render_detail(),
                    page=page,
                )
                while True:
                    await asyncio.sleep(step)
                    await self.emit(
                        state=state,
                        action=action,
                        detail=_render_detail(),
                        page=page,
                    )

        task = asyncio.create_task(_loop())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


@contextlib.contextmanager
def bind_flow_telemetry(telemetry: LiveBrowserTelemetry | None) -> Any:
    """Bind ``telemetry`` as the active Flow telemetry in the current async context."""
    token = _active_flow_telemetry.set(telemetry)
    try:
        yield telemetry
    finally:
        _active_flow_telemetry.reset(token)
