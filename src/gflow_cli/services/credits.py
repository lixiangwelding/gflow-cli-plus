"""Read-only Flow credit inspection shared by CLI and MCP adapters."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog

from gflow_cli import profile_store
from gflow_cli.api import flow_wire
from gflow_cli.api.client import FlowApiClient
from gflow_cli.api.dto import CreditsInfo
from gflow_cli.auth.renew import renew_profile
from gflow_cli.config import get_settings
from gflow_cli.errors import (
    AuthExpiredError,
    GFlowError,
    NetworkError,
    ProfileEngineDowngradeError,
    ProfileLockedError,
    RateLimitError,
    SecurityError,
)
from gflow_cli.resident_cdp import (
    create_silent_background_page,
    is_resident_cdp_auto_probe_enabled,
    is_resident_cdp_verify_binding_enabled,
    probe_cdp_version,
    resolve_profile_egress_proxy,
    resolve_resident_cdp_port,
    verify_attached_resident_chrome_binding,
)

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

log = structlog.get_logger(__name__)

FLOW_CREDITS_LIVE_FILENAME = "flow_credits_live.json"
_CREDITS_CACHE_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _credits_cache_lock(lock_path: Path) -> Iterator[None]:
    """Cross-process + in-process lock guarding ``flow_credits_live.json``."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _CREDITS_CACHE_THREAD_LOCK:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if sys.platform == "win32":
                os.lseek(fd, 0, os.SEEK_SET)
                deadline = time.monotonic() + 5.0
                while True:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.03)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def write_flow_credits_live_cache(
    profile: str,
    credits_val: int,
    *,
    cdp_port: int | None = None,
    home: Path | None = None,
) -> Path | None:
    """Atomically persist real Flow credit balance to ``<home>/flow_credits_live.json``.

    Strictly local telemetry: never writes emails, cookies, tokens, or project UUIDs.
    """
    tmp_path: Path | None = None
    try:
        base_home = Path(home).expanduser() if home is not None else get_settings().home
        base_home.mkdir(parents=True, exist_ok=True)
        cache_path = base_home / FLOW_CREDITS_LIVE_FILENAME
        lock_path = base_home / f".{FLOW_CREDITS_LIVE_FILENAME}.lock"

        with _credits_cache_lock(lock_path):
            per_profile: dict[str, int] = {}
            if cache_path.is_file():
                with contextlib.suppress(OSError, ValueError, TypeError):
                    prev = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(prev, dict) and isinstance(prev.get("per_profile"), dict):
                        for k, v in prev["per_profile"].items():
                            if isinstance(k, str) and isinstance(v, (int, float)):
                                per_profile[k] = int(v)

            clean_credits = max(0, int(credits_val))
            per_profile[str(profile)] = clean_credits
            probed_at = datetime.now().astimezone().isoformat(timespec="seconds")
            primary_credits = per_profile.get("default", clean_credits)
            payload: dict[str, Any] = {
                "schema_version": 1,
                "profile": "default" if "default" in per_profile else str(profile),
                "last_probed_profile": str(profile),
                "probed_at": probed_at,
                "source": "flow_web_live",
                "credits": primary_credits,
                "per_profile": per_profile,
                "total_credits": sum(per_profile.values()),
                "raw_label": f"{primary_credits:,} AI Credits",
                "cdp_port": cdp_port,
            }
            unique = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
            tmp_path = cache_path.with_name(f".{cache_path.name}.{unique}.tmp")
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            for attempt in range(6):
                try:
                    os.replace(tmp_path, cache_path)
                    tmp_path = None
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.015 * (attempt + 1))
        return cache_path
    except Exception as exc:  # noqa: BLE001 — telemetry write must never break CLI
        log.debug("credits.live_cache_write_skipped", profile=profile, error=str(exc))
        return None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


