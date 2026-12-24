"""Always-open resident Chrome CDP attach helper (`GFLOW_KEEP_BROWSER_OPEN=1`).

Keeps each isolated profile's visible Chrome window permanently open on desktop on a
deterministic loopback CDP port:

- ``gemini_ultra`` (``gemini_profile_gemini_ultra``) -> ``127.0.0.1:9241``
- ``default``      (``profile_default``, Flow)       -> ``127.0.0.1:9242``
- ``acc2``         (``profile_acc2``, Flow)          -> ``127.0.0.1:9243``
- ``acc3``         (``profile_acc3``, Flow)          -> ``127.0.0.1:9244``
- ``douyin_radar`` (``douyin_profile_radar``)        -> ``127.0.0.1:9233``

When attached over CDP, ``close()`` / ``__aexit__`` disconnects Playwright WITHOUT closing
the resident Chrome process or its visible window/tabs.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import zlib
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import structlog

from gflow_cli.live_browser_telemetry import (
    OFFSCREEN_WINDOW_POSITION,
    normalize_telemetry_profile_name,
)

log = structlog.get_logger(__name__)

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSY_VALUES = frozenset({"0", "false", "no", "off"})
_CAPTCHA_TARGET_URL_TOKENS = (
    "/sorry/",
    "google.com/sorry",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "verifycenter",
    "rmc-nocaptcha",
    "captcha",
    "accounts.google.com/v3/signin",
    "accounts.google.com/signin",
)
_CAPTCHA_TARGET_TITLE_TOKENS = (
    "验证码",
    "安全验证",
    "人机验证",
    "unusual traffic",
    "not a robot",
    "captcha",
    "verify",
)


def is_human_verify_target(target_info: Mapping[str, Any]) -> bool:
    """Return True if a CDP target (page or iframe) displays a human verification / CAPTCHA flow."""
    if not isinstance(target_info, Mapping):
        return False
    url = str(target_info.get("url") or "").strip().lower()
    if url and any(tok in url for tok in _CAPTCHA_TARGET_URL_TOKENS):
        return True
    title = str(target_info.get("title") or "").strip().lower()
    if title and any(tok in title for tok in _CAPTCHA_TARGET_TITLE_TOKENS):
        return True
    return False


def _load_cpu_governor_config(
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Load the local studio CPU/GPU governor JSON config if present."""
    source = os.environ if env is None else env
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(Path(config_path))
    else:
        raw_path = str(source.get("GFLOW_CPU_GOVERNOR_CONFIG", "") or "").strip()
        if raw_path:
            candidates.append(Path(raw_path))
        gflow_home = str(source.get("GFLOW_CLI_HOME", "") or "").strip()
        if gflow_home:
            candidates.append(Path(gflow_home) / "cpu_governor_config.json")
        candidates.append(Path.cwd() / ".local" / "flow-night" / "cpu_governor_config.json")
    for cand in candidates:
        if not cand.is_file():
            continue
        with contextlib.suppress(OSError, ValueError, TypeError):
            data = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    return {}


