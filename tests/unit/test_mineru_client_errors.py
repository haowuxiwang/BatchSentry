"""MinerU 客户端错误/降级分支护栏（`core/mineru_client.py`，无真实联网）。

本文件只补 **行为分支**，不重复 `test_ocr_clients_mock.py` 已覆盖的正常路径：

- 上传前的体积上限、PUT 网络异常（含签名 URL 脱敏）；
- 轮询：连续 5 次 HTTP / 非 JSON / 业务错误码、进度回调、超时；
- 下载：网络异常、原始 zip 落盘成功/失败（失败不阻断主流程）、
  content_list 结构异常（非数组、脏块、非常规 page_idx）；
- 降级：full.md 分页符（`\\f` 与 `\\n---\\n`）、无分页符且 PDF 多页时
  拒绝并页、空页占位；
- 编排：job_id 上下文设置/复位、拥塞退避重提、取消优先于重提、
  单页自愈失败时保留空文本。

所有 HTTP 均通过 monkeypatch 拦截，不发起真实请求。
"""
import io
import json
import zipfile

import pytest

from core import mineru_client
from config import config
from logging_config import ocr_job_id_var


# ── 辅助 ──────────────────────────────────────────────────────────────


class _Resp:
    """最小 requests.Response 替身。"""

    def __init__(self, status=200, payload=None, content=b"", text="", json_error=None):
        self.status_code = status
        self._payload = payload
        self.content = content
        self.text = text
        self._json_error = json_error

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


def _zip_bytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


@pytest.fixture
def mineru_cfg(monkeypatch):
    monkeypatch.setattr(config["mineru"], "token", "test-mineru-token")
    monkeypatch.setattr(config["mineru"], "model_version", "vlm")
    monkeypatch.setattr(config["mineru"], "language", "ch")
    monkeypatch.setattr(config["mineru"], "enable_formula", True)
    monkeypatch.setattr(config["mineru"], "enable_table", True)
    return config["mineru"]


def _make_pdf(tmp_path, pages: int = 3) -> str:
    """用 PyMuPDF 生成可被 fitz 解析的真实多页 PDF。"""
    import fitz

    doc = fitz.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"page {i + 1}")
    out = tmp_path / f"src_{pages}.pdf"
    doc.save(out)
    doc.close()
    return str(out)


# ── 1. submit_pdf：体积上限 / PUT 网络异常 ─────────────────────────────


class TestSubmitEdgeCases:
    def test_oversized_file_rejected_before_any_request(self, tmp_path, mineru_cfg, monkeypatch):
        """超过 MinerU 厂商上限 → 本地直接拒绝，不发上传请求。"""
        pdf = tmp_path / "big.pdf"
        pdf.write_bytes(b"%PDF-1.4\n" + b"x" * 30)
        monkeypatch.setattr(mineru_client, "MINERU_MAX_UPLOAD_BYTES", 10)
        called = {"post": 0, "put": 0}
        monkeypatch.setattr(
            mineru_client.requests, "post",
            lambda *a, **k: called.__setitem__("post", called["post"] + 1),
        )
        monkeypatch.setattr(
            mineru_client.requests, "put",
            lambda *a, **k: called.__setitem__("put", called["put"] + 1),
        )

        with pytest.raises(RuntimeError, match="超过 MinerU"):
            mineru_client.submit_pdf(str(pdf))
        assert called == {"post": 0, "put": 0}, "超限文件不得触达网络"

    def test_put_network_error_redacts_signed_url(self, tmp_path, mineru_cfg, monkeypatch):
        """PUT 抛网络异常 → RuntimeError，且不回显签名 URL 的 query。"""
        import requests

        pdf = tmp_path / "src.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")

        monkeypatch.setattr(
            mineru_client.requests, "post",
            lambda *a, **k: _Resp(payload={
                "code": 0,
                "data": {"batch_id": "b-1", "file_urls": ["https://oss.test/u?X-Amz-Signature=SECRET"]},
            }),
        )
        monkeypatch.setattr(
            mineru_client.requests, "put",
            lambda *a, **k: (_ for _ in ()).throw(
                requests.exceptions.ConnectionError(
                    "Max retries exceeded with url https://oss.test/u?X-Amz-Signature=SECRET"
                )
            ),
        )

        with pytest.raises(RuntimeError, match="文件上传网络错误") as ei:
            mineru_client.submit_pdf(str(pdf))
        assert "SECRET" not in str(ei.value), "签名 token 不得进入异常消息（会入库/进报告）"


