"""Stage 3 已落库 findings 的同源噪声清理（DB 写）。

从 `core.pipeline.stage3` 拆出（TODO 0-86）：这两个函数都直接读写 `findings`
表，与 `stage3` 的跨页分析编排是两件事。判据（日期字面量、聚合页清单）从
`stage3_dedup` 取，保证与内存路径口径一致。
"""
from __future__ import annotations

import json
import logging
import re

from core.pipeline.stage3_dedup import (
    _AGG_PAGES_RE,
    _DATE_DEDUP_TYPES,
    _date_claim_literals,
)
from core.pipeline.state import _audit_log

logger = logging.getLogger(__name__)

#: 规则层 `signature_pairing` 把「栏名」写进 `ocr_text`（`label=负责人 date_only=1`）。
#: 栏名可能含空格（如「QA 批准」），故用非贪婪到 `date_only=` 或行尾，不按空白切。
_LABEL_RE = re.compile(r"label=(.*?)(?:\s+date_only=|\s*$)")

#: B12-9：栏名的**书写别名** —— 规则层写「QC批准/日期」，LLM 文案写「QC批准人」。
#: 只取 `/` 前的核心词，不引入任何语义猜测。
_SENTENCE_SPLIT_RE = re.compile(r"[。；;，,\n]+")

#: 缺陷措辞。用于把「栏名」与「缺陷断言」**绑在同一句**里 —— 否则
#: 「QC批准人签名齐全，复核人签名缺失」这类的另一栏缺陷会被第一栏的标签连坐。
_DEFECT_WORDS: tuple[str, ...] = (
    "缺失", "为空", "空白", "无签名", "无姓名", "未签", "未填", "不完整", "缺少", "没有",
)


def _label_aliases(label: str) -> set[str]:
    """栏名及其书写别名（`QC批准/日期` → 也认 `QC批准`）。"""
    label = label.strip()
    if not label:
        return set()
    aliases = {label}
    core = label.split("/", 1)[0].strip()
    if core:
        aliases.add(core)
    return aliases


def _completeness_covered_by_rule_unreadable(
    description: str | None, labels: set[str],
) -> bool:
    """LLM 的 `completeness` 是否在重述规则层已判「该栏证据不足」的同一处。

    判据是**缺陷分句归属**：缺陷措辞所在的分句必须自己带栏名（含别名），
    签名/签字可以出现在该分句或**紧邻的前一分句**。实测 r14 p12 的文案是
    「工序负责人检查签名栏中，负责人姓名缺失。」—— 签名在逗号前、缺陷在逗号后，
    按「整句三元组」永远命不中（这正是首版判据在真实产物上漏判的根因）。
    但也不整段搜索：另一栏的真缺陷（「QC批准人签名齐全，复核人签名缺失」）
    其缺陷分句带的是**别的栏名**，不会被首页标签连坐。
    """
    norm_labels = {lb.replace(" ", "").replace("\u3000", "") for lb in labels}
    if not norm_labels:
        return False
    clauses = [
        c.replace(" ", "").replace("\u3000", "")
        for c in _SENTENCE_SPLIT_RE.split(str(description or ""))
        if c.strip()
    ]
    for i, clause in enumerate(clauses):
        if not any(w in clause for w in _DEFECT_WORDS):
            continue
        if not any(lb in clause for lb in norm_labels):
            continue
        prev = clauses[i - 1] if i else ""
        if ("签名" in clause or "签字" in clause
                or "签名" in prev or "签字" in prev):
            return True
    return False


