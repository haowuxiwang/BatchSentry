"""fp-v1 结构指纹（阶段③ T3-1 拍板 d）的判别力护栏。

锁三件事：
1. **版本前缀**是字面 ``fp-v1:`` —— 算法没变却改版本号（或反之）都会红；
2. **job 无关 / 文案无关 / 裁决态无关**：实例字段、description/ocr_text、
   severity/status 变化不得改变指纹（否则降噪改措辞就断裁决历史）；
3. **结构字段每个都有判别力**：page/source/type/rule_id/user_rule_id
   任一变化必须改变指纹（防「指纹退化成常量」的空转实现）。
"""
import hashlib

from core.finding_fingerprint import FP_VERSION, structured_fingerprint

_BASE = {
    "id": 11,
    "job_id": "job-A",
    "page": 3,
    "source": "rule",
    "type": "completeness",
    "rule_id": "R6",
    "user_rule_id": None,
    "description": "缺少签名",
    "ocr_text": "批记录正文……",
    "severity": "warning",
    "status": "pending",
    "created_at": "2026-01-01 00:00:00",
}


def _fp(**overrides) -> str:
    return structured_fingerprint({**_BASE, **overrides})


def test_version_prefix_is_literal_fp_v1():
    assert FP_VERSION == "fp-v1"
    fp = _fp()
    assert fp.startswith("fp-v1:")
    # 前缀 + 16 位十六进制摘要，长度固定（防摘要截断长度漂移）
    assert len(fp) == len("fp-v1:") + 16
    int(fp.split(":", 1)[1], 16)  # 必须是合法十六进制


def test_job_instance_fields_do_not_change_fingerprint():
    base = _fp()
    assert _fp(job_id="job-B") == base
    assert _fp(id=999) == base
    assert _fp(created_at="2027-01-01 00:00:00") == base


def test_wording_fields_do_not_change_fingerprint():
    base = _fp()
    assert _fp(description="完全另一段文案") == base
    assert _fp(ocr_text="另一页 OCR 文本") == base


def test_verdict_state_fields_do_not_change_fingerprint():
    base = _fp()
    assert _fp(severity="critical") == base
    assert _fp(status="confirmed") == base
    assert _fp(reviewer_note="误报") == base


def test_each_structural_field_has_discriminating_power():
    base = _fp()
    assert _fp(page=4) != base
    assert _fp(source="llm_page") != base
    assert _fp(type="accuracy") != base
    assert _fp(rule_id="R7") != base
    assert _fp(user_rule_id="UR1") != base


def test_source_and_type_are_normalized():
    assert _fp(source=" Rule ", type=" COMPLETENESS ") == _fp()


def test_none_and_empty_rule_ids_are_equivalent():
    assert _fp(rule_id=None) == _fp(rule_id="")
    assert _fp(user_rule_id=None) == _fp(user_rule_id="")


def test_page_accepts_str_and_int_equivalently():
    assert _fp(page="3") == _fp(page=3)


def test_deterministic_across_calls():
    assert _fp() == _fp()


# ── 金向量（R141）──────────────────────────────────────────────────────
# 上面的等价类/判别力用例抓不住「交换字段拼接顺序 / 换分隔符 / 换哈希算法
# 但 FP_VERSION 不变」—— 那些变异下所有既有断言仍然全绿。这里用固定合成
# 输入钉**完整输出**。
#
# raw 布局逐字符推导自 core/finding_fingerprint.py::structured_fingerprint：
#   parts = [str(int(page or 0)), source.strip().lower(), type.strip().lower(),
#            rule_id.strip(), user_rule_id.strip()]
#   raw = "|".join(parts)
#   输出 = FP_VERSION + ":" + sha256(raw 的 UTF-8 字节).hexdigest()[:16]
# 向量一取 _BASE（page=3, source="rule", type="completeness", rule_id="R6",
# user_rule_id=None → 空串）⇒ raw = "3|rule|completeness|R6|"（23 字节）。
# 向量二钉归一规则与第五字段：page="7", source=" Rule ", type=" COMPLETENESS ",
# rule_id=" R7 ", user_rule_id=" UR1 " ⇒ raw = "7|rule|completeness|R7|UR1"（26 字节）。
# 两向量均纯 ASCII、无浮点/编码歧义；期望摘要用 .NET SHA256 对 UTF-8 字节
# 离线计算（无 BOM/换行差异），**不是**从模块输出回填。
# 模块未暴露独立的 raw 构造函数 ⇒ 用下面第二条断言把 raw 布局串间接钉死。
_RAW_1 = "3|rule|completeness|R6|"
_RAW_2 = "7|rule|completeness|R7|UR1"
_GOLDEN_1 = "fp-v1:6c8af66891103b9f"
_GOLDEN_2 = "fp-v1:3d01b382aa70bd42"


def test_golden_vector_base_finding():
    assert structured_fingerprint(_BASE) == _GOLDEN_1, (
        "完整指纹偏离金向量 —— 字段顺序/分隔符/归一/哈希算法/截断长度任一漂移都会到这里；"
        "算法升级必须改 FP_VERSION 并显式重推金向量，不得静默改布局"
    )
    # 钉 raw 布局：金向量必须恰好等于「文档化 raw 串」的 sha256 前 16 位
    assert _GOLDEN_1 == (
        FP_VERSION + ":" + hashlib.sha256(_RAW_1.encode("utf-8")).hexdigest()[:16]
    )


def test_golden_vector_normalized_fields():
    f = {
        **_BASE,
        "page": "7",
        "source": " Rule ",
        "type": " COMPLETENESS ",
        "rule_id": " R7 ",
        "user_rule_id": " UR1 ",
    }
    assert structured_fingerprint(f) == _GOLDEN_2
    assert _GOLDEN_2 == (
        FP_VERSION + ":" + hashlib.sha256(_RAW_2.encode("utf-8")).hexdigest()[:16]
    )