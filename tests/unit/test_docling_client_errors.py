"""docling 客户端错误/降级分支护栏（`core/docling_client.py`，无真实重依赖）。

docling 是可选依赖，本机通常未安装 —— 这里用**假模块/假对象**覆盖：

- `is_available` 的导入成功路径；
- `_load_converter` 的延迟导入（确认真的从 docling.document_converter 取类）；
- `_num_pages` 的异常兜底：`num_pages()` 抛错、pages 映射键非整数；
- 逐页导出 / 整份导出抛错时返回空串（不摧毁整卷 OCR）；
- 进度回调抛错只告警，不中断解析；
- 无页数降级路径 + job_id ContextVar 复位。

不导入 torch / docling 模型，不联网。
"""
import sys
import types

import pytest

from core import docling_client
from logging_config import ocr_job_id_var


class _Doc:
    def __init__(self, n=3):
        self._n = n
        self.fail_export = False
        self.fail_single = False

    def num_pages(self):
        return self._n

    def export_to_markdown(self, page_no=None):
        if page_no is None and self.fail_export:
            raise RuntimeError("whole export failed")
        if page_no is not None and self.fail_single:
            raise RuntimeError("single page export failed")
        return "FULL" if page_no is None else f"page-{page_no}"


class _Result:
    def __init__(self, doc):
        self.document = doc


class _Converter:
    def __init__(self, doc):
        self._doc = doc

    def convert(self, path):
        return _Result(self._doc)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(docling_client, "is_available", lambda: True)


@pytest.fixture
def fake_docling_modules(monkeypatch):
    """注入假 docling 包，用于验证真实导入路径。"""
    fake_pkg = types.ModuleType("docling")
    fake_conv = types.ModuleType("docling.document_converter")

    class _FakeDocumentConverter:
        def __init__(self):
            self.marker = "fake"

    fake_conv.DocumentConverter = _FakeDocumentConverter
    fake_pkg.document_converter = fake_conv
    monkeypatch.setitem(sys.modules, "docling", fake_pkg)
    monkeypatch.setitem(sys.modules, "docling.document_converter", fake_conv)
    return _FakeDocumentConverter


# ── 1. 可用性 / 延迟导入 ──────────────────────────────────────────────


class TestAvailabilityAndLoader:
    def test_is_available_true_when_import_succeeds(self, fake_docling_modules):
        """顶层包可导入 → True（launcher 据此把 docling 纳入链路）。"""
        assert docling_client.is_available() is True

    def test_load_converter_uses_docling_document_converter(self, fake_docling_modules):
        """延迟导入必须真的从 docling.document_converter 取 DocumentConverter。"""
        conv = docling_client._load_converter()
        assert isinstance(conv, fake_docling_modules)
        assert conv.marker == "fake"

    def test_is_available_false_when_import_fails(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "docling", None)  # import 抛 ImportError
        assert docling_client.is_available() is False


# ── 2. _num_pages 兜底 ───────────────────────────────────────────────


class TestNumPagesFallbacks:
    def test_num_pages_call_raises_falls_back_to_pages_mapping(self):
        class _D:
            pages = {1: object(), 3: object()}

            def num_pages(self):
                raise RuntimeError("api drift")

        assert docling_client._num_pages(_D()) == 3, "num_pages 抛错时应退到 pages 键最大值"

    def test_non_integer_pages_mapping_returns_zero(self):
        class _D:
            pages = {"a": object(), "b": object()}

        assert docling_client._num_pages(_D()) == 0, "不可解析的页键不得编造页数"

    def test_callable_returning_zero_falls_through(self):
        class _D:
            pages = [object(), object()]

            def num_pages(self):
                return 0

        assert docling_client._num_pages(_D()) == 2


# ── 3. 导出容错 ──────────────────────────────────────────────────────


class TestExportFailureDegrades:
    def test_single_page_export_failure_yields_empty_text(self, enabled, monkeypatch):
        doc = _Doc(2)
        doc.fail_single = True
        monkeypatch.setattr(docling_client, "_load_converter", lambda: _Converter(doc))

        pages = docling_client.run_ocr("/tmp/x.pdf")

        assert [p["markdown"]["text"] for p in pages] == ["", ""], (
            "单页导出失败应保留空页（页数/页号仍完整），而非整卷失败"
        )
        assert [p["page_count"] for p in pages] == [1, 2]

    def test_whole_markdown_failure_degrades_to_single_empty_page(self, enabled, monkeypatch):
        doc = _Doc(2)
        doc._n = 0
        doc.fail_export = True
        monkeypatch.setattr(docling_client, "_load_converter", lambda: _Converter(doc))

        pages = docling_client.run_ocr("/tmp/x.pdf")

        assert len(pages) == 1
        assert pages[0]["markdown"]["text"] == ""
        assert pages[0]["_source"] == "docling"


# ── 4. 进度回调 / job_id ─────────────────────────────────────────────


class TestProgressAndContext:
    def test_progress_callback_failure_does_not_abort(self, enabled, monkeypatch):
        monkeypatch.setattr(docling_client, "_load_converter", lambda: _Converter(_Doc(3)))
        seen = []

        def bad_cb(done, total):
            seen.append((done, total))
            raise RuntimeError("ui gone")

        pages = docling_client.run_ocr("/tmp/x.pdf", progress_callback=bad_cb)

        assert len(pages) == 3, "回调异常不得中断逐页导出"
        assert seen == [(1, 3), (2, 3), (3, 3)]

    def test_job_id_context_reset_after_success(self, enabled, monkeypatch):
        doc = _Doc(1)

        def fake_load():
            assert ocr_job_id_var.get() == "doc-job", "run_ocr 内应设置 job_id 上下文"
            return _Converter(doc)

        monkeypatch.setattr(docling_client, "_load_converter", fake_load)
        before = ocr_job_id_var.get()

        pages = docling_client.run_ocr("/tmp/x.pdf", job_id="doc-job")

        assert pages[0]["markdown"]["text"] == "page-1"
        assert ocr_job_id_var.get() == before

    def test_fallback_path_progress_callback_failure_is_swallowed(self, enabled, monkeypatch):
        doc = _Doc(2)
        doc._n = 0  # 强制走"取不到页数 → 整份导出后拆分"
        monkeypatch.setattr(docling_client, "_load_converter", lambda: _Converter(doc))
        monkeypatch.setattr(
            doc, "export_to_markdown",
            lambda page_no=None: "A<!-- page break -->B",
        )

        def bad_cb(done, total):
            raise RuntimeError("ui gone")

        pages = docling_client.run_ocr("/tmp/x.pdf", progress_callback=bad_cb, job_id="fallback-job")

        assert [p["markdown"]["text"] for p in pages] == ["A", "B"]
        assert ocr_job_id_var.get() == ""

    def test_unavailable_raises_backend_unavailable(self, monkeypatch):
        from core.pipeline.ocr_support import OcrBackendUnavailable

        monkeypatch.setattr(docling_client, "is_available", lambda: False)
        with pytest.raises(OcrBackendUnavailable, match="docling 未安装"):
            docling_client.run_ocr("/tmp/x.pdf")