async def _suppress_persisted_llm_noise(db, job_id: str) -> dict:
    """清理**已落库**的 llm 行里三类同源噪声（R133）。

    为什么必须在库上做：`llm_page` 在 Stage 2 每页完成时就已入库，Stage 3 的
    `_is_unfounded_self_review` / `_same_literal_covered_by` 只看**内存列表**，
    对已落库的行无效 —— 与 0-64 同一病根（"护栏写好了，但没作用到这类行"）。

    两类（都只动 `llm_page` / `llm_cross`）：

    1. **前提不可判的 self_review**：同页规则层已判 `signature_unreadable`
       （无法区分"真同一人"与"OCR 把两人读成一人"）⇒ LLM 的同一人断言无依据，
       删除；规则层那条 info 已保留原始识别串，复核员看原页即可。
       实证：10 页记录 p4，页图核对为两人，LLM 仍报「均签署为'王小雨'」。
    2. **同一处日期读数被两种类型重复报**：同页 + 同一日期字面量，只留严重度
       最高的一条（同 0-75 口径；`year_contradiction`/`time_reversal` 断言的是
       关系，不在此列）。
    3. **同页同栏「只识别到日期、没识别到姓名」重复**：规则层
       （`signature_pairing`）已判 `completeness` + `evidence_strength='unreadable'`
       并进核对集，LLM 的 `completeness` 说同一栏就是第二张卡。判据只到
       **精确同类型 + 同栏名标签（含书写别名）+ 同句缺陷断言** ——
       不扩张到 `signature_*` 族（R95/A9：不同缺陷不得互吞，否则真缺陷被静默漏报）。
    """
    from core.pipeline import db_lock

    cur = await db.execute(
        "SELECT page FROM findings WHERE job_id = ? AND source = 'rule' "
        "AND type = 'signature_unreadable'", (job_id,),
    )
    unreadable = {r[0] for r in await cur.fetchall()}

    # R133 续：规则层已用**同类型**判据覆盖的页 ⇒ LLM 同名类型行是重复卡片。
    # 与内存路径 `_overlap_covered_by` 的「规则层用精确类型」口径一致（不套
    # 类型族，避免一条「签名日期倒置」吞掉独立的「签名人不符」）。
    # 实测 sy_r5：p7 rule/llm 各一条 `signature_time_anomaly`、p8 rule/llm 各
    # 一条 `suspicious_date`，同一处证据两张卡。
    cur = await db.execute(
        "SELECT page, type, ocr_text FROM findings WHERE job_id = ? AND source = 'rule' "
        "AND type IN ('suspicious_date', 'signature_time_anomaly')", (job_id,),
    )
    rule_dates = set()
    #: 规则层「文档级聚合 + 明确声明日期类不可信」覆盖的页（R133 续）。
    #: 这类行的 `type` 固定是 `suspicious_date`，而 LLM 同一处 OCR 年份误读可能
    #: 被标成 `signature_time_anomaly` ⇒ 按「同页同类型」的旧判据压不住，复核页
    #: 仍会出现两张卡（实测 sy_r7 p8：rule/suspicious_date + llm_page/signature_time_anomaly）。
    #: 聚合行的 `page_list` 落在 `ocr_text`（`pages=[…]`），故按其中列出的页收敛。
    rule_date_pages: set[int] = set()
    for page, ftype, ocr in await cur.fetchall():
        rule_dates.add((page, str(ftype or "").lower()))
        txt = str(ocr or "")
        if not txt.startswith("aggregated kind="):
            continue
        rule_date_pages.add(page)
        m = _AGG_PAGES_RE.search(txt)
        if m:
            for tok in m.group(1).split(","):
                tok = tok.strip()
                if tok.isdigit():
                    rule_date_pages.add(int(tok))

    # 规则层已按「领用/使用/损耗」表判定算术不成立（ocr_text 带 balance_row 标记）
    # ⇒ 同页 LLM 对同一张表的平衡描述是重复卡片。实测 sy_r5 漏报由规则补上、
    # sy_r6 由 LLM 报出：两者都在时保留规则（确定性），否则报告里会有两张卡。
    cur = await db.execute(
        "SELECT page FROM findings WHERE job_id = ? AND source = 'rule' "
        "AND type = 'mass_balance' AND ocr_text LIKE 'balance_row=%'", (job_id,),
    )
    rule_balance_pages = {r[0] for r in await cur.fetchall()}

    # B12-9 收口：规则层已判「该签名栏只识别到日期、没识别到姓名」= 证据不足
    # （`signature_pairing` 产出的 `completeness` + `evidence_strength='unreadable'`）。
    # 同页 LLM 的 `completeness` 说同一栏「有日期但无姓名」就是同一处证据的第二张卡
    # —— 主清单里只剩 LLM 的结论，规则层那条诚实判据反而被藏进核对集（实测 p12）。
    cur = await db.execute(
        "SELECT page, ocr_text FROM findings WHERE job_id = ? AND source = 'rule' "
        "AND type = 'completeness' AND evidence_strength = 'unreadable'", (job_id,),
    )
    rule_unreadable_labels: dict[int, set[str]] = {}
    for page, ocr in await cur.fetchall():
        m = _LABEL_RE.search(str(ocr or ""))
        if m:
            rule_unreadable_labels.setdefault(page, set()).update(
                _label_aliases(m.group(1))
            )

    # R141 P1：已裁决（confirmed/rejected/corrected）行是人工复核结论（审计
    # 证据），绝不进入折叠计划 —— SELECT 先挡一道，下方 DELETE 再以
    # status='pending' 兜底（与本文件兄弟函数同一纪律）。
    cur = await db.execute(
        "SELECT id, page, type, severity, description, ocr_text, source FROM findings "
        "WHERE job_id = ? AND source IN ('llm_page', 'llm_cross') "
        "AND type IN ('self_review', 'suspicious_date', 'signature_time_anomaly', "
        "'mass_balance', 'completeness') AND status = 'pending'",
        (job_id,),
    )
    rows = [dict(r) for r in await cur.fetchall()]

    drop: dict[int, str] = {}
    for r in rows:
        if r["type"] == "self_review" and r["page"] in unreadable:
            # T3-7：台账 reason 必须可抽检到触发规则类型（兄弟 reason 均带
            # 机器可辨前缀），嵌入 signature_unreadable 而非只写人类文案。
            drop[r["id"]] = "unfounded_self_review（同页 signature_unreadable：签名被规则层判为辨认不可靠）"

    keep: dict[tuple, dict] = {}
    for r in rows:
        if r["type"] == "completeness":
            # B12-9：只认「同页 + 同栏名（含别名）+ 同句缺陷断言」的 `completeness`。
            # 栏名由规则层 `ocr_text` 的 `label=` 给出（不是从 LLM 文案反推）。
            if _completeness_covered_by_rule_unreadable(
                r["description"], rule_unreadable_labels.get(r["page"], set())
            ):
                drop.setdefault(
                    r["id"],
                    "rule_unreadable_same_label（同页规则层已判该签名栏证据不足，"
                    "LLM 同栏 completeness 为重复卡片）",
                )
                continue
        if (r["type"] == "mass_balance" and r["page"] in rule_balance_pages
                and any(k in (r["description"] or "")
                        for k in ("平衡", "领用", "使用", "损耗"))):
            drop.setdefault(
                r["id"], "rule_balance_row（规则层已按领用/使用/损耗表判定，LLM 同表描述为重复）"
            )
            continue
        if r["type"] not in _DATE_DEDUP_TYPES:
            continue
        if r["page"] in rule_date_pages:
            drop.setdefault(
                r["id"],
                "rule_aggregated_date（同页规则层已聚合日期类判定并声明不可信，LLM 日期行为同源重复）",
            )
            continue
        if (r["page"], str(r["type"]).lower()) in rule_dates:
            drop.setdefault(
                r["id"], "rule_same_type（同页同类型规则判据已覆盖，规则层为权威）"
            )
            continue
        lits = _date_claim_literals(r)
        if not lits:
            continue
        for lit in lits:
            key = (r["page"], lit)
            prev = keep.get(key)
            if prev is None:
                keep[key] = r
                continue
            rank = {"info": 0, "warning": 1, "critical": 2}
            #: 保留更重的一条：prev 更重就丢 r，否则丢 prev（别把方向写反 ——
            #: 单测 `test_same_literal_keeps_heaviest` 就是这条的判别力来源）。
            loser = r if rank.get(prev["severity"], 0) >= rank.get(r["severity"], 0) else prev
            drop.setdefault(
                loser["id"], f"same_literal({lit}) 同页同字面量重复，已保留更重的一条"
            )

    if not drop:
        return {"deleted": 0}
    # T3-7：删除 ≠ 静默抑制 —— 与 DELETE 同一事务登记 finding_suppressions
    # （reason 非空、可回退、可抽检）。构造点复用 spec_guard 的唯一 SQL/行
    # 映射（stage2 / api 同源），不在这里另写一套 INSERT。
    from core.rules.spec_guard import SUPPRESSION_INSERT_SQL, suppression_rows

    rows_by_id = {r["id"]: r for r in rows}
    async with db_lock:
        for fid, reason in drop.items():
            r = rows_by_id[fid]
            for params in suppression_rows(job_id, r["page"], [{
                "finding": r,
                "reason": reason,
                "evidence": {
                    "rule": "core.pipeline.stage3_persisted._suppress_persisted_llm_noise",
                    "finding_id": fid,
                },
            }]):
                await db.execute(SUPPRESSION_INSERT_SQL, params)
            # SQL 再挡一次 status='pending'：SELECT 与 DELETE 之间可能插入人工
            # 裁决（对齐本文件文档级折叠的「SQL 再挡一次」纪律），绝不删复核结论。
            await db.execute(
                "DELETE FROM findings WHERE id = ? AND job_id = ? AND status = 'pending'", (fid, job_id),
            )
        await db.commit()
    detail = [{"id": k, "reason": v} for k, v in drop.items()]
    await _audit_log(
        db, job_id, "persisted_llm_noise_removed",
        f"count={len(drop)} — 已落库 llm 行的同源噪声清理（详见 detail）; "
        f"detail={json.dumps(detail[:40], ensure_ascii=False)}",
    )
    logger.info(f"[{job_id}] DB: 清理 %d 条已落库 llm 噪声", len(drop))
    return {"deleted": len(drop)}


