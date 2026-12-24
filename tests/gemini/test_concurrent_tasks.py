"""Unit tests for multi-tab concurrent Gemini Cloud Tasks submit, harvest, CLI, and telemetry."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from gflow_cli.cli import main
from gflow_cli.config import reset_settings
from gflow_cli.gemini import (
    DEFAULT_MAX_TASK_PER_BURST,
    HARVEST_SHARED_IP_WINDOW_S,
    GeminiChallengeDetectedError,
    GeminiConfigError,
    GeminiImageMetadata,
    GeminiRateLimitError,
    GeminiRiskBlockedError,
    GeminiRiskLedger,
    GeminiTaskHarvestBatchItemOutcome,
    GeminiTaskHarvestBatchResult,
    GeminiTaskHarvestResult,
    GeminiTaskSubmitBatchItemOutcome,
    GeminiTaskSubmitBatchResult,
    GeminiWebClient,
    load_task_harvest_batch_manifest,
    load_task_submit_batch_manifest,
    max_task_per_burst,
)


class _FakeLocatorCount:
    def __init__(self, n: int = 0) -> None:
        self._n = n

    async def count(self) -> int:
        return self._n

    def nth(self, _idx: int) -> Any:
        return self


class _FakeTabPage:
    def __init__(self, tab_num: int) -> None:
        self.tab_num = tab_num
        self.url = "https://gemini.google.com/app"
        self.closed = False
        self.brought_to_front = 0
        self.listeners: list[Any] = []

    def on(self, _event: str, cb: Any) -> None:
        self.listeners.append(cb)

    async def bring_to_front(self) -> None:
        self.brought_to_front += 1

    async def screenshot(self, **kwargs: Any) -> bytes:
        target = Path(kwargs["path"])
        data = b"\xff\xd8\xff\xe0JFIF\x00\x01tab-jpeg"
        target.write_bytes(data)
        return data

    async def close(self) -> None:
        self.closed = True


class _FakeBrowserContext:
    def __init__(self, root_page: _FakeTabPage) -> None:
        self.pages: list[_FakeTabPage] = [root_page]
        self.spawned_tabs: list[_FakeTabPage] = []

    async def new_page(self) -> _FakeTabPage:
        nxt = _FakeTabPage(len(self.pages))
        self.pages.append(nxt)
        self.spawned_tabs.append(nxt)
        return nxt

    async def close(self) -> None:
        for p in self.pages:
            p.closed = True


def test_load_task_submit_and_harvest_manifests(tmp_path: Path) -> None:
    prompt_file = tmp_path / "ep24.prompt.txt"
    prompt_file.write_text("Write episode 24 script in strict JSON.", encoding="utf-8")
    att_file = tmp_path / "memory.json"
    att_file.write_text("{}", encoding="utf-8")

    submit_manifest = tmp_path / "submit.json"
    submit_manifest.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "gp24_script",
                        "title": "EP24 Script",
                        "prompt_file": str(prompt_file),
                        "files": [str(att_file)],
                    },
                    {
                        "id": "dy07_paint",
                        "prompt": "Generate 6 plush slides",
                        "refs": [str(att_file)],
                        "model": "Pro",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    sub_items = load_task_submit_batch_manifest(submit_manifest)
    assert len(sub_items) == 2
    assert sub_items[0].id == "gp24_script"
    assert sub_items[0].title == "EP24 Script"
    assert sub_items[0].prompt == "Write episode 24 script in strict JSON."
    assert sub_items[0].attachments == [str(att_file)]
    assert sub_items[1].attachments == [str(att_file)]
    assert sub_items[1].model == "Pro"

    harvest_manifest = tmp_path / "harvest.json"
    harvest_manifest.write_text(
        json.dumps(
            [
                {
                    "id": "gp24_script",
                    "task_url": "https://gemini.google.com/app/task_alpha_01",
                    "out_file": str(tmp_path / "gp24.json"),
                    "download_images": False,
                    "extract_json": True,
                },
                {
                    "id": "dy07_paint",
                    "chat_url": "https://gemini.google.com/app/task_beta_02",
                    "out_dir": str(tmp_path / "dy07"),
                    "out_names": ["p1.png", "p2.png"],
                    "expected_images": 2,
                },
            ]
        ),
        encoding="utf-8",
    )
    harv_items = load_task_harvest_batch_manifest(harvest_manifest)
    assert len(harv_items) == 2
    assert harv_items[0].url == "https://gemini.google.com/app/task_alpha_01"
    assert harv_items[0].download_images is False
    assert harv_items[1].url == "https://gemini.google.com/app/task_beta_02"
    assert harv_items[1].expected_images == 2
    assert harv_items[1].out_names == ["p1.png", "p2.png"]

    bad_manifest = tmp_path / "bad.json"
    bad_manifest.write_text("[]", encoding="utf-8")
    with pytest.raises(GeminiConfigError):
        load_task_submit_batch_manifest(bad_manifest)


@pytest.mark.asyncio
async def test_submit_tasks_concurrent_opens_4_tabs_serializes_ui_and_emits_active_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    att = tmp_path / "ref.png"
    att.write_bytes(b"\x89PNG\r\n\x1a\nmock")

    client = GeminiWebClient(
        profile="gemini_ultra",
        home=tmp_path,
        enforce_risk_guard=False,
    )
    root_page = _FakeTabPage(0)
    fake_ctx = _FakeBrowserContext(root_page)
    client._page = root_page
    client._context = fake_ctx

    active_ui_sections = 0
    max_concurrent_ui_sections = 0
    observed_telemetry_snapshots: list[dict[str, Any]] = []
    telemetry_json = tmp_path / "live_telemetry" / "gemini_ultra.json"

    async def _fake_nav(page: _FakeTabPage, **_kwargs: Any) -> None:
        page.url = "https://gemini.google.com/app"
        await asyncio.sleep(0.01)

    async def _fake_activate(page: _FakeTabPage) -> None:
        nonlocal active_ui_sections, max_concurrent_ui_sections
        active_ui_sections += 1
        max_concurrent_ui_sections = max(max_concurrent_ui_sections, active_ui_sections)
        await asyncio.sleep(0.01)

    async def _fake_upload(_page: _FakeTabPage, _paths: Any) -> list[str]:
        return []

    async def _fake_submit(page: _FakeTabPage, prompt: str) -> None:
        nonlocal active_ui_sections
        tag = prompt.split(":")[-1].strip()
        page.url = f"https://gemini.google.com/app/taskid_{tag}"
        if telemetry_json.is_file():
            observed_telemetry_snapshots.append(
                json.loads(telemetry_json.read_text(encoding="utf-8"))
            )
        active_ui_sections -= 1

    monkeypatch.setattr(client, "_navigate_and_ready", _fake_nav)
    monkeypatch.setattr(client, "_activate_tasks_mode", _fake_activate)
    monkeypatch.setattr(client, "_upload_files", _fake_upload)
    monkeypatch.setattr(client, "_count_response_turns", AsyncMock(return_value=1))
    monkeypatch.setattr(client, "_enter_prompt_and_submit", _fake_submit)
    monkeypatch.setattr(client, "_check_page_risk_or_raise", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_is_streaming_active", AsyncMock(return_value=True))

    items = [
        {
            "id": f"item_{idx}",
            "title": f"Task #{idx}",
            "prompt": f"Generate cloud task: {idx:02d}",
            "attachments": [str(att)],
        }
        for idx in range(5)
    ]

    res = await client.submit_tasks_concurrent(
        items,
        concurrency=4,
        tab_stagger_seconds=0.02,
        timeout_seconds=30,
    )

    assert res.ok is True
    assert res.partial is False
    assert res.concurrency == 4
    assert res.total == 5
    assert res.submitted_count == 5
    assert res.failed_count == 0
    assert res.deferred_count == 0
    # 1 existing root tab + 3 newly spawned tabs = 4 parallel tabs total
    assert len(fake_ctx.spawned_tabs) == 3
    assert all(t.closed for t in fake_ctx.spawned_tabs)
    # UI lock must guarantee zero overlapping file-chooser/composer dispatches
    assert max_concurrent_ui_sections == 1
    assert [it.id for it in res.items] == [f"item_{i}" for i in range(5)]
    assert [it.task_url for it in res.items] == [
        f"https://gemini.google.com/app/taskid_{i:02d}" for i in range(5)
    ]
    assert {it.tab_index for it in res.items}.issubset({0, 1, 2, 3})

    # Verify multi-tab live telemetry snapshots during run and clean clear afterwards
    assert observed_telemetry_snapshots
    mid_snap = max(observed_telemetry_snapshots, key=lambda s: s.get("active_tab_count", 0))
    assert mid_snap["concurrency"] == 4
    assert mid_snap["active_tab_count"] >= 1
    assert isinstance(mid_snap["active_tabs"], list)
    first_tab = mid_snap["active_tabs"][0]
    for key in ("tab_index", "item_id", "title", "action", "state", "url", "detail"):
        assert key in first_tab

    final_snap = json.loads(telemetry_json.read_text(encoding="utf-8"))
    assert final_snap["concurrency"] == 4
    assert final_snap["active_tab_count"] == 0
    assert final_snap["active_tabs"] == []


@pytest.mark.asyncio
async def test_submit_tasks_concurrent_halts_peer_tabs_on_waf_challenge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(
        profile="gemini_ultra",
        home=tmp_path,
        enforce_risk_guard=False,
    )
    root_page = _FakeTabPage(0)
    client._page = root_page
    client._context = _FakeBrowserContext(root_page)

    async def _nav_failing_on_second(page: _FakeTabPage, **_kwargs: Any) -> None:
        if page.tab_num == 1:
            raise GeminiChallengeDetectedError("Unusual traffic challenge detected on tab 1.")
        await asyncio.sleep(0.08)
        page.url = "https://gemini.google.com/app/task_ok_00"

    monkeypatch.setattr(client, "_navigate_and_ready", _nav_failing_on_second)
    monkeypatch.setattr(client, "_activate_tasks_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_count_response_turns", AsyncMock(return_value=1))
    monkeypatch.setattr(client, "_enter_prompt_and_submit", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_check_page_risk_or_raise", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_is_streaming_active", AsyncMock(return_value=True))

    items = [{"id": f"job_{i}", "prompt": f"Prompt {i}"} for i in range(4)]
    res = await client.submit_tasks_concurrent(
        items,
        concurrency=2,
        tab_stagger_seconds=0.01,
        timeout_seconds=15,
    )

    assert res.ok is False
    assert res.stop_exit_code == 10
    assert res.hard_halt is True
    assert res.failed_count >= 1
    assert res.deferred_count >= 2
    statuses = {it.id: it.status for it in res.items}
    assert statuses["job_2"] == "deferred"
    assert statuses["job_3"] == "deferred"


@pytest.mark.asyncio
async def test_harvest_tasks_concurrent_polls_and_downloads_across_4_parallel_tabs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(
        profile="gemini_ultra",
        home=tmp_path,
        enforce_risk_guard=False,
    )
    root_page = _FakeTabPage(0)
    fake_ctx = _FakeBrowserContext(root_page)
    client._page = root_page
    client._context = fake_ctx

    async def _fake_harvest_on_tab(
        _page: _FakeTabPage,
        *,
        tab_index: int,
        item: Any,
        **_kwargs: Any,
    ) -> GeminiTaskHarvestResult:
        await asyncio.sleep(0.03)
        if item.id == "still_cooking":
            return GeminiTaskHarvestResult(
                ok=False,
                profile="gemini_ultra",
                chat_url=item.url,
                completed=False,
                status_label="running",
                text="Generating images...",
                extracted_json=None,
                exported_files=[],
                images=[],
                downloaded_count=0,
                expected_images=item.expected_images,
                missing_image_indices=[],
                elapsed_seconds=1.2,
            )
        out_img = tmp_path / f"{item.id}_01.png"
        out_img.write_bytes(b"png")
        meta = GeminiImageMetadata(
            path=str(out_img),
            width=1408,
            height=768,
            aspect_ratio="16:9",
            bytes=3,
            sha256="a" * 64,
            mime_type="image/png",
            download_method="task_button",
            watermark_stripped=False,
        )
        return GeminiTaskHarvestResult(
            ok=True,
            profile="gemini_ultra",
            chat_url=item.url,
            completed=True,
            status_label="completed",
            text='{"ok": true}',
            extracted_json={"ok": True, "tab": tab_index},
            exported_files=[],
            images=[meta],
            downloaded_count=1,
            expected_images=1,
            missing_image_indices=[],
            elapsed_seconds=2.4,
        )

    monkeypatch.setattr(client, "_harvest_task_on_tab", _fake_harvest_on_tab)

    items = [
        {"id": "ep24_paint", "url": "https://gemini.google.com/app/t_ep24", "expected_images": 1},
        {"id": "ep25_paint", "url": "https://gemini.google.com/app/t_ep25", "expected_images": 1},
        {
            "id": "still_cooking",
            "url": "https://gemini.google.com/app/t_ep26",
            "expected_images": 6,
        },
        {"id": "dy06_paint", "url": "https://gemini.google.com/app/t_dy06", "expected_images": 1},
    ]

    res = await client.harvest_tasks_concurrent(
        items,
        concurrency=4,
        wait_timeout=0,
        poll_interval=1.0,
    )

    assert len(fake_ctx.spawned_tabs) == 3
    assert res.ok is False
    assert res.partial is True
    assert res.completed_count == 3
    assert res.running_count == 1
    assert res.failed_count == 0
    assert [o.status_label for o in res.items] == [
        "completed",
        "completed",
        "running",
        "completed",
    ]


def test_harvest_preflight_uses_short_120s_courtesy_window_for_flow_rc10(tmp_path: Path) -> None:
    flow_dir = tmp_path / "flow_ledger"
    flow_dir.mkdir(parents=True)
    # Simulate a Flow video burst throttle (rc=10) 150s ago (> 120s harvest window, < 1800s submit)
    (flow_dir / "state.json").write_text(
        json.dumps(
            {
                "global_halted": False,
                "recent_waf_events": [
                    {"ts": time.time() - 150.0, "exit_code": 10, "profile": "default"}
                ],
                "profiles": {
                    "default": {
                        "quarantined_until": time.time() + 1650.0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ledger = GeminiRiskLedger(home=tmp_path)
    assert HARVEST_SHARED_IP_WINDOW_S == 120.0

    # New task/chat submission still yields for the 30-min shared-IP caution window (>1600s):
    with pytest.raises(GeminiRiskBlockedError) as exc_info:
        ledger.check_preflight(
            "gemini_ultra",
            kind="chat",
            flow_ledger_dir=flow_dir,
            linked_flow_profile="default",
        )
    assert (exc_info.value.cooldown_seconds or 0.0) > 1600.0
    assert exc_info.value.hard_halt is False

    # Read-only harvest of already-submitted Gemini Cloud Tasks proceeds immediately after 120s!
    harvest_decision = ledger.check_preflight(
        "gemini_ultra",
        kind="harvest",
        flow_ledger_dir=flow_dir,
        linked_flow_profile="default",
    )
    assert harvest_decision.allowed is True
    assert harvest_decision.pacing_wait_seconds == 0.0


def test_cli_task_submit_batch_and_harvest_batch_json_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submit_manifest = tmp_path / "sub.json"
    submit_manifest.write_text(
        json.dumps([{"id": "s1", "prompt": "p1"}, {"id": "s2", "prompt": "p2"}]),
        encoding="utf-8",
    )
    fake_sub_res = GeminiTaskSubmitBatchResult(
        ok=True,
        partial=False,
        profile="gemini_ultra",
        concurrency=4,
        total=2,
        submitted_count=2,
        failed_count=0,
        deferred_count=0,
        items=[
            GeminiTaskSubmitBatchItemOutcome(
                id="s1",
                tab_index=0,
                ok=True,
                status="submitted",
                chat_url="https://gemini.google.com/app/u1",
                task_url="https://gemini.google.com/app/u1",
            ),
            GeminiTaskSubmitBatchItemOutcome(
                id="s2",
                tab_index=1,
                ok=True,
                status="submitted",
                chat_url="https://gemini.google.com/app/u2",
                task_url="https://gemini.google.com/app/u2",
            ),
        ],
        elapsed_seconds=4.2,
    )
    monkeypatch.setattr(
        "gflow_cli.gemini.submit_tasks_concurrent",
        AsyncMock(return_value=fake_sub_res),
    )

    sub_cli = CliRunner().invoke(
        main,
        [
            "gemini",
            "task-submit-batch",
            "--manifest",
            str(submit_manifest),
            "--concurrency",
            "4",
            "--tab-stagger",
            "3.5",
            "--json",
        ],
    )
    assert sub_cli.exit_code == 0, sub_cli.output
    sub_payload = json.loads(sub_cli.stdout)
    assert sub_payload["status"] == "ok"
    assert sub_payload["command"] == "gemini task-submit-batch"
    assert sub_payload["submitted_count"] == 2
    assert sub_payload["concurrency"] == 4

    harvest_manifest = tmp_path / "harv.json"
    harvest_manifest.write_text(
        json.dumps(
            [
                {"id": "s1", "url": "https://gemini.google.com/app/u1"},
                {"id": "s2", "url": "https://gemini.google.com/app/u2"},
            ]
        ),
        encoding="utf-8",
    )
    fake_harv_res = GeminiTaskHarvestBatchResult(
        ok=False,
        partial=True,
        profile="gemini_ultra",
        concurrency=4,
        total=2,
        completed_count=1,
        running_count=1,
        incomplete_count=0,
        failed_count=0,
        items=[
            GeminiTaskHarvestBatchItemOutcome(
                id="s1",
                tab_index=0,
                ok=True,
                completed=True,
                status_label="completed",
                chat_url="https://gemini.google.com/app/u1",
                task_url="https://gemini.google.com/app/u1",
                downloaded_count=6,
            ),
            GeminiTaskHarvestBatchItemOutcome(
                id="s2",
                tab_index=1,
                ok=False,
                completed=False,
                status_label="running",
                chat_url="https://gemini.google.com/app/u2",
                task_url="https://gemini.google.com/app/u2",
            ),
        ],
        elapsed_seconds=8.1,
    )
    monkeypatch.setattr(
        "gflow_cli.gemini.harvest_tasks_concurrent",
        AsyncMock(return_value=fake_harv_res),
    )

    harv_cli = CliRunner().invoke(
        main,
        [
            "gemini",
            "task-harvest-batch",
            "--manifest",
            str(harvest_manifest),
            "--concurrency",
            "4",
            "--wait-timeout",
            "0",
            "--poll-interval",
            "25",
            "--json",
        ],
    )
    assert harv_cli.exit_code == 0, harv_cli.output
    harv_payload = json.loads(harv_cli.stdout)
    assert harv_payload["status"] == "running"
    assert harv_payload["command"] == "gemini task-harvest-batch"
    assert harv_payload["completed_count"] == 1
    assert harv_payload["running_count"] == 1


@pytest.mark.asyncio
async def test_16_tab_concurrency_and_30_task_burst_guard_with_dynamic_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_GEMINI_MAX_PER_BURST", raising=False)
    monkeypatch.delenv("GFLOW_GEMINI_MAX_TASK_PER_BURST", raising=False)
    reset_settings()

    assert DEFAULT_MAX_TASK_PER_BURST == 60
    assert max_task_per_burst() == 60

    att = tmp_path / "anchor.png"
    att.write_bytes(b"\x89PNG\r\n\x1a\nmock")

    client = GeminiWebClient(
        profile="gemini_ultra",
        home=tmp_path,
        enforce_risk_guard=True,
    )
    root_page = _FakeTabPage(0)
    fake_ctx = _FakeBrowserContext(root_page)
    client._page = root_page
    client._context = fake_ctx

    async def _fake_nav(page: _FakeTabPage, **_kwargs: Any) -> None:
        page.url = "https://gemini.google.com/app"

    async def _fake_submit(page: _FakeTabPage, prompt: str) -> None:
        tag = prompt.split(":")[-1].strip()
        page.url = f"https://gemini.google.com/app/wave16_{tag}"

    monkeypatch.setattr(client, "_navigate_and_ready", _fake_nav)
    monkeypatch.setattr(client, "_activate_tasks_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_upload_files", AsyncMock(return_value=[]))
    monkeypatch.setattr(client, "_count_response_turns", AsyncMock(return_value=1))
    monkeypatch.setattr(client, "_enter_prompt_and_submit", _fake_submit)
    monkeypatch.setattr(client, "_check_page_risk_or_raise", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_is_streaming_active", AsyncMock(return_value=True))

    # 16 image-anchored Cloud Tasks in ONE wave (> old 8/10m image cap, <= 30/10m task cap)
    items = [
        {"id": f"img_task_{i:02d}", "prompt": f"Render 6 shots: {i:02d}", "attachments": [str(att)]}
        for i in range(16)
    ]
    res = await client.submit_tasks_concurrent(
        items,
        concurrency=16,
        tab_stagger_seconds=0.0,
        timeout_seconds=20,
    )
    assert res.ok is True
    assert res.concurrency == 16
    assert res.submitted_count == 16
    assert len(fake_ctx.spawned_tabs) == 15  # 1 root + 15 spawned = 16 parallel tabs!

    snap = client.ledger.get_profile_risk_snapshot("gemini_ultra")
    assert snap["task_burst_count_10m"] == 16
    assert snap["task_burst_limit_10m"] == 60
    assert snap["burst_count_10m"] == 0  # single-image burst bucket untouched

    # Dynamic hot-reload env override: lowering cap to 12 triggers task_burst_cap cleanly
    monkeypatch.setenv("GFLOW_GEMINI_MAX_PER_BURST", "12")
    assert max_task_per_burst() == 12
    with pytest.raises(GeminiRateLimitError) as exc_info:
        client.ledger.check_preflight("gemini_ultra", kind="task_image")
    assert exc_info.value.risk_reason == "task_burst_cap"

    # Setting GFLOW_GEMINI_MAX_PER_BURST=0 disables the burst ceiling (unlimited)
    monkeypatch.setenv("GFLOW_GEMINI_MAX_PER_BURST", "0")
    assert max_task_per_burst() == 0
    decision = client.ledger.check_preflight("gemini_ultra", kind="task_image")
    assert decision.allowed is True


def test_cli_concurrency_bounds_1_to_16(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub_manifest = tmp_path / "m16.json"
    sub_manifest.write_text(json.dumps([{"id": "x", "prompt": "p"}]), encoding="utf-8")
    monkeypatch.setattr(
        "gflow_cli.gemini.submit_tasks_concurrent",
        AsyncMock(
            return_value=GeminiTaskSubmitBatchResult(
                ok=True,
                partial=False,
                profile="gemini_ultra",
                concurrency=16,
                total=1,
                submitted_count=1,
            )
        ),
    )
    ok16 = CliRunner().invoke(
        main,
        [
            "gemini",
            "task-submit-batch",
            "--manifest",
            str(sub_manifest),
            "--concurrency",
            "16",
            "--json",
        ],
    )
    assert ok16.exit_code == 0, ok16.output
    bad17 = CliRunner().invoke(
        main,
        [
            "gemini",
            "task-submit-batch",
            "--manifest",
            str(sub_manifest),
            "--concurrency",
            "17",
            "--json",
        ],
    )
    assert bad17.exit_code == 2
    assert "between 1 and 16" in bad17.output


@pytest.mark.asyncio
async def test_is_streaming_active_ignores_sidebar_long_aria_stop_substring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sidebar '更多选项' aria-labels embedding a prompt with 'stop' must not stall harvest."""
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()
    long_sidebar_aria = (
        "“GEMINI ULTRA CLOUD TASK — do not stop until all 12 scripts are validated”的更多选项"
    )

    class _FakeSidebarLocator:
        def __init__(self, aria: str) -> None:
            self._aria = aria
            self.first = self

        async def is_visible(self, timeout: int = 200) -> bool:
            return True

        async def get_attribute(self, name: str) -> str | None:
            return self._aria if name == "aria-label" else None

    class _FakePageWithLongSidebarAria:
        async def evaluate(self, _script: str) -> bool:
            return False

        def locator(self, _sel: str) -> _FakeSidebarLocator:
            return _FakeSidebarLocator(long_sidebar_aria)

    class _FakePageFallbackLongAria:
        async def evaluate(self, _script: str) -> None:
            raise RuntimeError("fallback to locator path")

        def locator(self, _sel: str) -> _FakeSidebarLocator:
            return _FakeSidebarLocator(long_sidebar_aria)

    class _FakePageRealStopButton:
        async def evaluate(self, _script: str) -> bool:
            return True

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, enforce_risk_guard=False)
    assert await client._is_streaming_active(_FakePageWithLongSidebarAria()) is False
    assert await client._is_streaming_active(_FakePageFallbackLongAria()) is False
    assert await client._is_streaming_active(_FakePageRealStopButton()) is True


