"""W1：模板级 completeness 家族分类 + 同页/整单聚合 + 已落库折叠计划。

覆盖三类风险（每条都对应一次真实踩坑）：
1. **误吞真信号**：参数空白、勾选不可判读、critical、关键参数原因不得归类；
2. **该合的没合**：LLM 通道（无 time=空 标记）签名/日期/版本必须能聚合；
3. **折叠丢信息**：摘要的 count/pages/members 必须守恒，可追溯到每一条原文。
"""
from __future__ import annotations

from core.finding_noise import (
    completeness_family,
    plan_completeness_collapse,
    reduce_completeness_noise,
)


def _c(page: int, text: str = "", desc: str = "", *,
       severity: str = "warning", typ: str = "completeness",
       es: str | None = None, cause: str | None = None,
       source: str = "llm_page", fid: int | None = None,
       status: str = "pending") -> dict:
    f = {
        "id": fid,
        "page": page,
        "type": typ,
        "severity": severity,
        "description": desc or text,
        "ocr_text": text,
        "source": source,
        "status": status,
        "evidence_strength": es,
    }
    if cause:
        # 与 core.rules.finding_aggregate.AGG_CAUSE 的真实值保持一致。
        f["_agg_cause"] = cause
    return f


class TestFamilyClassifier:
    def test_version_and_production_date(self):
        assert completeness_family(
            _c(1, desc="文件版本号字段缺失。")
        ) == "missing_version"
        assert completeness_family(
            _c(1, desc="生产日期字段缺失。")
        ) == "missing_production_date"

    def test_missing_year_same_page(self):
        for desc in ("水洗结束时间...缺少日期信息。", "缺少年份信息。"):
            assert completeness_family(_c(45, desc=desc)) == "missing_year"

    def test_signature_date_requires_same_clause(self):
        assert completeness_family(
            _c(18, desc="复核者签名栏存在但未填写日期。")
        ) == "signature_date"
        assert completeness_family(
            _c(17, desc="未提供签名日期。")
        ) == "signature_date"
        # 反例：日期已填、缺的是姓名 —— 不能误归"签名缺日期"。
        assert completeness_family(
            _c(4, desc="指令人： 日期： 2015.01.20；签名处姓名缺失。")
        ) == "signature"

    def test_role_specific_signature(self):
        assert completeness_family(
            _c(9, desc="复核者签名栏为空。")
        ) == "reviewer"
        assert completeness_family(
            _c(29, desc="QC批准人姓名缺失。")
        ) == "qa"
        assert completeness_family(
            _c(7, desc="负责人签名栏为空。")
        ) == "signature"

    def test_blank_row(self):
        assert completeness_family(
            _c(33, desc="表格中存在空白行，可能为印刷表单的未用行。")
        ) == "blank_row"

    def test_high_value_items_never_classified(self):
        # 参数读数空白：真实缺陷，必须逐条可见。
        assert completeness_family(
            _c(14, desc="盐酸调节后pH记录数据为空。")
        ) is None
        # 参数值语义可疑：不是模板页眉/签名缺口。
        assert completeness_family(
            _c(6, desc="磷酸用量记录为批号，疑似为批号而非用量值。")
        ) is None
        # 勾选矛盾：不是签名/页眉家族，不聚合（B12-2 走核对集）。
        assert completeness_family(
            _c(39, desc="是否发生偏差：勾选值与标注自相矛盾。", es="unreadable")
        ) is None
        # critical 永不折叠。
        assert completeness_family(
            _c(9, desc="复核者签名栏为空。", severity="critical")
        ) is None
        # 关键参数证据缺口原因。
        f = _c(9, desc="复核者签名栏为空。")
        f["_agg_cause"] = "key_param_unverified"
        assert completeness_family(f) is None

    def test_non_completeness_is_none(self):
        assert completeness_family(
            _c(1, desc="复核者签名栏为空。", typ="param_out_of_spec")
        ) is None

    def test_empty_description_and_batch_header(self):
        assert completeness_family(_c(1, desc="")) is None
        assert completeness_family(
            _c(34, desc="未见批号、生产日期等批次信息字段。")
        ) == "missing_production_date"

    def test_noise_group_key_reuses_family(self):
        from core.finding_noise import noise_group_key
        assert noise_group_key(_c(9, desc="复核者签名栏为空。")) == "reviewer"

    def test_aggregate_meta_skips_missing_page(self):
        from core.finding_noise import _aggregate_meta
        meta = _aggregate_meta("reviewer", [
            _c(1, desc="复核者签名栏为空。"),
            _c(None, desc="无页码条目。"),
        ], pages=[1], count=2)
        assert meta["page_counts"] == {"1": 1}
        assert len(meta["members"]) == 2


