"""B12-2「未识别到 ≠ 缺失」：证据强度打标 → 聚合传播 → 读侧分流。

为什么单写一组（与 B12-1 的 `test_b12_table_header_presence.py` 互补）：

- B12-1 解决"模板根本没有这一栏 ⇒ 别报"；B12-2 解决"栏在、但 OCR 读不清
  ⇒ 别当记录缺陷"。两者都**不删除**信息（D-B12-a），区别在落点：
  `unreadable` 进「需人工核对」，`absent`（有同角色具名签署作证的确认空白）
  留在主清单。
- 判据必须是**结构化字段** `evidence_strength`：描述关键词二次猜测会让同一条
  事实因为改个标点换通道（本组用"描述里含'未识别到签名'但无字段"的反例锁死）。
- 聚合摘要必须继承成员一致的证据强度，否则逐条明细进了核对集、摘要（无字段）
  却回到主清单 —— 这是最典型的"假修复"，本组用正反两向钉住。
- 读侧分流必须唯一入口（`split_manual_check`），报告附录要保留条目（防假删）。
"""
from __future__ import annotations

import aiosqlite

from api.report import _append_manual_check_section, _generate_markdown
from core.finding_noise import reduce_completeness_noise
from core.finding_quality import (
    EVIDENCE_STRENGTH_ABSENT,
    EVIDENCE_STRENGTH_UNREADABLE,
    needs_manual_check,
    split_manual_check,
)
from core.rules.rule_doc import _check_check_consistency, _check_completeness
from core.signature_pairing import pairing_findings
from db.client import _migrate_v18


def _step(step_no: str, *, with_time: bool, sigs: list[dict] | None = None) -> dict:
    step: dict = {"step_no": step_no, "operation": "放罐"}
    if with_time:
        step["start_time"] = "09:00"
    if sigs:
        step["signatures"] = sigs
    return step


def _finding(**kw) -> dict:
    base = {
        "id": kw.pop("id", 1),
        "page": kw.pop("page", 1),
        "type": kw.pop("type", "completeness"),
        "severity": kw.pop("severity", "warning"),
        "description": kw.pop("description", "示例"),
        "status": kw.pop("status", "pending"),
        "ocr_text": kw.pop("ocr_text", ""),
        "source": kw.pop("source", "rule"),
        "tier": kw.pop("tier", "rule"),
    }
    base.update(kw)
    return base


# ===========================================================================
# 生产者：规则层打标
# ===========================================================================
class TestProducerTags:
    def test_signature_missing_findings_are_unreadable(self):
        """「未识别到…签名」= 证据不足 ⇒ 核对集（不删除）。"""
        pages = [{"page": 8, "steps": [_step("1", with_time=True)]}]
        got = _check_completeness(pages)
        sig = [f for f in got if "未识别到" in f["description"]]
        assert len(sig) == 3, got
        assert all(f["evidence_strength"] == EVIDENCE_STRENGTH_UNREADABLE for f in sig)

    def test_blank_slot_findings_are_absent(self):
        """空槽位有"同角色另有具名签署"作证 ⇒ 确认空白，留主清单。"""
        sigs = [
            {"role": "reviewer", "name": "陈一", "sign_time": "2025.06.30"},
            {"role": "reviewer", "name": "", "sign_time": ""},
        ]
        pages = [{"page": 8, "steps": [_step("1", with_time=True, sigs=sigs)]}]
        got = _check_completeness(pages)
        blank = [f for f in got if "签名栏" in f["description"]]
        assert blank, got
        assert all(f["evidence_strength"] == EVIDENCE_STRENGTH_ABSENT for f in blank)

    def test_date_only_signature_cell_is_unreadable_but_name_only_is_not(self):
        """「只识别到日期」= OCR 漏掉姓名 ⇒ 核对集；「只有姓名没日期」是真缺陷。"""
        html = "<table><tr><td>复核人：2025.02.21</td></tr></table>"
        got = pairing_findings(1, html)
        date_only = [f for f in got if "date_only" in f["ocr_text"]]
        assert date_only
        assert all(f["evidence_strength"] == EVIDENCE_STRENGTH_UNREADABLE
                   for f in date_only)

        html2 = "<table><tr><td>中控QA签名/日期：赵阿珍</td></tr></table>"
        got2 = pairing_findings(1, html2)
        name_only = [f for f in got2 if "name_only" in f["ocr_text"]]
        assert name_only
        assert all("evidence_strength" not in f for f in name_only)

    def test_uncheckable_checkbox_is_unreadable(self):
        pages = [{"page": 3, "steps": [{
            "checks": [{"item": "温度", "selected": "无法识别", "marker": ""}],
        }]}]
        got = _check_check_consistency(pages)
        assert got and got[0]["evidence_strength"] == EVIDENCE_STRENGTH_UNREADABLE

    def test_empty_box_read_as_no_is_unreadable(self):
        """空框却读作「否」⇒ 选项不可信，属"看不清"，不得留在主清单。

        r14 p3 实测：「变更后第一批」「转产后第一批」两条正是这个形态，
        人工标注为误报；此前只降为 info、缺 evidence_strength ⇒ 仍进主清单。
        """
        pages = [{"page": 3, "steps": [{"checks": [
            {"item": "变更后第一批", "selected": "否", "marker": "☐"},
        ]}]}]
        got = _check_check_consistency(pages)
        assert len(got) == 1
        assert "勾选标记与选项不一致" in got[0]["description"]
        assert got[0]["evidence_strength"] == EVIDENCE_STRENGTH_UNREADABLE

    def test_confirmed_no_without_contradiction_stays_main(self):
        """反向控制：选中「否」且标记不是空框（如手写√）仍是 warning 主清单。

        语义是否预期取决于题面极性（p51「是否发生偏差=否」），本层不做语义
        判断；只把"标记与选择自相矛盾"的不可信项分流。
        """
        pages = [{"page": 3, "steps": [{"checks": [
            {"item": "是否发生偏差", "selected": "否", "marker": "√"},
        ]}]}]
        got = _check_check_consistency(pages)
        assert got and "evidence_strength" not in got[0]


