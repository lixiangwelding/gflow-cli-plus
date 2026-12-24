"""Unit tests for HITL visible-Chrome challenge hold, alert hook, and --clear-quarantine."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from gflow_cli.cli import main
from gflow_cli.config import reset_settings
from gflow_cli.gemini import (
    GeminiChallengeDetectedError,
    GeminiRiskLedger,
    GeminiWebClient,
    clear_profile_quarantine,
    resolve_human_verify_wait_seconds,
)


class _FakeHitlPage:
    def __init__(self, initial_url: str, initial_body: str) -> None:
        self.url = initial_url
        self.body = initial_body
        self.bring_to_front_calls = 0
        self.screenshot_calls = 0
        self.clicked = False

    async def bring_to_front(self) -> None:
        self.bring_to_front_calls += 1

    async def evaluate(self, _script: str) -> str:
        return self.body

    async def screenshot(self, **kwargs: Any) -> bytes:
        self.screenshot_calls += 1
        target = Path(kwargs["path"])
        data = b"\xff\xd8\xff\xe0JFIF\x00\x01hitl-shot"
        target.write_bytes(data)
        return data

    async def content(self) -> str:
        return f"<html><body>{self.body}</body></html>"


def test_resolve_human_verify_wait_seconds_defaults_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", raising=False)
    assert resolve_human_verify_wait_seconds(headless=False) == 900.0
    assert resolve_human_verify_wait_seconds(headless=True) == 0.0

    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "120")
    assert resolve_human_verify_wait_seconds(headless=False) == 120.0
    assert resolve_human_verify_wait_seconds(headless=True) == 120.0

    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "0")
    assert resolve_human_verify_wait_seconds(headless=False) == 0.0


@pytest.mark.asyncio
async def test_hitl_hold_snapshots_fires_alert_hook_once_and_auto_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "3.0")
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_POLL_SECONDS", "0.05")
    monkeypatch.setenv("GFLOW_ALERT_HOOK_CMD", "python fake_qq_notifier.py notify")
    reset_settings()

    # A human can clear a login hold. Timed WAF protection is tested separately.
    ledger = GeminiRiskLedger(home=tmp_path)
    ledger.record_outcome("gemini_ultra", exit_code=3, reason="AUTH_REQUIRED")
    assert ledger.get_profile_risk_snapshot("gemini_ultra")["quarantined"] is True

    hook_calls: list[list[str]] = []

    def _fake_popen(argv: list[str], **_kwargs: Any) -> Any:
        hook_calls.append(list(argv))
        return object()

    monkeypatch.setattr("gflow_cli.gemini.client.subprocess.Popen", _fake_popen)

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    page = _FakeHitlPage(
        "https://www.google.com/sorry/index?continue=https://gemini.google.com/app",
        "Our systems have detected unusual traffic from your computer network.",
    )
    client._page = page
    client._observed_statuses.append(429)

    telemetry_json = tmp_path / "live_telemetry" / "gemini_ultra.json"
    telemetry_jpg = tmp_path / "live_telemetry" / "gemini_ultra.jpg"

    async def _simulate_human_click() -> None:
        # Wait until HITL hold has emitted awaiting_human_verify
        for _ in range(40):
            if telemetry_json.is_file():
                snap = json.loads(telemetry_json.read_text(encoding="utf-8"))
                if snap.get("state") == "awaiting_human_verify":
                    break
            await asyncio.sleep(0.02)
        assert telemetry_jpg.is_file()
        # Simulate user finishing verification in desktop Chrome -> returns to gemini.google.com/app
        page.url = "https://gemini.google.com/app"
        page.body = "Ask Gemini anything"

    human_task = asyncio.create_task(_simulate_human_click())
    await client._check_page_risk_or_raise(page, tag="hitl_test")
    await human_task

    assert page.clicked is False
    # Default silent-tab mode avoids stealing foreground focus (e.g. during gaming)
    assert page.bring_to_front_calls == 0
    assert len(hook_calls) == 1
    assert "--profile" in hook_calls[0]
    assert "gemini_ultra" in hook_calls[0]
    assert "--reason" in hook_calls[0]
    assert "google_sorry_challenge" in hook_calls[0]
    assert "--screenshot" in hook_calls[0]

    # Calling alert hook a second time in the same Chrome session is throttled to 0 extra calls!
    assert (
        client._invoke_alert_hook_once(
            reason="google_sorry_challenge",
            url=page.url,
            detail="dup",
            screenshot_path=telemetry_jpg,
        )
        is False
    )
    assert len(hook_calls) == 1

    # Quarantine must be automatically cleared and telemetry switched back to running!
    assert ledger.get_profile_risk_snapshot("gemini_ultra")["quarantined"] is False
    final_snap = json.loads(telemetry_json.read_text(encoding="utf-8"))
    assert final_snap["state"] == "running"


@pytest.mark.asyncio
async def test_verified_page_cannot_resume_through_timed_waf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from gflow_cli.gemini.models import GeminiRiskBlockedError

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    client.ledger.record_outcome(client.profile, exit_code=10, reason="challenge")
    before = client.ledger.state_path.read_bytes()
    monkeypatch.setattr(client, "_await_human_verification", AsyncMock(return_value=True))
    with pytest.raises(GeminiRiskBlockedError) as stopped:
        await client._check_page_risk_or_raise(
            _FakeHitlPage("https://www.google.com/sorry/", "Unusual traffic"), tag="test"
        )
    for reason in (stopped.value.risk_reason, stopped.value.code.value):
        client.ledger.record_outcome(
            client.profile, exit_code=stopped.value.exit_code, reason=reason
        )
    assert client.ledger.state_path.read_bytes() == before


@pytest.mark.asyncio
async def test_hitl_hold_timeout_raises_normal_challenge_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "0.12")
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_POLL_SECONDS", "0.05")
    monkeypatch.delenv("GFLOW_ALERT_HOOK_CMD", raising=False)
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    page = _FakeHitlPage(
        "https://www.google.com/sorry/index",
        "Our systems have detected unusual traffic.",
    )
    client._page = page

    with pytest.raises(GeminiChallengeDetectedError) as exc_info:
        await client._check_page_risk_or_raise(page, tag="hitl_timeout")
    assert exc_info.value.exit_code == 10


def test_clear_profile_quarantine_and_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    ledger = GeminiRiskLedger(home=tmp_path)
    ledger.record_outcome("gemini_ultra", exit_code=10, reason="sorry_index")
    ledger.record_outcome("gemini_ultra", exit_code=10, reason="sorry_index")
    ledger.record_outcome("gemini_ultra", exit_code=3, reason="auth_expired")
    before = ledger.get_profile_risk_snapshot("gemini_ultra")
    assert before["quarantined"] is True
    assert before["global_halted"] is True

    ledger.record_outcome("ultra2_gemini", exit_code=10, reason="other_egress")
    ledger.record_outcome("ultra2_gemini", exit_code=10, reason="other_egress")

    # Test top-level helper directly
    cleared = clear_profile_quarantine("gemini_ultra", home=tmp_path)
    assert cleared["manual_quarantine_cleared"] is True
    assert cleared["quarantined_manual"] is False
    assert cleared["quarantined"] is True
    assert cleared["global_halted"] is True
    assert ledger.get_profile_risk_snapshot("ultra2_gemini")["global_halted"] is True

    # Re-quarantine and verify CLI `gflow gemini quota --clear-quarantine --json`
    ledger.record_outcome("gemini_ultra", exit_code=10, reason="sorry_index")
    # An older ledger can also carry an active global halt independent of this profile.
    shared = json.loads(ledger.state_path.read_text(encoding="utf-8"))
    shared.update(global_halted=True, global_halt_reason="operator", global_halt_until=0.0)
    ledger.state_path.write_text(json.dumps(shared), encoding="utf-8")
    res = CliRunner().invoke(
        main,
        ["gemini", "quota", "--profile", "gemini_ultra", "--clear-quarantine", "--json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["status"] == "ok"
    assert payload["quarantine_cleared"] is False
    assert payload["risk"]["quarantined_manual"] is False
    assert payload["risk"]["quarantined"] is True
    assert payload["risk"]["global_halted"] is True
    after_cli = json.loads(ledger.state_path.read_text(encoding="utf-8"))
    assert after_cli["profiles"]["ultra2_gemini"] == shared["profiles"]["ultra2_gemini"]
    assert len(shared["egress_halted"]) == 2
    for key in (
        "global_halted",
        "global_halt_reason",
        "global_not_before",
        "recent_waf_events",
        "egress_halted",
        "egress_waf_events",
    ):
        assert after_cli[key] == shared[key]


class _FakeAuthContext:
    def __init__(self, *, authenticated: bool = True) -> None:
        self._authenticated = authenticated

    async def cookies(self, urls: list[str] | None = None) -> list[dict[str, object]]:
        if not self._authenticated:
            return []
        return [{"name": "__Secure-1PSID", "value": "dummy-session-token", "expires": -1}]


class _FakeReadyPage(_FakeHitlPage):
    def __init__(self, url: str, body_text: str, *, goto_target_url: str | None = None) -> None:
        super().__init__(url, body_text)
        self.goto_target_url = goto_target_url
        self.goto_calls: list[str] = []

    async def goto(self, url: str, **_kwargs: object) -> None:
        self.goto_calls.append(url)
        if self.goto_target_url is not None:
            self.url = self.goto_target_url
            self.body = "Ask Gemini anything"


@pytest.mark.asyncio
@pytest.mark.parametrize("editor_mounted", [True, False])
async def test_interactive_gemini_requires_mounted_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, editor_mounted: bool
) -> None:
    from gflow_cli.gemini.models import GeminiUiDriftError

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=True)
    client._context = _FakeAuthContext()
    page = _FakeReadyPage("https://gemini.google.com/app", "Ask Gemini anything")
    wait_modes: list[str] = []

    async def goto(_url: str, *, wait_until: str, timeout: int) -> None:
        wait_modes.append(wait_until)

    async def evaluate(script: str) -> object:
        if "readyState" in script:
            return {"readyState": "interactive", "textLen": 19, "editorMounted": editor_mounted}
        return page.body

    async def authenticated(_context: object, _page: object) -> tuple[bool, None]:
        return True, None

    monkeypatch.setattr(page, "goto", goto)
    monkeypatch.setattr(page, "evaluate", evaluate)
    monkeypatch.setattr("gflow_cli.gemini.client.detect_gemini_authenticated", authenticated)
    monkeypatch.setattr("gflow_cli.gemini.client.jitter_delay", lambda _delay: 0.001)

    if editor_mounted:
        await client._navigate_and_ready(page, chat_url=None, new_chat=True, timeout_seconds=0.05)
    else:
        with pytest.raises(GeminiUiDriftError):
            await client._navigate_and_ready(
                page, chat_url=None, new_chat=True, timeout_seconds=0.05
            )
    assert wait_modes == ["commit"]


@pytest.mark.asyncio
async def test_navigate_and_ready_resets_deadline_after_hitl_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing HITL verification after ready_window must reset deadline instead of AUTH_REQUIRED."""
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "5")
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_POLL_SECONDS", "0.05")
    monkeypatch.delenv("GFLOW_ALERT_HOOK_CMD", raising=False)
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    client._context = _FakeAuthContext(authenticated=True)
    page = _FakeReadyPage(
        "https://www.google.com/sorry/index",
        "Our systems have detected unusual traffic.",
    )
    client._page = page

    async def _fake_dismiss(_p: object) -> None:
        return None

    async def _fake_detect_auth(_ctx: object, p: object) -> tuple[bool, str | None]:
        return ("gemini.google.com/app" in str(getattr(p, "url", "")), None)

    async def _fake_hydrated(_p: object) -> bool:
        return True

    async def _human_solves_after_window() -> None:
        # Exceeds timeout_seconds=0.15 so original deadline is already expired!
        await asyncio.sleep(0.22)
        page.url = "https://gemini.google.com/app?google_abuse=GOOGLE_ABUSE_EXEMPTION%3D1"
        page.body = "Ask Gemini anything"

    monkeypatch.setattr(client, "_dismiss_promo_overlays", _fake_dismiss)
    monkeypatch.setattr(client, "_is_page_hydrated", _fake_hydrated)
    monkeypatch.setattr("gflow_cli.gemini.client.detect_gemini_authenticated", _fake_detect_auth)
    monkeypatch.setattr("gflow_cli.gemini.client.jitter_delay", lambda _v: 0.01)

    solver = asyncio.create_task(_human_solves_after_window())
    try:
        await client._navigate_and_ready(page, chat_url=None, new_chat=True, timeout_seconds=0.15)
    finally:
        await solver
    assert "gemini.google.com/app" in page.url