# ── 2. poll_job：错误分支与进度 ───────────────────────────────────────


class TestPollErrorBranches:
    def test_five_consecutive_http_errors_raise(self, mineru_cfg, monkeypatch):
        calls = {"n": 0}

        def fake_get(*a, **k):
            calls["n"] += 1
            return _Resp(status=503, text="unavailable")

        monkeypatch.setattr(mineru_client.requests, "get", fake_get)
        monkeypatch.setattr(mineru_client.time, "sleep", lambda *_: None)

        with pytest.raises(RuntimeError, match="连续 5 次 HTTP 503"):
            mineru_client.poll_job("batch-err")
        assert calls["n"] == 5, "必须在第 5 次连续失败后才 fast-fail"

    def test_non_json_then_done_recovers(self, mineru_cfg, monkeypatch):
        """网关错误页（非 JSON）应先重试，而不是中断整个轮询。"""
        bad = _Resp(status=200, text="<html>gateway</html>", json_error=ValueError("not json"))
        good = _Resp(payload={
            "code": 0,
            "data": {"extract_result": [{"task_id": "t1", "state": "done"}]},
        })
        responses = iter([bad, good])
        monkeypatch.setattr(mineru_client.requests, "get", lambda *a, **k: next(responses))
        monkeypatch.setattr(mineru_client.time, "sleep", lambda *_: None)

        task = mineru_client.poll_job("batch-nonjson")
        assert task["state"] == "done"

    def test_five_consecutive_non_json_raise(self, mineru_cfg, monkeypatch):
        monkeypatch.setattr(
            mineru_client.requests, "get",
            lambda *a, **k: _Resp(text="<html/>", json_error=ValueError("bad json")),
        )
        monkeypatch.setattr(mineru_client.time, "sleep", lambda *_: None)

        with pytest.raises(RuntimeError, match="连续 5 次非 JSON 响应"):
            mineru_client.poll_job("batch-nonjson5")

    def test_business_error_code_then_done_recovers(self, mineru_cfg, monkeypatch):
        err = _Resp(payload={"code": -100, "msg": "internal busy"})
        good = _Resp(payload={
            "code": 0,
            "data": {"extract_result": [{"task_id": "t1", "state": "done"}]},
        })
        responses = iter([err, good])
        monkeypatch.setattr(mineru_client.requests, "get", lambda *a, **k: next(responses))
        monkeypatch.setattr(mineru_client.time, "sleep", lambda *_: None)

        task = mineru_client.poll_job("batch-code")
        assert task["task_id"] == "t1"

    def test_five_consecutive_error_codes_raise(self, mineru_cfg, monkeypatch):
        monkeypatch.setattr(
            mineru_client.requests, "get",
            lambda *a, **k: _Resp(payload={"code": 500, "msg": "busy"}),
        )
        monkeypatch.setattr(mineru_client.time, "sleep", lambda *_: None)

        with pytest.raises(RuntimeError, match="连续 5 次错误码"):
            mineru_client.poll_job("batch-code5")

    def test_progress_callback_receives_extracted_and_total(self, mineru_cfg, monkeypatch):
        """running 态携带整数进度 → 回调 (已抽页, 总页)，最终返回 done task。"""
        running = _Resp(payload={
            "code": 0,
            "data": {"extract_result": [{
                "task_id": "t1", "state": "running",
                "extract_progress": {"extracted_pages": 1, "total_pages": 3},
            }]},
        })
        done = _Resp(payload={
            "code": 0,
            "data": {"extract_result": [{"task_id": "t1", "state": "done"}]},
        })
        responses = iter([running, done])
        monkeypatch.setattr(mineru_client.requests, "get", lambda *a, **k: next(responses))
        monkeypatch.setattr(mineru_client.time, "sleep", lambda *_: None)

        seen = []
        task = mineru_client.poll_job("batch-prog", progress_callback=lambda d, t: seen.append((d, t)))
        assert seen == [(1, 3)]
        assert task["state"] == "done"

    def test_poll_timeout_raises_without_http(self, mineru_cfg, monkeypatch):
        monkeypatch.setattr(mineru_client, "POLL_TIMEOUT", 0)
        calls = {"n": 0}
        monkeypatch.setattr(
            mineru_client.requests, "get",
            lambda *a, **k: calls.__setitem__("n", calls["n"] + 1),
        )

        with pytest.raises(RuntimeError, match="轮询超时"):
            mineru_client.poll_job("batch-timeout")
        assert calls["n"] == 0


