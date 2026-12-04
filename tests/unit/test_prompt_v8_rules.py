"""prompt v8 完整性护栏（T2-5 / TODO 0-87）。

0-87 三类标注实证误报（R136：用户首批 5 条标注 = 4 误报 + 1 正确）：
  ① 文件控制日期被当批次事件日期比较；
  ② 文件编号（R20~R34）被当版本号 ⇒ 误报「版本号缺失」；
  ③ 页眉字段缺失凭 OCR 缺失断言（OCR 没读到 ≠ 原页没有）。
v8 以三条 user_suffix 规则修复。本文件锁住：
  1. 当前版本必须含三条规则（防规则被静默删掉）；
  2. 版本链 append-only（防改旧版正文破坏审计可比性）；
  3. system 全静态不变量（prompt caching，v3 起所有版本共享）。
注意：0-87 原计划「升 v7」，v7 已被 B12-4 占用 ⇒ 实际落 v8；
本护栏不钉死版本号字面量，只钉「当前版本必须含规则」，未来升版不破坏。
"""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from core.page_prompts import CURRENT_PROMPT_VERSION, PROMPTS  # noqa: E402

# 三条规则的块标题（与 page_prompts.py v8 正文逐字一致）
_RULE_MARKERS = (
    "[文件控制信息不参与批次日期比较]",
    "[文件编号≠版本号]",
    "[字段缺失须有OCR证据]",
)


def _version_num(v: str) -> int:
    return int(v.lstrip("v"))


def test_current_prompt_contains_all_three_rules():
    suffix = PROMPTS[CURRENT_PROMPT_VERSION]["user_suffix"]
    for marker in _RULE_MARKERS:
        assert marker in suffix, (
            f"当前 prompt {CURRENT_PROMPT_VERSION} 缺 0-87 规则块 {marker} —— "
            "三类标注实证误报会复发"
        )


def test_rule_blocks_carry_key_semantics():
    """块标题在但正文被掏空也要红：逐条钉关键语义短语。"""
    suffix = PROMPTS[CURRENT_PROMPT_VERSION]["user_suffix"]
    for phrase in (
        "不参与",                      # ① 文件控制日期不参与批次比较
        "旧模板用于新批次",            # ① 给出合规解释，防模型仍报矛盾
        "仅当模板确有「版本号」栏",    # ② 缺失判定的唯一合法前提
        "该栏存在且留白",              # ③ 缺失须有 OCR 证据
        "不属于 completeness",         # ③ OCR 覆盖问题归 confidence
    ):
        assert phrase in suffix, f"0-87 规则关键语义丢失: {phrase}"


def test_version_chain_is_append_only():
    """v3 起每版 user_suffix 必须完整包含前一版（审计可比性）。"""
    versions = sorted(PROMPTS, key=_version_num)
    # 已披露例外（仅 v3→v4 这一对）：c248259 在 v3 schema 示例**中间**插入
    # completeness_notes 锚定行（PARSE 论文口径，见 page_prompts.py L140-146
    # 注释），早于本护栏引入。v4 文本是历史审计证据，不回改；此处仅移除该
    # 披露插入行后再做包含断言，其余版本对维持严格 append-only。
    v4_inserted = (
        '"ocr_noise":[],\n'
        ' "completeness_notes":"仅当可从原文确证缺失时逐项填写；禁止推测；同类合并",'
    )
    for prev, cur in zip(versions, versions[1:]):
        if _version_num(prev) < 3:
            continue  # v2→v3 是重写，不是追加
        cur_suffix = PROMPTS[cur]["user_suffix"]
        if (prev, cur) == ("v3", "v4"):
            cur_suffix = cur_suffix.replace(v4_inserted, '"ocr_noise":[],', 1)
        assert PROMPTS[prev]["user_suffix"] in cur_suffix, (
            f"{cur} 未完整继承 {prev} 的 user_suffix —— 版本链被破坏"
        )


def test_system_prompt_static_since_v3():
    """prompt caching 不变量：v3 起 system 逐字相同（前缀缓存命中）。"""
    base = PROMPTS["v3"]["system"]
    for v, p in PROMPTS.items():
        if _version_num(v) >= 3:
            assert p["system"] == base, f"{v} 的 system 偏离 v3 —— 缓存不变量破坏"


def test_current_version_registered_and_latest():
    assert CURRENT_PROMPT_VERSION in PROMPTS
    assert _version_num(CURRENT_PROMPT_VERSION) == max(
        _version_num(v) for v in PROMPTS
    ), "CURRENT_PROMPT_VERSION 落后于已注册版本 —— 新规则不会生效"


def test_v8_does_not_silently_rewrite_dates():
    """0-87 边界：OCR 误读不进规则 —— v8 不得指示模型改写/纠正日期值。"""
    added = PROMPTS["v8"]["user_suffix"][len(PROMPTS["v7"]["user_suffix"]):]
    for forbidden in ("纠正为", "改写为", "修正日期", "自动更正"):
        assert forbidden not in added, (
            f"v8 新增规则含静默改日期指示 {forbidden!r} —— 违反 0-87 边界"
        )