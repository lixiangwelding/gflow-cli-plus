"""Unit tests for GFLOW_KEEP_BROWSER_OPEN=1 resident always-open Chrome CDP attach mode."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from gflow_cli.api.client import FlowApiClient
from gflow_cli.config import reset_settings
from gflow_cli.gemini.client import GeminiWebClient
from gflow_cli.resident_cdp import (
    DEFAULT_RESIDENT_MAX_TABS,
    RESIDENT_CDP_PORTS,
    ensure_and_connect_resident_cdp,
    is_keep_browser_open_enabled,
    resolve_resident_cdp_port,
)


class _FakeCdpPage:
    def __init__(self, url: str = "https://gemini.google.com/app") -> None:
        self.url = url
        self.closed = False

    def on(self, _event: str, _cb: Any) -> None:
        return None

    async def screenshot(self, **kwargs: Any) -> bytes:
        target = Path(kwargs["path"])
        data = b"\xff\xd8\xff\xe0JFIF\x00\x01cdp"
        target.write_bytes(data)
        return data

    async def close(self) -> None:
        self.closed = True


class _FakeCdpContext:
    def __init__(self, pages: list[_FakeCdpPage] | None = None) -> None:
        self.pages = pages if pages is not None else [_FakeCdpPage()]
        self.close_called = False

    async def new_page(self) -> _FakeCdpPage:
        p = _FakeCdpPage()
        self.pages.append(p)
        return p

    async def close(self) -> None:
        self.close_called = True


class _FakeCdpBrowser:
    def __init__(self, ctx: _FakeCdpContext) -> None:
        self.contexts = [ctx]
        self.close_called = False

    async def close(self) -> None:
        self.close_called = True


def test_resident_cdp_port_mapping_and_env_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GFLOW_KEEP_BROWSER_OPEN", raising=False)
    monkeypatch.delenv("GFLOW_CDP_PORT", raising=False)
    assert is_keep_browser_open_enabled() is False

    monkeypatch.setenv("GFLOW_KEEP_BROWSER_OPEN", "1")
    assert is_keep_browser_open_enabled() is True

    assert RESIDENT_CDP_PORTS["gemini_ultra"] == 9241
    assert resolve_resident_cdp_port("gemini_ultra") == 9241
    assert resolve_resident_cdp_port("gemini_profile_gemini_ultra") == 9241
    assert resolve_resident_cdp_port("default") == 9242
    assert resolve_resident_cdp_port("profile_default") == 9242
    assert resolve_resident_cdp_port("acc2") == 9243
    assert resolve_resident_cdp_port("acc3") == 9244
    assert resolve_resident_cdp_port("douyin_radar") == 9233

    monkeypatch.setenv("GFLOW_CDP_PORT", "9399")
    assert resolve_resident_cdp_port("gemini_ultra") == 9399


@pytest.mark.asyncio
async def test_ensure_and_connect_launches_once_then_attaches_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GFLOW_CDP_PORT", raising=False)
    profile_dir = tmp_path / "gemini_profile_gemini_ultra"
    ctx = _FakeCdpContext()
    browser = _FakeCdpBrowser(ctx)
    pw = MagicMock()
    pw.chromium.connect_over_cdp = AsyncMock(return_value=browser)

    # Case 1: Not listening yet -> spawns detached Chrome, then connects over CDP
    probe_responses = iter([None, {"Browser": "Chrome/140.0"}])
    monkeypatch.setattr(
        "gflow_cli.resident_cdp.probe_cdp_version",
        lambda _p: next(probe_responses),
    )
    launched: list[dict[str, Any]] = []

    def _fake_launch(pdir: Path, **kwargs: Any) -> int:
        launched.append({"profile_dir": pdir, **kwargs})
        return 42424

    monkeypatch.setattr("gflow_cli.resident_cdp.launch_detached_resident_chrome", _fake_launch)

    b1, c1, port1 = await ensure_and_connect_resident_cdp(
        pw,
        profile="gemini_ultra",
        profile_dir=profile_dir,
        start_url="https://gemini.google.com/app",
        proxy="http://127.0.0.1:7897",
    )
    assert port1 == 9241
    assert b1 is browser
    assert c1 is ctx
    assert len(launched) == 1
    assert launched[0]["port"] == 9241
    pw.chromium.connect_over_cdp.assert_awaited_once_with("http://127.0.0.1:9241")

    # Case 2: Already listening -> attaches directly without launching a second Chrome!
    monkeypatch.setattr(
        "gflow_cli.resident_cdp.probe_cdp_version",
        lambda _p: {"Browser": "Chrome/140.0"},
    )
    b2, c2, port2 = await ensure_and_connect_resident_cdp(
        pw,
        profile="gemini_ultra",
        profile_dir=profile_dir,
        start_url="https://gemini.google.com/app",
    )
    assert port2 == 9241
    assert b2 is browser
    assert c2 is ctx
    assert len(launched) == 1


@pytest.mark.asyncio
async def test_gemini_client_keep_open_detaches_cdp_without_closing_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_KEEP_BROWSER_OPEN", "1")
    reset_settings()

    pdir = tmp_path / "gemini_profile_gemini_ultra"
    pdir.mkdir(parents=True)

    ctx = _FakeCdpContext()
    browser = _FakeCdpBrowser(ctx)
    fake_pw = MagicMock()
    fake_pw.chromium.launch_persistent_context = AsyncMock(
        side_effect=AssertionError("Must not call launch_persistent_context in resident CDP mode!")
    )

    class _FakePwCm:
        def __init__(self) -> None:
            self.exited = False

        async def __aenter__(self) -> Any:
            return fake_pw

        async def __aexit__(self, *_args: Any) -> None:
            self.exited = True

    pw_cm = _FakePwCm()
    monkeypatch.setattr("gflow_cli.gemini.client.get_async_playwright", lambda: (lambda: pw_cm))
    monkeypatch.setattr(
        "gflow_cli.gemini.client.ensure_and_connect_resident_cdp",
        AsyncMock(return_value=(browser, ctx, 9241)),
    )

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, headless=False)
    await client.start()
    assert client._resident_cdp_attached is True
    assert client._context is ctx

    # Tab hygiene: 27 bloated tabs (stale prior waves + duplicates + blank) trimmed to <= 12
    stale_old = [
        _FakeCdpPage("about:blank"),
        _FakeCdpPage("https://gemini.google.com/app/dup_task"),
        *[_FakeCdpPage(f"https://gemini.google.com/app/old_{i}") for i in range(18)],
    ]
    newest_wave = [
        _FakeCdpPage("https://gemini.google.com/app/dup_task"),
        *[_FakeCdpPage(f"https://gemini.google.com/app/new_{i}") for i in range(5)],
    ]
    ctx.pages.extend(stale_old)
    ctx.pages.extend(newest_wave)
    assert len(ctx.pages) == 27

    await client._close_extra_tabs(newest_wave)
    alive_pages = [p for p in ctx.pages if not p.closed]
    assert len(alive_pages) <= DEFAULT_RESIDENT_MAX_TABS
    # Primary workspace tab + ALL newest_wave tabs survived; stale/blank/duplicate tabs pruned!
    assert ctx.pages[0] in alive_pages
    assert stale_old[0].closed is True  # about:blank pruned
    assert stale_old[1].closed is True  # older duplicate pruned
    assert all(not p.closed for p in newest_wave)

    # Closing GeminiWebClient disconnects Playwright driver WITHOUT closing Chrome context/browser!
    await client.close()
    assert pw_cm.exited is True
    assert ctx.close_called is False
    assert browser.close_called is False


@pytest.mark.asyncio
async def test_flow_client_keep_open_attaches_cdp_and_never_closes_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_KEEP_BROWSER_OPEN", "1")
    reset_settings()

    pdir = tmp_path / "profile_default"
    pdir.mkdir(parents=True)
    ctx = _FakeCdpContext([_FakeCdpPage("https://flow.google.com/")])
    browser = _FakeCdpBrowser(ctx)

    client = FlowApiClient(profile_dir=pdir, headless=False)
    pw_mock = MagicMock()
    pw_mock.stop = AsyncMock()
    client._pw = pw_mock
    monkeypatch.setattr(
        "gflow_cli.resident_cdp.ensure_and_connect_resident_cdp",
        AsyncMock(return_value=(browser, ctx, 9242)),
    )

    got_ctx = await client._launch_persistent_context({"headless": False})
    assert got_ctx is ctx
    assert client._resident_cdp_attached is True

    client._context = ctx
    client._page = ctx.pages[0]
    client._telemetry_active = True
    await client._close_browser_resources()

    assert ctx.close_called is False
    assert browser.close_called is False
    pw_mock.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_flow_credits_resident_cdp_fast_path_and_live_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`services.credits._fetch_once` reads via resident CDP and writes live credits cache."""
    import json

    from gflow_cli import profile_store
    from gflow_cli.api.dto import CreditsInfo
    from gflow_cli.services import credits as credits_svc

    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    pdir = tmp_path / "profile_default"
    pdir.mkdir(parents=True)
    meta = profile_store.ProfileMeta(
        name="default",
        profile_dir=pdir,
        cookies_present=True,
        last_used_at=None,
        is_default=True,
    )

    # Seed another profile first to verify per_profile merge + total_credits sum
    credits_svc.write_flow_credits_live_cache("acc2", 1209, cdp_port=9243, home=tmp_path)

    monkeypatch.setattr(credits_svc, "_read_wire", AsyncMock(return_value=None))
    monkeypatch.setattr(
        credits_svc,
        "_read_via_resident_cdp",
        AsyncMock(return_value=(CreditsInfo(credits=14033), 9242)),
    )

    res = await credits_svc._fetch_once(meta)
    assert res["status"] == "ok"
    assert res["credits"] == 14033

    cache_file = tmp_path / credits_svc.FLOW_CREDITS_LIVE_FILENAME
    assert cache_file.is_file()
    raw = cache_file.read_text(encoding="utf-8")
    assert "@" not in raw  # zero PII / zero email addresses
    data = json.loads(raw)
    assert data["schema_version"] == 1
    assert data["profile"] == "default"
    assert data["source"] == "flow_web_live"
    assert data["credits"] == 14033
    assert data["per_profile"] == {"acc2": 1209, "default": 14033}
    assert data["total_credits"] == 15242
    assert data["raw_label"] == "14,033 AI Credits"
    assert data["cdp_port"] == 9242