async def _collapse_persisted_blank_form(
    db, job_id: str, pages: list[int],
) -> dict:
    """清理**空白模板页**上已落库的 LLM「缺失」结论（P0，2026-11-24）。

    为什么必须在库上做：`llm_page` 在 Stage 2 已入库，Stage 3 内存里的
    `reduce_blank_form_noise` 看不到它们 —— 与 0-64 / W1 同一病根。

    只删**无执行证据的表单页**（页清单由 `core.blank_form.unfilled_pages`
    算出，判据唯一）上、**断言"没填/没识别"**的 `completeness` 行；批号
    不一致、参数超差等实质结论不受影响（`is_absence_claim` 排除）。
    只动 pending 行（人工已裁决的结论是审计证据，绝不改写）。

    折叠 ≠ 静默删除：删除条数、页清单与原文样例写入 `audit_log`，且同一
    事实上会保留一条文档级摘要（`reduce_blank_form_noise` 产出）。
    """
    from core.blank_form import is_absence_claim
    from core.pipeline import db_lock

    pages = sorted({int(p) for p in (pages or [])})
    if not pages:
        return {"deleted": 0}
    marks = ",".join("?" * len(pages))
    cur = await db.execute(
        f"SELECT id, page, type, description FROM findings WHERE job_id = ? "
        f"AND page IN ({marks}) AND source IN ('llm_page', 'llm_cross') "
        f"AND type = 'completeness' AND status = 'pending' "
        # 已聚合/已收敛的行不再动：它们可能跨了空白页与非空白页，删掉会连
        # 非空白页的证据一起丢失。
        f"AND aggregate_meta IS NULL",
        (job_id, *pages),
    )
    drop: dict[int, dict] = {}
    for r in await cur.fetchall():
        row = dict(r)
        if is_absence_claim(row):
            drop[row["id"]] = row
    if not drop:
        return {"deleted": 0}

    by_page: dict[int, int] = {}
    for row in drop.values():
        by_page[row["page"]] = by_page.get(row["page"], 0) + 1
    detail = [
        {"page": row["page"], "description": str(row["description"] or "")[:120]}
        for row in list(drop.values())[:40]
    ]
    async with db_lock:
        for fid in drop:
            # SELECT 已过滤 pending，SQL 再挡一次（双保险）：计划与执行之间
            # 可能插入人工裁决，已裁决行绝不删。
            await db.execute(
                "DELETE FROM findings WHERE id = ? AND job_id = ? AND status = 'pending'",
                (fid, job_id),
            )
        await db.commit()
    await _audit_log(
        db, job_id, "blank_form_absence_folded",
        f"deleted={len(drop)} pages={sorted(by_page)} counts={by_page} — "
        f"空白模板/无执行证据页上的 LLM 缺失类结论已折叠为文档级提示"
        f"（原文样例见 detail）; detail={json.dumps(detail, ensure_ascii=False)}",
    )
    logger.info(
        "[%s] DB: 空白模板页折叠 %d 条 LLM 缺失类结论（pages=%s）",
        job_id, len(drop), sorted(by_page),
    )
    return {"deleted": len(drop), "by_page": by_page}


