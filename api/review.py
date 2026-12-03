"""Review API — list/update findings with audit logging."""
import json
import logging
from typing import Optional, Any
from urllib.parse import urlencode
from fastapi import APIRouter, HTTPException, Form, Request

from db.client import get_db
from db.audit import insert_audit
from core.pipeline import db_lock
from core.zh_map import zh_finding_type

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["review"])


def _json_or_none(raw: object) -> Any:
    """JSON 列 → 结构体；空/坏数据返回 None（读路径不得因脏行 500）。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return None

# ── #8 字段级置信度 ────────────────────────────────────────────────────────
# M2/T2.4：评分逻辑下沉 core.finding_quality（stage3 写入期落库 + 此处读取期
# 兜底共用同一实现，避免口径漂移）。`_confidence_for` 保留为薄别名，
# 兼容既有调用点与历史引用。
from core.finding_quality import (  # noqa: E402
    confidence_for as _confidence_for,
    page_is_flagged as _page_is_flagged,
)


# ── 复核反馈统计（round-23 C）────────────────────────────────
# confirm/reject 数据本已落库（findings.status + reviewed_at）但从未聚合
# 利用。统计面回答三个问题：整体误报水平（驳回率）、哪类检查最易误报
# （高频驳回类型）、哪一层最需要调优（按来源驳回率 — 规则层驳回率持续
# 偏高即阈值过紧信号，LLM 层偏高即提示词收紧信号）。供 review-stats
# 端点与报告导出共用（纯函数：对 SELECT 出的行聚合，不自查 DB）。
_STATS_TOP_TYPES = 5


def _rule_desc_map() -> dict[str, str]:
    """内置规则 id → 中文描述（仅用于展示；取不到时静默降级为空）。

    只读 ``RULE_REGISTRY`` 静态元数据，不调用 ``enabled_rule_specs()``
    （后者会读 config，纯统计函数不应引入 IO）。
    """
    try:
        from core.rules.registry import RULE_REGISTRY
        return {s.id: s.description for s in RULE_REGISTRY}
    except Exception:  # 注册表不可用不阻断统计
        return {}


def _review_stats_from_rows(rows: list[dict]) -> dict:
    """聚合 findings 行（type/severity/source/rule/status）为复核统计。

    ``by_rule`` 是决策回流的核心：复核员的 confirm/reject/corrected 直接
    变成规则级精确率 ``confirmed / (confirmed + rejected + corrected)``，
    回答"哪条规则在制造噪声"。历史行没有 rule_id（v21 之前）⇒ 归入
    ``unattributed``，不按 type 反推（同一 type 可来自多条规则）。
    """
    total = len(rows)
    by_status: dict[str, int] = {}
    for r in rows:
        st = r.get("status") or "pending"
        by_status[st] = by_status.get(st, 0) + 1
    pending = by_status.get("pending", 0)
    adjudicated = total - pending
    confirmed = by_status.get("confirmed", 0)
    rejected = by_status.get("rejected", 0)
    corrected = by_status.get("corrected", 0)
    confirm_rate = round(confirmed / adjudicated, 4) if adjudicated else None
    reject_rate = round(rejected / adjudicated, 4) if adjudicated else None
    # 高频驳回类型（Top N，占驳回总数份额）
    rej_by_type: dict[str, int] = {}
    for r in rows:
        if (r.get("status") or "") == "rejected":
            rej_by_type[r.get("type") or "?"] = (
                rej_by_type.get(r.get("type") or "?", 0) + 1
            )
    top_rejected = [
        {
            "type": t,
            "type_zh": zh_finding_type(t),
            "count": c,
            "share": round(c / rejected, 4) if rejected else 0,
        }
        for t, c in sorted(
            rej_by_type.items(), key=lambda kv: (-kv[1], kv[0])
        )[:_STATS_TOP_TYPES]
    ]
    # 按来源驳回率（规则阈值调优信号）：total/rejected/pending 全量给出，
    # 未裁决完成时读者自行折算口径（驳回率分母=该来源全部 findings）。
    by_src: dict[str, dict] = {}
    for r in rows:
        src = r.get("source") or "rule"
        d = by_src.setdefault(src, {"total": 0, "rejected": 0, "pending": 0})
        d["total"] += 1
        st = r.get("status") or "pending"
        if st == "rejected":
            d["rejected"] += 1
        elif st == "pending":
            d["pending"] += 1
    by_source = [
        {
            "source": s,
            "total": d["total"],
            "rejected": d["rejected"],
            "pending": d["pending"],
            "reject_rate": round(d["rejected"] / d["total"], 4),
        }
        for s, d in sorted(
            by_src.items(), key=lambda kv: (-kv[1]["total"], kv[0])
        )
    ]
    # 按规则精确率（v21 决策回流）：confirmed/(confirmed+rejected+corrected)。
    # 无 rule_id 的历史行/聚合摘要归 unattributed —— 不按 type 猜归属。
    rule_desc = _rule_desc_map()
    by_rule_map: dict[str, dict] = {}
    for r in rows:
        rid = str(r.get("rule_id") or "").strip()
        if not rid:
            if (r.get("source") or "") == "user_rule" and r.get("user_rule_id"):
                rid = f"user:{r['user_rule_id']}"
            else:
                rid = "unattributed"
        d = by_rule_map.setdefault(rid, {
            "rule_id": rid, "total": 0, "pending": 0,
            "confirmed": 0, "rejected": 0, "corrected": 0,
        })
        d["total"] += 1
        st = r.get("status") or "pending"
        if st in ("pending", "confirmed", "rejected", "corrected"):
            d[st] += 1
    by_rule = []
    for rid, d in by_rule_map.items():
        decided = d["confirmed"] + d["rejected"] + d["corrected"]
        by_rule.append({
            **d,
            "decided": decided,
            # 精确率：修正视为"结论方向不可直接采信"，与驳回同列分母。
            "precision": round(d["confirmed"] / decided, 4) if decided else None,
            "rule_desc": rule_desc.get(rid, ""),
        })
    # 可行动优先：有裁决的在前；精确率低的在前；样本量大的在前。
    by_rule.sort(key=lambda x: (
        x["decided"] == 0,
        x["precision"] if x["precision"] is not None else 1.0,
        -x["decided"], x["rule_id"],
    ))
    return {
        "total": total,
        "adjudicated": adjudicated,
        "pending": pending,
        "by_status": {
            "pending": pending,
            "confirmed": confirmed,
            "rejected": rejected,
            "corrected": corrected,
        },
        "confirm_rate": confirm_rate,
        "reject_rate": reject_rate,
        "top_rejected_types": top_rejected,
        "by_source": by_source,
        "by_rule": by_rule,
    }


@router.get("/jobs/{job_id}/review-stats")
async def get_review_stats(job_id: str, request: Request = None):
    """复核反馈统计（round-23 C）：确认/驳回率、高频驳回类型、按来源驳回率。

    反哺规则阈值调优：某来源驳回率持续偏高（如 rule 层 > 50%）即阈值
    过紧信号；高频驳回类型定位具体检查项。GET 本地守卫与其余读端点一致。
    """
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT 1 FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    if not (await cursor.fetchone()):
        raise HTTPException(404, "Job 不存在")
    cursor = await db.execute(
        "SELECT type, severity, source, status, rule_id, user_rule_id "
        "FROM findings WHERE job_id = ?",
        (job_id,),
    )
    stats = _review_stats_from_rows([dict(r) for r in await cursor.fetchall()])
    # P0-2：抑制台账计数 — 与 findings 统计分列，避免把"被抑制"混入确认/驳回
    # 分母（抑制不是人工裁决，口径必须分开）。
    cursor = await db.execute(
        "SELECT COUNT(*) AS n, "
        "SUM(CASE WHEN reverted_at IS NOT NULL THEN 1 ELSE 0 END) AS r "
        "FROM finding_suppressions WHERE job_id = ?",
        (job_id,),
    )
    srow = await cursor.fetchone()
    assert srow is not None  # COUNT(*) 聚合查询必返回一行
    stats["suppressed"] = int(srow["n"] or 0)
    stats["suppressed_reverted"] = int(srow["r"] or 0)
    stats["job_id"] = job_id
    return stats


@router.get("/jobs/{job_id}/suppressions")
async def list_suppressions(
    job_id: str,
    page: Optional[int] = None,
    limit: int = 100,
    request: Request = None,
):
    """列出本 job 的抑制台账（P0-2：抑制必须可查）。

    抑制 ≠ 删除：被降噪规则抑制的候选条目全部落 `finding_suppressions`，
    复核者可在此查看**为什么被抑制**（reason + 命中的三元组证据）并一键
    回退为正式 finding。这是 EU GMP Annex 11 §16 / 中国附录《计算机化系统》
    第 15/16 条对"关键数据修改需记录理由"的落地，也是 PIC/S PI 041-1
    "经验证的异常报告"可抽检的前提。
    """
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    limit = max(1, min(limit, 500))
    db = await get_db()
    cursor = await db.execute(
        "SELECT 1 FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    if not (await cursor.fetchone()):
        raise HTTPException(404, "Job 不存在")
    if page:
        cursor = await db.execute(
            "SELECT * FROM finding_suppressions WHERE job_id = ? AND page = ? "
            "ORDER BY id",
            (job_id, page),
        )
    else:
        cursor = await db.execute(
            "SELECT * FROM finding_suppressions WHERE job_id = ? "
            "ORDER BY page, id LIMIT ?",
            (job_id, limit),
        )
    entries = []
    for r in await cursor.fetchall():
        e = dict(r)
        ftype = e.get("type")
        assert ftype is not None  # finding_suppressions.type NOT NULL（db/schema.sql）
        e["type_zh"] = zh_finding_type(ftype)
        try:
            parsed = json.loads(e.get("evidence") or "{}")
            e["evidence"] = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            e["evidence"] = {}
        e["reverted"] = e.get("reverted_at") is not None
        entries.append(e)
    # 全 job 计数（供复核页摘要展示，不受 page 过滤影响）
    cursor = await db.execute(
        "SELECT COUNT(*) AS n, "
        "SUM(CASE WHEN reverted_at IS NOT NULL THEN 1 ELSE 0 END) AS r "
        "FROM finding_suppressions WHERE job_id = ?",
        (job_id,),
    )
    row = await cursor.fetchone()
    assert row is not None  # COUNT(*) 聚合查询必返回一行
    total = int(row["n"] or 0)
    reverted = int(row["r"] or 0)
    return {
        "entries": entries,
        "count": len(entries),
        "total": total,
        "reverted": reverted,
        "active": total - reverted,
    }


@router.post("/jobs/{job_id}/suppressions/{suppression_id}/revert")
async def revert_suppression(
    job_id: str,
    suppression_id: int,
    request: Request = None,
    reviewer_note: Optional[str] = Form(default=None),
):
    """把一条被抑制的候选条目**回退为正式 finding**（P0-2）。

    人工复核怀疑抑制判定有误时的出口。落库语义：
    * 在 `findings` 插入一条 `status='pending'` 的正式记录（带法规依据与
      知识库引用，与原始 LLM 条目同等富集），复核者再走正常裁决流程；
    * 抑制台账行**不删除**，只记 `reverted_at` + `reverted_finding_id` ——
      台账不可变，回退本身也要可追溯；
    * 写 `audit_log(action='suppression_reverted')`。
    """
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    _MAX_NOTE_LEN = 2000
    if reviewer_note is not None and len(reviewer_note) > _MAX_NOTE_LEN:
        raise HTTPException(
            400,
            f"reviewer_note 超过 {_MAX_NOTE_LEN} 字符上限（实际 {len(reviewer_note)}）",
        )
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM finding_suppressions WHERE id = ? AND job_id = ?",
        (suppression_id, job_id),
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "抑制记录不存在")
    if row["reverted_at"]:
        raise HTTPException(400, "该抑制记录已回退，无需重复操作")
    sup = dict(row)

    from core.finding_quality import confidence_for as _conf, page_is_flagged
    from core.rules.gmp_basis import attach_gmp_basis
    cursor = await db.execute(
        "SELECT structured_json FROM page_cache WHERE job_id = ? AND page = ?",
        (job_id, sup["page"]),
    )
    prow = await cursor.fetchone()
    structured = {}
    if prow and prow["structured_json"]:
        try:
            structured = json.loads(prow["structured_json"])
        except ValueError:
            structured = {}
    source = sup.get("source") or "llm_page"
    conf = _conf({"source": source}, page_is_flagged(structured))
    restored = [{
        "type": sup["type"], "severity": sup["severity"],
        "description": sup["description"], "ocr_text": sup.get("ocr_text") or "",
        "source": source,
    }]
    attach_gmp_basis(restored)
    try:
        from core.kb.retriever import attach_kb_refs
        attach_kb_refs(restored)
    except Exception as e:  # 知识库不可用不阻断回退（依据可选）
        logger.warning(f"[{job_id}] kb_refs attach skipped on revert: {e}")
    g = restored[0]

    async with db_lock:
        cur = await db.execute(
            "INSERT OR IGNORE INTO findings "
            "(job_id, page, type, severity, description, ocr_text, source, "
            "gmp_basis, kb_refs, confidence, reviewer_note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now','localtime'))",
            (
                job_id, sup["page"], sup["type"], sup["severity"],
                sup["description"], sup.get("ocr_text") or "", source,
                g.get("gmp_basis"),
                json.dumps(g["kb_refs"], ensure_ascii=False) if g.get("kb_refs") else None,
                conf, reviewer_note,
            ),
        )
        # ⚠️ 不能用 lastrowid 判断"是否被 UNIQUE 去重忽略"：sqlite3 在
        # INSERT OR IGNORE 被忽略时**不更新** lastrowid，它返回的是**上一次**
        # 成功插入的 rowid —— 实测（id=1,2 已存在，插 'a' 被忽略）得到
        # rowcount=0 而 lastrowid=2。据此会把去重命中误判为新插入，把
        # reverted_finding_id / audit_log 指向一个**无关的 finding**（审计追踪
        # 被污染）。rowcount 才是可靠信号（插入 1 / 被忽略 0）。
        inserted = cur.rowcount == 1
        new_id = cur.lastrowid if inserted else None
        if not new_id:
            # UNIQUE 去重命中（同 job/source/page/type/description 已存在）—
            # 回退是幂等的：挂到既存行上，不制造重复 finding。
            cur2 = await db.execute(
                "SELECT id FROM findings WHERE job_id = ? AND source = ? "
                "AND page = ? AND type = ? AND description = ?",
                (job_id, source, sup["page"], sup["type"], sup["description"]),
            )
            ex = await cur2.fetchone()
            new_id = ex["id"] if ex else None
        await db.execute(
            "UPDATE finding_suppressions SET reverted_at = datetime('now','localtime'), "
            "reverted_finding_id = ? WHERE id = ? AND job_id = ?",
            (new_id, suppression_id, job_id),
        )
        note = f" note={reviewer_note[:50]!r}" if reviewer_note else ""
        await insert_audit(
            db, job_id, "suppression_reverted",
            finding_id=new_id,
            detail=(f"suppression_id={suppression_id} page={sup['page']} "
                    f"→ finding_id={new_id}{note}"),
            operator="local_user",
        )
        await db.commit()
    logger.info(
        f"[{job_id}] Suppression {suppression_id} reverted → finding {new_id}"
    )
    return {"ok": True, "finding_id": new_id, "page": sup["page"]}


async def load_document_scope_findings(db, job_id: str) -> list[dict]:
    """取该 job 的全部「文档级摘要」行（scope=document）。

    SQL 只做**粗筛**（避免把每页 OCR 全文拉回 Python 再过滤）：
    `aggregate_meta` 含 `"scope": "document"`，或历史行的 `ocr_text` 以
    `aggregated ` 开头。最终判据仍走 `core.finding_quality.is_document_scope`
    —— 单一真值，不在 SQL 另写一套（历史行没有 scope 字段，靠前缀兜底）。

    SSR（main.py）与 AJAX（list_findings）共用本函数，否则两条路径的
    「全份记录」会在翻页后消失或重复。
    """
    from core.finding_quality import is_document_scope
    cursor = await db.execute(
        "SELECT * FROM findings WHERE job_id = ? AND ("
        "aggregate_meta LIKE '%\"scope\": \"document\"%' "
        "OR ocr_text LIKE 'aggregated %')",
        (job_id,),
    )
    rows = [dict(r) for r in await cursor.fetchall()]
    for f in rows:
        f["aggregate_meta"] = _json_or_none(f.get("aggregate_meta"))
    return [f for f in rows if is_document_scope(f)]


@router.get("/jobs/{job_id}/findings")
async def list_findings(
    job_id: str,
    status: Optional[str] = None,
    page: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
    order: Optional[str] = None,
    request: Request = None,
):
    """List findings for a job, optionally filtered by status and/or page.

    统一端点：支持 status 和 page 过滤（AJAX 翻页用 page 参数）。
    分页：limit（默认 50，max 200）+ offset，防止 100+ findings 一次返回卡顿。
    order=confidence：按"风险优先"升序（最需要人工关注的排前面）。该值是
    `core.finding_quality.confidence_for` 的**确定性优先级代理**（来源 × 页面
    完整性信号），**不是**校准后的正确概率；UI 文案统一写"来源优先级，非概率"
    （T-P2-2：要么按金标校准，要么明确它只是排序口径）。读时计算（#8 字段级），
    不落库（无 schema 变更），信号变化（如页面横幅消除后重跑）自动反映。
    """
    # P2-1: GET 读端点守卫统一（request=None 时跳过，兼容单元测试直接调用）
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    # 钳制 limit 防止滥用
    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    db = await get_db()
    severity_order = (
        "CASE severity WHEN 'critical' THEN 0 "
        "WHEN 'warning' THEN 1 "
        "WHEN 'info' THEN 2 ELSE 3 END"
    )
    source_order = (
        "CASE COALESCE(source, 'rule') WHEN 'rule' THEN 0 "
        "WHEN 'llm_fallback' THEN 1 "
        "WHEN 'llm_page' THEN 2 "
        "WHEN 'llm_cross' THEN 3 ELSE 4 END"
    )
    by_confidence = (order == "confidence")
    # 按页过滤时，仅按 severity+source 排序（不需要 page）
    if by_confidence:
        # 置信度排序需全量取回后在 Python 侧排序分页（SQL 无该列）；
        # 上限 2000 行防超大 job 内存失控。
        # 对抗审查（生产事故）：page 过滤在本分支同样生效 —— 此前
        # WHERE 只有 job_id，复核页每次翻页（loadPageData 固定带
        # order=confidence）都拿到全 job 的前 50 条，问题清单与当前页
        # 完全脱钩（每页 total 恒为全局数）。
        if page:
            cursor = await db.execute(
                "SELECT * FROM findings WHERE job_id = ? AND page = ? "
                f"ORDER BY {severity_order}, {source_order}, id LIMIT 2000",
                (job_id, page),
            )
        else:
            cursor = await db.execute(
                "SELECT * FROM findings WHERE job_id = ? "
                f"ORDER BY {severity_order}, {source_order}, id LIMIT 2000",
                (job_id,),
            )
    elif page:
        order_clause = f"ORDER BY {severity_order}, {source_order}, id"
        cursor = await db.execute(
            f"SELECT * FROM findings WHERE job_id = ? AND page = ? {order_clause} "
            f"LIMIT ? OFFSET ?",
            (job_id, page, limit, offset),
        )
    elif status:
        order_clause = f"ORDER BY page, {severity_order}, {source_order}, id"
        cursor = await db.execute(
            f"SELECT * FROM findings WHERE job_id = ? AND status = ? {order_clause} "
            f"LIMIT ? OFFSET ?",
            (job_id, status, limit, offset),
        )
    else:
        order_clause = f"ORDER BY page, {severity_order}, {source_order}, id"
        cursor = await db.execute(
            f"SELECT * FROM findings WHERE job_id = ? {order_clause} LIMIT ? OFFSET ?",
            (job_id, limit, offset),
        )
    rows = await cursor.fetchall()
    findings = [dict(r) for r in rows]
    # W1：聚合摘要的成员明细（JSON）→ 结构体。坏数据降级为 None，
    # 不因一条历史脏行让整页清单 500。
    for f in findings:
        f["aggregate_meta"] = _json_or_none(f.get("aggregate_meta"))

    # 页级完整性警告标记（置信度扣分信号）— 一次批量载入。
    # P0-3 复用同一次查询带上 regions_json（区域级证据锚），避免为锚再多打
    # 一次 page_cache 全表扫描。
    page_flags: dict[Any, bool] = {}
    regions_by_page: dict[Any, dict] = {}
    flag_cursor = await db.execute(
        "SELECT page, structured_json, regions_json FROM page_cache "
        "WHERE job_id = ?",
        (job_id,),
    )
    for r in await flag_cursor.fetchall():
        flagged = False
        if r["structured_json"]:
            try:
                flagged = _page_is_flagged(json.loads(r["structured_json"]))
            except json.JSONDecodeError:
                pass
        page_flags[r["page"]] = flagged
        if r["regions_json"]:
            try:
                payload = json.loads(r["regions_json"])
                if isinstance(payload, dict) and payload.get("regions"):
                    regions_by_page[r["page"]] = payload
            except json.JSONDecodeError:
                pass

    for f in findings:
        # M2/T2.4：优先用写入期已落库的 confidence（v10）；旧 job 该列为 NULL
        # 时按同一 core 实现现算兜底 —— 口径一致，历史数据功能不降级。
        stored = f.get("confidence")
        f["confidence"] = (
            float(stored) if stored is not None
            else _confidence_for(f, page_flags.get(f.get("page"), False))
        )

    if by_confidence:
        findings.sort(key=lambda x: (x["confidence"], x.get("id", 0)))
        total_est = len(findings)
        findings = findings[offset:offset + limit]
        total = total_est
    else:
        # 总数（用于前端显示 "x/y" + has_more 截断提示）。
        # 对抗审查：旧实现 count 只按 job_id 统计全局总数，而列表按
        # page/status 过滤 — 全局 >50 条时每个页面都显示"本页问题超过 50
        # 条"，与实际列表条数完全不符（如当前页仅 1 条的页 6 也提示超过
        # 50 条，GMP 复核误导）。total/has_more 必须按当前过滤集统计。
        if page:
            count_cursor = await db.execute(
                "SELECT COUNT(*) FROM findings WHERE job_id = ? AND page = ?",
                (job_id, page),
            )
        elif status:
            count_cursor = await db.execute(
                "SELECT COUNT(*) FROM findings WHERE job_id = ? AND status = ?",
                (job_id, status),
            )
        else:
            count_cursor = await db.execute(
                "SELECT COUNT(*) FROM findings WHERE job_id = ?", (job_id,)
            )
        count_row = await count_cursor.fetchone()
        assert count_row is not None  # COUNT(*) 聚合查询必返回一行
        total = count_row[0]

    # 文档级摘要（scope=document）是"全份记录"口径，不属于任何单页。按页查询
    # 时必须并集返回，否则复核员在非锚点页看不到「全份记录」区（只能靠跨页
    # 总览发现）。SSR（main.py）用同一 helper，保证两条渲染路径同源。
    from core.finding_quality import is_document_scope
    if page is not None:
        doc_rows = await load_document_scope_findings(db, job_id)
        # total 的口径是"本页清单"，锚在本页的摘要行此前被算进了 COUNT，
        # 但它们不属于本页 → 扣掉，避免"本页共 N 条"比清单多。
        anchored = sum(1 for d in doc_rows if d.get("page") == page)
        # 先剔掉本页查询带回的摘要行再算 present —— 否则锚在本页的摘要行会
        # 既被剔除、又被"已存在"判定挡在并集外，直接从清单里消失。
        findings = [f for f in findings if not is_document_scope(f)]
        present = {f.get("id") for f in findings}
        findings = findings + [d for d in doc_rows if d.get("id") not in present]
        total = max(0, total - anchored)

    # 三色复核分级（M6/T6.4）：与 SSR（main.py 复核页）共用同一 core 函数，
    # 前端只读 f.tier —— 避免"SSR 一套颜色、AJAX 又一套"的映射漂移。
    from core.finding_quality import attach_review_tier, tier_counts
    attach_review_tier(findings)
    # B12-2：证据不足的条目单独标记（前端折叠进「需人工核对」，不混入主清单）。
    # 判据来自 core 单一实现（structured field，不做描述关键词二次猜测）。
    from core.finding_quality import needs_manual_check
    for f in findings:
        f["needs_manual_check"] = needs_manual_check(f)
    manual_check_count = sum(1 for f in findings if f["needs_manual_check"])
    # N2 复核保障分层（读时推导，与 SSR 同一 core 判据）：auto=免复核 /
    # suggest=建议采纳 / manual=需复核。徽章只是建议，不改 finding.status。
    from core.finding_quality import assurance_counts, attach_assurance
    _flagged = {p for p, fl in page_flags.items() if fl}
    attach_assurance(findings, _flagged)

    # P0-3 区域级证据锚：把每条 finding 锚回 OCR 版面区域（读时推导，不落库）。
    # 读时推导而非写入期固化：区域来自 page_cache.regions_json（与 OCR 产物
    # 同源），重分析后锚自动跟着更新，不存在"finding 的锚指向已消失的区域"
    # 这类漂移；且免去又一处 schema 变更与其回填风险。
    # 锚不上（文案无特征词 / 无命中 / 该页无区域）→ None，呈现层据此不显示
    # 定位入口（宁缺勿错：锚错会把复核员注意力引到无关区域）。
    from core.pipeline.regions import region_anchor
    for f in findings:
        payload = regions_by_page.get(f.get("page"), {})
        f["region_ref"] = region_anchor(
            f"{f.get('description') or ''} {f.get('ocr_text') or ''}", payload
        )

    tier_count = tier_counts(findings)

    # P0-2：同页同 type 聚合骨架（与 SSR 共用 core.group_findings）。
    # 只回传 `finding_ids` 而不是完整 items —— 同一条 finding 在响应里出现
    # 两遍会把载荷翻倍（本页最多 200 条），而前端手里已有 findings 本体。
    from core.finding_quality import group_findings
    # 分组只针对"本页问题"：把文档级摘要按 (page,type) 分组会造出跨页伪组。
    finding_groups = [
        {
            "page": g["page"],
            "type": g["type"],
            "severity": g["severity"],
            "finding_ids": [f.get("id") for f in g["items"]],
        }
        for g in group_findings([f for f in findings if not is_document_scope(f)])
    ]

    return {
        "findings": findings,
        "count": len(findings),
        "total": total,
        "page": page,
        "limit": limit,
        "offset": offset,
        "has_more": (offset + limit) < total,
        "tier_counts": tier_count,
        # N2：三层保障计数（与 SSR 首屏同一口径）
        "assurance_counts": assurance_counts(findings),
        # P0-2：同页同类型聚合骨架（顺序 = findings 首次出现顺序）
        "finding_groups": finding_groups,
        # B12-2：当前过滤集内「需人工核对」的条数（与主清单独立计数）
        "manual_check_count": manual_check_count,
    }


@router.get("/jobs/{job_id}/findings/{finding_id}")
async def get_finding(job_id: str, finding_id: int, request: Request = None):
    """Get a single finding detail."""
    # P2-1: GET 读端点守卫统一
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM findings WHERE id = ? AND job_id = ?", (finding_id, job_id)
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "问题记录不存在")
    # 与列表端点同源：单条详情也带三色分级（M6/T6.4）与 B12-2 分流标志
    from core.finding_quality import attach_review_tier, needs_manual_check
    item = attach_review_tier([dict(row)])[0]
    item["needs_manual_check"] = needs_manual_check(item)
    return item


@router.get("/jobs/{job_id}/findings/{finding_id}/evidence")
async def get_finding_evidence(
    job_id: str, finding_id: int, request: Request = None
):
    """W2：单条 finding 的"证据并排"数据（只读，不改变判定）。

    返回三块：
    - ``crop``：区域级高 DPI 裁剪 URL（region_ref 可用时）；
    - ``values``：从 ocr_text 确定性拆出的目标/规格/系统读数；
    - ``structured``：page_cache.structured_json 中同名参数（找不到为 None）。

    与列表端点同源地做本地请求守卫 + 区域锚推导；不返回服务器路径/密钥。
    """
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM findings WHERE id = ? AND job_id = ?", (finding_id, job_id)
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(404, "问题记录不存在")
    finding = dict(row)
    finding["aggregate_meta"] = _json_or_none(finding.get("aggregate_meta"))

    page = finding.get("page")
    page_total = None
    structured = None
    region_ref = None
    if page is not None:
        cur = await db.execute(
            "SELECT structured_json, regions_json FROM page_cache "
            "WHERE job_id = ? AND page = ?",
            (job_id, page),
        )
        prow = await cur.fetchone()
        if prow:
            structured = _json_or_none(prow["structured_json"])
            regions = _json_or_none(prow["regions_json"]) or {}
            from core.pipeline.regions import region_anchor
            region_ref = region_anchor(
                f"{finding.get('description') or ''} "
                f"{finding.get('ocr_text') or ''}",
                regions,
            )
    cur = await db.execute("SELECT total_pages FROM jobs WHERE id = ?", (job_id,))
    job_row = await cur.fetchone()
    if job_row and job_row["total_pages"]:
        page_total = int(job_row["total_pages"])

    crop_url = None
    bbox = (region_ref or {}).get("page_bbox")
    if page is not None and isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        crop_url = (
            f"/api/jobs/{job_id}/page/{page}/crop?"
            + urlencode({"bbox": ",".join(f"{float(v):.6f}" for v in bbox)})
        )

    from core.finding_quality import attach_review_tier
    item = attach_review_tier([finding])[0]
    from core.review_evidence import build_evidence_payload
    return build_evidence_payload(
        item,
        structured=structured if isinstance(structured, dict) else None,
        region_ref=region_ref,
        page_total=page_total,
        crop_url=crop_url,
        # W3 复读结果接入后在此返回；当前显式空列表，前端按"暂无复读"渲染。
        reread=[],
    )


# ── 写侧拆分（God-file ceiling，见 CLAUDE.md）─────────────────────────────
# review-events / finding 裁决 / 页面豁免搬入 api/review_write.py（叶子：
# 只 import db/core，绝不反向 import 本模块）。include 位置 = 原注册位置
# （evidence 之后、audit 之前），路由匹配顺序不变。
# revert_suppression 留守：tests/unit/test_suppression_ledger.py 源码锁定
# 本模块必须含回退端点路径与 `suppression_reverted` 审计动作名。
from api.review_write import router as review_write_router  # noqa: E402

router.include_router(review_write_router)

# 入口逐名 re-export：既有 `from api.review import update_finding / ...`
# 保持可用。⚠️ 打桩点随函数搬移 —— patch("api.review.db_lock") 不再影响
# 这三个端点，须 patch("api.review_write.db_lock")（见两个原子性护栏测试）。
from api.review_write import (  # noqa: E402,F401
    post_review_event,
    set_page_exemption,
    update_finding,
)


@router.get("/jobs/{job_id}/audit")
async def get_audit_log(job_id: str, limit: int = 50, request: Request = None):
    """Get audit log entries for a job."""
    # P2-1: GET 读端点守卫统一
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM audit_log WHERE job_id = ? ORDER BY id DESC LIMIT ?",
        (job_id, limit),
    )
    rows = await cursor.fetchall()
    entries = [dict(r) for r in rows]
    return {"entries": entries, "count": len(entries)}

# 拆分（TODO 0-86）：audit 组 / pages 组各自成模块；include 顺序必须
# 保持原注册顺序（audit → llm_audit → archived → pages → measurements），
# 否则 `{job_id}` 路由之间的匹配优先级会变。
from api.review_audit import router as review_audit_router  # noqa: E402
from api.review_pages import router as review_pages_router  # noqa: E402

router.include_router(review_audit_router)
router.include_router(review_pages_router)