# ── 3. download_result：网络 / 落盘 / 结构异常 ─────────────────────────


class TestDownloadEdgeCases:
    def test_network_error_redacts_signed_zip_url(self, mineru_cfg, monkeypatch):
        import requests

        monkeypatch.setattr(
            mineru_client.requests, "get",
            lambda *a, **k: (_ for _ in ()).throw(
                requests.exceptions.ConnectionError(
                    "boom https://cdn.test/r.zip?token=SECRET"
                )
            ),
        )
        with pytest.raises(RuntimeError, match="下载 zip 网络错误") as ei:
            mineru_client.download_result({"full_zip_url": "https://cdn.test/r.zip?token=SECRET"})
        assert "SECRET" not in str(ei.value)

    def test_original_zip_persisted_next_to_pdf(self, tmp_path, mineru_cfg, monkeypatch):
        """门禁 1c：原始产物落盘到 pdf 同级 `mineru_original.zip`（字节一致）。"""
        pdf = tmp_path / "job.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        zip_bytes = _zip_bytes({"full.md": "第一页\f第二页"})
        monkeypatch.setattr(
            mineru_client.requests, "get",
            lambda *a, **k: _Resp(content=zip_bytes),
        )

        pages = mineru_client.download_result(
            {"full_zip_url": "https://zip.test/x"}, pdf_path=str(pdf)
        )
        out = tmp_path / "mineru_original.zip"
        assert len(pages) == 2
        assert out.exists(), "原始证据 zip 未落盘 → 发布门禁证据链缺失"
        assert out.read_bytes() == zip_bytes

    def test_persist_failure_does_not_block_result(self, tmp_path, mineru_cfg, monkeypatch):
        """落盘失败仅告警，主流程照常返回页面。"""
        pdf = tmp_path / "job.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        zip_bytes = _zip_bytes({"full.md": "内容"})
        monkeypatch.setattr(
            mineru_client.requests, "get",
            lambda *a, **k: _Resp(content=zip_bytes),
        )
        monkeypatch.setattr(
            mineru_client.os, "replace",
            lambda *a, **k: (_ for _ in ()).throw(OSError("locked")),
        )

        pages = mineru_client.download_result(
            {"full_zip_url": "https://zip.test/x"}, pdf_path=str(pdf)
        )
        assert len(pages) == 1 and "内容" in pages[0]["markdown"]["text"]

    def test_content_list_not_array_raises(self, mineru_cfg, monkeypatch):
        zip_bytes = _zip_bytes({"x_content_list.json": json.dumps({"not": "array"})})
        monkeypatch.setattr(mineru_client.requests, "get", lambda *a, **k: _Resp(content=zip_bytes))

        with pytest.raises(RuntimeError, match="不是数组"):
            mineru_client.download_result({"full_zip_url": "https://zip.test/x"})

    def test_no_separator_with_multi_page_pdf_refuses_to_merge(self, tmp_path, mineru_cfg, monkeypatch):
        """P0-2：full.md 无分页符且 PDF 实为多页 → 抛错触发 failover，而非并页。"""
        pdf_path = _make_pdf(tmp_path, 3)
        zip_bytes = _zip_bytes({"full.md": "整篇没有任何分页符"})
        monkeypatch.setattr(mineru_client.requests, "get", lambda *a, **k: _Resp(content=zip_bytes))

        with pytest.raises(RuntimeError, match="无分页符且 PDF 为 3 页"):
            mineru_client.download_result({"full_zip_url": "https://zip.test/x"}, pdf_path=pdf_path)

    def test_unreadable_pdf_skips_page_count_check(self, tmp_path, mineru_cfg, monkeypatch):
        """fitz 打不开 pdf → 不校验页数，单页兜底而非抛错。"""
        fake_pdf = tmp_path / "broken.pdf"
        fake_pdf.write_bytes(b"not a pdf")
        zip_bytes = _zip_bytes({"full.md": "无分页符文本"})
        monkeypatch.setattr(mineru_client.requests, "get", lambda *a, **k: _Resp(content=zip_bytes))

        pages = mineru_client.download_result(
            {"full_zip_url": "https://zip.test/x"}, pdf_path=str(fake_pdf)
        )
        assert len(pages) == 1
        assert "无分页符文本" in pages[0]["markdown"]["text"]

    def test_v1_dirty_blocks_are_skipped_and_bad_page_idx_normalized(self, mineru_cfg, monkeypatch):
        content = [
            "junk-not-dict",
            {"page_idx": "bad", "type": "text", "text": "正文"},
            {"page_idx": 1, "type": "paragraph", "text": "第二页"},
        ]
        zip_bytes = _zip_bytes({"x_content_list.json": json.dumps(content)})
        monkeypatch.setattr(mineru_client.requests, "get", lambda *a, **k: _Resp(content=zip_bytes))

        pages = mineru_client.download_result({"full_zip_url": "https://zip.test/x"})
        assert len(pages) == 2
        assert "正文" in pages[0]["markdown"]["text"]
        assert "第二页" in pages[1]["markdown"]["text"]

    def test_v2_non_dict_blocks_ignored(self, mineru_cfg, monkeypatch):
        content = [["junk", {"type": "paragraph", "content": {"paragraph_content": [{"type": "text", "content": "保留"}]}}]]
        zip_bytes = _zip_bytes({"x_content_list_v2.json": json.dumps(content)})
        monkeypatch.setattr(mineru_client.requests, "get", lambda *a, **k: _Resp(content=zip_bytes))

        pages = mineru_client.download_result({"full_zip_url": "https://zip.test/x"})
        assert len(pages) == 1
        assert "保留" in pages[0]["markdown"]["text"]


