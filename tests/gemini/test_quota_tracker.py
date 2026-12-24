"""Unit tests for rolling 5h & 7d Gemini Ultra quota tracker, DOM banner probe, and CLI."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from gflow_cli.cli import main
from gflow_cli.config import reset_settings
from gflow_cli.gemini import (
    GeminiChallengeDetectedError,
    GeminiQuotaTracker,
    GeminiWebClient,
    classify_page_risk,
    detect_web_quota_banner,
    get_quota_snapshot,
    infer_quota_kind,
    infer_quota_lane,
    parse_live_quota_signals,
)


def test_infer_quota_kind_and_lane() -> None:
    assert infer_quota_kind(item_id="gp24_script") == "script_batch"
    assert infer_quota_lane("script_batch", "gp24_script") == "video_script"

    assert infer_quota_kind(item_id="dy08_carousel") == "carousel_task"
    assert infer_quota_lane("carousel_task", "dy08_carousel") == "innovation_matrix"

    assert infer_quota_kind(item_id="lane_cat_01") == "carousel_task"
    assert infer_quota_lane("anchor_task", "lane_cat_01") == "innovation_matrix"

    assert infer_quota_kind(item_id="gp25_paint", has_image_attachments=True) == "anchor_task"
    assert infer_quota_lane("anchor_task", "gp25_paint") == "video_anchor"


def test_detect_web_quota_banner_passive_and_pii_safe() -> None:
    now = 1_795_500_000.0
    assert detect_web_quota_banner("Welcome to Gemini! Ask anything.", now=now) is None

    # Synthetic email dynamically assembled so literal secret scanners see zero emails
    fake_acct = "user" + "@" + "example" + ".com"
    hit_5h = detect_web_quota_banner(
        f"Account {fake_acct}: You've reached your 5-hour limit. Resets in 2 hours 30 minutes.",
        now=now,
    )
    assert hit_5h is not None
    assert "@" not in hit_5h["banner"]
    assert hit_5h["scope"] == "5h"
    assert hit_5h["is_hard_limit"] is True
    assert hit_5h["reset_hint_at"] is not None

    hit_7d = detect_web_quota_banner(
        "本周额度已达上限，将在 18 小时后重置。",
        now=now,
    )
    assert hit_7d is not None
    assert hit_7d["scope"] == "7d"
    assert hit_7d["is_hard_limit"] is True
    assert hit_7d["reset_hint_at"] is not None


def test_rolling_5h_7d_metrics_idempotent_backfill_and_auto_saturator(tmp_path: Path) -> None:
    now = 1_795_520_000.0
    tracker = GeminiQuotaTracker(home=tmp_path)

    # Record an older event 2 days ago (counts in 7d, NOT in 5h)
    tracker.record_event(
        "gemini_ultra",
        kind="script_batch",
        item_id="gp01_script",
        task_url="https://gemini.google.com/app/old_script_01",
        timestamp=now - 2 * 86_400.0,
    )

    # Record 3 recent tasks inside the 5h window across all 3 studio lanes
    batch = [
        {
            "kind": "script_batch",
            "item_id": "gp24_script",
            "task_url": "https://gemini.google.com/app/t_script_24",
            "images_requested": 0,
            "ts": now - 7_200.0,
        },
        {
            "kind": "anchor_task",
            "item_id": "gp24_paint",
            "task_url": "https://gemini.google.com/app/t_paint_24",
            "images_requested": 6,
            "ts": now - 3_600.0,
        },
        {
            "kind": "carousel_task",
            "item_id": "dy07_paint",
            "task_url": "https://gemini.google.com/app/t_dy_07",
            "images_requested": 6,
            "ts": now - 1_200.0,
        },
    ]
    r1 = tracker.record_events_batch("gemini_ultra", batch, now=now)
    assert r1["recorded"] == 3

    # Re-running the exact same backfill is 100% idempotent (zero duplicate tasks!)
    r2 = tracker.record_events_batch("gemini_ultra", batch, now=now)
    assert r2["recorded"] == 0
    assert r2["updated"] == 3

    # Harvesting updates images_harvested in place without inflating used_tasks!
    tracker.record_events_batch(
        "gemini_ultra",
        [
            {
                "kind": "harvest",
                "item_id": "gp24_paint",
                "task_url": "https://gemini.google.com/app/t_paint_24",
                "images_harvested": 6,
                "ts": now - 300.0,
            }
        ],
        now=now,
    )

    snap = tracker.get_quota_snapshot("gemini_ultra", now=now)
    assert snap["ok"] is True
    w5 = snap["window_5h"]
    w7 = snap["window_7d"]
    rec = snap["auto_saturator_recommendation"]

    assert w5["used_tasks"] == 3
    assert w5["used_images"] == 12
    assert w5["target_budget_tasks"] == 80
    assert w5["by_kind"] == {"video_script": 1, "video_anchor": 1, "innovation_matrix": 1}
    assert len(w5["buckets_30m"]) == 10
    assert sum(b["tasks"] for b in w5["buckets_30m"]) == 3
    assert len(w5["recovery_schedule"]) >= 1

    assert w7["used_tasks"] == 4  # 3 in 5h + 1 from 2 days ago
    assert w7["used_images"] == 12
    assert len(w7["daily_buckets_7d"]) == 7

    # At 3/80 (3.8% < 80%) and 0 429s -> recommends turbo_max (10 tabs / 24 in-flight)
    assert rec["mode"] == "turbo_max"
    assert rec["recommended_preset"] == "turbo"
    assert rec["recommended_tabs"] == 10
    assert rec["recommended_max_in_flight"] == 24
    assert rec["recommended_in_flight"] == 24

    # Lower 5h budget to 4 -> 3/4 = 75% (still turbo_max), add 1 more -> 4/5 = 80% -> high_cruise!
    tracker.update_budgets("gemini_ultra", target_5h_budget_tasks=5, now=now)
    tracker.record_events_batch(
        "gemini_ultra",
        [{"kind": "anchor_task", "item_id": "gp25_paint", "images_requested": 6, "ts": now - 60}],
        now=now,
    )
    snap_cruise = tracker.get_quota_snapshot("gemini_ultra", now=now)
    assert snap_cruise["window_5h"]["utilization_pct"] == 80.0
    assert snap_cruise["auto_saturator_recommendation"]["mode"] == "high_cruise"
    assert snap_cruise["auto_saturator_recommendation"]["recommended_tabs"] == 6

    # Hitting exit=4 (429) auto-calibrates empirical_5h_task_cap and switches to cooldown_wait!
    tracker.record_events_batch(
        "gemini_ultra",
        [
            {
                "kind": "anchor_task",
                "item_id": "gp26_paint",
                "exit_code": 4,
                "web_quota_banner": "You've reached your 5-hour limit. Resets in 45 minutes.",
                "ts": now,
            }
        ],
        now=now,
    )
    snap_429 = get_quota_snapshot("gemini_ultra", home=tmp_path, now=now)
    assert snap_429["empirical_5h_task_cap"] == 4
    assert snap_429["window_5h"]["status"] == "cooldown_429"
    assert snap_429["auto_saturator_recommendation"]["mode"] == "cooldown_wait"


@pytest.mark.asyncio
async def test_client_passive_dom_banner_probe_records_into_quota_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    client = GeminiWebClient(profile="gemini_ultra", home=tmp_path, enforce_risk_guard=False)

    class _BannerPage:
        url = "https://gemini.google.com/app"

        async def evaluate(self, _script: str) -> str:
            return "5 prompts remaining in your 5-hour limit. Resets in 1 hour 15 minutes."

    page: Any = _BannerPage()
    await client._check_page_risk_or_raise(page, tag="probe_test")
    snap = client.quota_tracker.get_quota_snapshot("gemini_ultra")
    assert snap["web_quota_banner"] is not None
    assert "5 prompts remaining" in snap["web_quota_banner"]
    assert snap["reset_hint_at"] is not None


def test_cli_gemini_quota_command_and_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()

    bf_file = tmp_path / "backfill.json"
    bf_file.write_text(
        json.dumps(
            [
                {
                    "kind": "anchor_task",
                    "item_id": "gp22",
                    "task_url": "https://gemini.google.com/app/bf22",
                    "images_requested": 6,
                    "images_harvested": 6,
                    "ts": time.time() - 600.0,
                }
            ]
        ),
        encoding="utf-8",
    )

    res = CliRunner().invoke(
        main,
        [
            "gemini",
            "quota",
            "--profile",
            "gemini_ultra",
            "--set-5h-budget",
            "100",
            "--set-7d-budget",
            "700",
            "--backfill",
            str(bf_file),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["status"] == "ok"
    assert payload["command"] == "gemini quota"
    assert payload["window_5h"]["target_budget_tasks"] == 100
    assert payload["window_7d"]["target_budget_tasks"] == 700
    assert payload["window_5h"]["used_tasks"] == 1
    assert payload["window_5h"]["used_images"] == 6
    assert payload["backfill"]["recorded"] == 1


def test_parse_live_quota_signals_and_primary_truth_override(tmp_path: Path) -> None:
    now = 1_795_530_000.0

    # Honest negative case: normal page with no quota numbers -> official_fields_found is False
    empty_live = parse_live_quota_signals(["Hello Gemini, ask anything."], now=now)
    assert empty_live["official_fields_found"] is False
    assert empty_live["five_hour"]["source"] == "empirical_calibrated"
    assert empty_live["weekly"]["source"] == "empirical_calibrated"

    # Official case: 5h progressbar + weekly RPC remainingFraction + resetTime
    live = parse_live_quota_signals(
        ["5-hour limit: 40/100 used. Resets in 2 hours 30 minutes."],
        rpc_payloads=[
            {
                "quotaInfo": {
                    "remainingFraction": 0.75,
                    "resetTime": "2026-11-30T00:00:00+00:00",
                }
            }
        ],
        source_surface="gemini_web_app+model_picker",
        now=now,
    )
    assert live["official_fields_found"] is True
    assert live["five_hour"]["source"] == "gemini_web_live"
    assert live["five_hour"]["used"] == 40
    assert live["five_hour"]["limit"] == 100
    assert live["five_hour"]["used_pct"] == 40.0
    assert live["five_hour"]["reset_in_minutes"] == 150.0
    assert live["weekly"]["source"] == "gemini_web_live"
    assert live["weekly"]["used_pct"] == 25.0

    tracker = GeminiQuotaTracker(home=tmp_path)
    tracker.force_probe_flag_path.parent.mkdir(parents=True, exist_ok=True)
    tracker.force_probe_flag_path.write_text("1", encoding="utf-8")
    assert tracker.should_piggyback_probe("gemini_ultra", now=now) is True

    snap = tracker.record_live_official_quota("gemini_ultra", live, now=now)
    assert not tracker.force_probe_flag_path.exists()
    assert snap["quota_truth_source"] == "gemini_web_live"
    assert snap["window_5h"]["source"] == "gemini_web_live"
    assert snap["window_5h"]["used_tasks"] == 40
    assert snap["window_5h"]["effective_cap_tasks"] == 100
    assert snap["window_5h"]["utilization_pct"] == 40.0
    assert snap["window_7d"]["source"] == "gemini_web_live"
    assert snap["window_7d"]["utilization_pct"] == 25.0

    # Submitting 2 local tasks AFTER probed_ts updates live 5h used_tasks from 40 -> 42!
    tracker.record_events_batch(
        "gemini_ultra",
        [
            {"kind": "anchor_task", "item_id": "gp41", "ts": now + 20.0},
            {"kind": "anchor_task", "item_id": "gp42", "ts": now + 40.0},
        ],
        now=now + 60.0,
    )
    snap2 = tracker.get_quota_snapshot("gemini_ultra", now=now + 60.0)
    assert snap2["window_5h"]["used_tasks"] == 42
    assert snap2["window_5h"]["remaining_tasks"] == 58
    assert snap2["window_5h"]["utilization_pct"] == 42.0
    assert (
        tracker.should_piggyback_probe("gemini_ultra", min_interval_seconds=180.0, now=now + 60.0)
        is False
    )
    assert (
        tracker.should_piggyback_probe("gemini_ultra", min_interval_seconds=180.0, now=now + 200.0)
        is True
    )


def test_sorry_index_with_http_429_classified_as_challenge_not_rate_limit() -> None:
    err = classify_page_risk(
        "https://www.google.com/sorry/index?continue=https://gemini.google.com/app",
        "Our systems have detected unusual traffic from your computer network.",
        http_statuses=[429],
    )
    assert isinstance(err, GeminiChallengeDetectedError)
    assert err.exit_code == 10


def test_cli_gemini_quota_live_probe_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("GFLOW_CLI_HOME", str(tmp_path))
    reset_settings()
    fake_snap = GeminiQuotaTracker(home=tmp_path).get_quota_snapshot("gemini_ultra")
    fake_snap["quota_truth_source"] = "gemini_web_probed_empirical"
    monkeypatch.setattr("gflow_cli.gemini.probe_live_quota", AsyncMock(return_value=fake_snap))

    res = CliRunner().invoke(
        main,
        ["gemini", "quota", "--profile", "gemini_ultra", "--live-probe", "--json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["status"] == "ok"
    assert payload["quota_truth_source"] == "gemini_web_probed_empirical"


def test_parse_live_quota_signals_usage_page_zh_ja_en() -> None:
    """Official gemini.google.com/usage multi-line layout parses cleanly in ZH, JA, and EN."""
    now = 1_795_579_000.0

    zh_dom = (
        "Ultra\n用量限额\nULTRA\n刚刚更新\n当前用量\ninfo\n已使用 5%\n"
        "重置时间：12:14\n每周限额\n重置时间：11月29日0:14\n已使用 4%\n用量设置\n额外用量\nOff"
    )
    zh = parse_live_quota_signals([zh_dom], source_surface="gemini_usage_page", now=now)
    assert zh["official_fields_found"] is True
    assert zh["account_tier"] == "Google AI Ultra"
    assert zh["five_hour"]["used_pct"] == 5.0
    assert zh["five_hour"]["source"] == "gemini_web_live"
    assert zh["five_hour"]["reset_at"] is not None
    assert zh["weekly"]["used_pct"] == 4.0
    assert zh["weekly"]["source"] == "gemini_web_live"
    assert zh["weekly"]["reset_at"] is not None

    ja_dom = (
        "使用量上限\nULTRA\n現在の使用量\n5% 使用中\n12:14にリセット\n"
        "1 週間の上限\n4% 使用中\n11月29日の0:14にリセットされます\n使用量設定"
    )
    ja = parse_live_quota_signals([ja_dom], source_surface="gemini_usage_page", now=now)
    assert ja["official_fields_found"] is True
    assert ja["five_hour"]["used_pct"] == 5.0
    assert ja["five_hour"]["reset_at"] is not None
    assert ja["weekly"]["used_pct"] == 4.0
    assert ja["weekly"]["reset_at"] is not None

    en_dom = (
        "Usage limits\nULTRA\nCurrent usage\n12% used\nResets at 3:45 PM\n"
        "Weekly limit\n7% used\nResets Nov 29 at 12:14 AM\nUsage settings"
    )
    en = parse_live_quota_signals([en_dom], source_surface="gemini_usage_page", now=now)
    assert en["official_fields_found"] is True
    assert en["five_hour"]["used_pct"] == 12.0
    assert en["five_hour"]["reset_at"] is not None
    assert en["weekly"]["used_pct"] == 7.0
    assert en["weekly"]["reset_at"] is not None


def test_default_max_task_per_burst_raised_to_60() -> None:
    from gflow_cli.gemini.risk_guard import DEFAULT_MAX_TASK_PER_BURST

    assert DEFAULT_MAX_TASK_PER_BURST == 60


def test_classify_page_risk_task_concurrency_limit_not_quota_banner() -> None:
    from gflow_cli.gemini import GeminiRateLimitError

    samples = [
        "超出任务上限，请先等待当前任务完成后再试。",
        "超过任务上限：最多同时运行 8 个任务",
        "同时运行的任务已达上限",
        "You have exceeded the maximum number of active tasks.",
        "Too many concurrent tasks running right now.",
    ]
    for sample in samples:
        err = classify_page_risk("https://gemini.google.com/app/task1234", sample)
        assert isinstance(err, GeminiRateLimitError), sample
        assert err.exit_code == 4
        assert err.risk_reason == "task_concurrency_limit"
        assert detect_web_quota_banner(sample, now=1_795_579_000.0) is None


def test_p1_quota_tracker_expired_live_snapshot_leap_year_and_retry_dedupe(
    tmp_path: Path,
) -> None:
    """P1-8: Expired live snapshots decay after reset_at, Feb 29 parses across leap years,
    and retrying a failed item_id updates its exit_code to 0."""
    from datetime import UTC, datetime

    from gflow_cli.gemini.quota_tracker import _parse_reset_from_text

    # 1. Leap year Feb 29 parsed from Dec 2027 (non-leap) -> Feb 29, 2028
    dec_2027 = datetime(2027, 12, 20, 10, 0, tzinfo=UTC).timestamp()
    iso_res, delta = _parse_reset_from_text("重置时间：2月29日0:14", now=dec_2027)
    assert iso_res is not None and "2028-02-29" in iso_res
    assert delta is not None and delta > 0

    # 2. Expired live snapshot past reset_at falls back to empirical instead of staying 100% stuck
    t0 = 1_795_579_000.0
    tracker = GeminiQuotaTracker(home=tmp_path)
    live = {
        "probed_ts": t0,
        "five_hour": {
            "source": "gemini_web_live",
            "used": 100,
            "limit": 100,
            "used_pct": 100.0,
            "reset_at": datetime.fromtimestamp(t0 + 600.0, tz=UTC).isoformat(),
        },
        "weekly": {
            "source": "gemini_web_live",
            "used_pct": 100.0,
            "reset_at": datetime.fromtimestamp(t0 + 1200.0, tz=UTC).isoformat(),
        },
    }
    tracker.record_live_official_quota("gemini_ultra", live, now=t0)
    before_reset = tracker.get_quota_snapshot("gemini_ultra", now=t0 + 300.0)
    assert before_reset["window_5h"]["source"] == "gemini_web_live"
    assert before_reset["window_5h"]["utilization_pct"] == 100.0

    after_reset = tracker.get_quota_snapshot("gemini_ultra", now=t0 + 1800.0)
    assert after_reset["window_5h"]["source"] == "empirical_calibrated"
    assert after_reset["window_5h"]["utilization_pct"] == 0.0
    assert after_reset["window_7d"]["source"] == "empirical_calibrated"
    assert after_reset["live_official_quota"]["five_hour_stale"] is True
    assert after_reset["live_official_quota"]["weekly_stale"] is True

    # 3. Retry of failed item_id (exit_code=4 -> exit_code=0) updates exit_code & counts usage
    tracker.record_events_batch(
        "gemini_ultra",
        [{"kind": "anchor_task", "item_id": "retry_1", "exit_code": 4, "ts": t0 + 1900.0}],
        now=t0 + 1900.0,
    )
    snap_fail = tracker.get_quota_snapshot("gemini_ultra", now=t0 + 1910.0)
    assert snap_fail["window_5h"]["used_tasks"] == 0

    tracker.record_events_batch(
        "gemini_ultra",
        [{"kind": "anchor_task", "item_id": "retry_1", "exit_code": 0, "ts": t0 + 1950.0}],
        now=t0 + 1950.0,
    )
    snap_ok = tracker.get_quota_snapshot("gemini_ultra", now=t0 + 1960.0)
    assert snap_ok["window_5h"]["used_tasks"] == 1


