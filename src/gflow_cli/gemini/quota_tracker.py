"""Rolling 5h & 7d Gemini Ultra quota ledger, passive Web DOM banner probe, and auto-saturator.

Persists strictly local usage telemetry at ``<GFLOW_CLI_HOME>/gemini_quota_ledger.json`` with
cross-process file locking and atomic ``.tmp`` + ``os.replace`` writes. Never stores cookies,
tokens, auth headers, or email addresses.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from gflow_cli.gemini.models import DEFAULT_GEMINI_PROFILE
from gflow_cli.gemini.profiles import resolve_gemini_home, validate_gemini_profile_name
from gflow_cli.live_browser_telemetry import sanitize_telemetry_text, sanitize_telemetry_url

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

QUOTA_LEDGER_FILENAME = "gemini_quota_ledger.json"
WINDOW_5H_SECONDS: float = 18_000.0  # 5 hours
WINDOW_7D_SECONDS: float = 604_800.0  # 7 days
BUCKET_30M_SECONDS: float = 1_800.0  # 30 minutes (10 buckets in 5h)
RETENTION_SECONDS: float = 14 * 86_400.0  # Retain 14 days of history

DEFAULT_TARGET_5H_BUDGET_TASKS: int = 80
DEFAULT_TARGET_7D_BUDGET_TASKS: int = 560

VALID_QUOTA_KINDS: frozenset[str] = frozenset(
    {
        "script_batch",
        "anchor_task",
        "carousel_task",
        "seed_task",
        "harvest",
        "chat",
        "image",
    }
)

# Strictly read-only regexes matching visible Gemini Web quota / limit / reset banners
_QUOTA_BANNER_LINE_RE = re.compile(
    r"(?:"
    r"you['\u2019]?ve\s+reached\s+your.*?(?:limit|quota)|"
    r"(?:5[\s-]*hour|5\s*小时|weekly|本周|每周).*?(?:limit|quota|额度|上限|resets?|重置|恢复)|"
    r"(?:limit|quota|额度|上限).*?(?:resets?\s+in|将在|后重置|后恢复|until)|"
    r"\b\d+\s*(?:prompts?|tasks?|requests?|次|条)\s*(?:left|remaining|剩余)"
    r")",
    re.IGNORECASE,
)
_RESET_HOURS_RE = re.compile(
    r"(?:in|将在|约)?\s*(\d+(?:\.\d+)?)\s*(?:hours?\b|hrs?\b|小时)",
    re.IGNORECASE,
)
_RESET_MINUTES_RE = re.compile(
    r"(?:in|将在|约)?\s*(\d+)\s*(?:minutes?\b|mins?\b|分钟)",
    re.IGNORECASE,
)
_WEEKLY_HINT_RE = re.compile(
    r"(?:weekly|7[\s-]*day|本周|每周|周额度|1\s*週間の上限|週間上限)",
    re.IGNORECASE,
)
_FIVE_HOUR_HINT_RE = re.compile(
    r"(?:5[\s-]*h(?:our)?s?|5\s*小时|rolling|滑动|当前用量|当前使用量|現在の使用量|current\s+usage)",
    re.IGNORECASE,
)
_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_FRACTION_RE = re.compile(r"\b(\d{1,5})\s*/\s*(\d{1,5})\b")
_REMAINING_COUNT_RE = re.compile(
    r"(?:remaining|left|剩余)\s*[:：]?\s*(\d{1,5})\b|\b(\d{1,5})\s*(?:prompts?|tasks?|requests?|credits?|次|条)\s*(?:left|remaining|剩余)",
    re.IGNORECASE,
)
_CLOCK_UNTIL_RE = re.compile(
    r"(?:until|at|于|至|重置时间\s*[:：]|resets?\s*(?:at\s*)?)\s*(\d{1,2}):(\d{2})(?:\s*(am|pm))?",
    re.IGNORECASE,
)
_JA_CLOCK_RESET_RE = re.compile(r"(\d{1,2}):(\d{2})\s*にリセット")
_CJK_MONTH_DAY_TIME_RE = re.compile(
    r"(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:の|的|\s)*(\d{1,2}):(\d{2})"
)
_EN_MONTH_DAY_TIME_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})"
    r"(?:[,\s]+(?:at\s+)?)?(\d{1,2}):(\d{2})(?:\s*(am|pm))?",
    re.IGNORECASE,
)
_EN_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_USAGE_5H_SECTION_RE = re.compile(
    r"^(?:当前用量|当前使用量|現在の使用量|current\s+usage)$",
    re.IGNORECASE,
)
_USAGE_7D_SECTION_RE = re.compile(
    r"^(?:每周限额|每周上限|1\s*週間の上限|weekly\s+limit|weekly\s+usage)$",
    re.IGNORECASE,
)
_USAGE_SECTION_END_RE = re.compile(
    r"^(?:用量设置|使用量設定|usage\s+settings|额外用量|追加の使用量|extra\s+usage)$",
    re.IGNORECASE,
)
_USAGE_USED_PCT_RE = re.compile(
    r"(?:已使用\s*(\d{1,3}(?:\.\d+)?)\s*%|(\d{1,3}(?:\.\d+)?)\s*%\s*(?:使用中|used|已使用))",
    re.IGNORECASE,
)


def _resolve_month_day_time(
    dt_now: datetime, *, now: float, month: int, day: int, hour: int, minute: int
) -> datetime | None:
    """Build a local datetime for ``(month, day, hour, minute)``, safely crossing leap years."""
    for year_offset in (0, 1):
        try:
            cand = datetime(
                dt_now.year + year_offset,
                month,
                day,
                hour,
                minute,
                0,
                0,
                tzinfo=dt_now.tzinfo,
            )
        except ValueError:
            continue
        if year_offset == 0 and cand.timestamp() < now - 86_400.0 * 180:
            continue
        return cand
    return None


def _parse_reset_from_text(text: str, *, now: float) -> tuple[str | None, float | None]:
    """Extract ``(reset_at_iso, delta_seconds)`` from a Gemini quota/reset string (ZH/JA/EN)."""
    dt_now = datetime.fromtimestamp(now, tz=UTC).astimezone()

    # 1. CJK Month-Day + HH:MM (e.g. "重置时间：11月29日0:14" or "11月29日の0:14にリセットされます")
    cjk_m = _CJK_MONTH_DAY_TIME_RE.search(text)
    if cjk_m:
        mo, dy, hr, mn = (
            int(cjk_m.group(1)),
            int(cjk_m.group(2)),
            int(cjk_m.group(3)),
            int(cjk_m.group(4)),
        )
        target = _resolve_month_day_time(
            dt_now, now=now, month=mo, day=dy, hour=hr, minute=mn
        )
        if target is not None:
            delta = max(0.0, target.timestamp() - now)
            return target.isoformat(timespec="seconds"), delta

    # 2. English Month-Day + HH:MM (e.g. "Resets Nov 29 at 0:14" or "Nov 29, 12:14 AM")
    en_m = _EN_MONTH_DAY_TIME_RE.search(text)
    if en_m:
        mo = _EN_MONTH_MAP[en_m.group(1).lower()[:3]]
        dy = int(en_m.group(2))
        hr = int(en_m.group(3))
        mn = int(en_m.group(4))
        ampm = (en_m.group(5) or "").lower()
        if ampm == "pm" and hr < 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0
        target = _resolve_month_day_time(
            dt_now, now=now, month=mo, day=dy, hour=hr, minute=mn
        )
        if target is not None:
            delta = max(0.0, target.timestamp() - now)
            return target.isoformat(timespec="seconds"), delta

    # 3. Relative duration ("in 2 hours 30 minutes" / "将在 3 小时后重置")
    delta_s = 0.0
    h_match = _RESET_HOURS_RE.search(text)
    m_match = _RESET_MINUTES_RE.search(text)
    if h_match:
        with contextlib.suppress(ValueError):
            delta_s += float(h_match.group(1)) * 3600.0
    if m_match:
        with contextlib.suppress(ValueError):
            delta_s += float(m_match.group(1)) * 60.0
    if delta_s > 0.0:
        return _iso_from_ts(now + delta_s), delta_s

    # 4. Japanese clock reset ("12:14にリセット")
    ja_m = _JA_CLOCK_RESET_RE.search(text)
    if ja_m:
        try:
            hr, mn = int(ja_m.group(1)), int(ja_m.group(2))
            if 0 <= hr <= 23 and 0 <= mn <= 59:
                target = dt_now.replace(hour=hr, minute=mn, second=0, microsecond=0)
                if target.timestamp() <= now:
                    target += timedelta(days=1)
                return target.isoformat(timespec="seconds"), target.timestamp() - now
        except ValueError:
            pass

    # 5. Clock-only reset ("重置时间：12:14" / "Resets at 12:14 PM")
    clock_m = _CLOCK_UNTIL_RE.search(text)
    if clock_m:
        try:
            hr = int(clock_m.group(1))
            mn = int(clock_m.group(2))
            ampm = (clock_m.group(3) or "").lower()
            if ampm == "pm" and hr < 12:
                hr += 12
            elif ampm == "am" and hr == 12:
                hr = 0
            if 0 <= hr <= 23 and 0 <= mn <= 59:
                target = dt_now.replace(hour=hr, minute=mn, second=0, microsecond=0)
                if target.timestamp() <= now:
                    target += timedelta(days=1)
                delta = target.timestamp() - now
                return target.isoformat(timespec="seconds"), delta
        except ValueError:
            pass
    return None, None


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_live_quota_signals(
    dom_texts: Sequence[str],
    *,
    progressbars: Sequence[Mapping[str, Any]] = (),
    rpc_payloads: Sequence[Any] = (),
    model_items: Sequence[str] = (),
    source_surface: str = "gemini_web_app",
    account_tier: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Parse real Google-reported 5h & weekly quota fields from live DOM/RPC clues.

    Strictly honest: ``official_fields_found`` is ``True`` ONLY when Google actually
    returned a numeric ``used_pct``, ``used``, ``limit``, ``remaining``, or ``reset_at``.
    """
    current = time.time() if now is None else now
    five_hour: dict[str, Any] = {
        "used_pct": None,
        "used": None,
        "limit": None,
        "remaining": None,
        "reset_at": None,
        "reset_in_minutes": None,
        "raw_label": None,
        "source": "empirical_calibrated",
    }
    weekly: dict[str, Any] = {
        "used_pct": None,
        "used": None,
        "limit": None,
        "remaining": None,
        "reset_at": None,
        "reset_in_hours": None,
        "raw_label": None,
        "source": "empirical_calibrated",
    }
    model_quotas: list[dict[str, Any]] = []
    detected_tier = account_tier

    def _apply_line(raw_line: str, *, force_scope: str | None = None) -> bool:
        nonlocal detected_tier
        line = " ".join(str(raw_line or "").split()).strip()
        if not line or len(line) > 320:
            return False
        if detected_tier is None and re.search(r"google\s+ai\s+ultra|\bultra\b", line, re.I):
            detected_tier = "Google AI Ultra"
        is_quota_line = bool(
            _QUOTA_BANNER_LINE_RE.search(line)
            or _FIVE_HOUR_HINT_RE.search(line)
            or _WEEKLY_HINT_RE.search(line)
            or re.search(r"(?:quota|limit|remaining|resets?|额度|限额|用量|剩余|重置)", line, re.I)
        )
        if not is_quota_line:
            return False

        scope = force_scope or ("7d" if _WEEKLY_HINT_RE.search(line) else "5h")
        bucket = weekly if scope == "7d" else five_hour
        changed = False
        clean_label = sanitize_telemetry_text(line, max_len=220)

        frac_m = _FRACTION_RE.search(line)
        if frac_m:
            u_val, l_val = int(frac_m.group(1)), int(frac_m.group(2))
            if l_val > 0 and u_val <= l_val * 2:
                bucket["used"] = u_val
                bucket["limit"] = l_val
                bucket["remaining"] = max(0, l_val - u_val)
                bucket["used_pct"] = round(min(100.0, (u_val / l_val) * 100.0), 1)
                changed = True

        pct_m = _PCT_RE.search(line)
        if pct_m and bucket["used_pct"] is None:
            pct_val = float(pct_m.group(1))
            if 0.0 <= pct_val <= 100.0:
                low_l = line.lower()
                if any(k in low_l for k in ("remaining", "left", "剩余")):
                    bucket["used_pct"] = round(100.0 - pct_val, 1)
                else:
                    bucket["used_pct"] = round(pct_val, 1)
                changed = True

        rem_m = _REMAINING_COUNT_RE.search(line)
        if rem_m and bucket["remaining"] is None:
            rem_raw = rem_m.group(1) or rem_m.group(2)
            if rem_raw:
                bucket["remaining"] = int(rem_raw)
                changed = True

        reset_iso, delta_s = _parse_reset_from_text(line, now=current)
        if reset_iso is not None and bucket["reset_at"] is None:
            bucket["reset_at"] = reset_iso
            if scope == "7d":
                bucket["reset_in_hours"] = round((delta_s or 0.0) / 3600.0, 2)
            else:
                bucket["reset_in_minutes"] = round((delta_s or 0.0) / 60.0, 1)
            changed = True

        if changed:
            bucket["raw_label"] = bucket["raw_label"] or clean_label
            bucket["source"] = "gemini_web_live"
        return changed

    for pb in progressbars:
        aria = str(pb.get("aria") or pb.get("aria_label") or "")
        txt = str(pb.get("txt") or pb.get("text") or "")
        combined = f"{aria} {txt}".strip()
        if not combined:
            continue
        scope = "7d" if _WEEKLY_HINT_RE.search(combined) else "5h"
        if not (
            _FIVE_HOUR_HINT_RE.search(combined)
            or _WEEKLY_HINT_RE.search(combined)
            or re.search(r"(?:quota|limit|usage|额度|限额|用量)", combined, re.I)
        ):
            continue
        bucket = weekly if scope == "7d" else five_hour
        raw_now = pb.get("now") if pb.get("now") is not None else pb.get("aria_valuenow")
        raw_max = pb.get("max") if pb.get("max") is not None else pb.get("aria_valuemax")
        try:
            v_now = float(raw_now) if raw_now not in (None, "") else None
            v_max = float(raw_max) if raw_max not in (None, "") else 100.0
        except (TypeError, ValueError):
            v_now, v_max = None, 100.0
        if v_now is not None and v_max > 0:
            bucket["used_pct"] = round(min(100.0, max(0.0, (v_now / v_max) * 100.0)), 1)
            bucket["raw_label"] = sanitize_telemetry_text(combined, max_len=220)
            bucket["source"] = "gemini_web_live"
        _apply_line(combined, force_scope=scope)

    # Section-aware pass for Gemini's official `/usage` page (ZH / JA / EN multi-line layout):
    # ZH: "当前用量 / 已使用 5% / 重置时间：12:14" & "每周限额 / 重置时间：11月29日0:14 / 已使用 4%"
    # JA: "現在の使用量 / 5% 使用中 / 12:14にリセット" & "1 週間の上限 / 4% 使用中"
    for block in dom_texts:
        active_scope: str | None = None
        section_lines_left = 0
        section_parts: dict[str, list[str]] = {"5h": [], "7d": []}
        for raw_ln in str(block or "").splitlines():
            ln = " ".join(raw_ln.split()).strip()
            if not ln:
                continue
            if detected_tier is None and re.search(r"google\s+ai\s+ultra|\bultra\b", ln, re.I):
                detected_tier = "Google AI Ultra"
            if _USAGE_5H_SECTION_RE.match(ln):
                active_scope = "5h"
                section_lines_left = 6
                section_parts["5h"] = [ln]
                continue
            if _USAGE_7D_SECTION_RE.match(ln):
                active_scope = "7d"
                section_lines_left = 6
                section_parts["7d"] = [ln]
                continue
            if _USAGE_SECTION_END_RE.match(ln):
                active_scope = None
                section_lines_left = 0
                continue
            if active_scope is not None and section_lines_left > 0:
                section_lines_left -= 1
                bucket = weekly if active_scope == "7d" else five_hour
                matched_any = False
                upct_m = _USAGE_USED_PCT_RE.search(ln)
                if upct_m and bucket["used_pct"] is None:
                    raw_p = upct_m.group(1) or upct_m.group(2)
                    if raw_p is not None:
                        p_val = float(raw_p)
                        if 0.0 <= p_val <= 100.0:
                            bucket["used_pct"] = round(p_val, 1)
                            bucket["source"] = "gemini_web_live"
                            matched_any = True
                reset_iso, delta_s = _parse_reset_from_text(ln, now=current)
                if reset_iso is not None and bucket["reset_at"] is None:
                    bucket["reset_at"] = reset_iso
                    if active_scope == "7d":
                        bucket["reset_in_hours"] = round((delta_s or 0.0) / 3600.0, 2)
                    else:
                        bucket["reset_in_minutes"] = round((delta_s or 0.0) / 60.0, 1)
                    bucket["source"] = "gemini_web_live"
                    matched_any = True
                if matched_any:
                    section_parts[active_scope].append(ln)
                    bucket["raw_label"] = sanitize_telemetry_text(
                        " · ".join(section_parts[active_scope]), max_len=220
                    )

    for block in dom_texts:
        for line in str(block or "").splitlines():
            _apply_line(line)

    for m_txt in model_items:
        clean_m = sanitize_telemetry_text(" ".join(str(m_txt or "").split()), max_len=220)
        if not clean_m:
            continue
        _apply_line(clean_m)
        if re.search(r"(?:pro|flash|ultra|neon|deep\s*think|carbon|task|任务)", clean_m, re.I):
            pct_m = _PCT_RE.search(clean_m)
            rem_m = _REMAINING_COUNT_RE.search(clean_m)
            reset_iso, _ = _parse_reset_from_text(clean_m, now=current)
            if pct_m or rem_m or reset_iso:
                model_quotas.append(
                    {
                        "label": clean_m[:80],
                        "used_pct": float(pct_m.group(1)) if pct_m else None,
                        "remaining": int(rem_m.group(1) or rem_m.group(2)) if rem_m else None,
                        "reset_at": reset_iso,
                        "raw_label": clean_m,
                    }
                )

    def _walk_rpc(obj: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(obj, dict):
            # Recognize structured quota objects (e.g. {remainingFraction, resetTime})
            rem_frac = obj.get("remainingFraction")
            reset_t = obj.get("resetTime") or obj.get("resetAt")
            if isinstance(rem_frac, (int, float)) and 0.0 <= float(rem_frac) <= 1.0:
                used_pct = round((1.0 - float(rem_frac)) * 100.0, 1)
                reset_ts = _parse_iso_ts(reset_t)
                delta_h = ((reset_ts - current) / 3600.0) if reset_ts is not None else 0.0
                target_b = weekly if delta_h > 12.0 else five_hour
                if target_b["used_pct"] is None:
                    target_b["used_pct"] = used_pct
                    target_b["source"] = "gemini_web_live"
                    target_b["raw_label"] = "RPC remainingFraction"
                if reset_ts is not None and target_b["reset_at"] is None:
                    target_b["reset_at"] = _iso_from_ts(reset_ts)
                    if delta_h > 12.0:
                        target_b["reset_in_hours"] = round(max(0.0, delta_h), 2)
                    else:
                        target_b["reset_in_minutes"] = round(max(0.0, delta_h * 60.0), 1)
            for v in obj.values():
                _walk_rpc(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj[:40]:
                _walk_rpc(item, depth + 1)
        elif isinstance(obj, str) and len(obj) <= 320:
            _apply_line(obj)

    for payload in rpc_payloads:
        _walk_rpc(payload)

    official_found = (
        five_hour["source"] == "gemini_web_live"
        or weekly["source"] == "gemini_web_live"
        or bool(model_quotas)
    )
    return {
        "probed_at": _iso_from_ts(current),
        "probed_ts": round(current, 3),
        "source_surface": source_surface,
        "official_fields_found": official_found,
        "account_tier": detected_tier,
        "five_hour": five_hour,
        "weekly": weekly,
        "model_quotas": model_quotas[:12],
    }


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).astimezone().isoformat(timespec="seconds")


def infer_quota_kind(
    *,
    raw_kind: str | None = None,
    item_id: str | None = None,
    has_image_attachments: bool = False,
    expected_images: int | None = None,
) -> str:
    """Infer canonical quota ``kind`` from item metadata when not explicitly supplied."""
    if raw_kind and raw_kind.strip() in VALID_QUOTA_KINDS:
        return raw_kind.strip()
    ident = (item_id or "").strip().lower()
    if any(tok in ident for tok in ("script", "story", "outline")):
        return "script_batch"
    if ident.startswith(("dy", "ca", "hd", "im", "mx", "inno", "lane", "carousel")):
        return "carousel_task"
    if "seed" in ident:
        return "seed_task"
    if raw_kind in ("chat",):
        return "script_batch"
    if raw_kind in ("harvest",):
        return "harvest"
    if has_image_attachments or (expected_images is not None and expected_images > 0):
        return "anchor_task"
    if ident.startswith("gp") or "anchor" in ident or "paint" in ident:
        return "anchor_task"
    return "anchor_task"


def infer_quota_lane(kind: str, item_id: str | None = None) -> str:
    """Map an event ``kind`` + ``item_id`` to one of the 3 studio production lanes."""
    ident = (item_id or "").strip().lower()
    if kind in ("carousel_task",) or ident.startswith(
        ("dy", "ca", "hd", "im", "mx", "inno", "lane", "carousel")
    ):
        return "innovation_matrix"
    if kind in ("script_batch", "chat") or "script" in ident:
        return "video_script"
    return "video_anchor"


_TASK_CONCURRENCY_LIMIT_BANNER_RE = re.compile(
    r"(?:超出\s*任务\s*上限|超过\s*任务\s*上限|任务(?:数|数量)?\s*(?:已|已达|达到|超过|超出)\s*上限|"
    r"同时运行的?\s*任务\s*(?:已|已达|达到|超出|超过)?\s*上限|活动任务\s*(?:已达|超出|超过)?\s*上限|"
    r"(?:exceeded|reached)\s+(?:the\s+|your\s+)?(?:active\s+|concurrent\s+)?task\s+limit|"
    r"maximum\s+number\s+of\s+(?:active\s+|concurrent\s+|running\s+)?tasks|"
    r"too\s+many\s+(?:active\s+|concurrent\s+|running\s+)?tasks)",
    re.IGNORECASE,
)


def detect_web_quota_banner(
    visible_text: str,
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Passively scan already-read Gemini Web visible text for quota/limit/reset banners.

    Pure string inspection — performs zero DOM clicks or network requests, and strips any
    accidental PII/tokens via ``sanitize_telemetry_text``.
    """
    if not visible_text or not visible_text.strip():
        return None
    current = time.time() if now is None else now
    for raw_line in visible_text.splitlines():
        line = " ".join(raw_line.split()).strip()
        if not line or len(line) > 260:
            continue
        if _TASK_CONCURRENCY_LIMIT_BANNER_RE.search(line):
            continue
        if not _QUOTA_BANNER_LINE_RE.search(line):
            continue
        clean_banner = sanitize_telemetry_text(line, max_len=220)
        if not clean_banner:
            continue

        delta_s = 0.0
        h_match = _RESET_HOURS_RE.search(line)
        m_match = _RESET_MINUTES_RE.search(line)
        if h_match:
            with contextlib.suppress(ValueError):
                delta_s += float(h_match.group(1)) * 3600.0
        if m_match:
            with contextlib.suppress(ValueError):
                delta_s += float(m_match.group(1)) * 60.0

        reset_hint_at = _iso_from_ts(current + delta_s) if delta_s > 0.0 else None
        scope = "7d" if _WEEKLY_HINT_RE.search(line) else "5h"
        is_hard_limit = any(
            kw in line.lower()
            for kw in (
                "reached your",
                "limit reached",
                "quota exceeded",
                "try again",
                "已达上限",
                "额度已用完",
                "达到上限",
            )
        )
        return {
            "banner": clean_banner,
            "detected_at": _iso_from_ts(current),
            "reset_hint_at": reset_hint_at,
            "scope": scope,
            "is_hard_limit": is_hard_limit,
        }
    return None


def _default_profile_quota_entry() -> dict[str, Any]:
    return {
        "target_5h_budget_tasks": DEFAULT_TARGET_5H_BUDGET_TASKS,
        "target_7d_budget_tasks": DEFAULT_TARGET_7D_BUDGET_TASKS,
        "empirical_5h_task_cap": None,
        "empirical_7d_task_cap": None,
        "web_quota_banner": None,
        "web_quota_banner_at": None,
        "reset_hint_at": None,
        "last_429_at": None,
        "live_official_quota": None,
        "events": [],
    }


def _default_ledger_doc() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "updated_at": _iso_from_ts(time.time()),
        "profiles": {},
    }


def _resolve_quota_home(home: Path | None = None) -> Path:
    if home is not None or os.environ.get("GFLOW_CLI_HOME", "").strip():
        return resolve_gemini_home(home)
    default_home = resolve_gemini_home(None)
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        direct_home = Path(local_appdata) / "gflow-cli"
        if direct_home != default_home and (
            (direct_home / QUOTA_LEDGER_FILENAME).is_file()
            or (direct_home / "live_telemetry").is_dir()
            or (direct_home / "gemini_profile_gemini_ultra").is_dir()
        ):
            return direct_home
    return default_home


class GeminiQuotaTracker:
    """Persistent rolling 5h & 7d Gemini Ultra quota tracker & auto-saturator."""

    def __init__(self, *, home: Path | None = None) -> None:
        self._home = _resolve_quota_home(home)
        self.ledger_path = self._home / QUOTA_LEDGER_FILENAME
        self._lock_dir = self._home / "gemini_ledger"
        self.lock_path = self._lock_dir / ".quota.lock"

    @contextlib.contextmanager
    def _locked(self) -> Any:
        self._lock_dir.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(self.lock_path, flags, 0o600)
        try:
            if sys.platform == "win32":
                os.lseek(fd, 0, os.SEEK_SET)
                deadline = time.monotonic() + 10.0
                while True:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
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

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.ledger_path.is_file():
            return _default_ledger_doc()
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _default_ledger_doc()
        if not isinstance(raw, dict):
            return _default_ledger_doc()
        doc = _default_ledger_doc()
        doc.update(cast("dict[str, Any]", raw))
        if not isinstance(doc.get("profiles"), dict):
            doc["profiles"] = {}
        return doc

    def _write_unlocked(self, doc: dict[str, Any], *, now: float | None = None) -> None:
        self._home.mkdir(parents=True, exist_ok=True)
        doc["schema_version"] = 1
        doc["updated_at"] = _iso_from_ts(time.time() if now is None else now)
        unique = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
        tmp_path = self.ledger_path.with_name(f".gemini_quota_ledger.{unique}.tmp")
        payload = json.dumps(doc, ensure_ascii=False, indent=2)
        try:
            tmp_path.write_text(payload, encoding="utf-8")
            for attempt in range(4):
                try:
                    os.replace(tmp_path, self.ledger_path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.03 * (attempt + 1))
        finally:
            with contextlib.suppress(OSError):
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _ensure_profile(doc: dict[str, Any], profile: str) -> dict[str, Any]:
        profiles = cast("dict[str, dict[str, Any]]", doc["profiles"])
        entry = profiles.get(profile)
        if not isinstance(entry, dict):
            entry = _default_profile_quota_entry()
            profiles[profile] = entry
        else:
            defaults = _default_profile_quota_entry()
            for k, v in defaults.items():
                entry.setdefault(k, v)
            if not isinstance(entry.get("events"), list):
                entry["events"] = []
        return entry

    @staticmethod
    def _prune_old_events(events: list[dict[str, Any]], *, now: float) -> list[dict[str, Any]]:
        cutoff = now - RETENTION_SECONDS
        kept: list[dict[str, Any]] = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            try:
                ts = float(ev.get("ts") or 0.0)
            except (TypeError, ValueError):
                continue
            if ts >= cutoff:
                kept.append(ev)
        kept.sort(key=lambda e: float(e.get("ts") or 0.0))
        return kept

    @staticmethod
    def _count_submitted_tasks_in_window(
        events: Sequence[Mapping[str, Any]], *, now: float, window_s: float
    ) -> int:
        cutoff = now - window_s
        return sum(
            1
            for ev in events
            if float(ev.get("ts") or 0.0) >= cutoff
            and str(ev.get("kind") or "") != "harvest"
            and int(ev.get("exit_code") or 0) == 0
        )

    def update_budgets(
        self,
        profile: str = DEFAULT_GEMINI_PROFILE,
        *,
        target_5h_budget_tasks: int | None = None,
        target_7d_budget_tasks: int | None = None,
        clear_banner: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Update configurable 5h / 7d task budgets and return fresh snapshot."""
        validated = validate_gemini_profile_name(profile)
        current = time.time() if now is None else now
        with self._locked():
            doc = self._read_unlocked()
            entry = self._ensure_profile(doc, validated)
            if target_5h_budget_tasks is not None:
                entry["target_5h_budget_tasks"] = max(1, min(int(target_5h_budget_tasks), 2000))
            if target_7d_budget_tasks is not None:
                entry["target_7d_budget_tasks"] = max(1, min(int(target_7d_budget_tasks), 20000))
            if clear_banner:
                entry["web_quota_banner"] = None
                entry["web_quota_banner_at"] = None
                entry["reset_hint_at"] = None
            self._write_unlocked(doc, now=current)
        return self.get_quota_snapshot(validated, now=current)

    @property
    def force_probe_flag_path(self) -> Path:
        return self._home / "live_telemetry" / ".force_quota_probe"

    def should_piggyback_probe(
        self,
        profile: str = DEFAULT_GEMINI_PROFILE,
        *,
        min_interval_seconds: float = 180.0,
        now: float | None = None,
    ) -> bool:
        """Return True if a forced probe flag exists or last live probe is older than interval."""
        if self.force_probe_flag_path.is_file():
            return True
        validated = validate_gemini_profile_name(profile)
        current = time.time() if now is None else now
        doc = self._read_unlocked()
        profiles = cast("dict[str, dict[str, Any]]", doc.get("profiles") or {})
        entry = profiles.get(validated) or {}
        live_q = entry.get("live_official_quota")
        if not isinstance(live_q, dict):
            return True
        probed_ts = live_q.get("probed_ts")
        if not isinstance(probed_ts, (int, float)):
            probed_ts = _parse_iso_ts(live_q.get("probed_at")) or 0.0
        return (current - float(probed_ts)) >= max(10.0, float(min_interval_seconds))

    def record_live_official_quota(
        self,
        profile: str,
        live_quota: Mapping[str, Any],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist a live Google Gemini quota probe snapshot and clear any forced-probe flag."""
        validated = validate_gemini_profile_name(profile)
        wall_started = time.time()
        current = wall_started if now is None else now
        payload = dict(live_quota)
        payload.setdefault("probed_at", _iso_from_ts(current))
        payload.setdefault("probed_ts", round(current, 3))

        with self._locked():
            doc = self._read_unlocked()
            entry = self._ensure_profile(doc, validated)
            entry["live_official_quota"] = payload
            fh = payload.get("five_hour")
            if isinstance(fh, Mapping):
                if fh.get("raw_label"):
                    entry["web_quota_banner"] = sanitize_telemetry_text(
                        str(fh["raw_label"]), max_len=220
                    )
                    entry["web_quota_banner_at"] = str(payload["probed_at"])
                if fh.get("reset_at"):
                    entry["reset_hint_at"] = str(fh["reset_at"])
                if isinstance(fh.get("limit"), int) and int(fh["limit"]) > 0:
                    entry["empirical_5h_task_cap"] = int(fh["limit"])
            wk = payload.get("weekly")
            if (
                isinstance(wk, Mapping)
                and isinstance(wk.get("limit"), int)
                and int(wk["limit"]) > 0
            ):
                entry["empirical_7d_task_cap"] = int(wk["limit"])
            self._write_unlocked(doc, now=current)
            with contextlib.suppress(OSError):
                if self.force_probe_flag_path.is_file():
                    if self.force_probe_flag_path.stat().st_mtime <= wall_started + 1.0:
                        self.force_probe_flag_path.unlink(missing_ok=True)
        return self.get_quota_snapshot(validated, now=current)

    def record_web_banner(
        self,
        profile: str,
        banner_info: Mapping[str, Any],
        *,
        now: float | None = None,
    ) -> None:
        """Persist a passively detected Gemini Web quota/reset banner & auto-calibrate caps."""
        validated = validate_gemini_profile_name(profile)
        current = time.time() if now is None else now
        clean_banner = sanitize_telemetry_text(str(banner_info.get("banner") or ""), max_len=220)
        if not clean_banner:
            return
        with self._locked():
            doc = self._read_unlocked()
            entry = self._ensure_profile(doc, validated)
            raw_list = cast("list[dict[str, Any]]", entry["events"])
            events = self._prune_old_events(raw_list, now=current)
            entry["events"] = events
            entry["web_quota_banner"] = clean_banner
            entry["web_quota_banner_at"] = str(
                banner_info.get("detected_at") or _iso_from_ts(current)
            )
            if banner_info.get("reset_hint_at"):
                entry["reset_hint_at"] = str(banner_info["reset_hint_at"])

            if bool(banner_info.get("is_hard_limit")):
                scope = str(banner_info.get("scope") or "5h")
                if scope == "7d":
                    used_7d = self._count_submitted_tasks_in_window(
                        events, now=current, window_s=WINDOW_7D_SECONDS
                    )
                    if used_7d > 0:
                        entry["empirical_7d_task_cap"] = used_7d
                else:
                    used_5h = self._count_submitted_tasks_in_window(
                        events, now=current, window_s=WINDOW_5H_SECONDS
                    )
                    if used_5h > 0:
                        entry["empirical_5h_task_cap"] = used_5h
            self._write_unlocked(doc, now=current)

    def record_event(
        self,
        profile: str = DEFAULT_GEMINI_PROFILE,
        *,
        kind: str,
        item_id: str | None = None,
        task_url: str | None = None,
        images_requested: int = 0,
        images_harvested: int = 0,
        exit_code: int = 0,
        model: str | None = None,
        lane: str | None = None,
        event_id: str | None = None,
        timestamp: float | None = None,
        web_quota_banner: str | None = None,
        reset_hint_at: str | None = None,
    ) -> dict[str, Any]:
        """Record a Gemini submission/harvest/429 event idempotently and auto-calibrate on 429."""
        return self.record_events_batch(
            profile,
            [
                {
                    "kind": kind,
                    "item_id": item_id,
                    "task_url": task_url,
                    "images_requested": images_requested,
                    "images_harvested": images_harvested,
                    "exit_code": exit_code,
                    "model": model,
                    "lane": lane,
                    "event_id": event_id,
                    "ts": timestamp,
                    "web_quota_banner": web_quota_banner,
                    "reset_hint_at": reset_hint_at,
                }
            ],
        )

    def record_events_batch(
        self,
        profile: str,
        raw_events: Sequence[Mapping[str, Any]],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record or idempotently backfill multiple Gemini quota events in one locked write."""
        validated = validate_gemini_profile_name(profile)
        current = time.time() if now is None else now
        if not raw_events:
            return {"recorded": 0, "updated": 0}

        recorded = 0
        updated = 0
        with self._locked():
            doc = self._read_unlocked()
            entry = self._ensure_profile(doc, validated)
            raw_list = cast("list[dict[str, Any]]", entry["events"])
            events = self._prune_old_events(raw_list, now=current)

            by_event_id: dict[str, dict[str, Any]] = {}
            by_task_url: dict[str, dict[str, Any]] = {}
            for existing in events:
                eid = str(existing.get("event_id") or "")
                if eid:
                    by_event_id[eid] = existing
                t_url = str(existing.get("task_url") or "")
                if t_url and str(existing.get("kind") or "") != "harvest":
                    by_task_url[t_url] = existing

            for raw in raw_events:
                ev_ts_raw = raw.get("ts") if raw.get("ts") is not None else raw.get("timestamp")
                try:
                    ev_ts = float(ev_ts_raw) if ev_ts_raw is not None else current
                except (TypeError, ValueError):
                    ev_ts = current
                if not math.isfinite(ev_ts) or ev_ts <= 0:
                    ev_ts = current

                clean_id = sanitize_telemetry_text(str(raw.get("item_id") or ""), max_len=96)
                clean_url = sanitize_telemetry_url(str(raw.get("task_url") or ""))
                img_req = max(0, int(raw.get("images_requested") or 0))
                img_harv = max(0, int(raw.get("images_harvested") or 0))
                code = int(raw.get("exit_code") or 0)
                clean_model = (
                    sanitize_telemetry_text(str(raw.get("model") or ""), max_len=48) or None
                )

                canonical_kind = infer_quota_kind(
                    raw_kind=str(raw.get("kind") or "") or None,
                    item_id=clean_id,
                    has_image_attachments=img_req > 0,
                    expected_images=img_req if img_req > 0 else None,
                )
                canonical_lane = (
                    str(raw.get("lane")).strip()
                    if raw.get("lane") in ("video_script", "video_anchor", "innovation_matrix")
                    else infer_quota_lane(canonical_kind, clean_id)
                )

                # Harvest for a known submitted task_url updates images_harvested in place
                if canonical_kind == "harvest" and clean_url and clean_url in by_task_url:
                    parent_ev = by_task_url[clean_url]
                    if img_harv > int(parent_ev.get("images_harvested") or 0):
                        parent_ev["images_harvested"] = img_harv
                    updated += 1
                    continue

                explicit_eid = sanitize_telemetry_text(str(raw.get("event_id") or ""), max_len=140)
                if explicit_eid:
                    eid = explicit_eid
                elif clean_url and canonical_kind != "harvest":
                    eid = f"{canonical_kind}:{clean_url}"
                elif clean_id and ev_ts_raw is not None:
                    # Deterministic key for manifest backfills
                    eid = f"{canonical_kind}:{clean_id}"
                else:
                    eid = f"{canonical_kind}:{clean_id or 'anon'}:{int(ev_ts * 1000)}"

                if eid in by_event_id:
                    existing = by_event_id[eid]
                    if img_harv > int(existing.get("images_harvested") or 0):
                        existing["images_harvested"] = img_harv
                    if img_req > int(existing.get("images_requested") or 0):
                        existing["images_requested"] = img_req
                    if clean_url and not existing.get("task_url"):
                        existing["task_url"] = clean_url
                        by_task_url[clean_url] = existing
                    prev_code = int(existing.get("exit_code") or 0)
                    prev_ts = float(existing.get("ts") or 0.0)
                    if (prev_code != 0 and code == 0) or (ev_ts > prev_ts and code != prev_code):
                        existing["exit_code"] = code
                        if ev_ts >= prev_ts:
                            existing["ts"] = round(ev_ts, 3)
                            existing["iso_time"] = _iso_from_ts(ev_ts)
                    updated += 1
                    continue

                new_ev: dict[str, Any] = {
                    "event_id": eid,
                    "ts": round(ev_ts, 3),
                    "iso_time": _iso_from_ts(ev_ts),
                    "kind": canonical_kind,
                    "lane": canonical_lane,
                    "item_id": clean_id or None,
                    "task_url": clean_url or None,
                    "images_requested": img_req,
                    "images_harvested": img_harv,
                    "exit_code": code,
                    "model": clean_model,
                }
                events.append(new_ev)
                by_event_id[eid] = new_ev
                if clean_url and canonical_kind != "harvest":
                    by_task_url[clean_url] = new_ev
                recorded += 1

                if raw.get("web_quota_banner"):
                    entry["web_quota_banner"] = sanitize_telemetry_text(
                        str(raw["web_quota_banner"]), max_len=220
                    )
                    entry["web_quota_banner_at"] = _iso_from_ts(ev_ts)
                if raw.get("reset_hint_at"):
                    entry["reset_hint_at"] = str(raw["reset_hint_at"])

                if code == 4:
                    entry["last_429_at"] = _iso_from_ts(ev_ts)
                    banner_txt = str(
                        raw.get("web_quota_banner") or entry.get("web_quota_banner") or ""
                    )
                    if _WEEKLY_HINT_RE.search(banner_txt):
                        used_7d = self._count_submitted_tasks_in_window(
                            events, now=ev_ts, window_s=WINDOW_7D_SECONDS
                        )
                        if used_7d > 0:
                            entry["empirical_7d_task_cap"] = used_7d
                    else:
                        used_5h = self._count_submitted_tasks_in_window(
                            events, now=ev_ts, window_s=WINDOW_5H_SECONDS
                        )
                        if used_5h > 0:
                            entry["empirical_5h_task_cap"] = used_5h

            events.sort(key=lambda e: float(e.get("ts") or 0.0))
            entry["events"] = events
            self._write_unlocked(doc, now=current)
        return {"recorded": recorded, "updated": updated}

    def get_quota_snapshot(
        self,
        profile: str = DEFAULT_GEMINI_PROFILE,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Compute rolling 5h & 7d metrics, 30m/daily histograms, recovery schedule & saturator."""
        validated = validate_gemini_profile_name(profile)
        current = time.time() if now is None else now
        doc = self._read_unlocked()
        profiles = cast("dict[str, dict[str, Any]]", doc.get("profiles") or {})
        entry = profiles.get(validated) or _default_profile_quota_entry()
        raw_events = cast("list[dict[str, Any]]", entry.get("events") or [])
        events = [e for e in raw_events if isinstance(e, dict)]

        target_5h = max(
            1, int(entry.get("target_5h_budget_tasks") or DEFAULT_TARGET_5H_BUDGET_TASKS)
        )
        target_7d = max(
            1, int(entry.get("target_7d_budget_tasks") or DEFAULT_TARGET_7D_BUDGET_TASKS)
        )
        emp_5h = entry.get("empirical_5h_task_cap")
        emp_7d = entry.get("empirical_7d_task_cap")
        eff_5h = int(emp_5h) if isinstance(emp_5h, int) and emp_5h > 0 else target_5h
        eff_7d = int(emp_7d) if isinstance(emp_7d, int) and emp_7d > 0 else target_7d

        cutoff_5h = current - WINDOW_5H_SECONDS
        cutoff_7d = current - WINDOW_7D_SECONDS

        events_5h = [e for e in events if cutoff_5h <= float(e.get("ts") or 0.0) <= current + 60.0]
        events_7d = [e for e in events if cutoff_7d <= float(e.get("ts") or 0.0) <= current + 60.0]

        def _img_contrib(ev: Mapping[str, Any]) -> int:
            harv = int(ev.get("images_harvested") or 0)
            req = int(ev.get("images_requested") or 0)
            return max(harv, req)

        sub_5h = [
            e
            for e in events_5h
            if str(e.get("kind") or "") != "harvest" and int(e.get("exit_code") or 0) == 0
        ]
        sub_7d = [
            e
            for e in events_7d
            if str(e.get("kind") or "") != "harvest" and int(e.get("exit_code") or 0) == 0
        ]
        recent_429_5h = [e for e in events_5h if int(e.get("exit_code") or 0) == 4]
        recent_429_15m = [
            e for e in recent_429_5h if (current - float(e.get("ts") or 0.0)) <= 900.0
        ]

        used_tasks_5h = len(sub_5h)
        used_images_5h = sum(_img_contrib(e) for e in events_5h)
        util_5h = round(min(999.9, (used_tasks_5h / max(1, eff_5h)) * 100.0), 1)
        rem_tasks_5h = max(0, eff_5h - used_tasks_5h)
        reset_at_5h: str | None = None
        reset_in_minutes_5h: float | None = None
        source_5h = "empirical_calibrated"

        # Primary-truth override from live official Google quota probe (if fresh & official)
        raw_live_q = entry.get("live_official_quota")
        live_official_out: dict[str, Any] | None = None
        if isinstance(raw_live_q, dict):
            live_official_out = dict(raw_live_q)
            probed_ts_val = live_official_out.get("probed_ts")
            if not isinstance(probed_ts_val, (int, float)):
                probed_ts_val = _parse_iso_ts(live_official_out.get("probed_at")) or 0.0
            probed_age = max(0.0, current - float(probed_ts_val))
            live_official_out["probed_age_seconds"] = round(probed_age, 1)
            fh_live = live_official_out.get("five_hour")
            fh_reset_ts = (
                _parse_iso_ts(fh_live.get("reset_at"))
                if isinstance(fh_live, dict) and fh_live.get("reset_at")
                else None
            )
            fh_expired = (
                (fh_reset_ts is not None and fh_reset_ts <= current)
                or (fh_reset_ts is None and probed_age >= WINDOW_5H_SECONDS)
            )
            if fh_expired:
                live_official_out["five_hour_stale"] = True
            if (
                isinstance(fh_live, dict)
                and fh_live.get("source") == "gemini_web_live"
                and not fh_expired
            ):
                # Add local tasks submitted after probed_ts so live metrics stay current
                delta_post_probe = sum(
                    1 for e in sub_5h if float(e.get("ts") or 0.0) > float(probed_ts_val)
                )
                if isinstance(fh_live.get("limit"), int) and int(fh_live["limit"]) > 0:
                    eff_5h = int(fh_live["limit"])
                if isinstance(fh_live.get("used"), int):
                    used_tasks_5h = int(fh_live["used"]) + delta_post_probe
                    rem_tasks_5h = max(0, eff_5h - used_tasks_5h)
                    util_5h = round(min(100.0, (used_tasks_5h / max(1, eff_5h)) * 100.0), 1)
                elif isinstance(fh_live.get("remaining"), int):
                    rem_tasks_5h = max(0, int(fh_live["remaining"]) - delta_post_probe)
                    used_tasks_5h = max(0, eff_5h - rem_tasks_5h)
                    util_5h = round(min(100.0, (used_tasks_5h / max(1, eff_5h)) * 100.0), 1)
                elif isinstance(fh_live.get("used_pct"), (int, float)):
                    base_pct = float(fh_live["used_pct"])
                    delta_pct = (delta_post_probe / max(1, eff_5h)) * 100.0
                    util_5h = round(min(100.0, base_pct + delta_pct), 1)
                    used_tasks_5h = int(round((util_5h / 100.0) * eff_5h))
                    rem_tasks_5h = max(0, eff_5h - used_tasks_5h)
                if fh_reset_ts is not None and fh_reset_ts > current:
                    reset_at_5h = str(fh_live["reset_at"])
                    reset_in_minutes_5h = round((fh_reset_ts - current) / 60.0, 1)
                source_5h = "gemini_web_live"

        # Real-time burn rate (tasks/hr over active span in last 60m, fallback 5h average)
        sub_last_1h = [e for e in sub_5h if (current - float(e.get("ts") or 0.0)) <= 3600.0]
        if sub_last_1h:
            earliest_1h = min(float(e.get("ts") or current) for e in sub_last_1h)
            span_hr = max(0.25, (current - earliest_1h) / 3600.0)
            burn_rate_hr = round(len(sub_last_1h) / span_hr, 1)
        else:
            burn_rate_hr = round(used_tasks_5h / 5.0, 1)
        if reset_in_minutes_5h is not None and reset_in_minutes_5h > 0.0:
            ideal_burn_rate_hr = round(rem_tasks_5h / max(0.25, reset_in_minutes_5h / 60.0), 1)
        else:
            ideal_burn_rate_hr = round(eff_5h / 5.0, 1)

        # 10 x 30m buckets across [current - 5h, current]
        buckets_30m: list[dict[str, Any]] = []
        for idx in range(10):
            b_start = cutoff_5h + idx * BUCKET_30M_SECONDS
            b_end = b_start + BUCKET_30M_SECONDS
            dt_start = datetime.fromtimestamp(b_start, tz=UTC).astimezone()
            dt_end = datetime.fromtimestamp(b_end, tz=UTC).astimezone()
            b_sub = [
                e
                for e in sub_5h
                if (b_start <= float(e.get("ts") or 0.0) < b_end)
                or (idx == 9 and float(e.get("ts") or 0.0) >= b_start)
            ]
            b_all = [
                e
                for e in events_5h
                if (b_start <= float(e.get("ts") or 0.0) < b_end)
                or (idx == 9 and float(e.get("ts") or 0.0) >= b_start)
            ]
            buckets_30m.append(
                {
                    "bucket_index": idx,
                    "start_at": dt_start.isoformat(timespec="seconds"),
                    "end_at": dt_end.isoformat(timespec="seconds"),
                    "start_iso": dt_start.isoformat(timespec="seconds"),
                    "end_iso": dt_end.isoformat(timespec="seconds"),
                    "label": f"{dt_start.strftime('%H:%M')}-{dt_end.strftime('%H:%M')}",
                    "tasks": len(b_sub),
                    "images": sum(_img_contrib(e) for e in b_all),
                    "video_script": sum(
                        1 for e in b_sub if str(e.get("lane")) == "video_script"
                    ),
                    "video_anchor": sum(
                        1 for e in b_sub if str(e.get("lane")) == "video_anchor"
                    ),
                    "innovation_matrix": sum(
                        1 for e in b_sub if str(e.get("lane")) == "innovation_matrix"
                    ),
                }
            )

        # Sliding-window recovery schedule: when each non-empty 30m bucket ages past +5h
        recovery_schedule: list[dict[str, Any]] = []
        for idx, b in enumerate(buckets_30m):
            if int(b["tasks"]) <= 0:
                continue
            b_end_ts = cutoff_5h + (idx + 1) * BUCKET_30M_SECONDS
            frees_ts = b_end_ts + WINDOW_5H_SECONDS
            in_min = round(max(0.0, (frees_ts - current) / 60.0), 1)
            recovery_schedule.append(
                {
                    "frees_at": _iso_from_ts(frees_ts),
                    "in_minutes": in_min,
                    "tasks_freed": int(b["tasks"]),
                    "images_freed": int(b["images"]),
                }
            )

        if recent_429_15m:
            status_5h = "cooldown_429"
        elif util_5h >= 96.0:
            status_5h = "near_cap"
        elif util_5h >= 80.0:
            status_5h = "optimal_cruise"
        else:
            status_5h = "under_saturated"

        # 7d metrics & 7 daily stacked buckets
        used_tasks_7d = len(sub_7d)
        used_images_7d = sum(_img_contrib(e) for e in events_7d)
        util_7d = round(min(999.9, (used_tasks_7d / max(1, eff_7d)) * 100.0), 1)
        rem_tasks_7d = max(0, eff_7d - used_tasks_7d)
        reset_at_7d: str | None = None
        reset_in_hours_7d: float | None = None
        source_7d = "empirical_calibrated"
        if isinstance(live_official_out, dict):
            wk_live = live_official_out.get("weekly")
            probed_ts_wk = float(live_official_out.get("probed_ts") or 0.0)
            probed_age_wk = max(0.0, current - probed_ts_wk)
            wk_reset_ts = (
                _parse_iso_ts(wk_live.get("reset_at"))
                if isinstance(wk_live, dict) and wk_live.get("reset_at")
                else None
            )
            wk_expired = (
                (wk_reset_ts is not None and wk_reset_ts <= current)
                or (wk_reset_ts is None and probed_age_wk >= WINDOW_7D_SECONDS)
            )
            if wk_expired:
                live_official_out["weekly_stale"] = True
            if (
                isinstance(wk_live, dict)
                and wk_live.get("source") == "gemini_web_live"
                and not wk_expired
            ):
                delta_post_wk = sum(
                    1 for e in sub_7d if float(e.get("ts") or 0.0) > probed_ts_wk
                )
                if isinstance(wk_live.get("limit"), int) and int(wk_live["limit"]) > 0:
                    eff_7d = int(wk_live["limit"])
                if isinstance(wk_live.get("used"), int):
                    used_tasks_7d = int(wk_live["used"]) + delta_post_wk
                    rem_tasks_7d = max(0, eff_7d - used_tasks_7d)
                    util_7d = round(min(100.0, (used_tasks_7d / max(1, eff_7d)) * 100.0), 1)
                elif isinstance(wk_live.get("remaining"), int):
                    rem_tasks_7d = max(0, int(wk_live["remaining"]) - delta_post_wk)
                    used_tasks_7d = max(0, eff_7d - rem_tasks_7d)
                    util_7d = round(min(100.0, (used_tasks_7d / max(1, eff_7d)) * 100.0), 1)
                elif isinstance(wk_live.get("used_pct"), (int, float)):
                    base_w_pct = float(wk_live["used_pct"])
                    delta_w_pct = (delta_post_wk / max(1, eff_7d)) * 100.0
                    util_7d = round(min(100.0, base_w_pct + delta_w_pct), 1)
                    used_tasks_7d = int(round((util_7d / 100.0) * eff_7d))
                    rem_tasks_7d = max(0, eff_7d - used_tasks_7d)
                if wk_reset_ts is not None and wk_reset_ts > current:
                    reset_at_7d = str(wk_live["reset_at"])
                    reset_in_hours_7d = round((wk_reset_ts - current) / 3600.0, 2)
                source_7d = "gemini_web_live"

        now_local = datetime.fromtimestamp(current, tz=UTC).astimezone()
        monday_start = (now_local - timedelta(days=now_local.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        elapsed_week_s = max(0.0, current - monday_start.timestamp())
        elapsed_week_pct = round(min(100.0, (elapsed_week_s / WINDOW_7D_SECONDS) * 100.0), 1)

        if util_7d >= 95.0:
            pacing_health = "near_weekly_cap"
        elif util_7d > elapsed_week_pct + 20.0:
            pacing_health = "ahead_of_schedule"
        elif util_7d + 10.0 < elapsed_week_pct:
            pacing_health = "plenty_of_headroom"
        else:
            pacing_health = "on_track"

        today_midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        daily_buckets_7d: list[dict[str, Any]] = []
        for day_offset in range(-6, 1):
            d_start = today_midnight + timedelta(days=day_offset)
            d_end = d_start + timedelta(days=1)
            d_s_ts = d_start.timestamp()
            d_e_ts = d_end.timestamp()
            d_sub = [e for e in sub_7d if d_s_ts <= float(e.get("ts") or 0.0) < d_e_ts]
            d_all = [e for e in events_7d if d_s_ts <= float(e.get("ts") or 0.0) < d_e_ts]
            daily_buckets_7d.append(
                {
                    "date": d_start.strftime("%Y-%m-%d"),
                    "iso_date": d_start.strftime("%Y-%m-%d"),
                    "label": d_start.strftime("%m-%d"),
                    "tasks": len(d_sub),
                    "total_tasks": len(d_sub),
                    "images": sum(_img_contrib(e) for e in d_all),
                    "total_images": sum(_img_contrib(e) for e in d_all),
                    "video_script": sum(
                        1 for e in d_sub if str(e.get("lane")) == "video_script"
                    ),
                    "video_anchor": sum(
                        1 for e in d_sub if str(e.get("lane")) == "video_anchor"
                    ),
                    "innovation_matrix": sum(
                        1 for e in d_sub if str(e.get("lane")) == "innovation_matrix"
                    ),
                }
            )

        # Auto-Saturator recommendation for 5h full saturation
        if recent_429_15m or util_5h >= 100.0 or util_7d >= 99.0:
            next_free_m = recovery_schedule[0]["in_minutes"] if recovery_schedule else 15.0
            recommendation = {
                "mode": "cooldown_wait",
                "recommended_preset": "conservative",
                "recommended_tabs": 3,
                "recommended_max_in_flight": 6,
                "recommended_max_burst_10m": 12,
                "recommended_tab_stagger_s": 3.5,
                "reason": (
                    f"5h window saturated or recent 429 cooldown — waiting ~{next_free_m}m "
                    "for sliding-window bucket recovery before bursting again."
                ),
            }
        elif util_5h >= 96.0:
            recommendation = {
                "mode": "gentle_landing",
                "recommended_preset": "conservative",
                "recommended_tabs": 3,
                "recommended_max_in_flight": 6,
                "recommended_max_burst_10m": 16,
                "recommended_tab_stagger_s": 3.5,
                "reason": (
                    f"5h utilization at {util_5h}% (96%-100%) — soft landing to avoid hard 429."
                ),
            }
        elif util_5h >= 80.0:
            recommendation = {
                "mode": "high_cruise",
                "recommended_preset": "high",
                "recommended_tabs": 6,
                "recommended_max_in_flight": 16,
                "recommended_max_burst_10m": 30,
                "recommended_tab_stagger_s": 2.5,
                "reason": (
                    f"5h utilization at {util_5h}% (80%-96%) — cruising at 6 tabs / 16 in-flight."
                ),
            }
        else:
            recommendation = {
                "mode": "turbo_max",
                "recommended_preset": "turbo",
                "recommended_tabs": 10,
                "recommended_max_in_flight": 24,
                "recommended_max_burst_10m": 0,
                "recommended_tab_stagger_s": 1.8,
                "reason": (
                    f"5h utilization {util_5h}% (<80%) with 0 recent 429s — "
                    "full 10-tab / 24-in-flight saturation active."
                ),
            }

        recommendation["recommended_in_flight"] = recommendation["recommended_max_in_flight"]
        est_waves_rem = rem_tasks_7d // max(1, int(recommendation["recommended_tabs"]))
        by_kind_5h = {
            "video_script": sum(1 for e in sub_5h if str(e.get("lane")) == "video_script"),
            "video_anchor": sum(1 for e in sub_5h if str(e.get("lane")) == "video_anchor"),
            "innovation_matrix": sum(
                1 for e in sub_5h if str(e.get("lane")) == "innovation_matrix"
            ),
        }
        by_kind_7d = {
            "video_script": sum(1 for e in sub_7d if str(e.get("lane")) == "video_script"),
            "video_anchor": sum(1 for e in sub_7d if str(e.get("lane")) == "video_anchor"),
            "innovation_matrix": sum(
                1 for e in sub_7d if str(e.get("lane")) == "innovation_matrix"
            ),
        }
        recent_events_out = [
            {
                "timestamp": str(e.get("iso_time") or ""),
                "item_id": e.get("item_id"),
                "kind": e.get("kind"),
                "lane": e.get("lane"),
                "images": _img_contrib(e),
                "exit_code": int(e.get("exit_code") or 0),
                "task_url": e.get("task_url"),
            }
            for e in reversed(events_7d[-25:])
        ]
        if source_5h == "gemini_web_live" or source_7d == "gemini_web_live":
            truth_source = "gemini_web_live"
        elif isinstance(live_official_out, dict) and live_official_out.get("probed_at"):
            truth_source = "gemini_web_probed_empirical"
        else:
            truth_source = "empirical_calibrated"

        return {
            "ok": True,
            "schema_version": 1,
            "profile": validated,
            "ledger_path": str(self.ledger_path),
            "updated_at": str(doc.get("updated_at") or _iso_from_ts(current)),
            "quota_truth_source": truth_source,
            "live_official_quota": live_official_out,
            "web_quota_banner": entry.get("web_quota_banner"),
            "web_quota_banner_at": entry.get("web_quota_banner_at"),
            "reset_hint_at": entry.get("reset_hint_at"),
            "last_429_at": entry.get("last_429_at"),
            "empirical_5h_task_cap": emp_5h,
            "empirical_7d_task_cap": emp_7d,
            "window_5h": {
                "window_seconds": int(WINDOW_5H_SECONDS),
                "source": source_5h,
                "used_tasks": used_tasks_5h,
                "used_images": used_images_5h,
                "target_budget_tasks": target_5h,
                "effective_cap_tasks": eff_5h,
                "utilization_pct": util_5h,
                "remaining_tasks": rem_tasks_5h,
                "reset_at": reset_at_5h,
                "reset_in_minutes": reset_in_minutes_5h,
                "burn_rate_tasks_per_hr": burn_rate_hr,
                "ideal_burn_rate_to_max_5h": ideal_burn_rate_hr,
                "recent_429_count": len(recent_429_5h),
                "status": status_5h,
                "by_kind": by_kind_5h,
                "buckets_30m": buckets_30m,
                "recovery_schedule": recovery_schedule,
            },
            "window_7d": {
                "window_seconds": int(WINDOW_7D_SECONDS),
                "source": source_7d,
                "used_tasks": used_tasks_7d,
                "used_images": used_images_7d,
                "target_budget_tasks": target_7d,
                "effective_cap_tasks": eff_7d,
                "utilization_pct": util_7d,
                "remaining_tasks": rem_tasks_7d,
                "reset_at": reset_at_7d,
                "reset_in_hours": reset_in_hours_7d,
                "elapsed_week_pct": elapsed_week_pct,
                "pacing_health": pacing_health,
                "estimated_waves_remaining": est_waves_rem,
                "by_kind": by_kind_7d,
                "daily_buckets_7d": daily_buckets_7d,
            },
            "auto_saturator_recommendation": recommendation,
            "recent_events": recent_events_out,
        }


def get_quota_snapshot(
    profile: str = DEFAULT_GEMINI_PROFILE,
    *,
    home: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Top-level helper returning the rolling 5h & 7d quota snapshot for ``profile``."""
    return GeminiQuotaTracker(home=home).get_quota_snapshot(profile, now=now)


def record_quota_event(
    profile: str = DEFAULT_GEMINI_PROFILE,
    *,
    home: Path | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Top-level helper recording a single Gemini quota event."""
    return GeminiQuotaTracker(home=home).record_event(profile, **kwargs)
