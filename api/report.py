"""Report API — generate and download Markdown + JSON reports.

缓存策略：报告内容缓存在内存中（FIFO，maxsize=32），key 为 (job_id, findings_count,
last_finding_id)。findings 数量或最后一条 finding id 变化时自动失效。
job 删除时缓存项自然淘汰。

并发安全：_report_cache 用 asyncio.Lock 保护，防止 SSE 请求 + 报告请求并发读写导致
字典迭代器失效或 key 覆盖。
"""
import asyncio
import hashlib
import html
import json
import logging
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse

from db.client import get_db
from db.audit import insert_audit
from core.zh_map import zh_finding_status, zh_job_status, zh_severity
from core.kb.retriever import dedup_refs_for_report

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["report"])


# 缓存：key=(job_id, findings_count, last_finding_id) → markdown 文本
_report_cache: dict[tuple, str] = {}
_report_cache_lock = asyncio.Lock()
_REPORT_CACHE_MAX = 32


async def _audit_report_export(job_id: str, fmt: str, size: int) -> None:
    """报告导出写 audit_log（对抗审查：导出是质量体系事件，此前无留痕）。

    失败不阻断导出（审计是附属动作）。
    """
    try:
        db = await get_db()
        # 单连接上裸 commit 会把**其他协程**未完成事务一并提交（F2）：
        # 审计只写一行，代价很小，必须与写入同处 db_lock 内。
        from core.pipeline import db_lock
        async with db_lock:
            await insert_audit(
                db, job_id, "report_export", detail=f"format={fmt} size={size}",
                operator="local_user",
            )
            await db.commit()
    except Exception as e:
        logger.warning(f"Failed to write report_export audit log: {e}")


async def _load_exemptions(db, job_id: str) -> list[dict]:
    """加载本 job 的 OCR 完整性人工豁免清单（门禁 2 可追溯透出）。

    从 page_cache.ocr_diagnostics.exemption 提取已确认豁免的页，返回按页码
    排序的 [{page, reason, created_at, reasons}]。空列表 = 无豁免记录。
    """
    exemptions: list[dict] = []
    cursor = await db.execute(
        "SELECT page, ocr_diagnostics FROM page_cache "
        "WHERE job_id = ? AND ocr_diagnostics IS NOT NULL",
        (job_id,),
    )
    for r in await cursor.fetchall():
        try:
            diag = json.loads(r["ocr_diagnostics"])
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(diag, dict) and diag.get("exemption"):
            exemptions.append({
                "page": int(r["page"]),
                "reason": diag["exemption"].get("reason", ""),
                "created_at": diag["exemption"].get("created_at", ""),
                "reasons": diag.get("reasons") or [],
            })
    exemptions.sort(key=lambda x: x["page"])
    return exemptions