# ── 4. 页组合 / 诊断 / markdown 兜底 ──────────────────────────────────


class TestComposeAndHelpers:
    def test_empty_page_gets_explicit_placeholder(self):
        text, count = mineru_client._compose_page_markdown(2, [])
        assert "第 2 页" in text
        assert "此页无文本内容" in text, "空页必须有占位，不能返回空串（会毁页边界）"
        assert count == 0

    def test_sentence_end_flushes_paragraph(self):
        md, _ = mineru_client._compose_page_markdown(
            1, [{"type": "text", "text": "第一句。"}, {"type": "text", "text": "第二句"}]
        )
        assert md == "## 第 1 页\n第一句。\n第二句"

        md2, _ = mineru_client._compose_page_markdown(
            1, [{"type": "text", "text": "片段A"}, {"type": "text", "text": "片段B"}]
        )
        assert md2 == "## 第 1 页\n片段A 片段B", "无句末标点应合并为同一段落"

    def test_diagnostics_skip_non_dict_blocks(self):
        diag = mineru_client._page_ocr_diagnostics(
            ["junk", {"type": "text", "text": "正文"}, {"type": "table", "content": {"html": "<table></table>"}}],
            discarded_count=1,
            footer_dropped=0,
        )
        assert diag["total_blocks"] == 3
        assert diag["meaningful_blocks"] == 2
        assert diag["table_blocks"] == 1
        assert diag["header_footer_only"] is False

    def test_header_footer_only_page_flagged(self):
        diag = mineru_client._page_ocr_diagnostics(
            [{"type": "page_header", "text": "批记录"}, {"type": "footer", "text": "2/24"}], 0
        )
        assert diag["meaningful_blocks"] == 0
        assert diag["header_footer_only"] is True

    def test_empty_footer_text_is_not_counted_as_noise(self):
        assert mineru_client._is_pure_number_footer("") is False
        assert mineru_client._is_pure_number_footer("文件编号：SOP-001") is False
        assert mineru_client._is_pure_number_footer("2/24") is True
        assert mineru_client._count_noise_footers(["junk", {"type": "footer"}]) == 0

    def test_empty_footer_block_yields_empty_markdown(self):
        assert mineru_client._block_to_markdown({"type": "footer"}) == ""

    def test_table_without_structure_is_treated_as_missing(self):
        """服务端降级 stub（无 <table/<tr/<td/管道符）不能当正文输出。"""
        assert mineru_client._block_to_markdown(
            {"type": "table", "content": {"html": "simple_table"}}
        ) == ""

    def test_unknown_block_recursively_collects_strings(self):
        """格式漂移兜底：未知类型无已知文本字段时递归捞取（跳过元数据键）。"""
        block = {"type": "unknown", "extra": {"one": "a", "two": ["b。", "cd"]}}
        assert mineru_client._block_to_markdown(block) == "b。 cd"

    def test_table_html_scans_arbitrary_content_key(self):
        assert mineru_client._table_html({"content": {"raw": "<td>x</td>"}}) == "<td>x</td>"

    def test_table_html_top_level_html_field(self):
        html = "<table><tr><td>a</td></tr></table>"
        assert mineru_client._table_html({"html": html}) == html

    def test_content_text_list_of_strings(self):
        assert mineru_client._content_text({"content": ["甲", "乙"]}) == "甲 乙"


