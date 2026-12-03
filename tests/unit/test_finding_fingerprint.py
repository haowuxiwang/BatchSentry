"""fp-v1 结构指纹（阶段③ T3-1 拍板 d）的判别力护栏。

锁三件事：
1. **版本前缀**是字面 ``fp-v1:`` —— 算法没变却改版本号（或反之）都会红；
2. **job 无关 / 文案无关 / 裁决态无关**：实例字段、description/ocr_text、
   severity/status 变化不得改变指纹（否则降噪改措辞就断裁决历史）；
3. **结构字段每个都有判别力**：page/source/type/rule_id/user_rule_id
   任一变化必须改变指纹（防「指纹退化成常量」的空转实现）。
"""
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