def test_probe_human_verification_cleared_readonly_all_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only CDP probe handles Gemini, Flow, and Douyin cleanly with URL sanitization."""
    from gflow_cli import resident_cdp as rcdp

    # 1. Gemini cleared (UUID/hex stripped from sample URL)
    monkeypatch.setattr(
        rcdp,
        "probe_cdp_pages",
        lambda _port, **_kw: [
            {
                "type": "page",
                "url": "https://gemini.google.com/app/abcdef1234567890?google_abuse=SECRET",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9241/devtools/page/1",
            }
        ],
    )
    monkeypatch.setattr(
        rcdp,
        "_cdp_ws_eval_readonly",
        lambda _ws, _js, **_kw: {"challenge": False, "signin_cta": False, "app_ready": True},
    )
    res_g = rcdp.probe_human_verification_cleared("gemini_ultra", 9241)
    assert res_g["cleared"] is True
    assert res_g["reason"] == "verified_app_ready"
    assert res_g["app_url_sample"] == "https://gemini.google.com/app/<id>"
    assert "SECRET" not in res_g["app_url_sample"]

    # 2. Gemini blocked by /sorry/index tab
    monkeypatch.setattr(
        rcdp,
        "probe_cdp_pages",
        lambda _port, **_kw: [
            {"type": "page", "url": "https://www.google.com/sorry/index?continue=x"},
            {"type": "page", "url": "https://gemini.google.com/app"},
        ],
    )
    res_sorry = rcdp.probe_human_verification_cleared("gemini_ultra", 9241)
    assert res_sorry["cleared"] is False
    assert res_sorry["reason"] == "sorry_challenge_active"

    # 3. Flow cleared on labs.google/fx/tools/flow & blocked on visible challenge DOM
    monkeypatch.setattr(
        rcdp,
        "probe_cdp_pages",
        lambda _port, **_kw: [
            {
                "type": "page",
                "url": "https://labs.google/fx/tools/flow/project/11111111-2222-3333-4444-555555555555",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9242/devtools/page/2",
            }
        ],
    )
    res_f = rcdp.probe_human_verification_cleared("default", 9242)
    assert res_f["cleared"] is True
    assert "11111111" not in res_f["app_url_sample"]

    monkeypatch.setattr(
        rcdp,
        "_cdp_ws_eval_readonly",
        lambda _ws, _js, **_kw: {"challenge": True, "signin_cta": False, "app_ready": True},
    )
    res_f_blk = rcdp.probe_human_verification_cleared("default", 9242)
    assert res_f_blk["cleared"] is False
    assert res_f_blk["reason"] == "challenge_dom_visible"

    # 4. Douyin: requires BOTH no captcha/login modal AND logged-in session cookies
    monkeypatch.setattr(
        rcdp,
        "probe_cdp_pages",
        lambda _port, **_kw: [
            {
                "type": "page",
                "url": "https://www.douyin.com/jingxuan",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9233/devtools/page/3",
            }
        ],
    )
    monkeypatch.setattr(
        rcdp,
        "_cdp_ws_eval_readonly",
        lambda _ws, _js, **_kw: {"challenge": False, "signin_cta": False, "app_ready": True},
    )
    monkeypatch.setattr(rcdp, "_cdp_has_douyin_auth_cookies", lambda _ws, **_kw: False)
    res_d_unauth = rcdp.probe_human_verification_cleared("douyin_radar", 9233)
    assert res_d_unauth["cleared"] is False
    assert res_d_unauth["reason"] == "douyin_session_unauthenticated"

    monkeypatch.setattr(
        rcdp,
        "_cdp_ws_eval_readonly",
        lambda _ws, _js, **_kw: {"challenge": False, "signin_cta": True, "app_ready": True},
    )
    res_d_modal = rcdp.probe_human_verification_cleared("douyin_radar", 9233)
    assert res_d_modal["cleared"] is False
    assert res_d_modal["reason"] == "douyin_login_modal_visible"

    monkeypatch.setattr(
        rcdp,
        "_cdp_ws_eval_readonly",
        lambda _ws, _js, **_kw: {"challenge": False, "signin_cta": False, "app_ready": True},
    )
    monkeypatch.setattr(rcdp, "_cdp_has_douyin_auth_cookies", lambda _ws, **_kw: True)
    res_d = rcdp.probe_human_verification_cleared("douyin_radar", 9233)
    assert res_d["cleared"] is True
    assert res_d["family"] == "douyin"

    monkeypatch.setattr(
        rcdp,
        "probe_cdp_pages",
        lambda _port, **_kw: [{"type": "page", "url": "https://verify.snssdk.com/verifycenter"}],
    )
    res_d_blk = rcdp.probe_human_verification_cleared("douyin_radar", 9233)
    assert res_d_blk["cleared"] is False
    assert res_d_blk["reason"] == "douyin_verify_url_active"


def test_ultra2_resident_cdp_ports_and_families() -> None:
    """Ultra #2 profiles map deterministically to :9245 (Flow) and :9246 (Gemini)."""
    from gflow_cli import resident_cdp as rcdp

    assert rcdp.resolve_resident_cdp_port("ultra2_flow") == 9245
    assert rcdp.resolve_resident_cdp_port("ultra2_gemini") == 9246
    assert rcdp._profile_probe_family("ultra2_flow") == "flow"
    assert rcdp._profile_probe_family("ultra2_gemini") == "gemini"


