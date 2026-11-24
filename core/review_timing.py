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


def summarize_evidence_usage(events: list[dict]) -> dict:
    """证据并排使用情况（W2-4）：回答"点击快 ≠ 判断快"。

    输入为 ``audit_log`` 中 action ∈ ``{evidence_open, finding_update}`` 的
    事件（含 ``finding_id`` / ``created_at``）。口径：

    - ``opens``：去重后"打开过证据"的 finding 数（同一 finding 多次打开算 1）；
    - ``coverage``：裁决时**此前打开过该条证据**的比例（0~1）；
    - ``median_open_to_decision_s``：打开 → 该条裁决的中位间隔（秒）；
    - ``decisions_without_evidence``：未看证据直接裁决的条数 —— 只观察，
      不判错（有些条目看整页更快）。

    不做"打开时间戳晚于裁决"的配对（乱序/批量裁决/时钟回拨），直接忽略；
    负数间隔钳 0，与 ``summarize_review_timing`` 同口径。
    """
    opens: dict[int, datetime] = {}
    decisions: list[tuple[int, datetime]] = []
    for ev in events:
        ts = _parse_ts(ev.get("created_at"))
        if ts is None:
            continue
        raw_fid = ev.get("finding_id")
        if raw_fid is None:
            continue
        try:
            fid = int(raw_fid)
        except (TypeError, ValueError):
            continue
        action = str(ev.get("action") or "")
        if action == "evidence_open":
            # 只记首次打开：多次放大/切换不应拉长"判断耗时"。
            if fid not in opens or ts < opens[fid]:
                opens[fid] = ts
        elif action == "finding_update":
            decisions.append((fid, ts))

    gaps: list[int] = []
    with_evidence = 0
    for fid, decided_at in sorted(decisions, key=lambda pair: pair[1]):
        opened_at = opens.get(fid)
        if opened_at is not None and opened_at <= decided_at:
            with_evidence += 1
            gaps.append(max(0, int((decided_at - opened_at).total_seconds())))

    total = len(decisions)
    return {
        "opens": len(opens),
        "decisions": total,
        "decisions_with_evidence": with_evidence,
        "decisions_without_evidence": total - with_evidence,
        "coverage": round(with_evidence / total, 3) if total else None,
        "median_open_to_decision_s": _median(gaps) if gaps else None,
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
