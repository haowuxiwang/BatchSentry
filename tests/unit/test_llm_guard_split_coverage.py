"""TODO 0-86 拆分产物的分支补测 —— llm_guard_dates / llm_guard_checks。

拆分后这两个模块的主流程由 ``test_llm_finding_guard`` 从**公共入口**
（``review_llm_findings`` / ``apply_review``）覆盖；本文件只针对**私有判据**
的边界分支补洞，避免同一份语义在拆分时"看起来搬过去了、其实哪条分支都没跑"。

每个用例的断言都落在**判据结论**（抑制/降级/放过 + 理由文本），不是实现细节；
理由文本里的关键事实（日期、粒度、数字）同时被断言，防止"返了个字符串就算过"。
"""
from __future__ import annotations

from core.rules.llm_guard_checks import (
    _check_handwritten_numeric_conclusion,
    _handwritten_numeric_tokens,
    handwritten_caveat_clause,
    sanitize_accusatory_wording,
)
from core.rules.llm_guard_dates import (
    _check_declared_order,
    _check_production_date_mismatch,
    _check_production_date_premise,
    _check_same_day_contradiction,
    _date_in_pool,
    _document_current_dates,
    _fmt_date,
    _not_after,
    _parse_date_literal,
    _recompute_time_reversal,
    _ref_side_date,
)
from core.rules.llm_guard_values import _finding_text


# ── 日期字面量与粒度 ────────────────────────────────────────────────────


def test_parse_date_literal_rejects_non_numeric():
    """非数字字面量 → None（不得抛出）。"""
    assert _parse_date_literal("x", "y") is None
    assert _parse_date_literal("2025", "01") == (2025, 1, 0)
    assert _parse_date_literal("2025", "01", "20") == (2025, 1, 20)


def test_date_in_pool_month_granularity_requires_same_month():
    """池内同年但不同月 → 不匹配（不做"只记年份"的通配）。"""
    cited = (2025, 1, 20)
    assert not _date_in_pool(cited, {(2025, 2, 0)})
    assert _date_in_pool(cited, {(2025, 1, 0)})      # 池只到月 ⇒ 视为同月
    assert _date_in_pool(cited, {(2025, 1, 20)})
    assert not _date_in_pool(cited, {(2024, 1, 20)})  # 年不等


def test_date_in_pool_day_must_match_or_be_month_only():
    """池内同月不同日 → 不匹配；日=0 视为"只精确到月"。"""
    assert not _date_in_pool((2025, 1, 20), {(2025, 1, 21)})
    assert _date_in_pool((2025, 1, 20), {(2025, 1, 0)})


def test_ref_side_date_defaults_missing_month_and_day():
    from core.rules.llm_guard_dates import _CURRENT_REF_RE

    text = "当前年份 2026 的记录"
    ref = _CURRENT_REF_RE.search(text)
    assert _ref_side_date(text, ref) == (2026, 0, 0)
    text2 = "当前日期：2026.09 的记录"
    ref2 = _CURRENT_REF_RE.search(text2)
    assert _ref_side_date(text2, ref2) == (2026, 9, 0)
    assert _ref_side_date("当前日期 无字面量", _CURRENT_REF_RE.search("当前日期 无字面量")) is None


def test_not_after_granularity_is_fail_open():
    """粒度不明 ⇒ 视作"不晚于"（fail-open），不得误判未来日期。"""
    assert _not_after((2026, 0, 0), (2026, 9, 18)) is True   # 记录只到年
    assert _not_after((2026, 9, 0), (2026, 9, 18)) is True   # 记录只到月
    assert _not_after((2026, 9, 18), (2026, 0, 0)) is True   # 参照只到年
    assert _not_after((2026, 9, 18), (2026, 9, 0)) is True   # 参照只到月
    # 粒度齐全时按真实先后判：年 / 月 / 日三档
    assert _not_after((2024, 12, 31), (2025, 1, 1)) is True
    assert _not_after((2026, 12, 31), (2025, 1, 1)) is False
    assert _not_after((2025, 2, 1), (2025, 3, 1)) is True
    assert _not_after((2025, 4, 1), (2025, 3, 1)) is False
    assert _not_after((2025, 3, 2), (2025, 3, 5)) is True
    assert _not_after((2025, 3, 6), (2025, 3, 5)) is False


