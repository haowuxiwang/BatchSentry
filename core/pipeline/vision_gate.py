"""P1a — Stage 3 定向视觉互证门禁（#159 原型接入产品）。

只对规则层给出的**单格超差结论**（source=rule / rule_id=R3 /
param_out_of_spec / 非 info）做像素互证：渲染该格所在页图，让视觉模型
直读该格，与 OCR 值逐格比对（口径复用 core.vision_crosscheck）：

- 不一致 / 未读出 ⇒ 该 finding 降级 info + guard_reason（待人工核对，
  **不采信任何一方**）—— 降级发生在落库前，severity 统计与置信度同口径。
- 一致 ⇒ 不改（互证不是加分项，只是排除 OCR 误读导致的假超差）。

诚实的边界（与 finding_aggregate / vision_crosscheck 同一纪律）：
- 聚合摘要（多格合并行）不携带 ``_agg_parts`` ⇒ 跳过互证，
  **不从描述文本反推**单元格位置。
- 只送数值格；姓名永不送视觉模型（Round 35 实测硬约束）。
- 未配置（VISION_PROVIDER / VISION_MODEL 缺失或无 Key）⇒ 整体 no-op：
  不读 PDF、不发请求、不写审计。
- 任何失败（渲染/网络/模型）只跳过互证，绝不阻断主流程；页级失败
  不影响其余页。审计写 vision_crosscheck（聚合计数）或
  vision_crosscheck_skipped（失败原因，redact_urls 脱敏）。
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from core.pipeline.state import _audit_log
from core.security import redact_urls

logger = logging.getLogger(__name__)


def _render_page_jpeg(pdf_path: str, page: int) -> bytes:
    """同步渲染一页（在 to_thread 内调用，不阻塞事件循环）。

    每次独立打开 Document，不复用 api/jobs/page_image.py 的进程级缓存 ——
    那是 API 层的锁域，pipeline 跨模块共享会引入新的竞争面。
    """
    import fitz
    with fitz.open(pdf_path) as doc:
        pix = doc[page - 1].get_pixmap(dpi=150)
        return pix.tobytes("jpg")


def _select_candidates(findings: list[dict]) -> list[tuple[dict, dict]]:
    """筛出可互证的单格超差结论，返回 (finding, parts) 对。"""
    from core.rules.finding_aggregate import AGG_PARTS
    out: list[tuple[dict, dict]] = []
    for f in findings:
        if not isinstance(f, dict):
            continue
        if f.get("source") != "rule" or f.get("rule_id") != "R3":
            continue
        if f.get("type") != "param_out_of_spec" or f.get("severity") == "info":
            continue
        parts = f.get(AGG_PARTS)
        if not isinstance(parts, dict):
            # 聚合摘要不携带结构化部件 ⇒ 跳过（不从文本反推位置）
            continue
        raw = parts.get("raw_value")
        if raw is None or str(raw).strip() == "":
            continue
        out.append((f, parts))
    return out


async def run_vision_gate(db, job_id: str, findings: list[dict]) -> None:
    """视觉互证门禁入口 —— 任何异常都不上抛（附属动作不阻断主流程）。"""
    try:
        await _run_vision_gate(db, job_id, findings)
    except Exception as e:
        msg = redact_urls(str(e))[:300]
        logger.warning(f"[{job_id}] 视觉互证门禁跳过：{msg}")
        await _audit_log(
            db, job_id, "vision_crosscheck_skipped",
            json.dumps({"error": msg}, ensure_ascii=False),
        )


async def _run_vision_gate(db, job_id: str, findings: list[dict]) -> None:
    from config import config, load_vision_config
    vcfg = load_vision_config()
    if vcfg is None:
        return
    candidates = _select_candidates(findings)
    if not candidates:
        return

    cursor = await db.execute(
        "SELECT pdf_path FROM jobs WHERE id = ?", (job_id,))
    row = await cursor.fetchone()
    pdf_path = (row["pdf_path"] if row else None) or ""
    if not pdf_path or not Path(pdf_path).exists():
        return

    # 按页分组；critical 页优先（预算截断时先互证最重的结论）
    by_page: dict[int, list[tuple[dict, dict]]] = {}
    for f, parts in candidates:
        pg = parts.get("page")
        if not isinstance(pg, int) or pg < 1:
            continue
        by_page.setdefault(pg, []).append((f, parts))
    if not by_page:
        return
    _rank = {"critical": 0, "warning": 1}

    def _prio(pg: int) -> int:
        return min(_rank.get(str(f.get("severity")), 2) for f, _ in by_page[pg])

    pages = sorted(by_page, key=lambda p: (_prio(p), p))[:vcfg.max_pages]

    from core.vision_crosscheck import (
        AGREE, DISAGREE, UNREADABLE, Cell, crosscheck_cells,
    )
    from llm.client import LLMClient

    # 临时注册互证 provider（复用已注册端点/Key + 独立模型名）。
    # LLMClient 构造时即固化 adapter 配置 ⇒ 构造后立即摘除临时键，
    # 不污染 registry（并发 job 各自构造，互不影响）。
    config["providers"]["_vision_gate"] = vcfg.provider
    try:
        client = LLMClient("_vision_gate")
    finally:
        config["providers"].pop("_vision_gate", None)

    counts = {"agree": 0, "disagree": 0, "unreadable": 0}
    checked_pages: list[int] = []
    for pg in pages:
        items = by_page[pg][:vcfg.max_cells]
        cells: list[Cell] = []
        owner: dict[str, dict] = {}
        for i, (f, parts) in enumerate(items):
            key = f"p{pg}_{i}"
            where = str(parts.get("where") or "")
            ctx = f"参数'{parts.get('subject')}'"
            if where:
                ctx += f" {where}"
            ctx += f"（规格{parts.get('spec')}）"
            # 只送 number 格：姓名/自由文本永不进视觉 prompt
            cells.append(Cell(
                key=key, kind="number",
                ocr_value=str(parts.get("raw_value")), context=ctx,
            ))
            owner[key] = f
        try:
            image = await asyncio.to_thread(_render_page_jpeg, pdf_path, pg)
            result = await crosscheck_cells(
                client, image, cells,
                audit_ctx={"job_id": job_id, "stage": "vision_gate", "page": pg},
            )
        except Exception as e:
            logger.warning(
                f"[{job_id}] 视觉互证 p{pg} 失败（不影响其余页）："
                f"{redact_urls(str(e))[:200]}"
            )
            continue
        checked_pages.append(pg)
        for v in result.verdicts:
            fv = owner.get(v.key)
            if fv is None:
                continue
            if v.status == AGREE:
                counts["agree"] += 1
            elif v.status == DISAGREE:
                counts["disagree"] += 1
                fv["severity"] = "info"
                fv["guard_reason"] = (
                    f"视觉互证不一致（OCR={v.ocr_value} 视觉={v.visual_value}）"
                    f"⇒ 待人工核对，不采信任何一方"
                )
            elif v.status == UNREADABLE:
                counts["unreadable"] += 1
                fv["severity"] = "info"
                fv["guard_reason"] = (
                    "视觉未读出⇒待人工核对（不得据此判定 OCR 正确）"
                )

    if checked_pages:
        await _audit_log(db, job_id, "vision_crosscheck", json.dumps({
            "candidates": len(candidates), "pages": checked_pages,
            **counts, "model": vcfg.provider.model,
        }, ensure_ascii=False))
    else:
        await _audit_log(db, job_id, "vision_crosscheck_skipped", json.dumps({
            "reason": "all_pages_failed", "candidates": len(candidates),
        }, ensure_ascii=False))