# ── 5. full.md 降级拆分 ───────────────────────────────────────────────


class TestSeparatorSplitting:
    def test_dash_separator_supported(self):
        pages = mineru_client._split_pages_by_separator("A\n---\nB")
        assert [p["markdown"]["text"] for p in pages] == ["A", "B"]

    def test_blank_part_keeps_page_number_alignment(self):
        """空白扫描页保留占位，后续页号不与 PDF 物理页错位。"""
        pages = mineru_client._split_pages_by_separator("A\f\fB")
        assert [p["page_count"] for p in pages] == [1, 2, 3]
        assert "此页无文本内容" in pages[1]["markdown"]["text"]
        assert pages[2]["markdown"]["text"] == "B"


# ── 6. run_ocr 编排：job_id / 拥塞重提 / 取消优先 ─────────────────────


class TestRunOcrOrchestration:
    def _patch_chain(self, monkeypatch, poll_effects, download_pages=None):
        seen = {"submit_job_id": None}

        def fake_submit(path):
            seen["submit_job_id"] = ocr_job_id_var.get()
            return ("b-1", "x.pdf")

        monkeypatch.setattr(mineru_client, "submit_pdf", fake_submit)
        monkeypatch.setattr(mineru_client, "poll_job", lambda *a, **k: next(iter(poll_effects)))
        monkeypatch.setattr(
            mineru_client, "download_result",
            lambda *a, **k: download_pages or [{"markdown": {"text": "P1"}, "page_count": 1}],
        )
        return seen

    def test_job_id_context_set_during_run_and_reset_after(self, tmp_path, monkeypatch):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        seen = self._patch_chain(monkeypatch, iter([{"state": "done"}]))
        before = ocr_job_id_var.get()

        pages = mineru_client.run_ocr(str(pdf), job_id="job-m1")

        assert len(pages) == 1
        assert seen["submit_job_id"] == "job-m1", "run_ocr 内日志必须带 job_id 前缀"
        assert ocr_job_id_var.get() == before, "finally 必须复位 ContextVar（线程复用）"

    def test_transient_congestion_resubmits_once(self, tmp_path, monkeypatch):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        submitted = {"n": 0}

        def fake_submit(path):
            submitted["n"] += 1
            return ("b-1", "x.pdf")

        def fake_poll(*a, **k):
            if submitted["n"] == 1:
                raise RuntimeError("parsing failed, please try again later")
            return {"state": "done"}

        monkeypatch.setattr(mineru_client, "submit_pdf", fake_submit)
        monkeypatch.setattr(mineru_client, "poll_job", fake_poll)
        monkeypatch.setattr(
            mineru_client, "download_result",
            lambda *a, **k: [{"markdown": {"text": "ok"}, "page_count": 1}],
        )
        sleeps = []
        monkeypatch.setattr(mineru_client.time, "sleep", lambda s: sleeps.append(s))

        pages = mineru_client.run_ocr(str(pdf))
        assert submitted["n"] == 2, "容量类失败应重提恰好一次"
        assert sleeps == [20]
        assert pages[0]["markdown"]["text"] == "ok"

    def test_cancel_wins_over_transient_resubmit(self, tmp_path, monkeypatch):
        from core.ocr_client import OCRCancelled

        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        submitted = {"n": 0}

        def fake_submit(path):
            submitted["n"] += 1
            return ("b-1", "x.pdf")

        def fake_poll(*a, **k):
            raise RuntimeError("parsing failed, please try again later")

        monkeypatch.setattr(mineru_client, "submit_pdf", fake_submit)
        monkeypatch.setattr(mineru_client, "poll_job", fake_poll)
        sleeps = []
        monkeypatch.setattr(mineru_client.time, "sleep", lambda s: sleeps.append(s))

        with pytest.raises(OCRCancelled, match="cancelled before transient resubmit"):
            mineru_client.run_ocr(str(pdf), job_id="job-c", cancel_check=lambda: True)
        assert submitted["n"] == 1, "用户取消不得触发二次提交"
        assert sleeps == [], "取消应在 20s 退避前生效"