async def _read_via_resident_cdp(meta: profile_store.ProfileMeta) -> tuple[CreditsInfo, int] | None:
    """Read Flow's live ``nzlxg`` balance via an already-running resident Chrome CDP port.

    Opens one temporary tab, intercepts the wire reply, and closes ONLY that temporary tab
    (never touches other tabs, never closes Chrome, and never collides with ProfileLease).
    """
    if not is_resident_cdp_auto_probe_enabled():
        return None
    cdp_port = resolve_resident_cdp_port(meta.name)
    if await asyncio.to_thread(probe_cdp_version, cdp_port, timeout=1.0) is None:
        return None
    if is_resident_cdp_verify_binding_enabled():
        expected_proxy = resolve_profile_egress_proxy(meta.name)
        await asyncio.to_thread(
            verify_attached_resident_chrome_binding,
            port=cdp_port,
            profile=meta.name,
            profile_dir=meta.profile_dir,
            expected_proxy=expected_proxy,
        )
    from playwright.async_api import async_playwright

    from gflow_cli.api.transports.migrated_composer import read_credits

    temp_page = None
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
        if not browser.contexts:
            return None
        ctx = browser.contexts[0]
        try:
            temp_page = await create_silent_background_page(ctx, browser=browser)
            info = await read_credits(temp_page, timeout_s=20.0)
            return info, cdp_port
        finally:
            if temp_page is not None:
                with contextlib.suppress(Exception):
                    await temp_page.close()


def _profile_meta(name: str) -> profile_store.ProfileMeta:
    for meta in profile_store.list_profiles():
        if meta.name == name:
            return meta
    return profile_store.ProfileMeta(
        name=name,
        profile_dir=get_settings().profile_subdir(name),
        cookies_present=False,
        last_used_at=None,
        is_default=(profile_store.get_default_profile() == name),
    )


def _success(meta: profile_store.ProfileMeta, info: CreditsInfo) -> dict[str, Any]:
    return {
        "status": "ok",
        "profile": meta.name,
        "is_default": meta.is_default,
        "email": meta.google_account,
        "authenticated": True,
        **asdict(info),
    }


async def _read_wire(meta: profile_store.ProfileMeta) -> CreditsInfo | None:
    """The balance read with no browser (#1229), or None when the page path must answer."""
    try:
        return await flow_wire.read_credits(meta.profile_dir)
    except (SecurityError, RateLimitError, NetworkError):
        # Refused (a profile outside GFLOW_CLI_HOME), or back-pressure from Flow: the page
        # would send the same RPCs to a throttled account, so neither goes to the browser.
        raise
    except flow_wire.WireReadUnavailable as exc:
        log.info("credits.wire_fallback", profile=meta.name, reason=exc.reason.value)
    # A wire bug must never fail a read the page can answer.
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "credits.wire_fallback",
            profile=meta.name,
            reason=flow_wire.WireFallbackReason.UNEXPECTED.value,
            error_type=type(exc).__name__,
        )
    return None


async def _fetch_once(meta: profile_store.ProfileMeta) -> dict[str, Any]:
    # #795: the balance is flow.google.com's own `nzlxg` reply. The wire asks for it with the
    # profile's saved cookies BEFORE any FlowApiClient exists, because building one launches
    # Chrome; when resident CDP Chrome is already running on this profile's port (e.g. :9242),
    # read via a 1-tab read-only CDP attach so active video runs never trigger ProfileLockedError!
    settings = get_settings()
    if settings.wire_reads and (info := await _read_wire(meta)) is not None:
        log.info("credits.read", profile=meta.name, source="wire")
        write_flow_credits_live_cache(meta.name, info.credits)
        return _success(meta, info)
    try:
        cdp_res = await _read_via_resident_cdp(meta)
    except Exception as exc:  # noqa: BLE001 — fall through to FlowApiClient on CDP hiccup
        log.warning(
            "credits.resident_cdp_fallback",
            profile=meta.name,
            error_type=type(exc).__name__,
        )
        cdp_res = None
    if cdp_res is not None:
        info, cdp_port = cdp_res
        log.info("credits.read", profile=meta.name, source="resident_cdp", cdp_port=cdp_port)
        write_flow_credits_live_cache(meta.name, info.credits, cdp_port=cdp_port)
        return _success(meta, info)
    async with FlowApiClient(profile_dir=meta.profile_dir, headless=settings.headless) as client:
        info = await client.get_credits()
    log.info("credits.read", profile=meta.name, source="page")
    write_flow_credits_live_cache(meta.name, info.credits)
    return _success(meta, info)