@pytest.mark.asyncio
async def test_navigate_and_ready_valid_cookies_timeout_raises_ui_drift_not_auth_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hydration timeout on gemini.google.com/app with valid cookies raises UiDrift, not Auth."""
    from gflow_cli.gemini.models import GeminiUiDriftError

    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "0")
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    client._context = _FakeAuthContext(authenticated=True)
    page = _FakeReadyPage("https://gemini.google.com/app", "Loading Gemini...")
    client._page = page

    async def _fake_dismiss(_p: object) -> None:
        return None

    async def _fake_detect_auth(_ctx: object, _p: object) -> tuple[bool, str | None]:
        return (False, None)

    monkeypatch.setattr(client, "_dismiss_promo_overlays", _fake_dismiss)
    monkeypatch.setattr("gflow_cli.gemini.client.detect_gemini_authenticated", _fake_detect_auth)
    monkeypatch.setattr("gflow_cli.gemini.client.jitter_delay", lambda _v: 0.01)

    with pytest.raises(GeminiUiDriftError) as exc_info:
        await client._navigate_and_ready(page, chat_url=None, new_chat=True, timeout_seconds=0.05)
    assert exc_info.value.exit_code == 23
    assert exc_info.value.hard_halt is False


@pytest.mark.asyncio
async def test_sibling_tab_hitl_reloads_after_recent_peer_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After Tab 0 passes HITL, a sibling tab on /sorry/index reloads GEMINI_APP_URL once."""
    import time as _time

    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "5")
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_POLL_SECONDS", "0.05")
    monkeypatch.delenv("GFLOW_ALERT_HOOK_CMD", raising=False)
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    client._last_hitl_verified_at = _time.monotonic()
    sibling = _FakeReadyPage(
        "https://www.google.com/sorry/index",
        "Our systems have detected unusual traffic.",
        goto_target_url="https://gemini.google.com/app",
    )
    client._page = sibling

    recovered = await client._check_page_risk_or_raise(sibling, tag="sibling_check")
    assert recovered is True
    assert sibling.goto_calls == ["https://gemini.google.com/app"]