def test_fmt_date_month_only():
    assert _fmt_date((2026, 0, 0)) == "2026"
    assert _fmt_date((2026, 9, 0)) == "2026-09"    # 月缺日：不补 -00
    assert _fmt_date((2026, 9, 18)) == "2026-09-18"


# ── 三态重算 ────────────────────────────────────────────────────────────


def test_recompute_skips_non_dict_step():
    """steps 里混入非 dict ⇒ 跳过，不崩、不被计入样本。"""
    assert _recompute_time_reversal({"steps": ["oops"]}) is None
    assert _recompute_time_reversal({
        "page_info": {"production_date": "2025-01-20"},
        "steps": [{"start_time": "09:00", "end_time": "08:00"}],
    }) is True


# ── B1-4 文档级当前日期池 ───────────────────────────────────────────────


def test_document_current_dates_skips_non_dict_and_values():
    findings = [
        "not a dict",
        {"description": "生产日期 2025.01.20 早于当前日期 2026.09.18"},
        {"description": "当前年份 2026 内的记录"},
        {"description": "无参照物"},
        {"description": "当前日期 无字面量"},
    ]
    assert _document_current_dates(findings) == {
        (2026, 9, 18), (2026, 0, 0),
    }


def test_production_date_premise_requires_cited_value_in_pool():
    """引用值不在当前日期池 ⇒ 不去抑制（fail-open）。"""
    f = {"description": "生产日期 2025.01.20 与记录矛盾"}
    assert _check_production_date_premise(f, None, {(2026, 9, 18)}) is None
    # 引用值命中池 ⇒ 前提被证伪，给出抑制理由（含被引用的日期）
    reason = _check_production_date_premise(f, None, {(2025, 1, 0)})
    assert reason is not None and "2025-01-20" in reason
    # 池为空 ⇒ 判不了
    assert _check_production_date_premise(f, None, set()) is None


def test_production_date_mismatch_returns_none_when_unparsable():
    f = {"description": "生产日期 2025.01.20 与记录矛盾"}
    assert _check_production_date_mismatch(f, None) is None
    assert _check_production_date_mismatch(
        {"description": "无日期"}, {"page_info": {"production_date": "2025-01-25"}}
    ) is None
    assert _check_production_date_mismatch(
        f, {"page_info": {"production_date": ""}}
    ) is None
    # 页内只到月 ⇒ 与引用日匹配（不报矛盾）
    assert _check_production_date_mismatch(
        f, {"page_info": {"production_date": "2025-01"}}
    ) is None
    # 页内不同日 ⇒ 弱证据降级理由
    reason = _check_production_date_mismatch(
        f, {"page_info": {"production_date": "2025-01-25"}}
    )
    assert reason is not None and "2025-01-25" in reason


# ── 声明方向 / 同日自证其伪 ─────────────────────────────────────────────


def test_declared_order_no_dates_or_unknown_word():
    assert _check_declared_order({"description": "签名时间有问题"}) == (None, None)
    # 有方向词但两侧缺日期 ⇒ 判不了
    assert _check_declared_order(
        {"description": "开始时间晚于结束时间"}
    ) == (None, None)
    # 方向自洽 ⇒ 不干预
    assert _check_declared_order(
        {"description": "2025.01.20 早于 2025.01.25"}
    ) == (None, None)
    # 参照物是墙钟 ⇒ 交给 _check_current_date_reference 独占
    assert _check_declared_order(
        {"description": "2027.01.17 早于 当前日期 2026.09.18"}
    ) == (None, None)
    # 方向相反 ⇒ 只降级，并在理由里纠正
    suppress, downgrade = _check_declared_order(
        {"description": "2025.01.25 早于 2025.01.20"}
    )
    assert suppress is None
    assert downgrade is not None and "晚于" in downgrade
    # 两侧同一天却断言先后 ⇒ 抑制（同日不构成倒置）
    suppress2, downgrade2 = _check_declared_order(
        {"description": "2025.06.03 早于 2025.06.03"}
    )
    assert suppress2 is not None and "同一天" in suppress2
    assert downgrade2 is None