def is_gaming_mode_active(
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when the local studio CPU/GPU governor is currently in ``gaming`` mode."""
    data = _load_cpu_governor_config(config_path=config_path, env=env)
    return str(data.get("mode") or "").strip().lower() == "gaming"


def is_silent_tabs_enabled(
    env: Mapping[str, str] | None = None,
    *,
    config_path: Path | None = None,
) -> bool:
    """Return True when silent background tab creation & zero focus-stealing is active.

    Resolution order:
    1. ``mode == "gaming"`` in ``cpu_governor_config.json`` -> always ``True``.
    2. Explicit ``GFLOW_SILENT_TABS`` env var override (``0``/``false`` or ``1``/``true``).
    3. ``silent_tabs`` boolean in ``.local/flow-night/cpu_governor_config.json``.
    4. Default ``True`` when unset.
    """
    source = os.environ if env is None else env
    cfg = _load_cpu_governor_config(config_path=config_path, env=source)
    if str(cfg.get("mode") or "").strip().lower() == "gaming":
        return True
    raw = str(source.get("GFLOW_SILENT_TABS", "") or "").strip().lower()
    if raw in _FALSY_VALUES:
        return False
    if raw in _TRUTHY_VALUES:
        return True
    if "silent_tabs" in cfg:
        val = cfg.get("silent_tabs")
        if isinstance(val, bool):
            return val
        val_s = str(val or "").strip().lower()
        if val_s in _FALSY_VALUES:
            return False
        if val_s in _TRUTHY_VALUES:
            return True
    return True


async def bring_to_front_if_allowed(
    page: Any,
    *,
    force: bool = False,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> bool:
    """Call ``page.bring_to_front()`` ONLY when silent-tabs & gaming mode allow focus changes."""
    if page is None or not hasattr(page, "bring_to_front"):
        return False
    source = os.environ if env is None else env
    if is_gaming_mode_active(config_path=config_path, env=source):
        return False
    if not force and is_silent_tabs_enabled(source, config_path=config_path):
        return False
    with contextlib.suppress(Exception):
        await page.bring_to_front()
        return True
    return False


async def is_browser_window_minimized(browser: Any) -> bool:
    """Return True if the resident CDP browser's window is currently minimized."""
    if browser is None or not hasattr(browser, "new_browser_cdp_session"):
        return False
    cdp_session = None
    try:
        cdp_session = await browser.new_browser_cdp_session()
        targets = await cdp_session.send("Target.getTargets")
        page_targets = [
            t
            for t in (targets.get("targetInfos") or [])
            if isinstance(t, dict) and t.get("type") == "page" and t.get("targetId")
        ]
        if not page_targets:
            return False
        win = await cdp_session.send(
            "Browser.getWindowForTarget",
            {"targetId": page_targets[0]["targetId"]},
        )
        bounds = win.get("bounds") if isinstance(win, dict) else None
        return isinstance(bounds, dict) and bounds.get("windowState") == "minimized"
    except Exception:
        return False
    finally:
        if cdp_session is not None and hasattr(cdp_session, "detach"):
            with contextlib.suppress(Exception):
                await cdp_session.detach()


async def keep_window_minimized_if_silent(
    browser: Any,
    *,
    was_minimized: bool = False,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> bool:
    """Re-minimize a resident Chrome window if Chromium restored it during silent/gaming mode.

    Never minimizes a window that was already open/visible before attach (`was_minimized=False`)
    or currently holds any human CAPTCHA / verification page or iframe target.
    Returns True iff ``Browser.setWindowBounds(windowState="minimized")`` was issued.
    """
    if browser is None or not hasattr(browser, "new_browser_cdp_session"):
        return False
    source = os.environ if env is None else env
    gaming = is_gaming_mode_active(config_path=config_path, env=source)
    silent = is_silent_tabs_enabled(source, config_path=config_path)
    if not was_minimized or not (gaming or silent):
        return False
    cdp_session = None
    try:
        cdp_session = await browser.new_browser_cdp_session()
        targets = await cdp_session.send("Target.getTargets")
        target_infos = [t for t in (targets.get("targetInfos") or []) if isinstance(t, dict)]
        if any(is_human_verify_target(t) for t in target_infos):
            return False
        page_targets = [
            t for t in target_infos if t.get("type") == "page" and t.get("targetId")
        ]
        if not page_targets:
            return False
        win = await cdp_session.send(
            "Browser.getWindowForTarget",
            {"targetId": page_targets[0]["targetId"]},
        )
        if not isinstance(win, dict) or win.get("windowId") is None:
            return False
        bounds = win.get("bounds") if isinstance(win.get("bounds"), dict) else {}
        if bounds.get("windowState") != "minimized":
            await cdp_session.send(
                "Browser.setWindowBounds",
                {"windowId": win["windowId"], "bounds": {"windowState": "minimized"}},
            )
            return True
    except Exception:
        return False
    finally:
        if cdp_session is not None and hasattr(cdp_session, "detach"):
            with contextlib.suppress(Exception):
                await cdp_session.detach()
    return False


async def create_silent_background_page(
    context: Any,
    *,
    browser: Any | None = None,
    url: str = "about:blank",
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> Any:
    """Open a new tab silently in the background via CDP ``Target.createTarget(background=True)``.

    Prevents Windows Chrome from un-minimizing or stealing foreground focus from games/apps.
    Falls back gracefully to ``context.new_page()`` when CDP sessions are unavailable (e.g. mocks).
    """
    source = os.environ if env is None else env
    if browser is None:
        browser = getattr(context, "browser", None)
    was_min = (
        await is_browser_window_minimized(browser)
        if (browser is not None and is_silent_tabs_enabled(source, config_path=config_path))
        else False
    )
    if is_silent_tabs_enabled(source, config_path=config_path):
        before_ids = {id(p) for p in (getattr(context, "pages", None) or ())}
        cdp_session = None
        created_target_id: str | None = None
        try:
            if browser is not None and hasattr(browser, "new_browser_cdp_session"):
                cdp_session = await browser.new_browser_cdp_session()
            elif hasattr(context, "new_cdp_session") and getattr(context, "pages", None):
                cdp_session = await context.new_cdp_session(context.pages[0])
            if cdp_session is not None and hasattr(cdp_session, "send"):
                resp = await cdp_session.send(
                    "Target.createTarget",
                    {"url": url, "background": True},
                )
                if isinstance(resp, Mapping) and resp.get("targetId"):
                    created_target_id = str(resp["targetId"])
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    for p in getattr(context, "pages", None) or ():
                        if id(p) not in before_ids:
                            created_target_id = None
                            await keep_window_minimized_if_silent(
                                browser,
                                was_minimized=was_min,
                                env=source,
                                config_path=config_path,
                            )
                            return p
                    await asyncio.sleep(0.05)
        except Exception as exc:
            log.debug("resident_cdp.silent_tab_fallback", error=type(exc).__name__)
        finally:
            if (
                created_target_id is not None
                and cdp_session is not None
                and hasattr(cdp_session, "send")
            ):
                with contextlib.suppress(Exception):
                    await cdp_session.send(
                        "Target.closeTarget",
                        {"targetId": created_target_id},
                    )
            if cdp_session is not None and hasattr(cdp_session, "detach"):
                with contextlib.suppress(Exception):
                    await cdp_session.detach()

    page = await context.new_page()
    await keep_window_minimized_if_silent(
        browser,
        was_minimized=was_min,
        env=source,
        config_path=config_path,
    )
    return page

RESIDENT_CDP_PORTS: dict[str, int] = {
    "gemini_ultra": 9241,
    "default": 9242,
    "acc2": 9243,
    "acc3": 9244,
    "ultra2_flow": 9245,
    "ultra2_gemini": 9246,
    "douyin_radar": 9233,
}

#: Deterministic local egress proxy port bindings per profile (Ultra #1 / Ultra #2 / sub-accounts).
DEFAULT_PROFILE_EGRESS_PROXIES: dict[str, str | None] = {
    "gemini_ultra": "http://127.0.0.1:7897",
    "default": "http://127.0.0.1:7897",
    "ultra2_flow": "http://127.0.0.1:7898",
    "ultra2_gemini": "http://127.0.0.1:7898",
    "acc2": "http://127.0.0.1:7899",
    "acc3": "http://127.0.0.1:7899",
    "douyin_radar": None,
}

DEFAULT_PROFILE_EGRESS_GROUPS: dict[str, str] = {
    "gemini_ultra": "egress_a",
    "default": "egress_a",
    "ultra2_flow": "egress_b",
    "ultra2_gemini": "egress_b",
    "acc2": "egress_c",
    "acc3": "egress_c",
    "douyin_radar": "direct",
}

DEFAULT_RESIDENT_MAX_TABS: int = 12


def _load_egress_bindings_file(
    *,
    bindings_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Load optional local gitignored ``egress_bindings.json`` (never contains secrets)."""
    source = os.environ if env is None else env
    candidates: list[Path] = []
    if bindings_path is not None:
        candidates.append(Path(bindings_path))
    raw_env_path = str(source.get("GFLOW_EGRESS_BINDINGS_FILE", "") or "").strip()
    if raw_env_path:
        candidates.append(Path(raw_env_path))
    gflow_home = str(source.get("GFLOW_CLI_HOME", "") or "").strip()
    if gflow_home:
        candidates.append(Path(gflow_home) / "egress_bindings.json")
    for cand in candidates:
        if cand.is_file():
            with contextlib.suppress(OSError, ValueError, TypeError):
                parsed = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    return parsed
    return {}


def resolve_profile_egress_group(
    profile: str,
    *,
    env: Mapping[str, str] | None = None,
    bindings_path: Path | None = None,
) -> str:
    """Resolve the isolated egress group name (egress_a / egress_b / egress_c / direct)."""
    norm = normalize_telemetry_profile_name(profile)
    cfg = _load_egress_bindings_file(bindings_path=bindings_path, env=env)
    prof_map = cfg.get("profiles") if isinstance(cfg.get("profiles"), dict) else {}
    entry = prof_map.get(norm)
    if isinstance(entry, dict) and isinstance(entry.get("egress_group"), str):
        grp = entry["egress_group"].strip()
        if grp:
            return grp
    return DEFAULT_PROFILE_EGRESS_GROUPS.get(norm, "egress_a")


def resolve_profile_egress_proxy(
    profile: str,
    *,
    explicit_proxy: str | None = None,
    env: Mapping[str, str] | None = None,
    bindings_path: Path | None = None,
) -> str | None:
    """Resolve the local loopback egress proxy URL for ``profile``.

    Precedence:
    1. Explicit ``explicit_proxy`` argument
    2. Per-profile env var ``GFLOW_PROXY_<PROFILE_UPPER>`` (empty/``direct`` disables proxy)
    3. Local ``egress_bindings.json`` (``profiles[profile].proxy``)
    4. Built-in ``DEFAULT_PROFILE_EGRESS_PROXIES`` (Ultra #1 :7897, #2 :7898, acc2/3 :7899)
    """
    if explicit_proxy is not None and str(explicit_proxy).strip():
        cleaned = str(explicit_proxy).strip()
        return None if cleaned.lower() in ("direct", "none", "off") else cleaned

    source = os.environ if env is None else env
    norm = normalize_telemetry_profile_name(profile)
    env_key = f"GFLOW_PROXY_{re.sub(r'[^A-Za-z0-9]+', '_', norm).upper()}"
    if env_key in source:
        raw_val = str(source.get(env_key, "") or "").strip()
        if not raw_val or raw_val.lower() in ("direct", "none", "off"):
            return None
        return raw_val

    cfg = _load_egress_bindings_file(bindings_path=bindings_path, env=source)
    prof_map = cfg.get("profiles") if isinstance(cfg.get("profiles"), dict) else {}
    entry = prof_map.get(norm)
    if isinstance(entry, dict) and ("proxy_url" in entry or "proxy" in entry):
        p_val = entry.get("proxy_url") if "proxy_url" in entry else entry.get("proxy")
        if p_val is None:
            return None
        cleaned = str(p_val).strip()
        return None if (not cleaned or cleaned.lower() in ("direct", "none", "off")) else cleaned

    for global_env_key in ("GFLOW_PROXY_URL", "GFLOW_CLI_BROWSER_PROXY"):
        if global_env_key in source:
            g_val = str(source.get(global_env_key, "") or "").strip()
            if not g_val or g_val.lower() in ("direct", "none", "off"):
                return None
            return g_val

    return DEFAULT_PROFILE_EGRESS_PROXIES.get(norm)


def is_keep_browser_open_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when ``GFLOW_KEEP_BROWSER_OPEN=1`` resident CDP mode is enabled."""
    source = os.environ if env is None else env
    raw = str(source.get("GFLOW_KEEP_BROWSER_OPEN", "") or "").strip().lower()
    return raw in _TRUTHY_VALUES


def is_resident_cdp_auto_probe_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True unless ``GFLOW_RESIDENT_CDP_AUTO_PROBE`` explicitly disables auto-probing."""
    source = os.environ if env is None else env
    raw = str(source.get("GFLOW_RESIDENT_CDP_AUTO_PROBE", "") or "").strip().lower()
    if raw in _FALSY_VALUES:
        return False
    return True


def is_resident_cdp_verify_binding_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True unless ``GFLOW_RESIDENT_CDP_VERIFY_BINDING`` explicitly disables verification."""
    source = os.environ if env is None else env
    raw = str(source.get("GFLOW_RESIDENT_CDP_VERIFY_BINDING", "") or "").strip().lower()
    if raw in _FALSY_VALUES:
        return False
    return True


def should_use_resident_cdp(
    profile: str,
    *,
    headless: bool = False,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when resident CDP attach should be used for ``profile``.

    Never attaches in ``headless=True`` mode. Otherwise attaches when EITHER:
    1. ``GFLOW_KEEP_BROWSER_OPEN=1`` is explicitly enabled, OR
    2. Auto-probing is enabled (``GFLOW_RESIDENT_CDP_AUTO_PROBE`` not falsy) and the
       profile's deterministic resident CDP port is already listening (prevents
       ``ProcessSingleton`` failures even when callers omit ``GFLOW_KEEP_BROWSER_OPEN``).
    """
    if headless:
        return False
    source = os.environ if env is None else env
    if is_keep_browser_open_enabled(source):
        return True
    if not is_resident_cdp_auto_probe_enabled(source):
        return False
    port = resolve_resident_cdp_port(profile, env=source)
    return probe_cdp_version(port, timeout=0.6) is not None


def resolve_resident_cdp_port(
    profile: str,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    """Resolve deterministic loopback CDP port for ``profile`` (or ``GFLOW_CDP_PORT``)."""
    source = os.environ if env is None else env
    raw_override = str(source.get("GFLOW_CDP_PORT", "") or "").strip()
    if raw_override:
        with contextlib.suppress(ValueError):
            port_val = int(raw_override)
            if 1024 <= port_val <= 65535:
                return port_val

    norm = normalize_telemetry_profile_name(profile)
    if norm in RESIDENT_CDP_PORTS:
        return RESIDENT_CDP_PORTS[norm]
    return 9247 + (zlib.crc32(norm.encode("utf-8")) % 43)


def probe_cdp_version(port: int, *, timeout: float = 1.5) -> dict[str, Any] | None:
    """Probe ``http://127.0.0.1:<port>/json/version`` directly, strictly bypassing HTTP proxies."""
    url = f"http://127.0.0.1:{int(port)}/json/version"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def find_chrome_binary(explicit: str | None = None) -> str:
    """Locate the local Google Chrome executable."""
    if explicit and Path(explicit).is_file():
        return str(explicit)
    candidates: list[str] = []
    if sys.platform == "win32":
        for root in (
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if root:
                candidates.append(
                    str(Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe")
                )
    elif sys.platform == "darwin":
        candidates.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium"):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for cand in candidates:
        if Path(cand).is_file():
            return cand
    found_path = shutil.which("chrome") or shutil.which("chrome.exe")
    if found_path:
        return found_path
    raise FileNotFoundError("Google Chrome binary not found for resident CDP launch.")


RESIDENT_CHROME_MEMORY_GUARD_ARGS: tuple[str, ...] = (
    "--renderer-process-limit=4",
    "--js-flags=--max-old-space-size=1536",
    "--disk-cache-size=268435456",
    "--media-cache-size=134217728",
)


def launch_detached_resident_chrome(
    profile_dir: Path,
    *,
    port: int,
    start_url: str,
    proxy: str | None = None,
    chrome_executable: str | None = None,
    window_position: str = "",
) -> int | None:
    """Launch a detached visible Chrome bound to ``profile_dir`` and ``--remote-debugging-port``."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    chrome_bin = find_chrome_binary(chrome_executable)
    args = [
        chrome_bin,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={int(port)}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--password-store=basic",
        *RESIDENT_CHROME_MEMORY_GUARD_ARGS,
    ]
    if proxy and proxy.strip():
        args.append(f"--proxy-server={proxy.strip()}")
    if window_position and window_position.strip() != OFFSCREEN_WINDOW_POSITION:
        args.append(f"--window-position={window_position.strip()}")
    args.append(start_url)

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = detached | new_group
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(args, **popen_kwargs)  # noqa: S603
    log.info(
        "resident_cdp.chrome_launched",
        pid=proc.pid,
        port=port,
        profile_dir=str(profile_dir),
    )
    return proc.pid


def _find_resident_chrome_cmdline_on_port(port: int) -> str | None:
    """Best-effort scan for a live Chrome process owning ``--remote-debugging-port=<port>``."""
    needle = f"--remote-debugging-port={int(port)}"
    if sys.platform != "win32":
        proc_root = Path("/proc")
        if proc_root.is_dir():
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                with contextlib.suppress(OSError):
                    raw = (entry / "cmdline").read_bytes()
                    cmd = " ".join(
                        part.decode("utf-8", errors="replace")
                        for part in raw.split(b"\x00")
                        if part
                    )
                    if needle in cmd and "--type=" not in cmd:
                        return cmd
        return None
    try:
        import ctypes
        from ctypes import wintypes

        # Hardcoded PEB/RTL_USER_PROCESS_PARAMETERS offsets below are strictly x64.
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            return None

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        th32cs_snapprocess = 0x00000002
        process_query_limited_information = 0x1000
        process_vm_read = 0x0010

        class ProcessEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        class ProcessBasicInformation(ctypes.Structure):
            _fields_ = [
                ("Reserved1", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved2", ctypes.c_void_p * 2),
                ("UniqueProcessId", ctypes.c_size_t),
                ("Reserved3", ctypes.c_void_p),
            ]

        class UnicodeString(ctypes.Structure):
            _fields_ = [
                ("Length", wintypes.USHORT),
                ("MaximumLength", wintypes.USHORT),
                ("Buffer", ctypes.c_void_p),
            ]

        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.IsWow64Process.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        kernel32.IsWow64Process.restype = wintypes.BOOL
        kernel32.ReadProcessMemory.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCVOID,
            wintypes.LPVOID,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        kernel32.ReadProcessMemory.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE,
            wintypes.ULONG,
            wintypes.LPVOID,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
        ntdll.NtQueryInformationProcess.restype = wintypes.LONG

        invalid_handle = wintypes.HANDLE(-1).value
        snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
        if not snap or snap == invalid_handle:
            return None
        try:
            entry = ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(ProcessEntry32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                exe = str(entry.szExeFile or "").lower()
                if exe == "chrome.exe":
                    hproc = kernel32.OpenProcess(
                        process_query_limited_information | process_vm_read,
                        False,
                        entry.th32ProcessID,
                    )
                    if hproc and hproc != invalid_handle:
                        try:
                            is_wow64 = wintypes.BOOL(False)
                            if (
                                kernel32.IsWow64Process(hproc, ctypes.byref(is_wow64))
                                and is_wow64.value
                            ):
                                continue
                            pbi = ProcessBasicInformation()
                            ret_len = wintypes.ULONG(0)
                            status = ntdll.NtQueryInformationProcess(
                                hproc,
                                0,
                                ctypes.byref(pbi),
                                ctypes.sizeof(pbi),
                                ctypes.byref(ret_len),
                            )
                            if status == 0 and pbi.PebBaseAddress:
                                ptr_val = ctypes.c_void_p(0)
                                read_sz = ctypes.c_size_t(0)
                                if (
                                    kernel32.ReadProcessMemory(
                                        hproc,
                                        ctypes.c_void_p(pbi.PebBaseAddress + 0x20),
                                        ctypes.byref(ptr_val),
                                        ctypes.sizeof(ptr_val),
                                        ctypes.byref(read_sz),
                                    )
                                    and ptr_val.value
                                ):
                                    ustr = UnicodeString()
                                    if (
                                        kernel32.ReadProcessMemory(
                                            hproc,
                                            ctypes.c_void_p(ptr_val.value + 0x70),
                                            ctypes.byref(ustr),
                                            ctypes.sizeof(ustr),
                                            ctypes.byref(read_sz),
                                        )
                                        and ustr.Buffer
                                        and 0 < ustr.Length <= 32768
                                    ):
                                        buf = ctypes.create_unicode_buffer(ustr.Length // 2 + 1)
                                        if kernel32.ReadProcessMemory(
                                            hproc,
                                            ctypes.c_void_p(ustr.Buffer),
                                            buf,
                                            ustr.Length,
                                            ctypes.byref(read_sz),
                                        ):
                                            cmd = buf.value
                                            if needle in cmd and "--type=" not in cmd:
                                                return cmd
                        finally:
                            kernel32.CloseHandle(hproc)
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)
    except Exception:
        return None
    return None


def _normalize_proxy_endpoint(raw: str | None) -> str | None:
    """Normalize a proxy spec to lowercase ``host:port`` (stripping scheme/prefixes)."""
    text = str(raw or "").strip()
    if not text or text.lower() in ("direct", "none", "off", "direct://"):
        return None
    # WinINET may store "http=127.0.0.1:7897;https=127.0.0.1:7897;socks=..." — prefer https/http.
    if "=" in text:
        parts: dict[str, str] = {}
        for seg in text.split(";"):
            if "=" in seg:
                k, v = seg.split("=", 1)
                parts[k.strip().lower()] = v.strip()
        text = parts.get("https") or parts.get("http") or next(iter(parts.values()), "")
    text = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", text.strip())
    text = text.split("/", 1)[0].strip().lower()
    if text.startswith("localhost:"):
        text = "127.0.0.1:" + text.split(":", 1)[1]
    return text or None


def _read_wininet_system_proxy() -> str | None:
    """Read current-user WinINET proxy (``ProxyEnable==1`` -> ``ProxyServer``) or ``None``."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if int(enabled or 0) != 1:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            return str(server or "").strip() or None
    except Exception:
        return None


def verify_attached_resident_chrome_binding(
    *,
    port: int,
    profile: str,
    profile_dir: Path,
    expected_proxy: str | None,
    cmdline_override: str | None = None,
    system_proxy_override: str | None = None,
    strict: bool = True,
) -> None:
    """Fail-Closed check that a listening resident Chrome matches proxy & ``profile_dir``."""
    from gflow_cli.errors import ConfigurationError

    cmdline = (
        cmdline_override
        if cmdline_override is not None
        else _find_resident_chrome_cmdline_on_port(port)
    )
    if not cmdline:
        if strict:
            raise ConfigurationError(
                detail=(
                    f"Unable to inspect resident Chrome command line on 127.0.0.1:{port} "
                    f"for profile '{profile}'; refusing unverified attach (fail-closed)."
                )
            )
        log.warning(
            "resident_cdp.binding_unverified",
            port=port,
            profile=profile,
            reason="cmdline_unavailable",
        )
        return

    m_proxy = re.search(r'--proxy-server=(?:"([^"]+)"|([^\s"]+))', cmdline)
    actual_proxy = ((m_proxy.group(1) or m_proxy.group(2)) if m_proxy else "").strip() or None
    exp_clean = (expected_proxy or "").strip() or None
    exp_norm = _normalize_proxy_endpoint(exp_clean)
    act_norm = _normalize_proxy_endpoint(actual_proxy)
    effective_source = "--proxy-server"
    if act_norm is None and "--no-proxy-server" not in cmdline:
        # Legacy resident Chrome launched without an explicit flag follows the WinINET
        # system proxy (e.g. Clash writes 127.0.0.1:7897). Accept it only when that
        # system proxy resolves to exactly the expected egress endpoint.
        sys_proxy = (
            system_proxy_override
            if system_proxy_override is not None
            else _read_wininet_system_proxy()
        )
        act_norm = _normalize_proxy_endpoint(sys_proxy)
        effective_source = "wininet_system_proxy"
    if exp_norm != act_norm:
        raise ConfigurationError(
            detail=(
                f"Resident Chrome on 127.0.0.1:{port} for profile '{profile}' egresses via "
                f"{act_norm!r} ({effective_source}), expected {exp_norm!r}; "
                "refusing cross-egress attach."
            )
        )
    m_udir = re.search(r'--user-data-dir=(?:"([^"]+)"|([^\s"]+))', cmdline)
    if m_udir:
        actual_udir = (m_udir.group(1) or m_udir.group(2) or "").strip()
        if actual_udir:
            actual_base = Path(actual_udir.rstrip("\\/")).name.lower()
            expected_base = profile_dir.name.lower()
            if actual_base and expected_base and actual_base != expected_base:
                raise ConfigurationError(
                    detail=(
                        f"Resident Chrome on 127.0.0.1:{port} is bound to user-data-dir "
                        f"'{actual_base}', expected '{expected_base}'."
                    )
                )


async def ensure_and_connect_resident_cdp(
    playwright: Any,
    *,
    profile: str,
    profile_dir: Path,
    start_url: str,
    proxy: str | None = None,
    chrome_executable: str | None = None,
    window_position: str = "",
    wait_ready_seconds: float = 25.0,
    verify_binding: bool | None = None,
) -> tuple[Any, Any, int]:
    """Ensure resident Chrome is listening on its deterministic CDP port and connect Playwright."""
    port = resolve_resident_cdp_port(profile)
    endpoint = f"http://127.0.0.1:{port}"
    effective_proxy = resolve_profile_egress_proxy(profile, explicit_proxy=proxy)

    version_info = await asyncio.to_thread(probe_cdp_version, port)
    if version_info is not None:
        should_verify = (
            is_resident_cdp_verify_binding_enabled()
            if verify_binding is None
            else bool(verify_binding)
        )
        if should_verify:
            await asyncio.to_thread(
                verify_attached_resident_chrome_binding,
                port=port,
                profile=profile,
                profile_dir=profile_dir,
                expected_proxy=effective_proxy,
            )
    else:
        launch_detached_resident_chrome(
            profile_dir,
            port=port,
            start_url=start_url,
            proxy=effective_proxy,
            chrome_executable=chrome_executable,
            window_position=window_position,
        )
        deadline = time.monotonic() + max(5.0, float(wait_ready_seconds))
        while time.monotonic() < deadline:
            await asyncio.sleep(0.4)
            version_info = await asyncio.to_thread(probe_cdp_version, port)
            if version_info is not None:
                break
        if version_info is None:
            raise RuntimeError(
                f"Resident Chrome on {endpoint} did not become ready within {wait_ready_seconds}s."
            )

    browser = await playwright.chromium.connect_over_cdp(endpoint)
    context = browser.contexts[0] if browser.contexts else await browser.new_context()
    log.info("resident_cdp.connected", profile=profile, endpoint=endpoint, tabs=len(context.pages))
    return browser, context, port


# ---------------------------------------------------------------------------
# Strictly Read-Only Human Verification Cleared Probe (ZERO clicks/reloads)
# ---------------------------------------------------------------------------

_GOOGLE_CHALLENGE_URL_MARKERS: tuple[str, ...] = (
    "/sorry/index",
    "google.com/sorry",
    "recaptcha",
)
_GOOGLE_AUTH_URL_MARKERS: tuple[str, ...] = (
    "accounts.google.com",
    "servicelogin",
    "v3/signin",
    "consent.google.com",
)
_DOUYIN_VERIFY_URL_MARKERS: tuple[str, ...] = (
    "verifycenter",
    "captcha_verify",
    "verify.snssdk.com",
    "rmc.bytedance.com",
)
# Authenticated Douyin cookie names (presence-only check; values are NEVER logged or returned).
_DOUYIN_AUTH_COOKIE_NAMES: frozenset[str] = frozenset(
    {
        "sessionid",
        "sessionid_ss",
        "sid_tt",
        "uid_tt",
        "uid_tt_ss",
        "sid_guard",
    }
)
_HEX_OR_UUID_SEG_RE = re.compile(
    r"/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|/[0-9a-f]{12,}",
    re.IGNORECASE,
)


def _sanitize_probe_url(url: str) -> str:
    """Return origin + sanitized path (strips query strings and hex/UUID IDs)."""
    try:
        sp = urlsplit(str(url or ""))
        if not sp.scheme or not sp.netloc:
            return ""
        clean_path = _HEX_OR_UUID_SEG_RE.sub("/<id>", sp.path or "/")
        return f"{sp.scheme}://{sp.netloc}{clean_path}"
    except Exception:
        return ""


def probe_cdp_pages(port: int, *, timeout: float = 1.5) -> list[dict[str, Any]] | None:
    """Fetch ``http://127.0.0.1:<port>/json/list`` directly (read-only, bypasses proxies)."""
    url = f"http://127.0.0.1:{int(port)}/json/list"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return None
        return [t for t in parsed if isinstance(t, dict) and t.get("type") == "page"]
    except Exception:
        return None


def _cdp_ws_call_readonly(
    ws_url: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 2.5,
) -> dict[str, Any] | None:
    """Execute a strictly read-only CDP command on an existing local page WebSocket target.

    Pure stdlib RFC 6455 loopback client: zero Playwright startup, zero new tabs, zero clicks.
    """
    sp = urlsplit(ws_url)
    host = sp.hostname or "127.0.0.1"
    if host not in ("127.0.0.1", "localhost"):
        return None
    port = sp.port or 80
    path = sp.path or "/"
    if sp.query:
        path = f"{path}?{sp.query}"
    if "\r" in path or "\n" in path:
        return None

    overall_deadline = time.monotonic() + max(0.2, float(timeout))
    sock = socket.create_connection((host, port), timeout=max(0.2, float(timeout)))
    try:
        sock.settimeout(max(0.1, overall_deadline - time.monotonic()))
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(handshake.encode("ascii"))

        hdr_buf = b""
        while b"\r\n\r\n" not in hdr_buf:
            rem_h = overall_deadline - time.monotonic()
            if rem_h <= 0:
                return None
            sock.settimeout(max(0.05, rem_h))
            chunk = sock.recv(4096)
            if not chunk:
                return None
            hdr_buf += chunk
            if len(hdr_buf) > 65536:
                return None
        hdr_end = hdr_buf.index(b"\r\n\r\n") + 4
        status_line = hdr_buf[:hdr_end].split(b"\r\n", 1)[0]
        if b"101" not in status_line:
            return None
        extra = hdr_buf[hdr_end:]

        req_payload = json.dumps(
            {
                "id": 1,
                "method": method,
                "params": params or {},
            }
        ).encode("utf-8")

        # Client-to-server WebSocket text frame (FIN=1, opcode=1, MASK=1)
        mask_key = os.urandom(4)
        plen = len(req_payload)
        if plen < 126:
            frame_hdr = struct.pack("!BB", 0x81, 0x80 | plen)
        elif plen < 65536:
            frame_hdr = struct.pack("!BBH", 0x81, 0x80 | 126, plen)
        else:
            frame_hdr = struct.pack("!BBQ", 0x81, 0x80 | 127, plen)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(req_payload))
        sock.sendall(frame_hdr + mask_key + masked)

        def _recv_exact(n: int) -> bytes:
            nonlocal extra
            while len(extra) < n:
                rem = overall_deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("CDP WebSocket deadline exceeded")
                sock.settimeout(max(0.05, rem))
                chunk = sock.recv(4096)
                if not chunk:
                    raise EOFError("CDP WebSocket closed")
                extra += chunk
            out = extra[:n]
            extra = extra[n:]
            return out

        max_msg_bytes = 16 * 1024 * 1024
        frag_opcode: int | None = None
        frag_chunks: list[bytes] = []
        frag_total = 0

        while time.monotonic() < overall_deadline:
            b1, b2 = _recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            is_masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", _recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", _recv_exact(8))[0]
            if length > max_msg_bytes:
                return None
            mask = _recv_exact(4) if is_masked else b""
            data = _recv_exact(length)
            if is_masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:  # Close
                return None
            if opcode in (0x9, 0xA):  # Control frames (ping/pong) may interleave fragments
                continue
            if opcode in (0x1, 0x2):
                if fin:
                    if opcode != 0x1:
                        continue
                    payload_bytes = data
                else:
                    frag_opcode = opcode
                    frag_chunks = [data]
                    frag_total = len(data)
                    continue
            elif opcode == 0x0:  # Continuation frame
                if frag_opcode is None:
                    return None
                frag_total += len(data)
                if frag_total > max_msg_bytes:
                    return None
                frag_chunks.append(data)
                if not fin:
                    continue
                done_opcode = frag_opcode
                payload_bytes = b"".join(frag_chunks)
                frag_opcode = None
                frag_chunks = []
                frag_total = 0
                if done_opcode != 0x1:
                    continue
            else:
                continue
            msg = json.loads(payload_bytes.decode("utf-8", errors="replace"))
            if isinstance(msg, dict) and msg.get("id") == 1:
                result = msg.get("result")
                return result if isinstance(result, dict) else None
        return None
    except Exception:
        return None
    finally:
        with contextlib.suppress(Exception):
            sock.close()


def _cdp_ws_eval_readonly(ws_url: str, expression: str, *, timeout: float = 2.5) -> Any:
    """Execute a strictly read-only ``Runtime.evaluate`` on an existing local CDP page target."""
    result = _cdp_ws_call_readonly(
        ws_url,
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": False,
        },
        timeout=timeout,
    )
    if isinstance(result, dict):
        inner = result.get("result")
        if isinstance(inner, dict):
            return inner.get("value")
    return None


def _cdp_has_douyin_auth_cookies(ws_url: str, *, timeout: float = 2.5) -> bool:
    """Presence-only read-only check for Douyin auth cookies (never logs values)."""
    result = _cdp_ws_call_readonly(
        ws_url,
        "Network.getCookies",
        {"urls": ["https://www.douyin.com", "https://douyin.com"]},
        timeout=timeout,
    )
    if not isinstance(result, dict):
        return False
    cookies = result.get("cookies")
    if not isinstance(cookies, list):
        return False
    now = time.time()
    for c in cookies:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        val = str(c.get("value") or "").strip()
        exp = c.get("expires")
        if name not in _DOUYIN_AUTH_COOKIE_NAMES or not val:
            continue
        if isinstance(exp, (int, float)) and exp > 0 and float(exp) <= now:
            continue
        return True
    return False


def _profile_probe_family(profile: str) -> str:
    norm = normalize_telemetry_profile_name(profile)
    if norm.startswith("gemini") or "gemini" in norm:
        return "gemini"
    if norm.startswith("douyin") or "douyin" in norm:
        return "douyin"
    return "flow"


_READONLY_DOM_PROBE_JS: dict[str, str] = {
    "gemini": """(() => {
        const vis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
        };
        const body = document.body && document.body.innerText ? document.body.innerText : '';
        const txt = body.slice(0, 3000);
        const hasChallengeEl = Array.from(document.querySelectorAll(
            'iframe[src*="recaptcha"], iframe[src*="google.com/sorry"], #captcha-form, .g-recaptcha'
        )).some(vis);
        const challengeRe = new RegExp(
            "unusual traffic|i'm not a robot|verify it's you|"
            + '异常流量|人机身份验证|确认您不是机器人',
            'i'
        );
        const hasChallengeText = challengeRe.test(txt);
        const hasSignInCta = Array.from(document.querySelectorAll(
            'a[href*="accounts.google.com/ServiceLogin"], '
            + 'a[href*="accounts.google.com/signin"], '
            + 'a[href*="accounts.google.com/AccountChooser"]'
        )).some(vis) || Array.from(document.querySelectorAll(
            'header a, header button, nav a, nav button, '
            + '[role="banner"] a, [role="banner"] button, '
            + 'bard-sidenav a, bard-sidenav button, side-navigation-v2 a, side-navigation-v2 button'
        )).some((el) => {
            if (!vis(el)) return false;
            const t = (el.innerText || el.textContent || '').trim().toLowerCase();
            const a = (el.getAttribute('aria-label') || '').trim().toLowerCase();
            return t === 'sign in' || t === '登录' || a === 'sign in' || a === '登录';
        }) || /登录即可保存活动记录|sign in to save/i.test(txt);
        const shellSel = [
            'rich-textarea',
            'div.ql-editor[contenteditable="true"]',
            '[role="textbox"][contenteditable="true"]',
            'bard-sidenav',
            'main',
        ].join(', ');
        const hasAppShell = Array.from(document.querySelectorAll(shellSel)).some(vis);
        return {
            challenge: Boolean(hasChallengeEl || hasChallengeText),
            signin_cta: Boolean(hasSignInCta),
            app_ready: Boolean(hasAppShell && txt.trim().length > 10),
        };
    })()""",
    "flow": """(() => {
        const vis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
        };
        const body = document.body && document.body.innerText ? document.body.innerText : '';
        const txt = body.slice(0, 3000);
        const hasChallengeEl = Array.from(document.querySelectorAll(
            'iframe[src*="recaptcha"], iframe[src*="google.com/sorry"], #captcha-form, .g-recaptcha'
        )).some(vis);
        const challengeRe = new RegExp(
            "unusual traffic|i'm not a robot|verify it's you|"
            + '异常流量|人机身份验证|确认您不是机器人',
            'i'
        );
        const hasChallengeText = challengeRe.test(txt);
        const hasSignInCta = Array.from(document.querySelectorAll(
            'a[href*="accounts.google.com/ServiceLogin"], '
            + 'a[href*="accounts.google.com/signin"], '
            + 'a[href*="accounts.google.com/AccountChooser"]'
        )).some(vis) || Array.from(document.querySelectorAll(
            'header a, header button, nav a, nav button, '
            + '[role="banner"] a, [role="banner"] button, '
            + 'bard-sidenav a, bard-sidenav button, side-navigation-v2 a, side-navigation-v2 button'
        )).some((el) => {
            if (!vis(el)) return false;
            const t = (el.innerText || el.textContent || '').trim().toLowerCase();
            const a = (el.getAttribute('aria-label') || '').trim().toLowerCase();
            return t === 'sign in' || t === '登录' || a === 'sign in' || a === '登录';
        }) || /登录即可保存活动记录|sign in to save/i.test(txt);
        return {
            challenge: Boolean(hasChallengeEl || hasChallengeText),
            signin_cta: Boolean(hasSignInCta),
            app_ready: Boolean(txt.trim().length > 15),
        };
    })()""",
    "douyin": """(() => {
        const vis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
        };
        const body = document.body && document.body.innerText ? document.body.innerText : '';
        const txt = body.slice(0, 3000);
        const capSel = [
            '.captcha_verify_container',
            '[id*="captcha_verify"]',
            '.secsdk-captcha',
            '[class*="captcha-verify"]',
            'iframe[src*="verifycenter"]',
            'iframe[src*="captcha"]',
        ].join(', ');
        const hasCaptchaEl = Array.from(document.querySelectorAll(capSel)).some(vis);
        const hasCaptchaText = /请完成下列验证|拖动滑块|验证中心|安全验证|旋转图片/i.test(txt);
        const loginSel = [
            '[class*="login-mask"]',
            '[class*="login-guide"]',
            '[id*="login-full-panel"]',
            '.web-login-container',
            '[class*="login-modal"]',
        ].join(', ');
        const hasLoginEl = Array.from(document.querySelectorAll(loginSel)).some(vis);
        const hasLoginText = /扫码登录|验证码登录|手机号登录|登录后即可/i.test(txt);
        return {
            challenge: Boolean(hasCaptchaEl || hasCaptchaText),
            signin_cta: Boolean(hasLoginEl || hasLoginText),
            app_ready: Boolean(txt.trim().length > 15),
        };
    })()""",
}


def probe_human_verification_cleared(
    profile: str,
    cdp_port: int | None = None,
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Strictly read-only check of whether a resident Chrome profile has cleared human verification.

    COMPLIANCE: NEVER clicks, NEVER refreshes, NEVER opens a new tab, NEVER closes Chrome, and
    NEVER bypasses any CAPTCHA. Inspects existing open tabs via local CDP ``/json/list`` and
    read-only ``Runtime.evaluate`` only.
    """
    norm_profile = normalize_telemetry_profile_name(profile)
    port = int(cdp_port) if cdp_port is not None else resolve_resident_cdp_port(norm_profile)
    family = _profile_probe_family(norm_profile)
    checked_at = datetime.now().astimezone().isoformat(timespec="seconds")

    def _result(
        *,
        cdp_alive: bool,
        cleared: bool,
        reason: str,
        checked_tabs: int = 0,
        app_url_sample: str = "",
    ) -> dict[str, Any]:
        return {
            "profile": norm_profile,
            "family": family,
            "cdp_port": port,
            "cdp_alive": cdp_alive,
            "cleared": cleared,
            "reason": reason,
            "checked_tabs": checked_tabs,
            "app_url_sample": app_url_sample,
            "checked_at": checked_at,
        }

    pages = probe_cdp_pages(port, timeout=min(timeout, 2.0))
    if pages is None:
        return _result(cdp_alive=False, cleared=False, reason="cdp_unreachable")
    if not pages:
        return _result(cdp_alive=True, cleared=False, reason="no_open_tabs", checked_tabs=0)

    app_candidates: list[dict[str, Any]] = []
    for tab in pages:
        raw_url = str(tab.get("url") or "")
        low = raw_url.lower()
        if family in ("gemini", "flow"):
            if any(m in low for m in _GOOGLE_CHALLENGE_URL_MARKERS):
                return _result(
                    cdp_alive=True,
                    cleared=False,
                    reason="sorry_challenge_active",
                    checked_tabs=len(pages),
                    app_url_sample=_sanitize_probe_url(raw_url),
                )
            if any(m in low for m in _GOOGLE_AUTH_URL_MARKERS):
                return _result(
                    cdp_alive=True,
                    cleared=False,
                    reason="auth_redirect_active",
                    checked_tabs=len(pages),
                    app_url_sample=_sanitize_probe_url(raw_url),
                )
            if family == "gemini" and "gemini.google.com" in low:
                if any(seg in low for seg in ("/app", "/gem", "/usage")):
                    app_candidates.append(tab)
            elif family == "flow":
                if (
                    ("flow.google.com" in low or "labs.google/fx" in low)
                    and "/about" not in low
                ):
                    app_candidates.append(tab)
        else:
            if any(m in low for m in _DOUYIN_VERIFY_URL_MARKERS):
                return _result(
                    cdp_alive=True,
                    cleared=False,
                    reason="douyin_verify_url_active",
                    checked_tabs=len(pages),
                    app_url_sample=_sanitize_probe_url(raw_url),
                )
            if "douyin.com" in low:
                app_candidates.append(tab)

    if not app_candidates:
        return _result(
            cdp_alive=True,
            cleared=False,
            reason="no_app_tab",
            checked_tabs=len(pages),
        )

    # Read-only DOM check on up to 2 candidate app tabs (preferring first)
    probe_js = _READONLY_DOM_PROBE_JS[family]
    any_app_ready = False
    sample_url = _sanitize_probe_url(str(app_candidates[0].get("url") or ""))
    for tab in app_candidates[:2]:
        ws_url = str(tab.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            continue
        dom_res = _cdp_ws_eval_readonly(ws_url, probe_js, timeout=min(timeout, 2.5))
        if not isinstance(dom_res, dict):
            continue
        if dom_res.get("challenge"):
            return _result(
                cdp_alive=True,
                cleared=False,
                reason="challenge_dom_visible",
                checked_tabs=len(pages),
                app_url_sample=_sanitize_probe_url(str(tab.get("url") or "")),
            )
        if dom_res.get("signin_cta"):
            return _result(
                cdp_alive=True,
                cleared=False,
                reason="douyin_login_modal_visible"
                if family == "douyin"
                else "signin_cta_visible",
                checked_tabs=len(pages),
                app_url_sample=_sanitize_probe_url(str(tab.get("url") or "")),
            )
        if family == "douyin":
            if not _cdp_has_douyin_auth_cookies(ws_url, timeout=min(timeout, 2.5)):
                return _result(
                    cdp_alive=True,
                    cleared=False,
                    reason="douyin_session_unauthenticated",
                    checked_tabs=len(pages),
                    app_url_sample=_sanitize_probe_url(str(tab.get("url") or "")),
                )
        if dom_res.get("app_ready"):
            any_app_ready = True
            sample_url = _sanitize_probe_url(str(tab.get("url") or ""))

    if any_app_ready:
        return _result(
            cdp_alive=True,
            cleared=True,
            reason="verified_app_ready",
            checked_tabs=len(pages),
            app_url_sample=sample_url,
        )
    return _result(
        cdp_alive=True,
        cleared=False,
        reason="app_shell_not_ready",
        checked_tabs=len(pages),
        app_url_sample=sample_url,
    )