def test_should_use_resident_cdp_auto_attaches_when_port_listening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When auto-probe is enabled, a listening resident CDP port auto-attaches; headless never."""
    from gflow_cli import resident_cdp as rcdp

    monkeypatch.setattr(rcdp, "probe_cdp_version", lambda _port, **_kw: {"Browser": "Chrome"})
    assert rcdp.should_use_resident_cdp("ultra2_gemini", env={}) is True
    assert rcdp.should_use_resident_cdp("ultra2_gemini", headless=True, env={}) is False
    assert (
        rcdp.should_use_resident_cdp(
            "ultra2_gemini", env={"GFLOW_RESIDENT_CDP_AUTO_PROBE": "0"}
        )
        is False
    )
    assert (
        rcdp.should_use_resident_cdp(
            "ultra2_gemini",
            env={"GFLOW_RESIDENT_CDP_AUTO_PROBE": "0", "GFLOW_KEEP_BROWSER_OPEN": "1"},
        )
        is True
    )
    assert (
        rcdp.should_use_resident_cdp(
            "ultra2_gemini",
            headless=True,
            env={"GFLOW_KEEP_BROWSER_OPEN": "1"},
        )
        is False
    )


def test_resolve_profile_egress_proxy_and_group_bindings(tmp_path: Path) -> None:
    """Profiles bind deterministically to Egress A (:7897), B (:7898), C (:7899), or direct."""
    import json

    from gflow_cli import resident_cdp as rcdp

    # Defaults: Ultra #1 :7897 (egress_a); Ultra #2 :7898 (egress_b); acc2/3 :7899 (egress_c)
    assert rcdp.resolve_profile_egress_proxy("default", env={}) == "http://127.0.0.1:7897"
    assert rcdp.resolve_profile_egress_proxy("gemini_ultra", env={}) == "http://127.0.0.1:7897"
    assert rcdp.resolve_profile_egress_proxy("ultra2_flow", env={}) == "http://127.0.0.1:7898"
    assert rcdp.resolve_profile_egress_proxy("ultra2_gemini", env={}) == "http://127.0.0.1:7898"
    assert rcdp.resolve_profile_egress_proxy("acc2", env={}) == "http://127.0.0.1:7899"
    assert rcdp.resolve_profile_egress_proxy("acc3", env={}) == "http://127.0.0.1:7899"
    assert rcdp.resolve_profile_egress_proxy("douyin_radar", env={}) is None

    assert rcdp.resolve_profile_egress_group("default", env={}) == "egress_a"
    assert rcdp.resolve_profile_egress_group("gemini_ultra", env={}) == "egress_a"
    assert rcdp.resolve_profile_egress_group("ultra2_flow", env={}) == "egress_b"
    assert rcdp.resolve_profile_egress_group("ultra2_gemini", env={}) == "egress_b"
    assert rcdp.resolve_profile_egress_group("acc2", env={}) == "egress_c"
    assert rcdp.resolve_profile_egress_group("acc3", env={}) == "egress_c"
    assert rcdp.resolve_profile_egress_group("douyin_radar", env={}) == "direct"

    # Per-profile env override wins over default
    assert (
        rcdp.resolve_profile_egress_proxy(
            "acc3", env={"GFLOW_PROXY_ACC3": "http://127.0.0.1:7901"}
        )
        == "http://127.0.0.1:7901"
    )
    assert rcdp.resolve_profile_egress_proxy("acc3", env={"GFLOW_PROXY_ACC3": "direct"}) is None

    # Local egress_bindings.json override
    cfg_path = tmp_path / "egress_bindings.json"
    cfg_path.write_text(
        json.dumps(
            {
                "profiles": {
                    "acc3": {"egress_group": "egress_c", "proxy": "http://127.0.0.1:7900"},
                }
            }
        ),
        encoding="utf-8",
    )
    assert (
        rcdp.resolve_profile_egress_proxy("acc3", env={}, bindings_path=cfg_path)
        == "http://127.0.0.1:7900"
    )
    assert rcdp.resolve_profile_egress_group("acc3", env={}, bindings_path=cfg_path) == "egress_c"


@pytest.mark.asyncio
async def test_silent_background_tabs_and_zero_focus_steal_default(tmp_path: Path) -> None:
    """Default GFLOW_SILENT_TABS=1 skips bring_to_front and opens tabs with background=True."""
    import json

    from gflow_cli import resident_cdp as rcdp

    non_gaming_cfg = tmp_path / "cpu_governor_normal.json"
    non_gaming_cfg.write_text(json.dumps({"mode": "balanced"}), encoding="utf-8")
    gaming_cfg = tmp_path / "cpu_governor_gaming.json"
    gaming_cfg.write_text(json.dumps({"mode": "gaming"}), encoding="utf-8")

    # 1. Silent mode ON by default; gaming mode forces silent even if GFLOW_SILENT_TABS=0
    assert rcdp.is_silent_tabs_enabled(env={}, config_path=non_gaming_cfg) is True
    assert (
        rcdp.is_silent_tabs_enabled(env={"GFLOW_SILENT_TABS": "0"}, config_path=non_gaming_cfg)
        is False
    )
    assert (
        rcdp.is_silent_tabs_enabled(env={"GFLOW_SILENT_TABS": "0"}, config_path=gaming_cfg)
        is True
    )

    # 2. bring_to_front_if_allowed never steals focus under default or gaming mode
    class _FocusPage:
        def __init__(self) -> None:
            self.calls = 0

        async def bring_to_front(self) -> None:
            self.calls += 1

    fp = _FocusPage()
    assert await rcdp.bring_to_front_if_allowed(fp, env={}, config_path=non_gaming_cfg) is False
    assert fp.calls == 0
    assert (
        await rcdp.bring_to_front_if_allowed(
            fp, force=True, env={"GFLOW_SILENT_TABS": "0"}, config_path=gaming_cfg
        )
        is False
    )
    assert fp.calls == 0
    assert (
        await rcdp.bring_to_front_if_allowed(
            fp, env={"GFLOW_SILENT_TABS": "0"}, config_path=non_gaming_cfg
        )
        is True
    )
    assert fp.calls == 1

    # 3. create_silent_background_page sends CDP Target.createTarget(background=True)
    cdp_calls: list[tuple[str, dict[str, Any]]] = []
    bg_page = _FakeCdpPage("about:blank")
    ctx = _FakeCdpContext([_FakeCdpPage("https://gemini.google.com/app")])

    class _FakeCdpSession:
        def __init__(self) -> None:
            self.detached = False

        async def send(self, method: str, params: dict[str, Any]) -> dict[str, str]:
            cdp_calls.append((method, params))
            ctx.pages.append(bg_page)
            return {"targetId": "bg-1"}

        async def detach(self) -> None:
            self.detached = True

    session = _FakeCdpSession()

    class _FakeBrowserWithCdp:
        async def new_browser_cdp_session(self) -> _FakeCdpSession:
            return session

    got = await rcdp.create_silent_background_page(
        ctx,
        browser=_FakeBrowserWithCdp(),
        url="https://gemini.google.com/usage",
        env={},
        config_path=non_gaming_cfg,
    )
    assert got is bg_page
    assert cdp_calls == [
        ("Target.createTarget", {"url": "https://gemini.google.com/usage", "background": True})
    ]
    assert session.detached is True


@pytest.mark.asyncio
async def test_keep_window_minimized_if_silent_reminimizes_restored_window(
    tmp_path: Path,
) -> None:
    """If Chromium restores a minimized window during silent/gaming ops, CDP re-minimizes it."""
    import json

    from gflow_cli import resident_cdp as rcdp

    gaming_cfg = tmp_path / "cpu_governor_gaming.json"
    gaming_cfg.write_text(json.dumps({"mode": "gaming"}), encoding="utf-8")

    sent: list[tuple[str, dict[str, Any]]] = []

    class _FakeWinCdpSession:
        async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            sent.append((method, params or {}))
            if method == "Target.getTargets":
                return {"targetInfos": [{"type": "page", "targetId": "t1"}]}
            if method == "Browser.getWindowForTarget":
                return {"windowId": 42, "bounds": {"windowState": "normal"}}
            return {}

        async def detach(self) -> None:
            return None

    class _FakeWinBrowser:
        async def new_browser_cdp_session(self) -> _FakeWinCdpSession:
            return _FakeWinCdpSession()

    re_min = await rcdp.keep_window_minimized_if_silent(
        _FakeWinBrowser(),
        was_minimized=True,
        env={},
        config_path=gaming_cfg,
    )
    assert re_min is True
    assert (
        "Browser.setWindowBounds",
        {"windowId": 42, "bounds": {"windowState": "minimized"}},
    ) in sent


def test_is_silent_tabs_enabled_reads_cpu_governor_config_and_env_override(
    tmp_path: Path,
) -> None:
    """`is_silent_tabs_enabled` reads `silent_tabs` from cpu_governor_config.json."""
    import json

    from gflow_cli import resident_cdp as rcdp

    missing_cfg = tmp_path / "does_not_exist.json"
    assert rcdp.is_silent_tabs_enabled(env={}, config_path=missing_cfg) is True

    cfg_off = tmp_path / "cpu_governor_silent_off.json"
    cfg_off.write_text(
        json.dumps({"mode": "balanced", "silent_tabs": False}),
        encoding="utf-8",
    )
    assert rcdp.is_silent_tabs_enabled(env={}, config_path=cfg_off) is False
    # Explicit env override still wins over non-gaming config
    assert (
        rcdp.is_silent_tabs_enabled(env={"GFLOW_SILENT_TABS": "1"}, config_path=cfg_off)
        is True
    )

    cfg_on = tmp_path / "cpu_governor_silent_on.json"
    cfg_on.write_text(
        json.dumps({"mode": "balanced", "silent_tabs": True}),
        encoding="utf-8",
    )
    assert rcdp.is_silent_tabs_enabled(env={}, config_path=cfg_on) is True
    assert (
        rcdp.is_silent_tabs_enabled(env={"GFLOW_SILENT_TABS": "0"}, config_path=cfg_on)
        is False
    )

    # Gaming mode always forces silent_tabs=True even if config says false
    cfg_gaming_off = tmp_path / "cpu_governor_gaming_off.json"
    cfg_gaming_off.write_text(
        json.dumps({"mode": "gaming", "silent_tabs": False}),
        encoding="utf-8",
    )
    assert rcdp.is_silent_tabs_enabled(env={}, config_path=cfg_gaming_off) is True
    assert (
        rcdp.is_silent_tabs_enabled(env={"GFLOW_SILENT_TABS": "0"}, config_path=cfg_gaming_off)
        is True
    )


@pytest.mark.asyncio
async def test_p1_t4_egress_proxy_url_binding_mp4_size_gate_and_json_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json

    import gflow_cli.resident_cdp as rcdp
    from gflow_cli.api.transports.agent_only_composer import _select_uploaded_tile
    from gflow_cli.api.transports.batchexecute import GenerationRecord
    from gflow_cli.api.transports.migrated_composer import MigratedComposer
    from gflow_cli.errors import (
        ConfigurationError,
        FlowConsentRequiredError,
        ProfileLockedError,
        ReferenceNotFoundError,
        WireFormatError,
        exit_code_for,
    )
    from gflow_cli.gemini.client import _CHALLENGE_TEXT_RE, _RATE_LIMIT_TEXT_RE
    from gflow_cli.storage import _write_local

    # 1. ProfileLockedError -> 39, FlowConsentRequiredError -> 38
    assert exit_code_for(ProfileLockedError("locked")) == 39
    assert exit_code_for(FlowConsentRequiredError("consent")) == 38

    # 2. egress_bindings.json `proxy_url` + global `GFLOW_PROXY_URL` + binding verification
    bfile = tmp_path / "egress_bindings.json"
    bfile.write_text(
        _json.dumps({"profiles": {"custom_prof": {"proxy_url": "http://127.0.0.1:7898"}}}),
        encoding="utf-8",
    )
    assert (
        rcdp.resolve_profile_egress_proxy("custom_prof", env={}, bindings_path=bfile)
        == "http://127.0.0.1:7898"
    )
    assert (
        rcdp.resolve_profile_egress_proxy(
            "unmapped_prof",
            env={"GFLOW_PROXY_URL": "http://127.0.0.1:7897"},
            bindings_path=bfile,
        )
        == "http://127.0.0.1:7897"
    )
    pdir = tmp_path / "gemini_profile_gemini_ultra"
    with pytest.raises(ConfigurationError, match="refusing cross-egress attach"):
        rcdp.verify_attached_resident_chrome_binding(
            port=9241,
            profile="gemini_ultra",
            profile_dir=pdir,
            expected_proxy="http://127.0.0.1:7897",
            cmdline_override=f'chrome.exe --remote-debugging-port=9241 --user-data-dir="{pdir}" --proxy-server=http://127.0.0.1:7898',
        )
    # Legacy resident Chrome without --proxy-server follows WinINET system proxy (#844 Plan A):
    # accepted when WinINET matches expected egress (:7897), rejected on mismatch or no-proxy.
    rcdp.verify_attached_resident_chrome_binding(
        port=9242,
        profile="default",
        profile_dir=tmp_path / "profile_default",
        expected_proxy="http://127.0.0.1:7897",
        cmdline_override=(
            'chrome.exe --remote-debugging-port=9242 --user-data-dir="D:\\legacy\\profile_default"'
        ),
        system_proxy_override="http=127.0.0.1:7897;https=127.0.0.1:7897",
    )
    with pytest.raises(ConfigurationError, match="wininet_system_proxy"):
        rcdp.verify_attached_resident_chrome_binding(
            port=9244,
            profile="acc3",
            profile_dir=tmp_path / "profile_acc3",
            expected_proxy="http://127.0.0.1:7898",
            cmdline_override=(
                'chrome.exe --remote-debugging-port=9244 --user-data-dir="D:\\legacy\\profile_acc3"'
            ),
            system_proxy_override="127.0.0.1:7897",
        )
    with pytest.raises(ConfigurationError, match="refusing cross-egress attach"):
        rcdp.verify_attached_resident_chrome_binding(
            port=9242,
            profile="default",
            profile_dir=tmp_path / "profile_default",
            expected_proxy="http://127.0.0.1:7897",
            cmdline_override=(
                "chrome.exe --remote-debugging-port=9242 --no-proxy-server "
                '--user-data-dir="D:\\legacy\\profile_default"'
            ),
            system_proxy_override="127.0.0.1:7897",
        )
    with pytest.raises(ConfigurationError, match="user-data-dir"):
        rcdp.verify_attached_resident_chrome_binding(
            port=9242,
            profile="default",
            profile_dir=tmp_path / "profile_default",
            expected_proxy="http://127.0.0.1:7897",
            cmdline_override=(
                "chrome.exe --remote-debugging-port=9242 --proxy-server=http://127.0.0.1:7897 "
                '--user-data-dir="D:\\legacy\\profile_acc2"'
            ),
        )
    # Fail-closed when process cmdline cannot be inspected:
    with pytest.raises(ConfigurationError, match="fail-closed"):
        rcdp.verify_attached_resident_chrome_binding(
            port=9242,
            profile="default",
            profile_dir=tmp_path / "profile_default",
            expected_proxy="http://127.0.0.1:7897",
            cmdline_override="",
        )

    # 3. _mc_media.fetch_mp4 raises WireFormatError on truncated MP4 size mismatch
    class _FakeResp:
        status = 200

        async def body(self) -> bytes:
            return b"\x00\x00\x00\x18ftypmp42truncated"

    monkeypatch.setattr(
        "gflow_cli.api.transports._mc_media.get_signed_media",
        AsyncMock(return_value=_FakeResp()),
    )
    rec = GenerationRecord(
        media_id="m-trunc",
        workflow_id="wf-1",
        project_id="p-1",
        status="MEDIA_GENERATION_STATUS_SUCCESSFUL",
        video_url="https://storage.googleapis.com/ai-sandbox-videofx/video/clip.mp4",
        size_bytes=999999,
    )
    with pytest.raises(WireFormatError, match="truncated MP4 download"):
        await MigratedComposer.fetch_mp4(MagicMock(), rec)

    # 4. _select_uploaded_tile raises ReferenceNotFoundError without clicking historical `.first`
    first_clicked = False

    class _FakeLoc:
        @property
        def last(self) -> _FakeLoc:
            return self

        @property
        def first(self) -> _FakeLoc:
            return self

        async def count(self) -> int:
            return 0

        async def is_visible(self) -> bool:
            return False

        async def click(self, **_kw: Any) -> None:
            nonlocal first_clicked
            first_clicked = True

    class _FakePickerPage:
        def locator(self, _sel: str) -> _FakeLoc:
            return _FakeLoc()

        @property
        def keyboard(self) -> Any:
            kb = MagicMock()
            kb.press = AsyncMock()
            return kb

    monkeypatch.setattr("gflow_cli.api.transports.agent_only_composer.asyncio.sleep", AsyncMock())
    with pytest.raises(ReferenceNotFoundError) as rnf:
        await _select_uploaded_tile(_FakePickerPage(), "deadbeef", "hero-deadbeef.png")
    assert rnf.value.charged == "no"
    assert first_clicked is False

    # 5. Atomic _write_local leaves zero .tmp files; "unusual activity" routes to rate-limit.
    dst = tmp_path / "atomic_out.mp4"
    _write_local(dst, b"\x00\x00\x00\x18ftypmp42payload")
    assert dst.read_bytes() == b"\x00\x00\x00\x18ftypmp42payload"
    assert list(tmp_path.glob("*.tmp")) == []
    assert _CHALLENGE_TEXT_RE.search("Unusual activity detected") is None
    assert _RATE_LIMIT_TEXT_RE.search("Unusual activity detected") is not None


def test_launch_detached_resident_chrome_injects_memory_guardrails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resident Chrome launch enforces V8 heap, renderer, and cache caps (#860/#882)."""
    import gflow_cli.resident_cdp as rcdp

    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"MZ")
    captured: list[tuple[list[str], dict[str, Any]]] = []

    class _FakeProc:
        pid = 51515

    def _fake_popen(args: list[str], **kwargs: Any) -> _FakeProc:
        captured.append((list(args), dict(kwargs)))
        return _FakeProc()

    monkeypatch.setattr(rcdp.subprocess, "Popen", _fake_popen)
    pdir = tmp_path / "gemini_profile_gemini_ultra"
    pid = rcdp.launch_detached_resident_chrome(
        pdir,
        port=9241,
        start_url="https://gemini.google.com/app",
        proxy="http://127.0.0.1:7897",
        chrome_executable=str(fake_chrome),
    )
    assert pid == 51515
    assert len(captured) == 1
    launched_args, _ = captured[0]
    for expected_flag in (
        "--renderer-process-limit=4",
        "--js-flags=--max-old-space-size=1536",
        "--disk-cache-size=268435456",
        "--media-cache-size=134217728",
        "--proxy-server=http://127.0.0.1:7897",
    ):
        assert expected_flag in launched_args