@pytest.mark.asyncio
async def test_harvest_task_images_caps_timeout_and_falls_back_to_card_img(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-attempt expect_download timeout is capped at 30s and falls back to card <img>."""
    from io import BytesIO

    from PIL import Image

    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    buf = BytesIO()
    Image.new("RGB", (640, 640), color=(240, 200, 180)).save(buf, format="JPEG")
    sample_jpg = buf.getvalue()

    seen_timeouts: list[int] = []

    class _FakeBtn:
        async def scroll_into_view_if_needed(self, **_kwargs: Any) -> None:
            return None

        async def hover(self, **_kwargs: Any) -> None:
            return None

        async def click(self, **_kwargs: Any) -> None:
            return None

        async def evaluate(self, _script: str) -> str:
            return "blob:https://gemini.google.com/fake-card-blob"

    class _FakeBtnGroup:
        def nth(self, _idx: int) -> _FakeBtn:
            return _FakeBtn()

    class _FailingDownloadCM:
        def __init__(self, timeout: int) -> None:
            seen_timeouts.append(timeout)

        async def __aenter__(self) -> None:
            raise TimeoutError("expect_download timed out")

        async def __aexit__(self, *_args: Any) -> None:
            return None

    class _FakeDownloadPage:
        url = "https://gemini.google.com/app/fake_dl_task"

        async def bring_to_front(self) -> None:
            return None

        def expect_download(self, timeout: int = 30_000) -> _FailingDownloadCM:
            return _FailingDownloadCM(timeout)

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, enforce_risk_guard=False)
    monkeypatch.setattr(client, "_scroll_task_conversation", AsyncMock(return_value=None))
    monkeypatch.setattr(
        client,
        "_find_task_image_buttons",
        AsyncMock(return_value=(_FakeBtnGroup(), [0])),
    )
    monkeypatch.setattr(client, "_fetch_blob_bytes", AsyncMock(return_value=sample_jpg))

    out_dir = tmp_path / "dl_out"
    saved, missing, warnings = await client._harvest_task_images(
        _FakeDownloadPage(),
        out_dir=out_dir,
        out_names=["slide_01.jpg"],
        download_timeout=120,
        min_image_dim=512,
        strip_watermark=False,
        aspect=None,
        expected_images=1,
    )
    assert seen_timeouts == [30_000, 30_000]
    assert len(saved) == 1
    assert saved[0].download_method == "task_card_fallback"
    assert missing == []
    assert any("fast card fallback" in w for w in warnings)


@pytest.mark.asyncio
async def test_accept_first_time_upload_consent_handles_agree_dialog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First-time Gemini account upload consent modal ('同意'/'Agree') is accepted cleanly."""
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    clicked: list[str] = []

    class _ConsentLoc:
        def __init__(self, sel: str) -> None:
            self._sel = sel
            self.first = self

        async def is_visible(self, timeout: int = 400) -> bool:
            return 'button:has-text("同意")' in self._sel

        async def click(self, timeout: int = 2_000) -> None:
            clicked.append(self._sel)

    class _ConsentPage:
        def locator(self, sel: str) -> _ConsentLoc:
            return _ConsentLoc(sel)

    client = GeminiWebClient(profile="ultra2_gemini", home=tmp_path, enforce_risk_guard=False)
    monkeypatch.setattr("gflow_cli.gemini.client.jitter_delay", lambda _v: 0.01)
    assert await client._accept_first_time_upload_consent(_ConsentPage()) is True
    assert len(clicked) == 1


@pytest.mark.asyncio
async def test_submit_tasks_concurrent_aborts_before_spawning_extra_tabs_on_first_sorry_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1102 §1: First `/sorry/` hit inside `_check_page_risk_or_raise` MUST pause peers
    before HITL finishes so they never spawn 9 `/sorry/` tabs; an existing `/sorry/` tab
    MUST abort preflight with 0 new tabs spawned."""
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    # Case 1: Tab #0 hits `/sorry/index` during `_navigate_and_ready` while HITL waits 0.25s
    client = GeminiWebClient(profile="ultra2_gemini", home=tmp_path, enforce_risk_guard=False)
    root_page = _FakeTabPage(0)
    root_page.url = "https://gemini.google.com/app"
    fake_ctx = _FakeBrowserContext(root_page)
    client._page = root_page
    client._context = fake_ctx

    async def _slow_hitl_fail(_page: Any, _err: Any, *, tag: str) -> bool:
        await asyncio.sleep(0.25)
        return False

    async def _nav_hits_sorry(page: _FakeTabPage, **_kwargs: Any) -> None:
        page.url = "https://www.google.com/sorry/index?continue=https://gemini.google.com/app"
        await client._check_page_risk_or_raise(page, tag=f"nav_{page.tab_num}")

    monkeypatch.setattr(client, "_visible_body_text", AsyncMock(return_value="unusual traffic"))
    monkeypatch.setattr(client, "_await_human_verification", _slow_hitl_fail)
    monkeypatch.setattr(
        "gflow_cli.gemini.client.save_failure_diagnostics",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(client, "_navigate_and_ready", _nav_hits_sorry)

    items = [{"id": f"rb{i}", "prompt": f"Slide prompt {i}"} for i in range(10)]
    res = await client.submit_tasks_concurrent(
        items,
        concurrency=10,
        tab_stagger_seconds=0.3,
        timeout_seconds=15,
    )
    assert res.ok is False
    assert res.stop_exit_code == 10
    assert res.hard_halt is True
    # Must NOT spawn 9 extra `/sorry/index` tabs!
    assert len(fake_ctx.spawned_tabs) == 0
    assert res.deferred_count == 9
    assert res.failed_count == 1

    # Case 2: Existing resident tab already on `/sorry/index` -> preflight aborts with 0 new tabs!
    client2 = GeminiWebClient(profile="ultra2_gemini", home=tmp_path, enforce_risk_guard=False)
    clean_root = _FakeTabPage(0)
    clean_root.url = "https://gemini.google.com/app"
    sorry_tab = _FakeTabPage(99)
    sorry_tab.url = "https://www.google.com/sorry/index?continue=https://gemini.google.com/app"
    fake_ctx2 = _FakeBrowserContext(clean_root)
    fake_ctx2.pages.append(sorry_tab)
    client2._page = clean_root
    client2._context = fake_ctx2

    res2 = await client2.submit_tasks_concurrent(
        items,
        concurrency=10,
        tab_stagger_seconds=0.1,
        timeout_seconds=15,
    )
    assert res2.ok is False
    assert res2.stop_exit_code == 10
    assert res2.hard_halt is True
    assert len(fake_ctx2.spawned_tabs) == 0
    assert res2.deferred_count == 10
    assert sorry_tab.closed is False


@pytest.mark.asyncio
async def test_harvest_tasks_concurrent_closes_completed_tabs_and_preserves_base_and_sorry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1102 §2: After concurrent harvest on resident CDP Chrome, finished `/app/<id>` tabs are
    closed down to 1 clean base page while any `/sorry/` verification tab is strictly untouched."""
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(profile="ultra2_gemini", home=tmp_path, enforce_risk_guard=False)
    base_page = _FakeTabPage(0)
    base_page.url = "https://gemini.google.com/app"
    fake_ctx = _FakeBrowserContext(base_page)

    sorry_page = _FakeTabPage(90)
    sorry_page.url = "https://www.google.com/sorry/index?continue=https://gemini.google.com/app"
    old_done_1 = _FakeTabPage(91)
    old_done_1.url = "https://gemini.google.com/app/oldtask0001"
    old_done_2 = _FakeTabPage(92)
    old_done_2.url = "https://gemini.google.com/app/oldtask0002"
    fake_ctx.pages.extend([old_done_1, old_done_2])

    client._page = base_page
    client._context = fake_ctx
    client._resident_cdp_attached = True

    async def _fake_harvest_tab(
        page: _FakeTabPage, *, item: Any, **_kwargs: Any
    ) -> GeminiTaskHarvestResult:
        page.url = item.url
        if sorry_page not in fake_ctx.pages:
            fake_ctx.pages.append(sorry_page)
        return GeminiTaskHarvestResult(
            ok=True,
            profile="ultra2_gemini",
            chat_url=item.url,
            completed=True,
            status_label="completed",
            text="done",
            extracted_json=None,
            exported_files=[],
            images=[],
            downloaded_count=4,
            expected_images=4,
            missing_image_indices=[],
            elapsed_seconds=1.0,
            out_file=None,
            warnings=[],
        )

    monkeypatch.setattr(client, "_harvest_task_on_tab", _fake_harvest_tab)
    monkeypatch.setattr(client, "_maybe_piggyback_quota_probe", AsyncMock(return_value=None))

    items = [
        {"id": f"h{i}", "url": f"https://gemini.google.com/app/newtask000{i}", "expected_images": 4}
        for i in range(1, 4)
    ]
    res = await client.harvest_tasks_concurrent(items, concurrency=3, wait_timeout=5)
    assert res.ok is True
    assert res.completed_count == 3
    # `/sorry/` tab MUST NEVER be closed or touched!
    assert sorry_page.closed is False
    # Historical completed `/app/<id>` tabs MUST be closed!
    assert old_done_1.closed is True
    assert old_done_2.closed is True
    # Newly spawned completed harvest tabs MUST be closed, leaving only 1 clean base page (+ sorry)!
    assert all(t.closed for t in fake_ctx.spawned_tabs)
    alive_non_sorry = [
        p for p in fake_ctx.pages if not p.closed and "/sorry/" not in str(p.url)
    ]
    assert len(alive_non_sorry) == 1


@pytest.mark.asyncio
async def test_1244_harvest_tasks_concurrent_sorry_preflight_and_lazy_circuit_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1244: Concurrent harvest MUST preflight-abort if a resident `/sorry/` tab already exists,
    and MUST lazily spawn tabs + immediately trip `abort_event` when tab #0 hits `/sorry/` so
    0 extra `/sorry/index` tabs are ever spawned."""
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    # Case 1: Tab #0 hits `/sorry/index` during navigation -> 0 extra tabs spawned, batch halts!
    client = GeminiWebClient(profile="ultra2_gemini", home=tmp_path, enforce_risk_guard=False)
    tab0 = _FakeTabPage(0)
    tab0.url = "https://gemini.google.com/app"
    fake_ctx = _FakeBrowserContext(tab0)
    client._page = tab0
    client._context = fake_ctx

    async def _slow_hitl_fail(_page: Any, _err: Any, *, tag: str) -> bool:
        await asyncio.sleep(0.25)
        return False

    async def _nav_hits_sorry(page: _FakeTabPage, **_kwargs: Any) -> None:
        page.url = "https://www.google.com/sorry/index?continue=https://gemini.google.com/app/t0"
        await client._check_page_risk_or_raise(page, tag=f"harv_nav_{page.tab_num}")

    monkeypatch.setattr(client, "_visible_body_text", AsyncMock(return_value="unusual traffic"))
    monkeypatch.setattr(client, "_await_human_verification", _slow_hitl_fail)
    monkeypatch.setattr(
        "gflow_cli.gemini.client.save_failure_diagnostics",
        AsyncMock(return_value=(None, None)),
    )
    monkeypatch.setattr(client, "_navigate_and_ready", _nav_hits_sorry)

    items = [
        {"id": f"h{i}", "url": f"https://gemini.google.com/app/task000{i}", "expected_images": 4}
        for i in range(10)
    ]
    res = await client.harvest_tasks_concurrent(items, concurrency=10, wait_timeout=30)
    assert res.ok is False
    assert res.stop_exit_code == 10
    assert res.hard_halt is True
    assert len(fake_ctx.spawned_tabs) == 0
    assert res.failed_count == 1
    assert res.running_count == 9

    # Case 2: Resident Chrome ALREADY has a `/sorry/index` tab -> preflight aborts with 0 new tabs!
    client2 = GeminiWebClient(profile="ultra2_gemini", home=tmp_path, enforce_risk_guard=False)
    clean_root = _FakeTabPage(0)
    clean_root.url = "https://gemini.google.com/app"
    sorry_tab = _FakeTabPage(99)
    sorry_tab.url = "https://www.google.com/sorry/index?continue=https://gemini.google.com/app/t99"
    fake_ctx2 = _FakeBrowserContext(clean_root)
    fake_ctx2.pages.append(sorry_tab)
    client2._page = clean_root
    client2._context = fake_ctx2

    res2 = await client2.harvest_tasks_concurrent(items, concurrency=10, wait_timeout=30)
    assert res2.ok is False
    assert res2.stop_exit_code == 10
    assert res2.hard_halt is True
    assert len(fake_ctx2.spawned_tabs) == 0
    assert res2.running_count == 10
    assert sorry_tab.closed is False


@pytest.mark.asyncio
async def test_submit_task_post_url_settle_detects_task_concurrency_limit_and_aborts_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, enforce_risk_guard=True)
    tab0 = _FakeTabPage(0)
    tab0.url = "https://gemini.google.com/app"
    fake_ctx = _FakeBrowserContext(tab0)
    client._page = tab0
    client._context = fake_ctx

    prompt_f = tmp_path / "p0.txt"
    prompt_f.write_text("Generate anchors", encoding="utf-8")

    async def _fake_nav(page: _FakeTabPage, **_kwargs: Any) -> None:
        page.url = "https://gemini.google.com/app"

    async def _fake_enter(page: _FakeTabPage, _prompt: str) -> None:
        # Resolve to /app/<id>, then post-URL settle reads "超出任务上限" toast!
        page.url = "https://gemini.google.com/app/tasklimit999"

    monkeypatch.setattr(client, "_navigate_and_ready", _fake_nav)
    monkeypatch.setattr(client, "_activate_tasks_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_count_response_turns", AsyncMock(return_value=1))
    monkeypatch.setattr(client, "_is_streaming_active", AsyncMock(return_value=False))
    monkeypatch.setattr(client, "_enter_prompt_and_submit", _fake_enter)
    monkeypatch.setattr(
        client,
        "_visible_body_text",
        AsyncMock(
            side_effect=lambda p: (
                "超出任务上限，请稍后再试" if "tasklimit999" in str(p.url) else "normal composer"
            )
        ),
    )
    monkeypatch.setattr(
        "gflow_cli.gemini.client.save_failure_diagnostics",
        AsyncMock(return_value=(None, None)),
    )

    items = [
        {"id": f"it_{i}", "prompt_file": str(prompt_f), "attachments": []}
        for i in range(3)
    ]
    res = await client.submit_tasks_concurrent(
        items, concurrency=2, tab_stagger_seconds=0.05, timeout_seconds=10
    )
    assert res.ok is False
    assert res.submitted_count == 0
    assert res.stop_exit_code == 4
    assert res.stop_risk_reason == "task_concurrency_limit"
    assert res.items[0].ok is False
    assert res.items[0].risk_reason == "task_concurrency_limit"
    assert res.deferred_count >= 1
    # Verify risk_guard applied submit cooldown WITHOUT 45-min quarantine & harvest remains open!
    assert client.ledger.check_preflight("gemini_ultra", kind="harvest").allowed is True
    assert client.ledger.get_profile_risk_snapshot("gemini_ultra")["quarantined"] is False


@pytest.mark.asyncio
async def test_harvest_task_concurrency_limit_keeps_sibling_tabs_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, enforce_risk_guard=False)
    tab0 = _FakeTabPage(0)
    fake_ctx = _FakeBrowserContext(tab0)
    client._page = tab0
    client._context = fake_ctx

    async def _fake_harv(
        page: _FakeTabPage, *, item: Any, **_kwargs: Any
    ) -> GeminiTaskHarvestResult:
        page.url = item.url
        if item.id == "dead_limit":
            raise GeminiRateLimitError(
                "Gemini active task concurrency limit reached (超出任务上限).",
                retry_after_seconds=90.0,
                risk_reason="task_concurrency_limit",
            )
        await asyncio.sleep(0.05)
        return GeminiTaskHarvestResult(
            ok=True,
            profile="gemini_ultra",
            chat_url=item.url,
            completed=True,
            status_label="completed",
            text='{"ok": true}',
            extracted_json={"ok": True},
            exported_files=[],
            images=[],
            downloaded_count=0,
            expected_images=None,
            missing_image_indices=[],
            elapsed_seconds=0.1,
            out_file=None,
            warnings=[],
        )

    monkeypatch.setattr(client, "_harvest_task_on_tab", _fake_harv)
    monkeypatch.setattr(client, "_maybe_piggyback_quota_probe", AsyncMock(return_value=None))

    items = [
        {
            "id": "dead_limit",
            "url": "https://gemini.google.com/app/dead001",
            "download_images": False,
        },
        {
            "id": "healthy_task",
            "url": "https://gemini.google.com/app/ok002",
            "download_images": False,
        },
    ]
    res = await client.harvest_tasks_concurrent(items, concurrency=2, wait_timeout=10)
    assert res.failed_count == 1
    assert res.completed_count == 1
    assert res.items[0].status_label == "failed"
    assert res.items[0].risk_reason == "task_concurrency_limit"
    assert res.items[1].ok is True
    assert res.items[1].completed is True


@pytest.mark.asyncio
async def test_p0_hitl_recovery_in_concurrent_batch_resumes_without_self_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1: When tab #0 hits `/sorry/` and HITL succeeds, peer tabs pause without spawning
    extra `/sorry/` tabs during HITL and the batch resumes cleanly instead of self-aborting."""
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(profile="ultra2_gemini", home=tmp_path, enforce_risk_guard=False)
    tab0 = _FakeTabPage(0)
    tab0.url = "https://gemini.google.com/app"
    fake_ctx = _FakeBrowserContext(tab0)
    client._page = tab0
    client._context = fake_ctx

    hit_once = [False]
    spawned_during_hitl: list[int] = []

    async def _hitl_succeeds(page: _FakeTabPage, _err: Any, *, tag: str) -> bool:
        await asyncio.sleep(0.15)
        spawned_during_hitl.append(len(fake_ctx.spawned_tabs))
        page.url = "https://gemini.google.com/app"
        return True

    async def _nav_once_sorry(page: _FakeTabPage, **_kwargs: Any) -> None:
        if not hit_once[0]:
            hit_once[0] = True
            page.url = "https://www.google.com/sorry/index?continue=https://gemini.google.com/app"
            await client._check_page_risk_or_raise(page, tag="nav_tab0")
        page.url = "https://gemini.google.com/app"

    counter = [0]

    async def _enter_submit(page: _FakeTabPage, _prompt: str) -> None:
        counter[0] += 1
        page.url = f"https://gemini.google.com/app/recovered{counter[0]:04d}"

    monkeypatch.setattr(
        client,
        "_visible_body_text",
        AsyncMock(
            side_effect=lambda p: (
                "unusual traffic" if "/sorry/" in str(p.url) else "Ask Gemini anything"
            )
        ),
    )
    monkeypatch.setattr(client, "_await_human_verification", _hitl_succeeds)
    monkeypatch.setattr(client, "_navigate_and_ready", _nav_once_sorry)
    monkeypatch.setattr(client, "_activate_tasks_mode", AsyncMock(return_value=None))
    monkeypatch.setattr(client, "_count_response_turns", AsyncMock(return_value=1))
    monkeypatch.setattr(client, "_is_streaming_active", AsyncMock(return_value=False))
    monkeypatch.setattr(client, "_enter_prompt_and_submit", _enter_submit)
    monkeypatch.setattr(client, "_maybe_piggyback_quota_probe", AsyncMock(return_value=None))

    items = [{"id": f"rec_{i}", "prompt": f"Prompt {i}"} for i in range(3)]
    res = await client.submit_tasks_concurrent(
        items, concurrency=3, tab_stagger_seconds=0.05, timeout_seconds=10
    )
    assert spawned_during_hitl == [0]
    assert res.ok is True
    assert res.submitted_count == 3
    assert res.failed_count == 0
    assert res.deferred_count == 0


@pytest.mark.asyncio
async def test_p0_concurrent_batch_records_waf_even_after_benign_tab_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-2: A benign error (e.g. UI drift) on tab #0 must NOT swallow a subsequent WAF (10)
    or 429 (4) risk-ledger recording from a peer tab in the same concurrent batch."""
    from gflow_cli.gemini.models import GeminiChallengeDetectedError, GeminiUiDriftError

    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(profile="ultra2_gemini", home=tmp_path, enforce_risk_guard=True)
    tab0 = _FakeTabPage(0)
    tab0.url = "https://gemini.google.com/app"
    fake_ctx = _FakeBrowserContext(tab0)
    client._page = tab0
    client._context = fake_ctx

    async def _submit_on_tab(
        _page: Any, *, item_id: str, **_kwargs: Any
    ) -> Any:
        if item_id == "benign_fail":
            raise GeminiUiDriftError("selector drift on tab 0")
        await asyncio.sleep(0.05)
        raise GeminiChallengeDetectedError("Google /sorry/ WAF hit on tab 1")

    monkeypatch.setattr(client, "_submit_task_on_tab", _submit_on_tab)
    monkeypatch.setattr(client, "_maybe_piggyback_quota_probe", AsyncMock(return_value=None))

    items = [
        {"id": "benign_fail", "prompt": "A"},
        {"id": "waf_hit", "prompt": "B"},
    ]
    res = await client.submit_tasks_concurrent(
        items, concurrency=2, tab_stagger_seconds=0.01, timeout_seconds=10
    )
    assert res.ok is False
    assert res.stop_exit_code == 10
    snap = client.ledger.get_profile_risk_snapshot("ultra2_gemini")
    assert snap["quarantined"] is True