async def _fetch(meta: profile_store.ProfileMeta, *, refresh: bool = False) -> dict[str, Any]:
    # `refresh` loads Flow headlessly so Google rotates the cookies on disk
    # (`auth/renew.py`), and the retried read sees the NEW session. Opt-in, because it
    # costs one more Chrome launch per signed-out profile.
    try:
        return await _fetch_once(meta)
    except AuthExpiredError as exc:
        if not refresh:
            raise
        expired = exc
    log.info("credits.refresh_renewing", profile=meta.name, error_type=type(expired).__name__)
    try:
        result = await renew_profile(meta.profile_dir, source="credits_refresh")
    except (ProfileLockedError, ProfileEngineDowngradeError):
        raise  # typed and actionable on their own: "in use", "newer browser"
    except Exception as exc:  # noqa: BLE001 — a renewal that never ran changes nothing
        # The browser could not start (the user's own Chrome holds the profile, the
        # channel is missing). The first read's diagnosis is still the accurate one.
        log.info("credits.refresh_failed", profile=meta.name, error_type=type(exc).__name__)
        raise expired from exc
    # `labs_unverified` (Flow authenticated the session, the labs step itself failed) still
    # gets the re-ask: the Flow visit may have rotated what the read needs. A labs 410 is
    # already `renewed` (#1023).
    if not result.renewed and result.result != "labs_unverified":
        # Revoked, or held at Flow's /about page: the first read's diagnosis stands.
        log.info(
            "credits.refresh_failed",
            profile=meta.name,
            outcome=result.verdict.outcome.value,
            landing=result.landing,
            labs_stale=result.labs_stale,
        )
        raise expired
    # Flow authenticated the session, so the direct read gets one more try. If the cookies
    # did not change, it is marked signed out again and the read falls back to the page.
    flow_wire.session_recovered(meta.profile_dir)
    return await _fetch_once(meta)


async def inspect_profile(profile: str | None, *, refresh: bool = False) -> dict[str, Any]:
    """Inspect one profile selected with the normal CLI precedence chain.

    With ``refresh``, an expired session is renewed headlessly and asked again.
    """

    resolved = profile_store.resolve_profile(profile)
    return await _fetch(_profile_meta(resolved), refresh=refresh)


def _failure(meta: profile_store.ProfileMeta, exc: BaseException) -> dict[str, Any]:
    remediation: str | None = None
    if isinstance(exc, GFlowError):
        error = exc.title
        error_type = type(exc).__name__
        # #795: the title alone is the generic class name ("aisandbox-pa authentication
        # failed"). Without the hint, `credits list` and the all_profiles MCP call are
        # the one surface that still cannot tell the user why, or that re-login will not
        # help — the exact gap the single-profile path was just fixed for.
        remediation = exc.remediation_hint or None
    else:
        error_type = type(exc).__name__
        error = f"Unexpected {error_type}"
    return {
        "status": "error",
        "profile": meta.name,
        "is_default": meta.is_default,
        "email": meta.google_account,
        "authenticated": False,
        **{field.name: None for field in fields(CreditsInfo)},
        "error": error,
        "error_type": error_type,
        "remediation_hint": remediation,
    }


async def inspect_all_profiles(*, refresh: bool = False) -> dict[str, Any]:
    """Inspect all saved profiles sequentially, preserving partial results.

    With ``refresh``, each expired session is renewed headlessly and asked again.
    """

    snapshots: list[dict[str, Any]] = []
    for meta in profile_store.list_profiles():
        try:
            snapshots.append(await _fetch(meta, refresh=refresh))
        except SecurityError:
            raise
        except Exception as exc:  # noqa: BLE001 — preserve partial cross-profile results
            snapshots.append(_failure(meta, exc))
    successful = [item for item in snapshots if item["authenticated"]]
    return {
        "status": "ok" if len(successful) == len(snapshots) else "partial",
        "profiles": snapshots,
        "total_credits": sum(int(item["credits"]) for item in successful),
        "count": len(snapshots),
    }
