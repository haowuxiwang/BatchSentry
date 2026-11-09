# -*- coding: utf-8 -*-
"""P1-4：报告「依据条文附录」的元数据/条号/章名必须转义。

背景：报告页把 `_generate_markdown` 产出的 HTML 以 Markup **免转义**注入模板
（`templates/report.html` 的 `{{ report_html }}`），所以生成端是唯一的转义点。
旧实现只对条文正文 `esc(body)`，而来源标题、文号、版本、条号、章名全部直出
—— 知识库 JSON 一旦被替换/导入污染就是注入点（`<script>` / `<img onerror>`）。
"""
from __future__ import annotations

import pytest

import api.report as report_mod

_JOB = {"id": "j1", "filename": "batch.pdf", "status": "review"}

# 必须带一条 finding：零 findings 时 `_generate_markdown` 走"空报告"提前返回，
# 根本到不了「依据条文附录」段（那样测不到本次要钉的转义点）。
_FINDING = {
    "page": 1, "type": "completeness", "severity": "warning",
    "status": "pending", "description": "缺少签名", "source": "rule",
}

_REF = {
    "entry_id": "kb-e1",
    "label": "<img src=x onerror=alert(1)>",
    "chapter": "</h4><script>alert(2)</script>",
    "excerpt": "fallback excerpt",
    "text_kind": "original",
}

_META = {
    "source_id": "SRC",
    "title": "<script>alert(3)</script>",
    "document_no": "<b>文号</b>",
    "version": "v<i>1</i>",
}


def _patch_kb(monkeypatch, meta=None, ref=None):
    meta = _META if meta is None else meta
    ref = _REF if ref is None else ref

    monkeypatch.setattr(
        report_mod, "dedup_refs_for_report", lambda findings: [ref],
    )
    import core.kb.retriever as retriever
    import core.kb.store as store

    monkeypatch.setattr(retriever, "group_refs_by_source", lambda refs: [(meta, refs)])
    monkeypatch.setattr(store, "get_entry", lambda entry_id: None)
    return ref, meta


def test_kb_appendix_escapes_title_document_no_and_version(monkeypatch):
    _patch_kb(monkeypatch)
    md = report_mod._generate_markdown(_JOB, [_FINDING], 1)

    assert "<script>" not in md, "来源标题未转义 —— 报告页会直接执行注入的脚本"
    assert "<b>" not in md, "文号未转义"
    assert "<i>" not in md, "版本号未转义"
    assert "&lt;script&gt;alert&#40;3&#41;&lt;/script&gt;" in md


def test_kb_appendix_escapes_label_and_chapter(monkeypatch):
    _patch_kb(monkeypatch)
    md = report_mod._generate_markdown(_JOB, [_FINDING], 1)

    assert "<img" not in md, "条号未转义 —— `<img onerror>` 会在报告页执行"
    assert "</h4>" not in md, "章名未转义 —— 可提前闭合标题并注入标签"
    assert "&lt;/h4&gt;&lt;script&gt;alert&#40;2&#41;" in md


def test_kb_appendix_still_escapes_body(monkeypatch):
    """正文转义是既有行为，改元数据时不得回退（fail-closed）。"""
    _patch_kb(
        monkeypatch,
        meta={"source_id": "SRC"},
        ref={**_REF, "excerpt": "<script>body</script>", "text_kind": "paraphrase"},
    )
    md = report_mod._generate_markdown(_JOB, [_FINDING], 1)

    assert "&lt;script&gt;body&lt;/script&gt;" in md
    assert "### SRC" in md, "无 title 时回退到 source_id"
    assert "（要点摘编）" in md