def test_same_day_contradiction_guards():
    assert _check_same_day_contradiction({"description": "签名日期有问题"}) is None
    assert _check_same_day_contradiction(
        {"description": "签名日期 2025.06.03 晚于 复核日期"}
    ) is None  # 无"相同/一致"自述
    assert _check_same_day_contradiction(
        {"description": "签名日期均为 2025.06.03 10:00，晚于复核 2025.06.03 09:00"}
    ) is None  # 有具体时刻 ⇒ 可能是真实同日先后
    assert _check_same_day_contradiction(
        {"description": "签名日期 2025.06.03 早于 复核日期 2025.06.05"}
    ) is None  # 两个不同日期 ⇒ 判不了
    assert _check_same_day_contradiction(
        {"description": "签名日期与复核日期一致，2025.06.03 早于 2025.06.05"}
    ) is None  # 自述"一致"但给出两个不同日期 ⇒ 判不了
    reason = _check_same_day_contradiction(
        {"description": "签名日期与复核日期均为 2025.06.03，复核日期不应早于签名日期"}
    )
    assert reason is not None and "2025-06-03" in reason


# ── R132 手写数值 / 指控措辞 ─────────────────────────────────────────────


def test_handwritten_tokens_cover_all_sources_and_skip_non_dict():
    structured = {
        "steps": [
            "not a dict",
            {
                "parameters": [
                    "not a dict",
                    {"value": "领用 20.5", "value_source": "handwritten"},
                    {"value": "使用 30", "value_source": "printed"},
                ],
                "measurements": [
                    "not a dict",
                    {"values": {"A": {"actual": "13.6", "value_source": "handwritten"}}},
                ],
                "handwritten": ["损耗 0"],
            },
        ]
    }
    assert _handwritten_numeric_tokens(structured) == {"20.5", "13.6", "0"}
    assert _handwritten_numeric_tokens(None) == set()


def test_handwritten_conclusion_needs_type_comparison_and_cited_number():
    structured = {"steps": [{"parameters": [
        {"value": "20", "value_source": "handwritten"},
    ]}]}
    # 非 mass_balance ⇒ 不管
    assert _check_handwritten_numeric_conclusion(
        {"type": "time_reversal", "description": "使用 20 多于领用"}, structured
    ) is None
    # 无比较语义 ⇒ 不管
    assert _check_handwritten_numeric_conclusion(
        {"type": "mass_balance", "description": "领用数 20"}, structured
    ) is None
    # 无引用数字 ⇒ 不管
    assert _check_handwritten_numeric_conclusion(
        {"type": "mass_balance", "description": "物料不平衡"}, structured
    ) is None
    reason = _check_handwritten_numeric_conclusion(
        {"type": "mass_balance", "description": "使用 20 多于领用 10"}, structured
    )
    assert reason is not None and "20" in reason


def test_handwritten_caveat_is_idempotent_and_gated():
    f = {
        "type": "mass_balance",
        "guard_reason": "结论依赖手写数值（20），…",
        "description": "物料不平衡",
    }
    assert handwritten_caveat_clause(f).startswith("（该结论依赖手写读数")
    # 已带附注 ⇒ 不重复追加
    f2 = dict(f, description="物料不平衡" + handwritten_caveat_clause(f))
    assert handwritten_caveat_clause(f2) == ""
    assert handwritten_caveat_clause({"type": "time_reversal"}) == ""
    assert handwritten_caveat_clause({"type": "mass_balance"}) == ""


def test_sanitize_accusatory_wording_rejects_non_dict():
    assert sanitize_accusatory_wording(None) is None  # type: ignore[arg-type]
    assert sanitize_accusatory_wording(["x"]) is None  # type: ignore[arg-type]


def test_finding_text_reads_description_and_ocr_text():
    """私有判据的共用取文函数：description + ocr_text 拼接（缺省空串）。"""
    assert _finding_text({"description": "abc"}).strip() == "abc"
    assert _finding_text({"description": "abc", "ocr_text": "证据"}).strip() == "abc 证据"
    assert _finding_text({}).strip() == ""
