"""Unit tests for local live browser telemetry, throttled JPEG snapshots, and headed overrides."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from gflow_cli.api.client import FlowApiClient
from gflow_cli.config import Settings, reset_settings
from gflow_cli.gemini.client import GeminiWebClient
from gflow_cli.gemini.profiles import build_gemini_launch_kwargs
from gflow_cli.live_browser_telemetry import (
    LiveBrowserTelemetry,
    normalize_telemetry_profile_name,
    resolve_effective_headless,
    resolve_effective_window_position,
    sanitize_telemetry_text,
    sanitize_telemetry_url,
    set_cli_headless_override,
)

REQUIRED_TELEMETRY_KEYS = {
    "profile",
    "engine",
    "state",
    "action",
    "last_action",
    "detail",
    "current_url",
    "headed",
    "pid",
    "started_at",
    "updated_at",
    "elapsed_seconds",
    "screenshot_file",
    "screenshot_updated_at",
    "last_exit_code",
}


class _FakePage:
    def __init__(self, url: str = "https://gemini.google.com/app/task_abc123") -> None:
        self.url = url
        self.screenshot_calls: list[dict[str, Any]] = []
        self.raise_on_screenshot: Exception | None = None

    async def screenshot(self, **kwargs: Any) -> bytes:
        self.screenshot_calls.append(kwargs)
        if self.raise_on_screenshot is not None:
            raise self.raise_on_screenshot
        target = Path(kwargs["path"])
        data = b"\xff\xd8\xff\xe0JFIF\x00\x01mock-jpeg-bytes"
        target.write_bytes(data)
        return data


@pytest.mark.asyncio
async def test_atomic_json_schema_and_throttled_jpeg_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    clock = [100.0]
    monkeypatch.setattr("gflow_cli.live_browser_telemetry.time.monotonic", lambda: clock[0])

    tel = LiveBrowserTelemetry(
        profile="gemini_ultra",
        engine="gemini",
        headed=True,
    )
    page = _FakePage("https://gemini.google.com/app/task_wave_01")

    payload1 = await tel.emit(
        state="polling_task",
        action="harvest_task",
        detail="Polling Cloud Task: 2/6 images ready (42s)",
        page=page,
    )
    assert payload1 is not None
    assert REQUIRED_TELEMETRY_KEYS.issubset(payload1.keys())

    json_file = tmp_path / "live_telemetry" / "gemini_ultra.json"
    jpg_file = tmp_path / "live_telemetry" / "gemini_ultra.jpg"
    assert json_file.is_file()
    assert jpg_file.is_file()
    # Zero leftover .tmp files after atomic os.replace
    leftovers = [p.name for p in (tmp_path / "live_telemetry").iterdir() if ".tmp" in p.name]
    assert leftovers == []

    disk_data = json.loads(json_file.read_text(encoding="utf-8"))
    assert disk_data["profile"] == "gemini_ultra"
    assert disk_data["engine"] == "gemini"
    assert disk_data["state"] == "polling_task"
    assert disk_data["action"] == "harvest_task"
    assert disk_data["detail"] == "Polling Cloud Task: 2/6 images ready (42s)"
    assert disk_data["current_url"] == "https://gemini.google.com/app/task_wave_01"
    assert disk_data["headed"] is True
    assert isinstance(disk_data["pid"], int) and disk_data["pid"] > 0
    assert disk_data["screenshot_file"] == "gemini_ultra.jpg"
    assert isinstance(disk_data["screenshot_updated_at"], str)
    assert len(page.screenshot_calls) == 1
    assert page.screenshot_calls[0]["type"] == "jpeg"
    assert page.screenshot_calls[0]["quality"] == 58
    assert page.screenshot_calls[0]["timeout"] == 2500

    # Within 6.0s window -> JSON updates, but screenshot is throttled!
    clock[0] = 103.5
    await tel.emit(
        state="polling_task",
        action="harvest_task",
        detail="Polling Cloud Task: 4/6 images ready (45s)",
        page=page,
    )
    assert len(page.screenshot_calls) == 1
    disk_data2 = json.loads(json_file.read_text(encoding="utf-8"))
    assert disk_data2["detail"] == "Polling Cloud Task: 4/6 images ready (45s)"
    assert disk_data2["elapsed_seconds"] == 3.5

    # At >= 6.0s -> next screenshot is captured!
    clock[0] = 106.2
    await tel.emit(
        state="downloading",
        action="harvest_task",
        detail="Downloading Cloud Task image 1/6",
        page=page,
    )
    assert len(page.screenshot_calls) == 2


@pytest.mark.asyncio
async def test_screenshot_error_never_crashes_and_blank_park_preserves_existing(
    tmp_path: Path,
) -> None:
    tel = LiveBrowserTelemetry(
        profile="default",
        engine="flow",
        headed=True,
        home=tmp_path,
        min_screenshot_interval_s=0.0,
    )
    page = _FakePage("https://flow.google.com/project/proj-1234")
    await tel.emit(state="running", action="video_i2v", detail="Generating", page=page)
    first_bytes = tel.screenshot_path.read_bytes()
    assert len(page.screenshot_calls) == 1

    # Parking on about:blank must NOT clobber existing JPEG or current_url
    page.url = "about:blank"
    await tel.emit(state="running", action="video_i2v", detail="Parking", page=page)
    assert len(page.screenshot_calls) == 1
    assert tel.screenshot_path.read_bytes() == first_bytes
    saved = json.loads(tel.json_path.read_text(encoding="utf-8"))
    assert saved["current_url"] == "https://flow.google.com/project/proj-1234"

    # Playwright screenshot raising an error is suppressed and never crashes emit()
    page.url = "https://flow.google.com/project/proj-1234"
    page.raise_on_screenshot = TimeoutError("screenshot timed out after 2500ms")
    res = await tel.emit(
        state="polling_task",
        action="video_i2v",
        detail="Still rendering safely",
        page=page,
        force_screenshot=True,
    )
    assert res is not None
    assert res["detail"] == "Still rendering safely"


@pytest.mark.asyncio
async def test_mark_idle_preserves_url_screenshot_and_last_action_across_runs(
    tmp_path: Path,
) -> None:
    tel = LiveBrowserTelemetry(profile="acc2", engine="flow", headed=True, home=tmp_path)
    page = _FakePage("https://flow.google.com/project/ep03-project")
    await tel.emit(
        state="polling_task",
        action="video_i2v",
        detail="Rendering Flow video (38s)",
        page=page,
        last_exit_code=0,
    )
    shot_ts = json.loads(tel.json_path.read_text(encoding="utf-8"))["screenshot_updated_at"]

    idle_payload = await tel.mark_idle(detail="Flow browser closed (idle)")
    assert idle_payload is not None
    assert idle_payload["state"] == "idle"
    assert idle_payload["last_action"] == "video_i2v"
    assert idle_payload["action"] == "video_i2v"
    assert idle_payload["current_url"] == "https://flow.google.com/project/ep03-project"
    assert idle_payload["screenshot_file"] == "acc2.jpg"
    assert idle_payload["screenshot_updated_at"] == shot_ts
    assert idle_payload["last_exit_code"] == 0

    # Cold-starting a second instance preserves screenshot_updated_at, current_url, and last_action
    tel2 = LiveBrowserTelemetry(profile="acc2", engine="flow", headed=True, home=tmp_path)
    boot_payload = tel2.write_state(state="launching", action="flow_bootstrap", detail="Booting")
    assert boot_payload is not None
    assert boot_payload["current_url"] == "https://flow.google.com/project/ep03-project"
    assert boot_payload["screenshot_updated_at"] == shot_ts


def test_zero_secret_and_zero_pii_redaction() -> None:
    synthetic_oauth = "ya29." + ("z" * 28)
    synthetic_key = "AIza" + ("K" * 26)
    synthetic_cookie = "__Secure-1PSID=" + ("c" * 24)
    dirty_text = (
        f"Account studio.owner@example.com failed with Authorization: Bearer {synthetic_oauth} "
        f"cookie {synthetic_cookie} SAPISID=secret123456 key={synthetic_key}"
    )
    cleaned = sanitize_telemetry_text(dirty_text)
    assert "studio.owner@example.com" not in cleaned
    assert synthetic_oauth not in cleaned
    assert synthetic_key not in cleaned
    assert "secret123456" not in cleaned
    assert "__Secure-1PSID=" not in cleaned

    dirty_url = (
        "https://user:hunter2@flow.google.com/project/abcd-1234"
        "?Signature=secret_sig&Expires=99999&email=studio.owner@example.com#token=xyz"
    )
    clean_url = sanitize_telemetry_url(dirty_url)
    assert clean_url == "https://flow.google.com/project/abcd-1234"
    assert "hunter2" not in clean_url
    assert "Signature" not in clean_url
    assert "studio.owner" not in clean_url


def test_force_headed_and_window_position_env_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_FORCE_HEADED", raising=False)
    monkeypatch.delenv("GFLOW_WINDOW_POSITION", raising=False)
    monkeypatch.delenv("GFLOW_CLI_BROWSER_WINDOW_POSITION", raising=False)
    monkeypatch.delenv("GFLOW_CLI_HEADLESS", raising=False)
    set_cli_headless_override(None)
    reset_settings()

    # 1. Default FlowApiClient keeps off-screen -30000,-30000 when no override is set
    profile_default = tmp_path / "profile_default"
    profile_default.mkdir()
    c_default = FlowApiClient(profile_dir=profile_default, headless=True, settings=Settings())
    kw_default = c_default._persistent_context_kwargs()  # noqa: SLF001
    assert kw_default["headless"] is True
    assert "--window-position=-30000,-30000" in kw_default["args"]
    assert c_default._live_telemetry.profile == "default"  # noqa: SLF001
    assert c_default._live_telemetry.headed is False  # noqa: SLF001

    # 2. GFLOW_FORCE_HEADED=1 forces headless=False AND removes off-screen -30000,-30000!
    monkeypatch.setenv("GFLOW_FORCE_HEADED", "1")
    reset_settings()
    c_forced = FlowApiClient(profile_dir=profile_default, headless=True, settings=Settings())
    kw_forced = c_forced._persistent_context_kwargs()  # noqa: SLF001
    assert kw_forced["headless"] is False
    assert not any(a.startswith("--window-position") for a in kw_forced["args"])
    assert c_forced._live_telemetry.headed is True  # noqa: SLF001

    # 3. GFLOW_FORCE_HEADED=1 + GFLOW_WINDOW_POSITION=120,80 places visibly at (120, 80)
    monkeypatch.setenv("GFLOW_WINDOW_POSITION", "120,80")
    kw_pos = c_forced._persistent_context_kwargs()  # noqa: SLF001
    assert kw_pos["headless"] is False
    assert "--window-position=120,80" in kw_pos["args"]
    assert c_forced._live_telemetry.headed is True  # noqa: SLF001

    # Gemini launch kwargs also honor GFLOW_FORCE_HEADED=1 + GFLOW_WINDOW_POSITION
    gem_dir = tmp_path / "gemini_profile_gemini_ultra"
    gem_dir.mkdir()
    gem_kw = build_gemini_launch_kwargs(
        gem_dir,
        headless=True,
        chrome_executable="C:/Program Files/Google/Chrome/Application/chrome.exe",
    )
    assert gem_kw["headless"] is False
    assert "--window-position=120,80" in gem_kw["args"]

    # 4. GFLOW_CLI_HEADLESS=0 (without GFLOW_FORCE_HEADED) also restores visible desktop placement
    monkeypatch.delenv("GFLOW_FORCE_HEADED", raising=False)
    monkeypatch.delenv("GFLOW_WINDOW_POSITION", raising=False)
    monkeypatch.setenv("GFLOW_CLI_HEADLESS", "0")
    reset_settings()
    assert resolve_effective_headless(True) is False
    assert resolve_effective_window_position("-30000,-30000") == ""

    # 5. CLI --headed override also restores visible desktop placement
    monkeypatch.delenv("GFLOW_CLI_HEADLESS", raising=False)
    set_cli_headless_override(False)
    try:
        assert resolve_effective_headless(True) is False
        assert resolve_effective_window_position("-30000,-30000") == ""
    finally:
        set_cli_headless_override(None)


def test_profile_name_normalization_for_all_four_studio_profiles() -> None:
    assert normalize_telemetry_profile_name("gemini_profile_gemini_ultra") == "gemini_ultra"
    assert normalize_telemetry_profile_name("profile_default") == "default"
    assert normalize_telemetry_profile_name("profile_acc2") == "acc2"
    assert normalize_telemetry_profile_name("profile_acc3") == "acc3"


@pytest.mark.asyncio
async def test_gemini_client_submit_and_close_writes_live_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(
        profile="gemini_ultra",
        headless=False,
        home=tmp_path,
        enforce_risk_guard=False,
    )
    fake_page = _FakePage("https://gemini.google.com/app/9876543210abcdef")
    client._page = fake_page  # noqa: SLF001
    monkeypatch.setattr(client, "_navigate_and_ready", AsyncMock())
    monkeypatch.setattr(client, "_activate_tasks_mode", AsyncMock())
    monkeypatch.setattr(client, "_count_response_turns", AsyncMock(return_value=1))
    monkeypatch.setattr(client, "_enter_prompt_and_submit", AsyncMock())

    res = await client.submit_task("Generate 4 episode scripts in JSON")
    assert res.ok is True
    assert res.chat_url == "https://gemini.google.com/app/9876543210abcdef"

    tel_json = tmp_path / "live_telemetry" / "gemini_ultra.json"
    tel_jpg = tmp_path / "live_telemetry" / "gemini_ultra.jpg"
    assert tel_json.is_file()
    assert tel_jpg.is_file()
    mid_state = json.loads(tel_json.read_text(encoding="utf-8"))
    assert mid_state["state"] == "running"
    assert mid_state["action"] == "submit_task"
    assert mid_state["current_url"] == "https://gemini.google.com/app/9876543210abcdef"
    assert mid_state["last_exit_code"] == 0

    await client.close()
    end_state = json.loads(tel_json.read_text(encoding="utf-8"))
    assert end_state["state"] == "idle"
    assert end_state["last_action"] == "submit_task"
    assert end_state["current_url"] == "https://gemini.google.com/app/9876543210abcdef"
    assert end_state["screenshot_file"] == "gemini_ultra.jpg"
    assert tel_jpg.is_file()


@pytest.mark.asyncio
async def test_flow_heartbeat_emits_periodic_snapshots(tmp_path: Path) -> None:
    tel = LiveBrowserTelemetry(
        profile="acc3",
        engine="flow",
        headed=True,
        home=tmp_path,
        min_screenshot_interval_s=0.0,
    )
    page = _FakePage("https://flow.google.com/project/veo-shot-03")
    async with tel.heartbeat(
        page=page,
        state="polling_task",
        action="video_poll",
        detail_fn=lambda s: f"Rendering Flow video ({int(s)}s)",
        interval_s=1.0,
    ):
        await asyncio.sleep(0.15)

    data = json.loads(tel.json_path.read_text(encoding="utf-8"))
    assert data["profile"] == "acc3"
    assert data["engine"] == "flow"
    assert data["state"] == "polling_task"
    assert data["action"] == "video_poll"
    assert tel.screenshot_path.is_file()
