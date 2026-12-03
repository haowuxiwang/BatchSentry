"""复核页 SSR 的纯装配逻辑（自 main.py `GET /jobs/{id}/review` 下沉）。

叶子模块：只依赖 stdlib + core.finding_quality，**绝不 import main / api**。
全部函数无 IO —— DB 查询留守 main.py 端点，这里只做「行 → 模板上下文」
的解码 / 聚合 / 派生。拆分遵循 CLAUDE.md「God-file ceiling」五步模式
（先例：release_gate→gate_facts、finding_quality→finding_types）。

留守 main.py 的部分（源码契约锁定，见 tests/unit/test_region_anchor_wiring.py）：
region_anchor 导入与 `f["region_ref"] = region_anchor(` 逐页富集循环、
`"region_refs": region_refs` ctx 注入。
"""
import json
import re

from core.finding_quality import needs_manual_check, page_is_flagged


def decode_page_cache_row(row) -> dict:
    """page_cache 单行 → 复核页首屏所需的解码产物（坏数据安全退化）。

    返回 keys：raw_html / ocr_diagnostics / structured_json /
    regions_payload / ocr_text。row 为 None（该页无缓存）时全部空值。
    """
    raw_html = row["raw_html"] if row else ""
    ocr_diagnostics = None
    if row and row["ocr_diagnostics"]:
        try:
            ocr_diagnostics = json.loads(row["ocr_diagnostics"])
        except (TypeError, json.JSONDecodeError):
            pass
    structured_json = row["structured_json"] if row else None
    # P0-3：本页区域级证据锚（与 AJAX 端点同源同函数 —— SSR 首屏与翻页后
    # 刷新必须是同一套锚，否则会出现"翻页前能定位、翻页后不能"的假缺陷）
    regions_payload = None
    if row and row["regions_json"]:
        try:
            _rp = json.loads(row["regions_json"])
            if isinstance(_rp, dict) and _rp.get("regions"):
                regions_payload = _rp
        except (TypeError, json.JSONDecodeError):
            pass
    # Strip HTML tags for display — keep line breaks so tables stay readable.
    # Full raw_html goes to the template separately as ocr_raw_html and is
    # converted client-side by review.js htmlToText (same path as AJAX paging,
    # no 5000-char truncation — F1 fix).
    ocr_text = re.sub(r"<[^>]+>", " ", raw_html) if raw_html else ""
    ocr_text = re.sub(r"[ \t]+", " ", ocr_text)
    ocr_text = re.sub(r"\n{3,}", "\n\n", ocr_text).strip()
    return {
        "raw_html": raw_html,
        "ocr_diagnostics": ocr_diagnostics,
        "structured_json": structured_json,
        "regions_payload": regions_payload,
        "ocr_text": ocr_text,
    }