@pytest.mark.asyncio
async def test_keep_window_minimized_skips_visible_window_and_captcha_targets_in_gaming_mode(
    tmp_path: Path,
) -> None:
    """Never minimize Chrome during gaming mode if window was visible or holds CAPTCHA/verify."""
    import json

    from gflow_cli import resident_cdp as rcdp

    gaming_cfg = tmp_path / "cpu_governor_gaming.json"
    gaming_cfg.write_text(json.dumps({"mode": "gaming"}), encoding="utf-8")

    sent: list[tuple[str, dict[str, Any]]] = []
    targets_payload: list[dict[str, Any]] = [
        {
            "type": "page",
            "targetId": "p1",
            "url": "https://gemini.google.com/app",
            "title": "Gemini",
        },
    ]

    class _FakeGuardCdpSession:
        async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            sent.append((method, params or {}))
            if method == "Target.getTargets":
                return {"targetInfos": targets_payload}
            if method == "Browser.getWindowForTarget":
                return {"windowId": 42, "bounds": {"windowState": "normal"}}
            return {}

        async def detach(self) -> None:
            return None

    class _FakeGuardBrowser:
        async def new_browser_cdp_session(self) -> _FakeGuardCdpSession:
            return _FakeGuardCdpSession()

    # 1. Window was NOT minimized on attach (e.g. user brought Chrome forward) -> do NOT minimize!
    res_visible = await rcdp.keep_window_minimized_if_silent(
        _FakeGuardBrowser(),
        was_minimized=False,
        env={},
        config_path=gaming_cfg,
    )
    assert res_visible is False
    assert sent == []

    # 2. Even if was_minimized=True, a /sorry/ or verifycenter iframe blocks minimization.
    targets_payload.append(
        {
            "type": "iframe",
            "targetId": "f1",
            "url": "https://rmc.bytedance.com/verifycenter/captcha/v2",
            "title": "安全验证",
        }
    )
    res_captcha = await rcdp.keep_window_minimized_if_silent(
        _FakeGuardBrowser(),
        was_minimized=True,
        env={},
        config_path=gaming_cfg,
    )
    assert res_captcha is False
    assert all(method != "Browser.setWindowBounds" for method, _ in sent)