class TestSamePageAndDocAggregation:
    def test_same_page_year_merges_and_preserves_members(self):
        items = [_c(45, desc=f"缺少年份信息（第{i}条）。") for i in range(4)]
        kept, rep = reduce_completeness_noise(items, total_pages=51)
        assert len(kept) == 1
        summary = kept[0]
        assert summary["page"] == 45
        assert summary["aggregate_meta"]["count"] == 4
        assert summary["aggregate_meta"]["pages"] == [45]
        assert len(summary["aggregate_meta"]["members"]) == 4
        assert rep["aggregated"] == {}
        assert rep["page_merged"]["missing_year"] == {45: 4}

    def test_llm_signature_document_aggregation(self):
        items = [_c(p, desc="复核者签名栏为空。") for p in range(1, 10)]
        kept, rep = reduce_completeness_noise(items, total_pages=51)
        assert len(kept) == 1
        assert rep["aggregated"]["reviewer"]["count"] == 9
        assert kept[0]["aggregate_meta"]["pages"] == list(range(1, 10))
        # 守恒：9 条成员一条不少地出现在明细里
        assert len(kept[0]["aggregate_meta"]["members"]) == 9

    def test_below_min_group_kept_individual(self):
        items = [_c(p, desc="复核者签名栏为空。") for p in range(1, 8)]
        kept, rep = reduce_completeness_noise(items, total_pages=51)
        assert len(kept) == 7
        assert rep["aggregated"] == {}

    def test_critical_survives_document_aggregation(self):
        items = [_c(p, desc="复核者签名栏为空。") for p in range(1, 10)]
        items.append(_c(20, desc="复核者签名栏为空。", severity="critical"))
        kept, _ = reduce_completeness_noise(items, total_pages=51)
        assert any(
            f.get("severity") == "critical" for f in kept
        ), "critical 条目必须逐条保留，不能被整单摘要吞掉"

    def test_family_item_without_page_stays(self):
        kept, _ = reduce_completeness_noise(
            [_c(None, desc="复核者签名栏为空。")], total_pages=51
        )
        assert len(kept) == 1

    def test_conservation_of_counts(self):
        items = ([_c(p, desc="复核者签名栏为空。") for p in range(1, 10)] +
                 [_c(45, desc="缺少年份信息。") for _ in range(4)] +
                 [_c(1, desc="文件版本号字段缺失。")])
        kept, rep = reduce_completeness_noise(items, total_pages=51)
        page_merged_members = sum(
            f["aggregate_meta"]["count"]
            for f in kept
            if f.get("aggregated") and f["aggregate_meta"].get("pages") == [45]
        )
        accounted = (
            rep["aggregated_total"]
            + page_merged_members
            + sum(1 for f in kept if not f.get("aggregated"))
        )
        # 守恒：整单 9 + 同页 4 + 独立 1 = 14，一条不丢。
        assert accounted == len(items) == 14


class TestPersistedPlanner:
    def test_pending_llm_rows_collapse(self):
        rows = [_c(p, desc="复核者签名栏为空。", fid=100 + p)
                for p in range(1, 10)]
        rows += [_c(45, desc="缺少年份信息。", fid=200 + i) for i in range(4)]
        plan = plan_completeness_collapse(rows, total_pages=51)
        # 9 条 reviewer → 1；4 条 p45 同页 → 1
        assert len(plan["update"]) == 2
        # reviewer 9 → 保留 1 删 8；year 4 → 保留 1 删 3。
        assert len(plan["delete_ids"]) == 8 + 3
        keeper = next(v for v in plan["update"].values()
                      if v["aggregate_meta"]["family"] == "reviewer")
        assert keeper["aggregate_meta"]["count"] == 9
        assert keeper["aggregate_meta"]["pages"] == list(range(1, 10))

    def test_decided_rows_untouched(self):
        rows = [_c(p, desc="复核者签名栏为空。", fid=p, status="confirmed")
                for p in range(1, 10)]
        plan = plan_completeness_collapse(rows, total_pages=51)
        assert plan == {"update": {}, "delete_ids": [], "groups": {}}

    def test_rule_source_not_handled_here(self):
        # 规则行由内存路径处理；已落库折叠只接 llm_page/llm_cross，避免重复。
        rows = [_c(p, text="step_no=1 time=空", fid=p, source="rule")
                for p in range(1, 10)]
        plan = plan_completeness_collapse(rows, total_pages=51)
        assert plan["update"] == {}

    def test_existing_summary_not_reaggregated(self):
        existing = _c(45, desc="全份记录共 9 处同类问题：缺少年份。", fid=1)
        existing["aggregate_meta"] = '{"family":"missing_year","count":9}'
        rows = [existing] + [
            _c(45, desc=f"缺少年份信息（{i}）。", fid=10 + i) for i in range(3)
        ]
        plan = plan_completeness_collapse(rows, total_pages=51)
        # 已有摘要行不参与，避免重跑把摘要当成员再折一次。
        assert 1 not in plan["update"]
        assert 1 not in plan["delete_ids"]

    def test_high_value_row_not_in_plan(self):
        rows = [_c(p, desc="复核者签名栏为空。", fid=p) for p in range(1, 10)]
        rows.append(_c(14, desc="盐酸调节后pH记录数据为空。", fid=999))
        plan = plan_completeness_collapse(rows, total_pages=51)
        assert 999 not in plan["update"]
        assert 999 not in plan["delete_ids"]