def extract_page_metrics(structured_json) -> dict:
    """structured_json → 测量矩阵 + 页级透明度旗标（复核横幅的数据源）。

    Phase 3: extract measurement matrix from structured_json so the template
    can render the 9×8 cell grid with in_spec colors without an extra API call.
    返回 keys 与模板 ctx 同名（measurements / matrix_columns / page_*）。
    """
    measurements = []
    matrix_columns: list[str] = []
    if structured_json:
        import json as _json
        try:
            data = _json.loads(structured_json)
        except _json.JSONDecodeError:
            data = {}
        # Phase 5C: extract page-level confidence + parse_error flag for the
        # template so reviewers can see when LLM parsing failed or was unsure.
        page_parse_error = bool(data.get("_parse_error"))
        page_ocr_empty = bool(data.get("_ocr_empty"))
        page_ocr_sparse = bool(data.get("_ocr_sparse"))
        # Todo 11: 截断透出 — HTML 超上限被截 → 复核横幅提示以 PDF 原图为准
        page_ocr_truncated = bool(data.get("_ocr_truncated"))
        # C3 修复（Round 3）：OCR 不完整警告（MinerU 低置信度丢弃块）透出
        # 到 review 横幅 — LLM 已被系统警告降级置信度，复核者需知道缺失原因
        page_ocr_warning = str(data.get("_ocr_warning") or "")
        # 幻觉防护：LLM 提取数值未在 OCR 原文找到 — 横幅提醒复核重点核对
        page_grounding_warn = data.get("_grounding_warn") or []
        # 对抗审查 P1：LLM 输出截断已被 _repair_truncated_json 静默恢复 /
        # schema 校验重试后仍不合规 — 此前这两个标记无任何消费终端，
        # 复核者看不到"数据可能缺失"，必须与 OCR 横幅同等透出
        page_llm_truncated = bool(data.get("_truncated_warn"))
        page_schema_warn = data.get("_schema_warn") or []
        page_confidence = data.get("overall_confidence") or ""
        # #135：把**具体失败原因**随 SSR 注入，让首屏横幅就能显示
        # "401 凭据失效"这类全局原因，而不只是一句通用文案。
        # 此前 `_error` 只由 review.js 在 AJAX/SSE 后写入，而
        # DOMContentLoaded 不触发 updatePageLevelUI ⇒ 直接打开/刷新终态任务
        # 的第一页，复核者看不到真实原因（#127 假阴性的界面侧同源问题）。
        page_parse_error_reason = str(data.get("_error") or "")
        col_set: dict[str, None] = {}
        for step in data.get("steps", []) or []:
            for m in step.get("measurements", []) or []:
                values = m.get("values") or {}
                for col in values.keys():
                    col_set.setdefault(col, None)
                measurements.append({
                    "step_no": step.get("step_no"),
                    "time": m.get("time"),
                    "values": values,
                })
        matrix_columns = list(col_set.keys())
    else:
        page_parse_error = False
        page_ocr_empty = False
        page_ocr_sparse = False
        page_ocr_truncated = False
        page_ocr_warning = ""
        page_grounding_warn = []
        page_llm_truncated = False
        page_schema_warn = []
        page_confidence = ""
        page_parse_error_reason = ""
    return {
        "measurements": measurements,
        "matrix_columns": matrix_columns,
        "page_parse_error": page_parse_error,
        "page_ocr_empty": page_ocr_empty,
        "page_ocr_sparse": page_ocr_sparse,
        "page_ocr_truncated": page_ocr_truncated,
        "page_ocr_warning": page_ocr_warning,
        "page_grounding_warn": page_grounding_warn,
        "page_llm_truncated": page_llm_truncated,
        "page_schema_warn": page_schema_warn,
        "page_confidence": page_confidence,
        "page_parse_error_reason": page_parse_error_reason,
    }


def summarize_coverage(page_coverage_map: dict, total_pages: int) -> dict:
    """每页可审核状态 → 「可审核 X/Y」汇总（N1 覆盖面诚实化）。"""
    coverage_summary = {
        "total": total_pages, "reviewable": 0,
        "failed": 0, "empty": 0, "error": 0, "pending": 0,
    }
    for _cov_state in page_coverage_map.values():
        if _cov_state == "analyzed":
            coverage_summary["reviewable"] += 1
        elif _cov_state in coverage_summary:
            coverage_summary[_cov_state] += 1
    return coverage_summary


def flagged_pages_from_rows(rows) -> set[int]:
    """page_cache 全 job 行 → 被旗标页集合（N2 复核保障分层的输入）。

    坏 JSON 行跳过（读路径不得因脏行 500）；判据单源
    core.finding_quality.page_is_flagged，与 AJAX list_findings 同口径。
    """
    _flagged_pages: set[int] = set()
    for _pc_row in rows:
        try:
            _pc_payload = (
                json.loads(_pc_row["structured_json"])
                if _pc_row["structured_json"] else None
            )
        except (json.JSONDecodeError, TypeError):
            continue
        if page_is_flagged(_pc_payload):
            _flagged_pages.add(int(_pc_row["page"]))
    return _flagged_pages


def attach_doc_scope_extras(doc_scope_findings: list[dict]) -> None:
    """文档级摘要（跨页汇总）的展示富集：kb_refs 解码 + 人工核对判据。

    文档级摘要横跨多页，锚到单页区域会把注意力引偏 → 不提供"定位原图"
    （region_ref 恒 None）。就地修改，与逐页富集循环（留守 main.py）口径
    一致：坏 kb_refs 数据安全退化为空列表。
    """
    for f in doc_scope_findings:
        raw_refs = f.get("kb_refs")
        refs = []
        if raw_refs:
            try:
                parsed = json.loads(raw_refs)
                if isinstance(parsed, list):
                    refs = [x for x in parsed if isinstance(x, dict)]
            except ValueError:
                pass
        f["kb_refs_list"] = refs
        f.pop("kb_refs", None)
        # 文档级摘要横跨多页，锚到单页区域会把注意力引偏 → 不提供"定位原图"
        f["region_ref"] = None
        f["needs_manual_check"] = needs_manual_check(f)