async def _load_flagged_pages(db, job_id: str) -> set[int]:
    """带完整性警告的页集合（assurance 分层输入，JSON 导出路径用）。

    判据唯一来源是 core.finding_quality.page_is_flagged —— 与复核页
    list_findings 完全一致；Markdown 路径复用其已有的 page_cache 扫描。
    """
    from core.finding_quality import page_is_flagged
    flagged: set[int] = set()
    cursor = await db.execute(
        "SELECT page, structured_json FROM page_cache "
        "WHERE job_id = ? AND structured_json IS NOT NULL",
        (job_id,),
    )
    for r in await cursor.fetchall():
        try:
            sj = json.loads(r["structured_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        if page_is_flagged(sj):
            flagged.add(r["page"])
    return flagged


async def _generate_report_md_cached(job_id: str) -> str:
    """生成 Markdown 报告（带缓存，并发安全）。

    缓存 key 为 (job_id, findings_count, last_finding_id)。
    复核操作改变 findings 时，下次请求会因 key 变化而重新生成。
    """
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    job = await cursor.fetchone()
    if not job:
        raise HTTPException(404, "Job not found")

    cursor = await db.execute(
        "SELECT * FROM findings WHERE job_id = ? ORDER BY page, "
        "CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 WHEN 'info' THEN 2 END, id",
        (job_id,),
    )
    findings = [dict(r) for r in await cursor.fetchall()]

    cursor = await db.execute(
        "SELECT total_pages FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,)
    )
    row = await cursor.fetchone()
    # 总页数以 jobs.total_pages 为准（OCR 时写入的物理页数，P1-4 保证
    # 缺页时也保持物理页数）；page_cache 行数可能因 OCR 失败而偏少，
    # 旧实现用它导致报告页数比真实 PDF 少（GMP 报告信息失真）。
    total_pages = row["total_pages"] if row and row["total_pages"] else 0
    if not total_pages:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM page_cache WHERE job_id = ?", (job_id,)
        )
        _count_row = await cursor.fetchone()
        assert _count_row is not None, "COUNT(*) 必返回一行"
        total_pages = _count_row[0]

    # 缓存 key 的构成见后段 `cache_key`（对抗审查 R84 第二十四批：改为对
    # **渲染输入**取内容摘要）。此处不再单独算 last_id / status_hash —— 二者
    # 已被「整体 findings 摘要」覆盖；P1-A 的历史教训保留在 `cache_key` 注释。

    # 生成报告（在锁外执行，避免长时间持锁）
    exemptions = await _load_exemptions(db, job_id)
    # round-23 C：复核反馈统计（纯函数聚合已载入的 findings 行 —
    # 缓存 key 的 status_hash 已含 (id,status) 对，裁决变化自动失效）
    from api.review import _review_stats_from_rows
    review_stats = _review_stats_from_rows(findings)
    # p19 配套：复核耗时（审计时间戳聚合，纯函数 core.review_timing）
    review_timing = await _load_review_timing(db, job_id, findings, job)
    # 对抗审查 P1：零 findings ≠ 全部合规。OCR 全空页/分析缺失时 job 照样
    # 终态 review，旧报告输出"✅ 无需人工复核"= 静默合规通过假象。
    # 报告头部与汇总必须声明 OCR 覆盖情况，供复核者判定可信度。
    empty_pages = 0
    unanalyzed_pages = 0
    # N2 导出分层：页完整性警告集合（与复核页 list_findings 同一 core 判据），
    # 复用同一次 page_cache 扫描，不为分层再多打一次全表查询。
    flagged_pages: set[int] = set()
    from core.finding_quality import page_is_flagged
    pc = await db.execute(
        "SELECT page, structured_json FROM page_cache WHERE job_id = ?", (job_id,)
    )
    for r in await pc.fetchall():
        sj_raw = r["structured_json"]
        if not sj_raw:
            unanalyzed_pages += 1
            continue
        try:
            sj = json.loads(sj_raw)
        except json.JSONDecodeError:
            unanalyzed_pages += 1
            continue
        if isinstance(sj, dict) and sj.get("_ocr_empty"):
            empty_pages += 1
        if page_is_flagged(sj):
            flagged_pages.add(r["page"])
    # N2 导出分层：读时附加 tier / assurance（与 api/review.py 同一实现，
    # 徽章只是建议，不改 finding.status）。附加后的字段随 findings 进入
    # 渲染输入摘要 ⇒ 页警告变化时缓存自动失效，无需再单列 flagged_pages。
    from core.finding_quality import attach_review_tier, attach_assurance
    attach_review_tier(findings)
    attach_assurance(findings, flagged_pages)
    # 缓存 key = **渲染输入的内容摘要**（对抗审查 R84 第二十四批）。
    #
    # 旧 key = (job_id, findings 数量, last_id, status_hash, 豁免**规模**)，
    # 但 `_generate_markdown` 还消费：job 级元数据（status / 页数 / stage*_ms /
    # 时间戳 / 文件名）、页面覆盖计数（empty_pages / unanalyzed_pages）、豁免
    # **内容**。这些都能在 findings **不变**时改变 —— 例：job 终态含 1 页未完成
    # 分析且 0 findings，用户 retry（status≠review ⇒ 不清 findings、不重置
    # structured_json）⇒ Stage 2 重新分析该页成功 ⇒ unanalyzed_pages 1→0、
    # findings 仍 0 ⇒ 旧 key 逐项相同 ⇒ report.md 静默返回**过期**内容
    # （GMP 场景下携带过期的覆盖声明）。这与项目此前已修的 P1-A（同状态二次
    # 修正后报告仍返回旧文本）**同源**：缓存 key 未覆盖**全部**渲染输入。
    #
    # 修法：对**恰好传给 `_generate_markdown` 的输入**取 SHA-256 摘要 ⇒ 任何
    # 输入变化都使 key 失效（不会漏；代价仅是极端情况下多一次重算，远小于
    # 静默返回过期报告的风险）。P1-A 的 corrected_text/reviewer_note 教训已由
    # 「整体 findings 摘要」天然覆盖。

    # #148：失败页清单也参与渲染（头部 + 汇总），因此**必须进缓存 key**。
    # 用 `api/jobs/status._parse_failed_pages` 这个单一实现：NULL/非法 → None
    # （不伪造 `[]` —— `[]` 是"确认零失败页"的断言，两者在 GMP 审阅下含义不同）。
    from api.jobs.status import _parse_failed_pages
    failed_pages = _parse_failed_pages(job["failed_pages"])

    def _render_input_digest() -> str:
        h = hashlib.sha256()
        for part in (
            (job["filename"], job["status"], job["total_pages"],
             job["stage1_ms"], job["stage2_ms"], job["stage3_ms"],
             job["created_at"], job["finished_at"],
             # #148：`error_message` 是新增渲染输入（头部"失败原因"行）。
             # ⚠️ 这里**不**再放 `job["failed_pages"]`：渲染用的是下面那份
             # **解析后**的 `failed_pages`，同一输入进摘要两次会让"删掉其中
             # 一处"的变异看起来被抓住、实际只是冗余项 —— R123 的 M12 第一版
             # 就是这么 MISSED 的。摘要只取**恰好传给渲染的东西**。
             job["error_message"]),
            findings,
            exemptions,
            total_pages,
            empty_pages,
            unanalyzed_pages,
            failed_pages,
            review_stats,
            review_timing,
        ):
            h.update(repr(part).encode("utf-8", "replace"))
            h.update(b"\x1f")
        return h.hexdigest()

    cache_key = (job_id, _render_input_digest())

    # 并发安全：用锁保护字典读写
    async with _report_cache_lock:
        if cache_key in _report_cache:
            logger.info(f"[{job_id}] Report.md cache hit (findings={len(findings)})")
            return _report_cache[cache_key]

    # 生成报告（在锁外执行，避免长时间持锁）
    md = _generate_markdown(dict(job), findings, total_pages, exemptions,
                            empty_pages=empty_pages,
                            unanalyzed_pages=unanalyzed_pages,
                            review_stats=review_stats,
                            review_timing=review_timing,
                            failed_pages=failed_pages)

    # 写入缓存，清理超出的项
    async with _report_cache_lock:
        _report_cache[cache_key] = md
        if len(_report_cache) > _REPORT_CACHE_MAX:
            # 简单 FIFO 淘汰：删除最早插入的 key
            oldest = next(iter(_report_cache))
            del _report_cache[oldest]

    logger.info(
        f"[{job_id}] Report.md generated and cached: {len(findings)} findings, {len(md)} chars"
    )
    return md


@router.get("/jobs/{job_id}/report.md", response_class=PlainTextResponse)
async def download_report_md(job_id: str, request: Request = None):
    """Generate and return Markdown report (cached)."""
    # P2-1: GET 读端点守卫统一
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    md = await _generate_report_md_cached(job_id)
    await _audit_report_export(job_id, "md", len(md))
    return PlainTextResponse(md, media_type="text/markdown")


@router.get("/jobs/{job_id}/report.json")
async def download_report_json(job_id: str, request: Request = None):
    """Return structured JSON report with job metadata + findings.

    Phase 3 fix: include job field (filename/status/total_pages/stages) so
    downstream consumers (e.g. E2E test, external integrations) can identify
    the job without a separate API call.
    """
    # P2-1: GET 读端点守卫统一
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    job = await cursor.fetchone()
    if not job:
        raise HTTPException(404, "Job not found")

    cursor = await db.execute(
        "SELECT * FROM findings WHERE job_id = ? ORDER BY page, "
        "CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 WHEN 'info' THEN 2 END, "
        "CASE COALESCE(source, 'rule') WHEN 'rule' THEN 0 "
        "WHEN 'llm_fallback' THEN 1 WHEN 'llm_page' THEN 2 "
        "WHEN 'llm_cross' THEN 3 ELSE 4 END, id",
        (job_id,),
    )
    findings = [dict(r) for r in await cursor.fetchall()]
    exemptions = await _load_exemptions(db, job_id)
    # N2 导出分层：与复核页同一 core 判据（tier + assurance 读时推导），
    # 下游不必再按 source/evidence_strength 自己猜分层。
    from core.finding_quality import (
        attach_review_tier, attach_assurance, assurance_counts, tier_counts,
    )
    attach_review_tier(findings)
    attach_assurance(findings, await _load_flagged_pages(db, job_id))
    # round-23 C：复核反馈统计随 JSON 报告导出（下游做规则阈值调优分析）
    from api.review import _review_stats_from_rows
    review_stats = _review_stats_from_rows(findings)
    # 复核耗时：与 Markdown 报告同一口径（audit_log 时间戳 + 上传时刻）
    review_timing = await _load_review_timing(db, job_id, findings, job)
    logger.info(f"[{job_id}] Report.json generated: {len(findings)} findings, {len(exemptions)} exemptions")
    # #148：GMP 导出件必须自带"这份报告覆盖了什么、缺了什么"。原先 job 块只有
    # status/页数/耗时 ⇒ 下游拿到一份 status=partial_review 的报告，无从知道
    # 哪几页没跑成、为什么，只能回查 API 或数据库 —— 而导出件一旦离机就没有
    # 数据库了。三个字段的口径：
    #   · pages_analyzed —— 复用 `api/jobs/status._count_analyzed_pages`
    #     （排除 `_parse_error` 占位页），**不**在这里另写一份 SQL；
    #   · failed_pages   —— `_parse_failed_pages` 解析（NULL → None，不伪造 []）；
    #   · error_message  —— 任务级原因（页级原因在 findings/页诊断里）。
    from api.jobs.status import _count_analyzed_pages, _parse_failed_pages
    pages_analyzed = await _count_analyzed_pages(db, job_id)
    # B12-2：JSON 导出同样透出分流结果（每条带 needs_manual_check + 独立计数），
    # 下游不必再自己按 evidence_strength 猜（字段语义唯一来源在 core）。
    from core.finding_quality import needs_manual_check
    for f in findings:
        f["needs_manual_check"] = needs_manual_check(f)
    manual_check_count = sum(1 for f in findings if f["needs_manual_check"])
    await _audit_report_export(job_id, "json", len(findings))
    return {
        # v9: 对外 JSON 报告加版本字段 —— 后续列演进（如 kb_refs）时
        # 下游消费者可据此分支，避免 SELECT * 直出的静默漂移。
        # #148 新增三个 job 字段属**增量**（不改既有键的语义），故不升版本；
        # 下游按"键是否存在"分支即可。
        "schema_version": 1,
        "job": {
            "id": job["id"],
            "filename": job["filename"],
            "status": job["status"],
            "total_pages": job["total_pages"],
            "pages_analyzed": pages_analyzed,
            "failed_pages": _parse_failed_pages(job["failed_pages"]),
            "error_message": job["error_message"],
            "stage1_ms": job["stage1_ms"],
            "stage2_ms": job["stage2_ms"],
            "stage3_ms": job["stage3_ms"],
            "created_at": job["created_at"],
            "finished_at": job["finished_at"],
        },
        "findings": findings,
        "count": len(findings),
        "manual_check_count": manual_check_count,
        # N2：三层保障计数 + 来源分级（与复核页 assurance_counts/tier_counts
        # 同口径；增量键，不升 schema_version，下游按键存在分支即可）。
        "assurance_counts": assurance_counts(findings),
        "tier_counts": tier_counts(findings),
        "ocr_exemptions": exemptions,
        "review_stats": review_stats,
        "review_timing": review_timing,
    }


def _append_manual_check_section(lines: list[str], manual: list[dict], esc) -> None:
    """B12-2：追加「需人工核对」章节（证据不足/未识别到，**不删除**）。

    与主清单分离展示：这些条目说的是"系统没读到/读不清"，不是"记录有缺陷"。
    放在报告附录里保证条目不丢（防假删），同时不污染主问题清单的结论。
    """
    lines.append("---")
    lines.append("")
    lines.append("## 需人工核对（证据不足 / 未识别到）")
    lines.append("")
    lines.append(
        "> 以下条目**不计入主问题清单**：系统未能从 OCR 结果确认签名/勾选的真实"
        "状态（手写漏识别、手绘勾选无法判读等）。请对照 PDF 原页逐条核对后"
        "再判定是否构成缺陷。"
    )
    lines.append("")
    for f in manual:
        lines.append(
            f"- **第{f['page']}页** | `{esc(f['type'])}` "
            f"{esc(zh_finding_status(f['status']))}"
        )
        lines.append(f"  - {esc(f['description'])}")
        if f.get("ocr_text"):
            lines.append(f"  - OCR原文: `{esc(f['ocr_text'][:100])}`")
        lines.append("")


def _append_assurance_section(
    lines: list[str], counts: dict, tiers: dict, auto_items: list[dict], esc,
) -> None:
    """N2：复核保障分层章节（与复核页同一 core 判据，读时推导）。

    导出此前只有 findings 清单，丢失了"免复核 / 建议采纳 / 需复核"分层 ——
    下游拿到报告无从知道哪些结论可抽检、哪些必须逐条复核。绿色通过清单
    只列 auto 层（确定性规则 + OCR 证据 + 金标校准 sufficient）；徽章是
    建议不是自动放行，最终裁决仍以人工复核为准。
    """
    lines.append("---")
    lines.append("")
    lines.append("## 复核保障分层")
    lines.append("")
    lines.append(
        f"- **免复核（auto）**: {counts['auto']} 条 · "
        f"**建议采纳（suggest）**: {counts['suggest']} 条 · "
        f"**需复核（manual）**: {counts['manual']} 条"
    )
    lines.append(
        f"- 来源分级: 规则命中 {tiers.get('rule', 0)} 条 · "
        f"LLM 辅助 {tiers.get('llm', 0)} 条"
    )
    lines.append("")
    lines.append(
        "> 分层与复核页同口径，由金标校准快照推导（校准不足一律降为"
        "「建议采纳/需复核」，fail-closed）。「免复核」仅是抽检建议，"
        "不改变条目状态，最终裁决以人工复核为准。"
    )
    lines.append("")
    if auto_items:
        lines.append("### 绿色通过清单（免复核层，建议抽检）")
        lines.append("")
        for f in auto_items:
            rule = f" | 规则 `{esc(f['rule_id'])}`" if f.get("rule_id") else ""
            lines.append(
                f"- **第{f['page']}页** | `{esc(f['type'])}` "
                f"{zh_finding_status(f['status'])}{rule}"
            )
            lines.append(f"  - {esc(f['description'])}")
        lines.append("")


def _append_exemption_section(lines: list[str], exemptions: list[dict], esc) -> None:
    """门禁 2：在报告中追加 OCR 完整性豁免清单章节。"""
    lines.append("---")
    lines.append("")
    lines.append("## OCR 完整性豁免（人工已核对原图）")
    lines.append("")
    for ex in exemptions:
        lines.append(
            f"- **第{ex['page']}页** | {esc(ex['created_at'])} | "
            f"原因: {esc(ex['reason'])}"
        )
        if ex.get("reasons"):
            lines.append(f"  - 原始完整性原因: {esc('；'.join(ex['reasons']))}")
    lines.append("")


def _append_review_stats_section(lines: list[str], stats: dict, esc) -> None:
    """round-23 C：复核反馈统计章节（确认/驳回率 + 高频驳回类型 +
    按来源驳回率）— 复核数据回流报告，反哺规则阈值调优。"""
    from core.zh_map import zh_finding_type as _zh_type

    lines.append("---")
    lines.append("")
    lines.append("## 复核反馈统计")
    lines.append("")
    lines.append(
        f"- **已裁决**: {stats['adjudicated']}/{stats['total']} 条"
        f"（确认 {stats['by_status']['confirmed']} · 驳回 "
        f"{stats['by_status']['rejected']} · 修正 "
        f"{stats['by_status']['corrected']} · 待复核 {stats['pending']}）"
    )
    if stats["adjudicated"]:
        lines.append(
            f"- **确认率**: {stats['confirm_rate'] * 100:.1f}% · "
            f"**驳回率**: {stats['reject_rate'] * 100:.1f}%"
        )
    else:
        lines.append("- 尚无已裁决条目（确认率/驳回率待复核后统计）。")
    if stats["top_rejected_types"]:
        lines.append("")
        lines.append("### 高频驳回类型")
        lines.append("")
        for t in stats["top_rejected_types"]:
            lines.append(
                f"- {esc(_zh_type(t['type']))}"
                f"（`{esc(t['type'])}`）: {t['count']} 条"
                f"（占驳回 {t['share'] * 100:.1f}%）"
            )
    if stats["by_source"]:
        lines.append("")
        lines.append("### 按来源驳回率（规则阈值调优信号）")
        lines.append("")
        for s in stats["by_source"]:
            flag = " ⚠️ 驳回率偏高，建议核查该层阈值/提示词" if (
                s["reject_rate"] > 0.5 and s["total"] >= 4
            ) else ""
            lines.append(
                f"- `{esc(s['source'])}`: {s['total']} 条中驳回 "
                f"{s['rejected']} 条（{s['reject_rate'] * 100:.1f}%，"
                f"待复核 {s['pending']}）{flag}"
            )
    # v21 决策回流：规则级精确率（confirmed / 已裁决）。这是"哪条规则在
    # 制造噪声"的直接答案；未归属行（LLM/历史/聚合）单列，不混入规则分母。
    by_rule = stats.get("by_rule") or []
    decided_rules = [r for r in by_rule if r.get("decided")]
    if decided_rules:
        lines.append("")
        lines.append("### 按规则精确率（决策回流）")
        lines.append("")
        for r in decided_rules:
            rid = r.get("rule_id") or "unattributed"
            desc = r.get("rule_desc") or ""
            name = f"`{esc(rid)}`" if rid != "unattributed" else "未归属"
            if desc:
                name += f" {esc(desc)}"
            flag = " ⚠️ 精确率偏低，建议核查该规则判据/阈值" if (
                r["precision"] < 0.5 and r["decided"] >= 2
            ) else ""
            lines.append(
                f"- {name}: 精确率 {r['precision'] * 100:.1f}%"
                f"（确认 {r['confirmed']} / 驳回 {r['rejected']} / "
                f"修正 {r['corrected']}，共 {r['total']} 条，"
                f"待复核 {r['pending']}）{flag}"
            )
    lines.append("")


async def _load_review_timing(db, job_id: str, findings: list[dict], job) -> dict:
    """复核耗时 / 证据使用 / 页驻留 / 族覆盖 —— 两个报告端点共用一套口径。

    事件全部来自 `audit_log`（时间戳由服务端生成，前端不可伪造）：
    `finding_update` / `evidence_open` / `page_view`。
    """
    from core.review_timing import (
        summarize_evidence_usage, summarize_family_timing,
        summarize_page_dwell, summarize_review_timing,
    )
    cursor = await db.execute(
        "SELECT action, finding_id, detail, created_at FROM audit_log "
        "WHERE job_id = ? AND action IN "
        "('finding_update', 'evidence_open', 'page_view') ORDER BY created_at",
        (job_id,),
    )
    events = [dict(r) for r in await cursor.fetchall()]
    timing = summarize_review_timing(
        [e["created_at"] for e in events if e["action"] == "finding_update"],
        uploaded_at=job["created_at"],
    )
    # W2-4：证据并排查看率 / 打开→裁决间隔（"点击快 ≠ 判断快"）。
    timing["evidence"] = summarize_evidence_usage(events)
    # 每页有效驻留；族摘要"一次裁决覆盖几条证据"（证明折叠真的省了点击）。
    timing["page_dwell"] = summarize_page_dwell(events)
    timing["family"] = summarize_family_timing(events, findings)
    return timing


def _append_review_timing_section(
    lines: list[str], timing: dict | None, stats: dict, esc,
) -> None:
    """复核耗时（p19 配套）：用审计时间戳量化"人工复核到底花了多久"。

    只展示**可核对**的数字（事件来自 `audit_log`，时间戳不可由前端伪造）；
    没有决策事件时整节省略 —— 不输出"0 分钟"这种会被误读成"已复核"的字。
    """
    if not timing or not timing.get("batches"):
        return
    from core.review_timing import format_duration

    lines.append("")
    lines.append("### 复核耗时（由审计时间戳聚合）")
    lines.append("")
    if timing.get("first_decision_lag_s") is not None:
        lines.append(
            f"- **首条决策距上传**: {format_duration(timing['first_decision_lag_s'])}"
            "（含 OCR/分析等待，属端到端可见性）"
        )
    lines.append(
        f"- **决策事件**: {timing['decisions']} 次，"
        f"分 {timing['batches']} 批（同一秒的批量裁决计 1 批；"
        f"已裁决 {stats.get('adjudicated', 0)} 条）"
    )
    if timing.get("review_span_s") is not None:
        lines.append(
            f"- **复核有效时长**: {format_duration(timing['review_span_s'])}"
            "（首批决策 → 末批决策）"
        )
    if timing.get("median_batch_gap_s") is not None:
        lines.append(
            f"- **批间中位间隔**: {format_duration(timing['median_batch_gap_s'])}"
        )
    if timing.get("per_decision_s") is not None:
        lines.append(
            f"- **平均每条决策**: {format_duration(timing['per_decision_s'])}"
            "（含组级批量裁决；用于对比人工逐条翻页核对）"
        )
    # 页驻留 / 族覆盖：回答"折叠到底替人省了多少逐条核对"。
    dwell = timing.get("page_dwell") or {}
    if dwell.get("median_dwell_s") is not None:
        lines.append(
            f"- **每页中位驻留**: {format_duration(dwell['median_dwell_s'])}"
            f"（停留超过 {format_duration(dwell.get('capped_s'))} 视为离开，不计入）"
        )
    fam = timing.get("family") or {}
    if fam.get("decisions"):
        lines.append(
            f"- **族摘要裁决覆盖**: {fam['decisions']} 次裁决覆盖 "
            f"{fam['covered']} 条证据（平均每次 {fam['per_decision']} 条）"
        )
    # W2-4：只有真正用过证据并排才输出 —— 不把"功能未使用"写成噪声。
    ev = timing.get("evidence") or {}
    if ev.get("opens"):
        lines.append(
            f"- **证据并排查看**: {ev['opens']} 条"
            f"（裁决时已查看证据 {ev.get('decisions_with_evidence', 0)}"
            f"/{ev.get('decisions', 0)} 条）"
        )
        if ev.get("median_open_to_decision_s") is not None:
            lines.append(
                f"- **打开证据 → 裁决中位间隔**: "
                f"{format_duration(ev['median_open_to_decision_s'])}"
                "（衡量判断速度，不是点击速度）"
            )
        if ev.get("decisions_without_evidence"):
            lines.append(
                f"- **未看证据直接裁决**: "
                f"{ev['decisions_without_evidence']} 条（仅观察，不判错）"
            )
    lines.append("")


def _job_field(job, key):
    """从 job 行取字段，缺失时返回 None。

    `_generate_markdown` 既收到 aiosqlite 的 Row（缺列抛 `IndexError`），
    也被单元测试用 dict 直调（缺键抛 `KeyError`）—— 两种都要能取。
    """
    try:
        return job[key]
    except (KeyError, IndexError):
        return None


def _coverage_gap_text(empty_pages: int, unanalyzed_pages: int,
                       failed_pages: list[int] | None) -> str:
    """覆盖缺口的统一文案（头部与汇总两处必须逐字一致，否则读者要自己对齐）。"""
    parts = []
    if empty_pages:
        parts.append(f"{empty_pages} 页 OCR 内容为空")
    if unanalyzed_pages:
        parts.append(f"{unanalyzed_pages} 页未完成分析")
    if failed_pages:
        parts.append(f"{len(failed_pages)} 页分析失败")
    return "，".join(parts)


def _generate_markdown(job: dict, findings: list[dict], total_pages: int,
                       exemptions: list[dict] | None = None,
                       empty_pages: int = 0,
                       unanalyzed_pages: int = 0,
                       review_stats: dict | None = None,
                       review_timing: dict | None = None,
                       failed_pages: list[int] | None = None) -> str:
    """Build Markdown report from findings.

    `failed_pages`（#148）：Stage 2 分析失败的页。它们**不**计入
    `empty_pages` / `unanalyzed_pages` —— 失败页的 `structured_json` 是带
    `_parse_error` 的占位对象，既不是空也不是 NULL ⇒ 旧报告里这些页
    **完全不可见**，一份"0 条 finding + 全部页面失败"的报告会渲染成
    "✅ 未发现问题，无需人工复核"。GMP 导出件不能这样说话。
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    failed_pages = sorted(failed_pages or [])
    # B12-2：主清单与「需人工核对」集合在此分流（读侧唯一入口，见
    # core.finding_quality.split_manual_check）。证据不足的条目**不删除** ——
    # 报告附录仍逐条列出，只是不再混进主问题清单的结论里。
    from core.finding_quality import (
        assurance_counts, is_document_scope, split_manual_check, tier_counts,
    )
    # N2 导出分层：读端点已附加 assurance（与复核页同口径）。单测用裸 dict
    # 直调时无该字段 ⇒ 整节省略，不伪造"0 条免复核"。计数在分流**前**统计
    # 全集（复核页口径含需人工核对/跨页摘要条目）。
    has_assurance = any("assurance" in f for f in findings)
    a_counts = assurance_counts(findings) if has_assurance else None
    src_tiers = tier_counts(findings) if has_assurance else None
    auto_items = [f for f in findings if f.get("assurance") == "auto"]
    findings, manual_check = split_manual_check(findings)
    # 文档级摘要（跨页汇总）单列一节：它们的 `page` 只是落库锚点，写的是
    # "全份记录共 N 处"。逐条印在 "**第5页**" 下会把跨页事实读成单页缺陷。
    doc_scope = [f for f in findings + manual_check if is_document_scope(f)]
    findings = [f for f in findings if not is_document_scope(f)]
    manual_check = [f for f in manual_check if not is_document_scope(f)]
    SeverityIcon = {"critical": "🔴", "warning": "🟡", "info": "🔵"}
    StatusIcon = {
        "pending": "⏳",
        "confirmed": "✅",
        "rejected": "❌",
        "corrected": "✏️",
    }

    # 对抗审查(cr-7): 报告里的 LLM/OCR 内容是模型生成的可疑文本，可能含
    # HTML/脚本。Markdown 本身浏览器不渲染，但用户常用 Typora/Obsidian 等
    # 自动渲染 HTML 的编辑器打开 → 形成 XSS 执行面。统一 HTML-escape。
    # 对抗审查 P1-B：html.escape 只转义 <>& — LLM 文本里的 `![x](url)` /
    # `[x](...)` 在 Typora/Obsidian 中成为真实图片/链接（远端图片会触发
    # 请求 = 隐私泄露/追踪；路径外链可指向 file://）。对 LLM/OCR 无信任
    # 文本额外转义 Markdown 元字符，使其成为纯文本。
    def esc(text) -> str:
        s = html.escape(str(text), quote=False)
        # 转义 Markdown 图像/链接/强调元字符 — 仅限无信任来源字段
        for ch in ("!", "[", "]", "(", ")"):
            s = s.replace(ch, "&#{};".format(ord(ch)))
        return s

    err_msg = _job_field(job, "error_message")
    lines = [
        "# GMP 批生产记录合规检查报告",
        "",
        f"- **文件名**: {esc(job['filename'])}",
        # #148：导出件必须自述"这份报告对应哪个终态"。`review` 与
        # `partial_review` 的结论强度不同（后者定义就是"存在失败页或双后端
        # 差异"），只给页数与 findings 数时，下游无从区分。
        f"- **任务状态**: {zh_job_status(job['status'])}（{job['status']}）",
        f"- **总页数**: {total_pages}",
        f"- **生成时间**: {now}",
        f"- **Job ID**: {job['id']}",
        f"- **总 Findings**: {len(findings) + len(manual_check) + len(doc_scope)}"
        + (f"（主清单 {len(findings)} 条 + 需人工核对 {len(manual_check)} 条"
           f"{f' + 全份记录 {len(doc_scope)} 条' if doc_scope else ''}）"
           if manual_check or doc_scope else ""),
    ]
    if failed_pages:
        lines.append(
            f"- **分析失败页**: 第 {'、'.join(str(p) for p in failed_pages)} 页"
            f"（共 {len(failed_pages)} 页，未产出可用分析结果）"
        )
    if err_msg:
        lines.append(f"- **失败原因**: {esc(err_msg)}")
    # 对抗审查 P1：OCR 覆盖不完整时报告头部必须显式声明 —
    # 零 findings 可能只是数据缺失，不是合规通过。
    # #148：失败页并入同一行 —— 它们的 `structured_json` 是带 `_parse_error`
    # 的占位对象，既不进 empty_pages 也不进 unanalyzed_pages ⇒ 原先完全不可见。
    if empty_pages or unanalyzed_pages or failed_pages:
        lines.append("- **页面覆盖**: "
                     + _coverage_gap_text(empty_pages, unanalyzed_pages, failed_pages))
    lines += [
        "",
        "---",
        "",
        "## Findings 列表",
        "",
    ]

    # 空报告文案：无 findings 时明确告知"未发现问题"，而不是只输出
    # 空分组（复核者导出空报告会困惑是否数据丢失）
    if not findings and not manual_check and not doc_scope:
        lines.append("## Findings 列表")
        lines.append("")
        lines.append("未发现问题。")
        lines.append("")
        if exemptions:
            _append_exemption_section(lines, exemptions, esc)
        lines.append("---")
        lines.append("")
        lines.append("## 汇总")
        lines.append("")
        gap = _coverage_gap_text(empty_pages, unanalyzed_pages, failed_pages)
        if gap:
            # 覆盖不完整：零问题可能只是数据缺失，不得宣称合规通过
            lines.append(
                f"⚠️ 未发现问题，但页面覆盖不完整（{gap}）。"
                f"零问题记录可能源于数据缺失，请人工核对 PDF 原件后再判定。"
            )
        else:
            lines.append("✅ 未发现问题，无需人工复核。")
        lines.append("")
        return "\n".join(lines)

    # 主清单为空、但有证据不足的条目：不能写"未发现问题"（那会把「没读到」
    # 说成「没问题」），也不能把它们塞回主清单 —— 明示地去附录核对。
    if not findings:
        lines.append("主问题清单未发现问题。")
        lines.append("")

    # 全份记录（跨页汇总）：单列一节，不按"第 N 页"归因。
    if doc_scope:
        from core.finding_quality import is_readability_summary
        lines.append("### 全份记录（跨页汇总，不计入单页）")
        lines.append("")
        for f in doc_scope:
            st_icon = StatusIcon.get(f["status"], "")
            flag = "（可读性提示，不计为记录缺陷）" if is_readability_summary(f) else ""
            lines.append(
                f"- `{esc(f['type'])}` {SeverityIcon.get(f['severity'], '')} "
                f"{st_icon} {zh_finding_status(f['status'])}{flag}"
            )
            lines.append(f"  - {esc(f['description'])}")
            lines.append("")

    # Group by severity
    for sev in ["critical", "warning", "info"]:
        sev_findings = [f for f in findings if f["severity"] == sev]
        if not sev_findings:
            continue
        icon = SeverityIcon.get(sev, "")
        lines.append(f"### {icon} {zh_severity(sev)} ({len(sev_findings)})")
        lines.append("")
        for f in sev_findings:
            st_icon = StatusIcon.get(f["status"], "")
            lines.append(f"- **第{f['page']}页** | `{esc(f['type'])}` {st_icon} {zh_finding_status(f['status'])}")
            lines.append(f"  - {esc(f['description'])}")
            if f.get("ocr_text"):
                # P2: 先截原始文本再转义 — 反过来的话实体（如 &#33;）会被
                # 拦腰截断，渲染成字面 "&#33"，且实际展示字符数不足
                lines.append(f"  - OCR原文: `{esc(f['ocr_text'][:100])}`")
            # GMP 依据引用（v7）：报告携带法规依据（gmp_basis.py 知识库映射）
            if f.get("gmp_basis"):
                lines.append(f"  - 法规依据: {esc(f['gmp_basis'])}")
            if f.get("corrected_text"):
                lines.append(f"  - 修正为: `{esc(f['corrected_text'][:100])}`")
            if f.get("reviewer_note"):
                lines.append(f"  - 审查员备注: {esc(f['reviewer_note'])}")
            lines.append("")

    # B12-2：证据不足的条目单独成章（不删除、不混入主清单）
    if manual_check:
        _append_manual_check_section(lines, manual_check, esc)

    # N2：复核保障分层 + 绿色通过清单（导出件不得丢失复核页的分层口径）
    # 显式判 None 而非 has_assurance：两者同条件赋值（L680-681），语义等价，
    # 但让类型收窄对静态检查可见。
    if a_counts is not None and src_tiers is not None:
        _append_assurance_section(lines, a_counts, src_tiers, auto_items, esc)

    # 门禁 2（OCR 金标发布门禁）：豁免页清单 — 人工已核对原图的 OCR
    # 不完整页面，在报告中显式列出，GMP 审计可追溯。
    if exemptions:
        _append_exemption_section(lines, exemptions, esc)

    # v8 知识库：本次 findings 引用的法规条文附录（去重，全文）
    kb_cited = dedup_refs_for_report(findings)
    if kb_cited:
        from core.kb.retriever import group_refs_by_source as _group_kb
        from core.kb.store import get_entry as _kb_entry

        lines.append("## 依据条文附录")
        lines.append("")
        lines.append(
            "> 以下为本次问题清单引用的法规条文，**按来源分组**；每条引用可追溯到"
            "具体法规、文号与知识库版本。标注「要点摘编」的条目为外文法规的中文"
            "摘编，非条文原文。"
        )
        lines.append("")
        for meta, _refs in _group_kb(kb_cited):
            # P1-4（对抗审查）：本段此前只转义了条文正文（`esc(body)`），标题/
            # 文号/版本/条号/章名都直出 —— 而报告页把生成的 HTML 以 Markup
            # 免转义注入模板（`{{ report_html }}`），注入点就在这里。知识库
            # 虽是本地 JSON，仍按"无信任数据"处理（防数据文件被替换/导入污染）。
            title = esc(meta.get("title") or meta.get("source_id") or "未标注来源")
            bits = []
            if meta.get("document_no"):
                bits.append(esc(meta["document_no"]))
            if meta.get("version"):
                bits.append(f"版本 {esc(meta['version'])}")
            suffix = f"（{'，'.join(bits)}）" if bits else ""
            lines.append(f"### {title}{suffix}")
            lines.append("")
            for r in _refs:
                e = _kb_entry(r["entry_id"])
                body = e["text"] if e else r.get("excerpt", "")
                kind = (r.get("text_kind")
                        or (e or {}).get("text_kind") or "original")
                mark = "" if kind == "original" else "（要点摘编）"
                lines.append(
                    f"#### {esc(r['label'])}{mark}"
                    f"（{esc(r.get('chapter', '') or '')}）"
                )
                lines.append("")
                lines.append(esc(body))
                lines.append("")
    else:
        from core.kb.store import source_meta as _kb_meta

        if _kb_meta()["source_id"]:
            pass  # 知识库已装载但本报告无引用 —— 不输出空章节
        # 知识库未装载时同样静默：附录是增强项，非必需章节

    # round-23 C：复核反馈统计章节（有 findings 才有意义 — 零 findings
    # 无反馈数据，不输出空节）
    if review_stats and review_stats.get("total"):
        _append_review_stats_section(lines, review_stats, esc)
        _append_review_timing_section(lines, review_timing, review_stats, esc)

    # Summary
    pending = len([f for f in findings if f["status"] == "pending"])
    lines.append("---")
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    if failed_pages:
        # 有 findings ≠ 覆盖完整：失败页里的问题**不在**本报告里。
        lines.append(
            f"⚠️ 本报告不覆盖第 {'、'.join(str(p) for p in failed_pages)} 页"
            f"（分析失败），这些页需人工核对 PDF 原件。"
        )
        lines.append("")
    if pending:
        lines.append(f"⚠️ **{pending} 条 Finding 需人工复核**，请在复核界面确认/拒绝/修正后重新导出。")
    else:
        lines.append("✅ 所有 Findings 已处理完毕。")
    lines.append("")

    return "\n".join(lines)
