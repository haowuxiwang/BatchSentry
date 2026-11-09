"""B12-7：同一主批号的子批后缀 / 跨文书类型 —— 不是混批。

三条实测（`0c5cfb00`）分开看：
  · 9#4  fp：`-04` 是主批号 `1127011N250101` 的合理子批 ⇒ 不报；
  · 11#5 tp：`1127011N·250101-04` 与 `1127011N250101-04` **仅书写格式**
    不同 ⇒ 用户裁定**应当提示**（要确认是否同一子批），不得抑制；
  · 14#5 fp：生产记录 vs 检验报告单（**跨 record_type**）⇒ 不报。
"""
from __future__ import annotations

from core.rules.llm_finding_guard import review_llm_findings
from core.rules.llm_guard_checks import check_batch_subbatch_claim


def _f(desc, page=9, source="llm_cross", type_="batch_inconsistency", ocr=""):
    return {"page": page, "type": type_, "source": source,
            "description": desc, "ocr_text": ocr, "severity": "warning"}


NINE_FOUR = (
    "SP-1树脂吸附岗位批号 '1127011N250101-04' 是主批号的合理子批，但与预处理"
    "岗位子批 '-03' 序列衔接，需确认工序顺序和批号分配逻辑是否正确。"
)
ELEVEN_FIVE = (
    "第11页批号 '1127011N·250101-04' 与第9页 '1127011N250101-04' 实质相同但"
    "格式略有差异（多了一个点），可能为OCR或书写格式不一致，需确认是否为同一子批。"
)
FOURTEEN_FIVE = (
    "浓缩、过滤岗位批号 '1127011N250101 -05'（有空格）与检验报告单批号 "
    "'1127011/250101-05' 类似但格式不同，可能指向同一中间品，但记录不一致。"
)


class TestSubbatchClaim:
    def test_fourteen_five_cross_record_type_suppressed(self):
        pages = {
            14: {"record_type": "production",
                 "page_info": {"batch_no": "1127011N250101-05"}},
            20: {"record_type": "inspection",
                 "page_info": {"batch_no": "1127011/250101-05"}},
        }
        assert check_batch_subbatch_claim(_f(FOURTEEN_FIVE, page=14), pages)

    def test_fourteen_five_separator_variant_is_structurally_compatible(self):
        """14#5 的 `N` vs `/` 差异在同一主批号结构内 ⇒ 即便拿不到跨文书证据
        也按"结构兼容"抑制（用户裁定该条为误报）。"""
        assert check_batch_subbatch_claim(_f(FOURTEEN_FIVE, page=14), {})

    def test_nine_four_self_admitted_subbatch_suppressed(self):
        assert check_batch_subbatch_claim(_f(NINE_FOUR, page=9), {})

    def test_eleven_five_format_only_is_kept(self):
        """11#5 用户判 tp：只差一个 `·` 的书写格式仍应提示。"""
        pages = {9: {"record_type": "production",
                     "page_info": {"batch_no": "1127011N250101-04"}},
                 11: {"record_type": "production",
                      "page_info": {"batch_no": "1127011N·250101-04"}}}
        assert check_batch_subbatch_claim(_f(ELEVEN_FIVE, page=11), pages) is None

    def test_subbatch_suffix_difference_suppressed(self):
        desc = "第9页批号 '1127011N250101-03' 与第11页 '1127011N250101-04' 不一致。"
        pages = {9: {"record_type": "production",
                     "page_info": {"batch_no": "1127011N250101-03"}},
                 11: {"record_type": "production",
                      "page_info": {"batch_no": "1127011N250101-04"}}}
        assert check_batch_subbatch_claim(_f(desc), pages)

    def test_different_main_batch_is_kept(self):
        """真正的主批号本体不同 ⇒ 必须保留（不能被"同前缀"洗掉）。"""
        desc = "第9页批号 'B202201' 与第11页 'B202202' 不一致。"
        pages = {9: {"record_type": "production", "page_info": {"batch_no": "B202201"}},
                 11: {"record_type": "production", "page_info": {"batch_no": "B202202"}}}
        assert check_batch_subbatch_claim(_f(desc), pages) is None

    def test_denial_wording_blocks_self_admission(self):
        desc = ("第9页批号 '1127011N250101-04' 与预处理岗位批号不同；"
                "并非同一主批号，确实是两个批号。")
        assert check_batch_subbatch_claim(_f(desc), {}) is None

    def test_rule_layer_untouched(self):
        """规则层的 batch_inconsistency 是确定性判据，守卫链不得代它收权。"""
        assert check_batch_subbatch_claim(
            _f(NINE_FOUR, source="rule"), {}) is None

    def test_other_types_untouched(self):
        assert check_batch_subbatch_claim(
            _f(NINE_FOUR, type_="completeness"), {}) is None


class TestGuardWiring:
    def test_subbatch_suppressed_end_to_end(self):
        kept, _d, suppressed = review_llm_findings(
            [_f(NINE_FOUR, page=9)], structured_by_page={9: {}}, raw_by_page={9: ""})
        assert kept == []
        assert suppressed[0]["evidence"]["guard_layer"] == "L1-batch-subbatch"

    def test_format_only_kept_end_to_end(self):
        pages = {9: {"record_type": "production"},
                 11: {"record_type": "production"}}
        kept, downgraded, suppressed = review_llm_findings(
            [_f(ELEVEN_FIVE, page=11)], structured_by_page=pages,
            raw_by_page={11: ""})
        # 可能被 L2 溯源改判（证据强度降级），但**不得**被抑制掉。
        assert len(kept) + len(downgraded) == 1 and not suppressed