# ===========================================================================
# 聚合：摘要继承成员一致强度
# ===========================================================================
class TestAggregationPropagation:
    def _items(self, strength: str | None, n: int = 8) -> list[dict]:
        out = []
        for i in range(n):
            f = _finding(
                id=i + 1, page=i + 1, type="completeness",
                ocr_text="step_no=1 reviewer=空",
                description=f"第{i + 1}页 未识别到复核人签名",
            )
            if strength:
                f["evidence_strength"] = strength
            out.append(f)
        return out

    def test_unanimous_unreadable_summary_is_unreadable(self):
        kept, report = reduce_completeness_noise(
            self._items(EVIDENCE_STRENGTH_UNREADABLE), total_pages=8,
        )
        assert report["aggregated_total"] == 8
        summary = report["aggregated"]["signature"]["summary"]
        assert summary["evidence_strength"] == EVIDENCE_STRENGTH_UNREADABLE
        assert needs_manual_check(summary)

    def test_mixed_or_untagged_summary_stays_in_main_list(self):
        """混合组不许整组藏进核对集（会掩盖真缺失）⇒ 无字段、留主清单。"""
        items = self._items(EVIDENCE_STRENGTH_UNREADABLE, 4) + \
            self._items(EVIDENCE_STRENGTH_ABSENT, 4)
        kept, report = reduce_completeness_noise(items, total_pages=8)
        summary = report["aggregated"]["signature"]["summary"]
        assert "evidence_strength" not in summary or not summary["evidence_strength"]
        assert not needs_manual_check(summary)


# ===========================================================================
# 读侧：唯一分流入口（结构化字段，不做关键词猜测）
# ===========================================================================
class TestReadSideSplit:
    def test_split_keeps_both_sides(self):
        findings = [
            _finding(id=1),
            _finding(id=2, evidence_strength=EVIDENCE_STRENGTH_ABSENT),
            _finding(id=3, evidence_strength=EVIDENCE_STRENGTH_UNREADABLE),
        ]
        main, manual = split_manual_check(findings)
        assert [f["id"] for f in main] == [1, 2]
        assert [f["id"] for f in manual] == [3]

    def test_description_keyword_alone_does_not_move_finding(self):
        """反例：描述里出现"未识别到签名"但无结构化字段 ⇒ 不换通道。"""
        f = _finding(description="第1页 未识别到复核人签名（如原页已签，属 OCR 漏识别）")
        assert not needs_manual_check(f)
        assert split_manual_check([f])[1] == []

    def test_report_appendix_keeps_unreadable_items_and_main_list_excludes_them(self):
        """报告：主清单不出现"未识别到"，附录逐条保留（防假删）。"""
        job = {
            "id": "job-1", "filename": "record.pdf", "status": "review",
            "total_pages": 1, "created_at": "2026-01-01 00:00",
        }
        findings = [
            _finding(id=1, description="第1页 复核人签名栏为空"),
            _finding(
                id=2, description="第1页 未识别到复核人签名（如原页已签，属 OCR 漏识别）",
                evidence_strength=EVIDENCE_STRENGTH_UNREADABLE,
            ),
        ]
        md = _generate_markdown(job, findings, total_pages=1)
        main_part, _, appendix = md.partition("## 需人工核对")
        assert "未识别到复核人签名" not in main_part
        assert "未识别到复核人签名" in appendix
        assert "复核人签名栏为空" in main_part
        assert "主清单 1 条 + 需人工核对 1 条" in md

    def test_appendix_builder_lists_every_item(self):
        lines: list[str] = []
        _append_manual_check_section(lines, [
            _finding(id=1, description="A", evidence_strength=EVIDENCE_STRENGTH_UNREADABLE),
            _finding(id=2, page=2, description="B",
                     evidence_strength=EVIDENCE_STRENGTH_UNREADABLE),
        ], lambda s: s)
        text = "\n".join(lines)
        assert text.count("**第") == 2
        assert "A" in text and "B" in text


# ===========================================================================
# 落库：v18 迁移
# ===========================================================================
class TestMigrationV18:
    async def test_adds_column_idempotently(self):
        async with aiosqlite.connect(":memory:") as db:
            db.row_factory = aiosqlite.Row
            await db.execute("CREATE TABLE findings (id INTEGER PRIMARY KEY)")
            await db.commit()
            await _migrate_v18(db)
            cur = await db.execute("PRAGMA table_info(findings)")
            cols = {r["name"] for r in await cur.fetchall()}
            assert "evidence_strength" in cols
            await _migrate_v18(db)  # 幂等：重复执行不报错