@pytest.mark.asyncio
async def test_ip_mismatch_preserves_sorry_tab_after_recent_peer_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as _time

    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "0.08")
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_POLL_SECONDS", "0.05")
    monkeypatch.delenv("GFLOW_ALERT_HOOK_CMD", raising=False)
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    client._last_hitl_verified_at = _time.monotonic()
    page = _FakeReadyPage(
        "https://www.google.com/sorry/index?continue=private-reply",
        "Unusual traffic\nIP 地址：192.0.2.3 ≠ 198.51.100.9",
        goto_target_url="https://gemini.google.com/app",
    )
    client._page = page

    with pytest.raises(GeminiChallengeDetectedError) as caught:
        await client._check_page_risk_or_raise(page, tag="sibling_check")
    assert caught.value.risk_reason == "google_sorry_egress_ip_mismatch"
    assert page.goto_calls == []
    assert page.screenshot_calls == 0
    assert caught.value.screenshot_path is None and caught.value.dom_path is None


@pytest.mark.asyncio
async def test_concurrent_sibling_tabs_fast_fail_after_first_hitl_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Tab 0 times out waiting for HITL, concurrent sibling tabs fast-fail (no N×wait_s)."""
    import time as _time

    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_WAIT_SECONDS", "0.25")
    monkeypatch.setenv("GFLOW_HUMAN_VERIFY_POLL_SECONDS", "0.05")
    monkeypatch.delenv("GFLOW_ALERT_HOOK_CMD", raising=False)
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    pages = [
        _FakeHitlPage(
            "https://www.google.com/sorry/index",
            "Our systems have detected unusual traffic.",
        )
        for _ in range(4)
    ]
    client._page = pages[0]

    async def _run_tab(idx: int) -> int:
        try:
            await client._check_page_risk_or_raise(pages[idx], tag=f"tab_{idx}")
        except GeminiChallengeDetectedError as exc:
            return exc.exit_code
        return 0

    started = _time.monotonic()
    exit_codes = await asyncio.gather(*(_run_tab(i) for i in range(4)))
    elapsed = _time.monotonic() - started

    assert exit_codes == [10, 10, 10, 10]
    assert client._hitl_batch_timed_out is True
    # Must be ~1×0.25s, never 4×0.25s (>=1.0s)
    assert elapsed < 0.65, f"HITL timeout stacked across 4 tabs: elapsed={elapsed:.2f}s"


