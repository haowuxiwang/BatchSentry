"""记录类型分流分类器（P0）—— 全分支锁定。

分类器只看**页眉/标题**（印刷体），判定顺序敏感；无法判定必须保守回落
``production``（宁可多跑规则，不可把生产页误当清洗页而漏跑规则）。
"""
from __future__ import annotations

import pytest

from core.record_type import (
    CLEANING_TYPES,
    RECORD_TYPES,
    classify_record_type,
    is_cleaning,
)


@pytest.mark.parametrize(
    "title, expected",
    [
        ("目录", "toc"),
        ("目 录", "toc"),
        ("Table of Contents", "toc"),
        ("清洗指令", "cleaning_instruction"),
        ("清洁指令", "cleaning_instruction"),
        ("Cleaning Order", "cleaning_instruction"),
        ("清场记录", "line_clearance"),
        ("清场单", "line_clearance"),
        ("Line Clearance", "line_clearance"),
        ("成品放行审核记录", "release_review"),
        ("放行记录", "release_review"),
        ("Review Record for Product Release", "release_review"),
        ("清洗记录", "cleaning_record"),
        ("清洁记录", "cleaning_record"),
        ("Cleaning Record", "cleaning_record"),
        ("批生产记录", "production"),
        ("工序记录", "production"),
        ("", "production"),
    ],
)
def test_classify_by_title(title, expected):
    assert classify_record_type({"title": title}) == expected


def test_raw_html_is_second_evidence_source():
    assert classify_record_type({}, "<h1>清洗记录</h1>") == "cleaning_record"


def test_raw_html_scan_is_bounded_to_first_400_chars():
    """正文扫描只取前 400 字符：深处的表单名不得改变页面类型。"""
    html = "x" * 410 + "清洗记录"
    assert classify_record_type({}, html) == "production"


def test_title_beats_raw_html_when_both_carry_hints():
    """目录页常复述后续表单名：标题「目录」必须先于正文命中。"""
    assert classify_record_type(
        {"title": "目录"}, "<table>清洗记录</table>"
    ) == "toc"


def test_instruction_is_checked_before_cleaning_record():
    """「清洗指令」不含「清洗记录」，顺序写反会把指令页判成记录页。"""
    assert classify_record_type({"title": "清洗指令"}) == "cleaning_instruction"
    assert classify_record_type({"title": "清洗记录"}) == "cleaning_record"


def test_case_and_whitespace_are_normalized():
    """中英混排 + 全角空格：归一后仍须命中。"""
    assert classify_record_type({"title": "CLEANING\u3000RECORD"}) == "cleaning_record"
    assert classify_record_type({"title": "LINE  CLEARANCE"}) == "line_clearance"


@pytest.mark.parametrize("page_info", [None, [], "title", 0, False])
def test_non_dict_page_info_does_not_crash(page_info):
    """LLM 输出的 page_info 可能是标量/列表 —— 不得抛异常。"""
    assert classify_record_type(page_info, "<p>清洗记录</p>") == "cleaning_record"


def test_non_str_raw_html_is_ignored():
    assert classify_record_type({"title": "清场记录"}, None) == "line_clearance"


def test_constants_are_single_source():
    """新增类型必须同步 RECORD_TYPES；清洗段集合与分类器输出必须一致。"""
    assert set(RECORD_TYPES) == {
        "production",
        "cleaning_instruction",
        "cleaning_record",
        "line_clearance",
        "release_review",
        "toc",
    }
    assert CLEANING_TYPES == {
        "cleaning_instruction",
        "cleaning_record",
        "line_clearance",
    }
    assert set(CLEANING_TYPES) <= set(RECORD_TYPES)


@pytest.mark.parametrize(
    "record_type, expected",
    [
        ("cleaning_instruction", True),
        ("cleaning_record", True),
        ("line_clearance", True),
        ("production", False),
        ("release_review", False),
        ("toc", False),
        ("", False),
        ("unknown", False),
    ],
)
def test_is_cleaning(record_type, expected):
    assert is_cleaning(record_type) is expected