async def _collapse_persisted_document_facts(db, job_id: str) -> dict:
    """把**已落库**的页级 LLM「文档级事实」收敛为一条（TODO 0-64）。

    为什么必须单独一层：`reduce_document_level_facts` 只跑在 Stage 3 的**内存**
    findings 上，而 `llm_page` 在 Stage 2 每页完成时就已落库、**不在那个列表里**
    ⇒ 页级 LLM 在 p5 与 p10 各报一条「批生产记录缺少生产日期信息」，两条谁也
    收不到（实测 `4cffb358`，10 页，复核页上就是两张一模一样的卡片）。

    判据在 `core.finding_noise.plan_document_level_collapse`（纯函数，复用 CR-10
    的 `document_fact_kind` 分类器 —— 不新造词表，两套词表必然漂移）。这里只
    执行计划：改保留行 → 删多余行 → 落审计。
    """
    from core.finding_noise import plan_document_level_collapse
    from core.pipeline import db_lock

    cursor = await db.execute(
        "SELECT id, page, type, severity, description, source, status, "
        "guard_reason, aggregate_meta FROM findings WHERE job_id = ? "
        "AND source IN ('llm_page', 'llm_cross') "
        "AND type IN ('completeness', 'suspicious_date')",
        (job_id,),
    )
    plan = plan_document_level_collapse([dict(r) for r in await cursor.fetchall()])
    if not plan["update"]:
        return plan
    async with db_lock:
        for fid, cols in plan["update"].items():
            await db.execute(
                "UPDATE findings SET description = ?, severity = ?, ocr_text = ?, "
                "aggregate_meta = ?, guard_reason = ? WHERE id = ? AND job_id = ?",
                (cols["description"], cols["severity"], cols["ocr_text"],
                 json.dumps(cols["aggregate_meta"], ensure_ascii=False),
                 cols["guard_reason"], fid, job_id),
            )
        if plan["delete_ids"]:
            marks = ",".join("?" * len(plan["delete_ids"]))
            # 计划与执行之间可能插入复核动作（人工刚好确认了那条）⇒ SQL 再挡一次：
            # 只删 pending。判据在计划里，这是**兜底围栏**，不是第二套判据。
            await db.execute(
                f"DELETE FROM findings WHERE job_id = ? AND status = 'pending' "
                f"AND id IN ({marks})",
                (job_id, *plan["delete_ids"]),
            )
        await db.commit()
    await _audit_log(
        db, job_id, "findings_doc_level_collapsed",
        f"merged={len(plan['delete_ids'])} "
        f"groups={json.dumps(plan['groups'], ensure_ascii=False)} — 文档级事实"
        f"（模板级）原逐页重复，已收敛为 1 条并标注页清单",
    )
    logger.info(
        f"[{job_id}] doc-level facts collapsed: "
        f"{sum(g['count'] for g in plan['groups'].values())} rows → "
        f"{len(plan['groups'])} row(s)"
    )
    return plan


