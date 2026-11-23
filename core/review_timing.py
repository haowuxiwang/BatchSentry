"""复核耗时聚合（纯函数，无 IO）—— 把"省了多少时间"变成可核对的数字。

## 数据来源

- `audit_log`（action=`finding_update`）的 `created_at`：每一次确认/驳回/修正
  都是一条审计事件，时间戳由 `db.audit.insert_audit` 生成，不可由前端伪造。
- `jobs.created_at`：上传时刻（分析尚未开始）。

## 口径（刻意写死，避免报告与复核页各算一套）

- **首条决策距上传**：第一条审计事件 − 上传时刻。回答"上传后多久开始有人
  处理"——含 OCR/LLM 分析等待，因此这是**端到端**可见性指标。
- **决策事件数**：`finding_update` 行数（同一 finding 多次改判各算一次）。
- **决策批次**：把同一秒内的事件并为一批（组级批量裁决会在一秒内写多条，
  按"次"统计会把批量操作误当成大量人工点击）。
- **复核有效时长**：最后一批 − 第一批。
- **每批中位间隔**：相邻批次时间差的中位数（≥2 批才有意义）。
- **平均每条决策**：复核有效时长 / 决策事件数（含批量操作，因此会显著低于
  人工逐条点击的直觉值——这正是"省时"的量化体现）。

一律使用本地时间字符串 `%Y-%m-%d %H:%M:%S`（与全库同口径）；非法/空时间戳
直接忽略，不抛异常。负数间隔（时钟回拨/跨机写入）钳为 0，并在文档中说明。
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

_TS_FMT = "%Y-%m-%d %H:%M:%S"


def _parse_ts(value: object) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, _TS_FMT)
    except ValueError:
        return None


def _median(values: list[int]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def summarize_review_timing(
    event_times: list[str], *, uploaded_at: object = None,
) -> dict:
    """把 `finding_update` 时间戳聚合成复核耗时指标。

    返回字段（无法计算时为 ``None``，**不伪造 0**）：

    - ``decisions`` / ``batches``
    - ``first_decision_lag_s``：上传 → 首条决策（秒）
    - ``review_span_s``：首批 → 末批（秒）
    - ``median_batch_gap_s``：批间中位间隔（秒，≥2 批才有）
    - ``per_decision_s``：复核有效时长 / 决策事件数（秒）
    """
    parsed = [t for t in (_parse_ts(e) for e in event_times) if t is not None]
    decisions = len(parsed)
    batches = sorted(set(parsed))
    if not batches:
        return {
            "decisions": decisions,
            "batches": 0,
            "first_decision_lag_s": None,
            "review_span_s": None,
            "median_batch_gap_s": None,
            "per_decision_s": None,
        }

    first, last = batches[0], batches[-1]
    span = max(0, int((last - first).total_seconds()))
    gaps = [
        max(0, int((b - a).total_seconds()))
        for a, b in zip(batches, batches[1:])
    ]
    upload = _parse_ts(uploaded_at)
    lag = max(0, int((first - upload).total_seconds())) if upload else None
    return {
        "decisions": decisions,
        "batches": len(batches),
        "first_decision_lag_s": lag,
        "review_span_s": span,
        "median_batch_gap_s": _median(gaps) if gaps else None,
        "per_decision_s": round(span / decisions, 1) if decisions else None,
    }


def format_duration(seconds: object) -> str:
    """秒 → 中文时长（``0 秒`` / ``1.5 秒`` / ``3 分 12 秒`` / ``1 小时 05 分``）。"""
    if seconds is None:
        return "—"
    try:
        raw = max(0.0, float(str(seconds)))
    except (TypeError, ValueError):
        return "—"
    total = int(raw)
    if raw < 10 and raw != total:
        # 复核动作常在秒级：1.5 秒 不该被截断成 1 秒（会低估批量裁决耗时）
        return f"{raw:.1f} 秒"
    if total < 60:
        return f"{total} 秒"
    if total < 3600:
        return f"{total // 60} 分 {total % 60} 秒"
    return f"{total // 3600} 小时 {total % 3600 // 60:02d} 分"