def test_cdp_ws_call_readonly_reassembles_fragmented_frames_and_rejects_crlf() -> None:
    """P1-9: WebSocket client handles FIN=0 + continuation frames and rejects CRLF paths."""
    import json
    import socket
    import struct
    import threading

    from gflow_cli import resident_cdp as rcdp

    assert (
        rcdp._cdp_ws_call_readonly(
            "ws://127.0.0.1:9241/devtools/page/1\r\nX-Injected: yes",
            "Network.getCookies",
        )
        is None
    )

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def _frame(first_byte: int, payload: bytes) -> bytes:
        n = len(payload)
        if n < 126:
            return struct.pack("!BB", first_byte, n) + payload
        return struct.pack("!BBH", first_byte, 126, n) + payload

    def _serve() -> None:
        conn, _ = srv.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n"
            )
            conn.recv(4096)
            body = json.dumps({"id": 1, "result": {"cookies": [{"name": "ok"}]}}).encode("utf-8")
            mid = len(body) // 2
            # Frag 1 (FIN=0, op=1), interleaved ping (FIN=1, op=9), Frag 2 (FIN=1, op=0)
            conn.sendall(
                _frame(0x01, body[:mid]) + _frame(0x89, b"hi") + _frame(0x80, body[mid:])
            )

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        res = rcdp._cdp_ws_call_readonly(
            f"ws://127.0.0.1:{port}/devtools/page/abc",
            "Network.getCookies",
            timeout=2.0,
        )
        assert res == {"cookies": [{"name": "ok"}]}
    finally:
        t.join(timeout=2.0)
        srv.close()