async def _collapse_persisted_completeness(
    db, job_id: str, *, total_pages: int | None = None,
) -> dict:
    """把**已落库**的 LLM 模板级 completeness 折叠为摘要（W1）。

    与 `_collapse_persisted_document_facts` 同一形态：判据在
    `core.finding_noise.plan_completeness_collapse`（纯函数），这里只执行
    "改保留行 → 删多余行 → 落审计"。只动 pending 的 LLM 行；已裁决行与
    规则行不动（规则行在内存路径已由 `reduce_completeness_noise` 治理）。
    """
    from core.finding_noise import plan_completeness_collapse
    from core.pipeline import db_lock

    if total_pages is None:
        cursor = await db.execute(
            "SELECT total_pages FROM jobs WHERE id = ?", (job_id,)
        )
        row = await cursor.fetchone()
        total_pages = int(row["total_pages"]) if row and row["total_pages"] else None

    cursor = await db.execute(
        "SELECT id, page, type, severity, description, ocr_text, source, "
        "status, evidence_strength, guard_reason, aggregate_meta "
        "FROM findings WHERE job_id = ? AND type = 'completeness' "
        "AND source IN ('llm_page', 'llm_cross')",
        (job_id,),
    )
    plan = plan_completeness_collapse(
        [dict(r) for r in await cursor.fetchall()],
        total_pages=total_pages,
    )
    if not plan["update"]:
        return plan
    async with db_lock:
        for fid, cols in plan["update"].items():
            await db.execute(
                "UPDATE findings SET page = ?, description = ?, severity = ?, "
                "ocr_text = ?, evidence_strength = ?, aggregate_meta = ?, "
                "guard_reason = ? WHERE id = ? AND job_id = ? AND status = 'pending'",
                (
                    cols["page"], cols["description"], cols["severity"],
                    cols["ocr_text"], cols.get("evidence_strength"),
                    json.dumps(cols["aggregate_meta"], ensure_ascii=False),
                    cols["guard_reason"], fid, job_id,
                ),
            )
        if plan["delete_ids"]:
            # 与文档级事实同款兜底：执行与计划之间可能有人工裁决插入，
            # SQL 再挡一次 status='pending'，绝不删复核结论。
            for start in range(0, len(plan["delete_ids"]), 500):
                chunk = plan["delete_ids"][start:start + 500]
                marks = ",".join("?" * len(chunk))
                await db.execute(
                    f"DELETE FROM findings WHERE job_id = ? AND status = 'pending' "
                    f"AND id IN ({marks})",
                    (job_id, *chunk),
                )
        await db.commit()
    await _audit_log(
        db, job_id, "completeness_aggregated",
        f"merged={len(plan['delete_ids'])} "
        f"groups={json.dumps(plan['groups'], ensure_ascii=False)} — 模板级"
        f"完整性缺口同页/整单重复，已折叠为摘要并保留页清单与成员明细",
    )
    logger.info(
        f"[{job_id}] completeness collapsed: "
        f"{sum(g['count'] for g in plan['groups'].values())} rows → "
        f"{len(plan['groups'])} row(s)"
    )
    return plan
