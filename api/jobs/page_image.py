"""PDF page preview — cached fitz document + PNG rendering."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
from pathlib import Path

import fitz  # PyMuPDF — 页码 PNG 渲染

from fastapi import HTTPException, Request
from fastapi.responses import Response

from config import config
from db.client import get_db
from api.jobs import router

logger = logging.getLogger(__name__)

# PDF 文档句柄缓存（fitz Document）— 页码 PNG 渲染用，避免每次翻页重新
# 打开大 PDF（200MB 文件打开需数秒）。简单容量 + TTL 淘汰。
_pdf_doc_cache: dict[str, tuple] = {}  # job_id -> (fitz.Document, last_ts)
_PDF_CACHE_MAX = 6
_PDF_CACHE_TTL = 1800.0  # 秒 — 大 PDF（百 MB 级）重开成本高，拉长 TTL
# fitz.Document 非线程安全：并发页面请求（双标签页/预取）会从不同线程
# 同时调用同一缓存 Document 的 load_page/get_pixmap，存在竞争崩溃风险。
# per-doc 锁串行化渲染（渲染本身在线程池，不阻塞事件循环）。
_doc_locks: dict[str, threading.Lock] = {}


def _doc_lock(job_id: str) -> threading.Lock:
    lock = _doc_locks.get(job_id)
    if lock is None:
        lock = threading.Lock()
        _doc_locks[job_id] = lock
    return lock
# 渲染输出上限：批记录扫描件常为 300dpi+（单页 27MP），按 72dpi 基准
# zoom=1.5 输出 4500x6000px/9-18MB PNG，浏览器解码慢且每翻页重传。
# 限制输出宽度 ≤2000px（CSS fit-width 实际显示 ~1000px，2000px 足够清晰），
# 体积下降 ~10 倍。zoom 取 min(1.5, 2000/page_width_pt)。
_PDF_RENDER_ZOOM = 1.5  # ~108 dpi，批记录扫描件清晰度/体积平衡
_PDF_RENDER_MAX_W = 2000  # 输出最大宽度（px）

def _pdf_render_zoom(page) -> float:
    """按页面物理宽度自适应渲染缩放，输出宽度不超过 _PDF_RENDER_MAX_W。"""
    w_pt = max(page.rect.width, 1.0)
    return min(_PDF_RENDER_ZOOM, _PDF_RENDER_MAX_W / w_pt)

def _get_pdf_doc(job_id: str, pdf_path: str):
    """Return a cached fitz.Document for the job, opening + caching if needed.

    TTL/容量淘汰时 close 句柄；Windows 上未关闭的 fitz 句柄会锁住 PDF
    文件（delete_job 的 rmtree 会因此失败），删除前须 _invalidate_pdf_doc。

    对抗审查 P2：淘汰 close 必须持该 doc 的渲染锁 —— 否则并发渲染线程
    正用此句柄 load_page 时被 close，抛 "document closed" 500。
    """
    now = time.time()
    stale = [k for k, (_, ts) in _pdf_doc_cache.items() if now - ts > _PDF_CACHE_TTL]
    for k in stale:
        try:
            with _doc_lock(k):
                entry = _pdf_doc_cache.get(k)
                if entry is not None:
                    entry[0].close()
        except Exception:
            pass
        _pdf_doc_cache.pop(k, None)
    cached = _pdf_doc_cache.get(job_id)
    if cached:
        _pdf_doc_cache[job_id] = (cached[0], now)
        return cached[0]
    doc = fitz.open(pdf_path)
    if len(_pdf_doc_cache) >= _PDF_CACHE_MAX:
        oldest = min(_pdf_doc_cache, key=lambda k: _pdf_doc_cache[k][1])
        try:
            with _doc_lock(oldest):
                victim = _pdf_doc_cache.get(oldest)
                if victim is not None:
                    victim[0].close()
        except Exception:
            pass
        _pdf_doc_cache.pop(oldest, None)
    _pdf_doc_cache[job_id] = (doc, now)
    return doc

def _invalidate_pdf_doc(job_id: str):
    """Close + drop the cached fitz handle for a job (releases the file lock).

    Windows 上未 close 的 fitz Document 保持对 PDF 文件的独占锁，
    使 delete_job 的 shutil.rmtree 抛 WinError 32（文件被占用），
    任务删除后 output 目录残留。删除前必须先失效缓存。
    """
    entry = _pdf_doc_cache.pop(job_id, None)
    if entry:
        try:
            entry[0].close()
        except Exception:
            pass

@router.get("/{job_id}/page/{page_num}")
async def get_job_page_image(job_id: str, page_num: int, request: Request = None):
    """Render a PDF page to JPEG for inline preview.

    替代浏览器原生 PDF viewer（iframe）：新版 Chromium/Electron 的 PDF
    viewer 忽略 toolbar=0 参数，自带打印/下载/更多操作按钮且缩放不可控。
    PyMuPDF 渲染后以 <img> 展示 — 无浏览器工具栏、缩放 fit-width
    由 CSS 控制、页码与渲染页严格对应。

    输出格式 JPEG（质量 82）：扫描件是照片类内容（白底 + 密集文字），
    PNG 无损压缩单页仍 3-6MB（2000px @ 300dpi），弱机上 <img> 解码 +
    本地传输要数秒，用户感知"正在渲染第 N 页"卡住。JPEG 体积降低
    5-10 倍（单页 ~300-800KB），视觉上白底文档无可见差异。

    Security: pdf_path 校验同 serve_pdf（必须在 output_dir 内，防路径穿越）。
    page_num 1-based；越界返回 404。文档句柄缓存 _pdf_doc_cache 避免
    大 PDF 反复打开。
    """
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    db = await get_db()
    cursor = await db.execute(
        "SELECT pdf_path FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    row = await cursor.fetchone()
    if not row or not row["pdf_path"]:
        raise HTTPException(404, "任务不存在或缺少 PDF")
    pdf_path = Path(row["pdf_path"]).resolve()
    output_root = Path(config["app"].output_dir).resolve()
    try:
        pdf_path.relative_to(output_root)
    except ValueError:
        logger.warning(
            f"Path traversal blocked: pdf_path={pdf_path} outside output_dir={output_root}"
        )
        raise HTTPException(403, "访问被拒绝")
    if not pdf_path.exists():
        raise HTTPException(404, "PDF 文件不存在（可能已删除或归档）")
    # Runtime resolution — tests monkeypatch api.jobs._get_pdf_doc.
    from api.jobs import _get_pdf_doc
    try:
        # fitz.open 对损坏/超大 PDF 的 xref 修复可能秒级（upload.py 页数
        # 统计已为同款威胁包了 to_thread），此处同样不能在事件循环上裸调。
        doc = await asyncio.to_thread(_get_pdf_doc, job_id, str(pdf_path))
    except Exception as e:
        logger.error(f"[{job_id}] Failed to open PDF for rendering: {e}")
        raise HTTPException(500, "PDF 无法渲染（文件可能损坏）")
    if page_num < 1 or page_num > doc.page_count:
        raise HTTPException(404, f"页码越界（有效范围 1-{doc.page_count}）")
    # 对抗审查 P1（性能）：复核动作此前每次确认/拒绝都整页 reload，页面
    # 图无 ETag → no-cache 协商无从命中 → fitz 对同一页反复渲染 + 数百 KB
    # 重传。ETag 由 (job, page, pdf mtime, size) 组成：job 终态后页内容不变，
    # If-None-Match 命中即 304 短路（渲染与传输都省掉）。
    try:
        st = pdf_path.stat()
        etag = f'"{job_id}-{page_num}-{int(st.st_mtime)}-{st.st_size}"'
    except OSError:
        etag = None
    if (
        etag
        and request is not None
        and request.headers.get("if-none-match", "").strip() == etag
    ):
        return Response(status_code=304, headers={"ETag": etag})
    # 渲染在线程池执行：大扫描页 get_pixmap 需秒级，同步执行会阻塞整个
    # 事件循环（所有 API/SSE 请求排队，前端"正在渲染"卡住）。尺寸由
    # _pdf_render_zoom 限制（≤2000px 宽），输出 JPEG 体积再降 5-10x。
    def _render_sync() -> bytes:
        with _doc_lock(job_id):
            page = doc.load_page(page_num - 1)
            zoom = _pdf_render_zoom(page)
            pix = page.get_pixmap(
                matrix=fitz.Matrix(zoom, zoom), alpha=False, colorspace=fitz.csRGB
            )
            return pix.tobytes("jpeg", jpg_quality=82)

    try:
        jpeg = await asyncio.to_thread(_render_sync)
    except Exception as e:
        logger.error(f"[{job_id}] Page render failed (p{page_num}): {e}")
        raise HTTPException(500, "页面渲染失败，请重试")
    headers = {"Cache-Control": "private, max-age=300"}  # 页内容 job 内不变；短窗免往返
    if etag:
        headers["ETag"] = etag
    return Response(
        content=jpeg,
        media_type="image/jpeg",
        headers=headers,
    )

# ── W2：证据并排用的区域裁剪 ───────────────────────────────────────────
# 复核员判断一条 finding 时需要"原页那一块 + 系统读数"同屏，而不是翻整页
# PDF 自己找。裁剪坐标来自 `regions.page_bbox`（归一化页面坐标，与复核页
# 区域锚同源），只到**区域级** —— Paddle/MinerU 都不回传单元格 bbox。
_CROP_MAX_ZOOM = 6.0      # ~432dpi；再高只是放大像素，不增加信息
_CROP_MAX_W = 2000        # 输出宽上限（px）
_CROP_MAX_H = 2600        # 输出高上限（px）
_CROP_PAD_MAX = 0.4       # pad 参数上限（相对区域尺寸）


def _parse_crop_bbox(raw: str) -> tuple[float, float, float, float]:
    """解析 ``x0,y0,x1,y1`` 归一化 bbox；非法值抛 400。"""
    parts = [p.strip() for p in (raw or "").split(",")]
    if len(parts) != 4:
        raise HTTPException(400, "bbox 需要 4 个归一化坐标：x0,y0,x1,y1")
    try:
        x0, y0, x1, y1 = (float(p) for p in parts)
    except ValueError:
        raise HTTPException(400, "bbox 含非数字坐标")
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        raise HTTPException(400, "bbox 含非法数值")
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise HTTPException(400, "bbox 必须在 [0,1] 内且 x0<x1、y0<y1")
    return x0, y0, x1, y1


@router.get("/{job_id}/page/{page_num}/crop")
async def get_job_page_crop(
    job_id: str,
    page_num: int,
    bbox: str,
    pad: float = 0.15,
    max_w: int = _CROP_MAX_W,
    request: Request = None,
):
    """按归一化 bbox 裁剪页面并渲染为高 DPI JPEG（证据并排用）。

    - ``pad``：在 bbox 四周外扩的比例（相对区域宽/高），默认 15%，让参数行
      的规格/表头也能进入画面。上限 0.4，防止裁出整页。
    - ``max_w``：输出宽上限 200..4000；高度另有 2600px 上限。
    - 坐标空间与复核页区域锚一致（`page.rect`，fitz 已处理 /Rotate）。
      bbox 与服务端坐标系不同源时前端宽高比闸门会拦；这里只保证输入合法。
    - 只允许本地请求；pdf_path 必须位于 output_dir 内。
    """
    from core.security import is_local_request
    if request is not None and not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")
    x0, y0, x1, y1 = _parse_crop_bbox(bbox)
    if not (0.0 <= pad <= _CROP_PAD_MAX):
        raise HTTPException(400, f"pad 必须在 0~{_CROP_PAD_MAX} 之间")
    max_w = max(200, min(4000, int(max_w)))
    db = await get_db()
    cursor = await db.execute(
        "SELECT pdf_path FROM jobs WHERE id = ? AND deleted_at IS NULL", (job_id,))
    row = await cursor.fetchone()
    if not row or not row["pdf_path"]:
        raise HTTPException(404, "任务不存在或缺少 PDF")
    pdf_path = Path(row["pdf_path"]).resolve()
    output_root = Path(config["app"].output_dir).resolve()
    try:
        pdf_path.relative_to(output_root)
    except ValueError:
        logger.warning(
            f"Path traversal blocked: pdf_path={pdf_path} outside output_dir={output_root}"
        )
        raise HTTPException(403, "访问被拒绝")
    if not pdf_path.exists():
        raise HTTPException(404, "PDF 文件不存在（可能已删除或归档）")

    from api.jobs import _get_pdf_doc
    try:
        doc = await asyncio.to_thread(_get_pdf_doc, job_id, str(pdf_path))
    except Exception as e:
        logger.error(f"[{job_id}] Failed to open PDF for crop: {e}")
        raise HTTPException(500, "PDF 无法渲染（文件可能损坏）")
    if page_num < 1 or page_num > doc.page_count:
        raise HTTPException(404, f"页码越界（有效范围 1-{doc.page_count}）")

    # pad 按区域自身尺寸外扩，再 clamp 到 [0,1]。
    dx = (x1 - x0) * pad
    dy = (y1 - y0) * pad
    cx0, cy0 = max(0.0, x0 - dx), max(0.0, y0 - dy)
    cx1, cy1 = min(1.0, x1 + dx), min(1.0, y1 + dy)
    try:
        st = pdf_path.stat()
        etag = (
            f'"{job_id}-{page_num}-crop-{cx0:.4f}-{cy0:.4f}-{cx1:.4f}-'
            f'{cy1:.4f}-{max_w}-{int(st.st_mtime)}-{st.st_size}"'
        )
    except OSError:
        etag = None
    if (
        etag
        and request is not None
        and request.headers.get("if-none-match", "").strip() == etag
    ):
        return Response(status_code=304, headers={"ETag": etag})

    def _render_crop_sync() -> bytes:
        with _doc_lock(job_id):
            page = doc.load_page(page_num - 1)
            w_pt, h_pt = max(page.rect.width, 1.0), max(page.rect.height, 1.0)
            clip = fitz.Rect(
                cx0 * w_pt, cy0 * h_pt, cx1 * w_pt, cy1 * h_pt
            )
            # 目标 300dpi ≈ 4.17x；小区域允许放大到 6x，大区域按输出上限
            # 自动降 zoom（fitz 支持 <1 的矩阵）。高度优先保证不被裁断。
            zoom = min(
                _CROP_MAX_ZOOM,
                max_w / max(clip.width, 1.0),
                _CROP_MAX_H / max(clip.height, 1.0),
            )
            zoom = max(0.2, zoom)
            pix = page.get_pixmap(
                matrix=fitz.Matrix(zoom, zoom),
                clip=clip,
                alpha=False,
                colorspace=fitz.csRGB,
            )
            return pix.tobytes("jpeg", jpg_quality=85)

    try:
        jpeg = await asyncio.to_thread(_render_crop_sync)
    except Exception as e:
        logger.error(f"[{job_id}] Crop render failed (p{page_num}): {e}")
        raise HTTPException(500, "区域裁剪失败，请重试")
    headers = {"Cache-Control": "private, max-age=300"}
    if etag:
        headers["ETag"] = etag
    return Response(content=jpeg, media_type="image/jpeg", headers=headers)


async def _page_finding_counts(db, job_id: str) -> dict[int, dict]:
    """每页 finding 统计（severity）— 前端页码导航圆点实时更新用。

    文档级摘要（`aggregate_meta.scope=="document"`）不计入任何单页：它们挂在
    `pages[0]` 只是落库锚点，写的是"全份记录共 N 处"。与 SSR 页使用同一判据，
    否则运行中（SSE 圆点）与刷新后（SSR 圆点）会显示不同的每页计数。
    """
    from core.finding_quality import is_document_scope

    cursor = await db.execute(
        "SELECT page, severity, aggregate_meta, ocr_text FROM findings WHERE job_id = ?",
        (job_id,),
    )
    counts: dict[int, dict] = {}
    for r in await cursor.fetchall():
        if is_document_scope({
            "aggregate_meta": r["aggregate_meta"], "ocr_text": r["ocr_text"],
        }):
            continue
        p = r["page"]
        entry = counts.setdefault(
            p, {"critical": 0, "warning": 0, "info": 0, "total": 0}
        )
        sev = r["severity"]
        if sev in entry:
            entry[sev] += 1
        entry["total"] += 1
    return counts


# N1 覆盖面诚实化：每页的可审核状态。旧导航只给"有 finding 的页"画点，
# 失败页/空白页/未分析页与"已分析且干净"的页在视觉上完全相同 —— 复核员
# 会把"没点"读成"没问题"（GMP 假阴性）。状态枚举：
#   failed   — jobs.failed_pages（OCR 缺页/整页分析失败，无任何产出）
#   error    — page_cache._parse_error（LLM 解析失败，清单为空≠无问题）
#   empty    — page_cache._ocr_empty（空白/低质量页，未执行分析）
#   analyzed — 已完成分析（无论有无 finding）
#   pending  — 尚无 page_cache 行（排队/进行中）
# 与 _page_finding_counts 一样是读时推导：重分析后状态自动跟进，不落库。
_COVERAGE_RANK = {"analyzed": 3, "error": 2, "empty": 1}


async def page_coverage(
    db, job_id: str, total_pages: int, failed_pages: list[int] | None = None
) -> dict[int, str]:
    """返回 1..total_pages 每页的可审核状态（供 SSR 导航与 SSE 共用）。"""
    failed = set(failed_pages or [])
    best: dict[int, str] = {}
    cursor = await db.execute(
        "SELECT page, structured_json FROM page_cache WHERE job_id = ?",
        (job_id,),
    )
    for row in await cursor.fetchall():
        page = int(row["page"])
        state = "analyzed"
        raw = row["structured_json"]
        if raw:
            try:
                payload = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                payload = None
            if isinstance(payload, dict):
                if payload.get("_parse_error"):
                    state = "error"
                elif payload.get("_ocr_empty"):
                    state = "empty"
            else:
                # 存了 JSON 却解析不出 dict：保守按解析失败处理
                state = "error"
        # 同页多行（重试/多后端）取最优：analyzed > error > empty
        prev = best.get(page)
        if prev is None or _COVERAGE_RANK[state] > _COVERAGE_RANK[prev]:
            best[page] = state
    return {
        p: ("failed" if p in failed else best.get(p, "pending"))
        for p in range(1, max(0, total_pages) + 1)
    }