# ── 7. run_ocr_sliced: job_id 透传 / 单页自愈失败 ─────────────────────


class TestSlicedJobIdAndRetryFailure:
    def test_sliced_job_id_visible_in_worker_thread(self, tmp_path, monkeypatch):
        """worker 线程不继承 ContextVar → run_ocr_sliced 必须显式 set。"""
        pdf_path = _make_pdf(tmp_path, 3)
        seen = []

        def fake_submit(path):
            seen.append(ocr_job_id_var.get())
            return ("b", "x.pdf")

        monkeypatch.setattr(mineru_client, "submit_pdf", fake_submit)
        monkeypatch.setattr(mineru_client, "poll_job", lambda *a, **k: {"full_zip_url": "z"})
        monkeypatch.setattr(mineru_client, "download_result",
                            lambda *a, **k: [{"markdown": {"text": "p"}, "page_count": 1}])

        mineru_client.run_ocr_sliced(pdf_path, 2, job_id="job-slice")

        assert seen == ["job-slice", "job-slice"], "每片日志都应带同一个 job_id"
        assert ocr_job_id_var.get() == "", "分片结束后 ContextVar 应复位"

    def test_single_page_retry_failure_returns_empty_text(self, tmp_path, monkeypatch):
        """批失败 → 单页兜底也失败时保留空文本，不中断其余页。"""
        pdf_path = _make_pdf(tmp_path, 2)
        monkeypatch.setattr(
            mineru_client, "run_ocr",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("upstream down")),
        )

        out = mineru_client.run_ocr_pages(pdf_path, [1, 2], batch_size=2)
        assert out == [(1, "", 0), (2, "", 0)], "单页也失败时该页应保持空、由外层空页逻辑兜底"

    def test_single_page_empty_response_returns_empty_text(self, tmp_path, monkeypatch):
        """单页重跑返回空列表（服务端也没识别出页）→ 该页保持空文本。"""
        pdf_path = _make_pdf(tmp_path, 2)
        calls = {"n": 0}

        def fake_ocr(*a, **k):
            calls["n"] += 1
            return []

        monkeypatch.setattr(mineru_client, "run_ocr", fake_ocr)

        out = mineru_client.run_ocr_pages(pdf_path, [1, 2], batch_size=2)
        assert out == [(1, "", 0), (2, "", 0)]
        assert calls["n"] == 3, "1 批 + 2 次单页兜底"
