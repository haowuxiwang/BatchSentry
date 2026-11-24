"""review-evidence.js 行为护栏：打开/渲染/关闭与 XSS 转义（W2）。

源码扫描只能证明"写了 fetch"，证明不了"抽屉真的打开、裁剪 URL 真的来自
接口、复读为空时真的如实提示"。本文件用假 DOM 真实调用。
"""
from __future__ import annotations

from tests.js_harness import run_js_async

FILES = ["findings-map.js", "review-state.js", "review-evidence.js"]

_STUB = r"""
globalThis.__PBC__ = { job_id: "J1", page: 3, total_pages: 51 };
"""

_PRE = r"""
const R = window.PbcReview;
R.state.jobId = "J1";
R.state.totalPages = 51;
R.state.currentPage = 3;

const mk = (id) => __el(id);
const drawer = mk("evidence-drawer");
drawer.classList.add("hidden");
mk("evidence-crop-pane");
mk("evidence-meta-pane");
mk("evidence-subtitle");
const footer = mk("evidence-actions");

globalThis.__fetchCalls = [];
globalThis.fetch = async (url, opts) => {
  __fetchCalls.push(String(url));
  if (String(url).includes("/review-events")) {
    return { ok: true, json: async () => ({ ok: true }) };
  }
  return {
    ok: true,
    json: async () => ({
      finding: {
        id: 7, page: 3, type: "param_out_of_spec", severity: "warning",
        status: "pending", description: "<img onerror=alert(1)> 残留溶剂超标",
        ocr_text: "残留溶剂: spec=≤0.5%, value=0.8",
      },
      page: { n: 3, total: 51 },
      crop: {
        url: "/api/jobs/J1/page/3/crop?bbox=0.1,0.2,0.6,0.7",
        bbox: [0.1, 0.2, 0.6, 0.7],
        label: "区域级裁剪（非单元格级）",
      },
      values: {
        target: "残留溶剂", where: "", spec: "≤0.5%", value: "0.8",
        raw: "残留溶剂: spec=≤0.5%, value=0.8",
      },
      structured: {
        name: "残留溶剂", spec: "≤0.5%", value: "0.8", unit: "%",
        value_source: "printed",
      },
      aggregate: null,
      reread: [],
    }),
  };
};
"""

_PROBE = r"""
const meta = document.getElementById("evidence-meta-pane");
const crop = document.getElementById("evidence-crop-pane");
await R.openFindingEvidence(null, 7);
await new Promise((r) => setImmediate(r));
const out = {
  hidden: document.getElementById("evidence-drawer").classList.contains("hidden"),
  overflow: document.body.style.overflow,
  metaHasTarget: meta.innerHTML.includes("残留溶剂"),
  metaHasSpec: meta.innerHTML.includes("≤0.5%"),
  metaHasNoReread: meta.innerHTML.includes("暂无复读"),
  metaEscaped: meta.innerHTML.includes("&lt;img") && !meta.innerHTML.includes("<img onerror"),
  cropHasApi: crop.innerHTML.includes("/api/jobs/J1/page/3/crop"),
  cropHasLabel: crop.innerHTML.includes("非单元格级"),
  footerHasConfirm: document.getElementById("evidence-actions").innerHTML.includes("确认"),
  fetchCalls: __fetchCalls.slice(),
};
R.closeFindingEvidence();
out.hiddenAfter = document.getElementById("evidence-drawer").classList.contains("hidden");
out.overflowAfter = document.body.style.overflow;
console.log(JSON.stringify(out));
"""


def test_open_render_and_close():
    out = run_js_async(FILES, _PRE + _PROBE, stub=_STUB, use_dom=True)
    assert out["hidden"] is False
    assert out["overflow"] == "hidden"
    assert out["metaHasTarget"] is True
    assert out["metaHasSpec"] is True
    assert out["metaHasNoReread"] is True
    assert out["cropHasApi"] is True
    assert out["cropHasLabel"] is True
    assert out["footerHasConfirm"] is True
    assert out["hiddenAfter"] is True
    assert out["overflowAfter"] == ""
    assert any("/findings/7/evidence" in u for u in out["fetchCalls"])
    assert any("/review-events" in u for u in out["fetchCalls"])


def test_xss_payload_is_escaped():
    out = run_js_async(FILES, _PRE + _PROBE, stub=_STUB, use_dom=True)
    assert out["metaEscaped"] is True


def test_no_crop_falls_back_to_explicit_message():
    probe = r"""
const crop = document.getElementById("evidence-crop-pane");
globalThis.fetch = async (url) => ({
  ok: true,
  json: async () => ({
    finding: { id: 8, page: 3, type: "completeness", severity: "info",
               status: "pending", description: "无区域锚" },
    page: { n: 3, total: 51 },
    crop: null, values: {}, structured: null, aggregate: null, reread: [],
  }),
});
await R.openFindingEvidence(null, 8);
await new Promise((r) => setImmediate(r));
console.log(JSON.stringify({ html: crop.innerHTML }));
"""
    out = run_js_async(FILES, _PRE + probe, stub=_STUB, use_dom=True)
    assert "无法定位到具体版面区域" in out["html"]
