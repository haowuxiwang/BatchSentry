# -*- coding: utf-8 -*-
"""F-9 完整性/可读性噪声折叠（纯呈现层）的行为锁。

复核页 completeness 条目与聚合可读性提示数量大、单条信息量低，混在实质
发现里把真正的偏差淹没。collapseNoise 把它们移入底部默认收起的折叠区：
  · 判据是结构化标记 data-type / data-readability（SSR 宏与 mainCardHtml
    同源写入），不做描述关键词匹配；
  · **一条不删**：id / data-status / 裁决按钮全部保留，展开可逐条裁决；
  · 混合组 / 混合文档级汇总不动 —— 宁可少折叠，不可藏实质发现；
  · 标注模式一律展开（键盘选中项必须可见）。

⚠️ harness 的 innerHTML 只解析扁平兄弟节点 —— DOM 行为用 createElement
手工建树断言；标记写入走 renderFindings 的 innerHTML 字符串断言（与
test_finding_groups_js 同一手法）。
"""

from __future__ import annotations

from pathlib import Path

from tests.js_harness import run_js_async

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

FILES = ["findings-map.js", "review-state.js", "review-findings.js"]

_STUB = r"""
globalThis.__PBC__ = { job_id: "J1", page: 1, total_pages: 3 };
globalThis.__toasts = [];
globalThis.PBC = { showToast: (m, t) => __toasts.push({ m: m, t: t }) };
globalThis.location = { reload: () => {} };
globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
"""

_PRE = r"""
const R = window.PbcReview;
const F = R.findings;
const list = __el("findings-list");

const mkCard = (i, type, readability) => {
  const c = document.createElement("div");
  c.id = "finding-" + i;
  c.className = "finding-card tier-rule";
  c.dataset.status = "pending";
  c.dataset.type = type;
  if (readability) c.dataset.readability = "1";
  c.textContent = "f" + i;
  return c;
};
const mkGroup = (cards) => {
  const d = document.createElement("details");
  d.className = "finding-group border-b border-border";
  const s = document.createElement("summary");
  d.appendChild(s);
  cards.forEach((c) => d.appendChild(c));
  return d;
};
const mkDocScope = (cards) => {
  const d = document.createElement("details");
  d.id = "doc-scope-findings";
  d.open = true;
  const s = document.createElement("summary");
  d.appendChild(s);
  cards.forEach((c) => d.appendChild(c));
  return d;
};
// 实质卡 + 噪声单卡×2 + 全噪声组 + 混合组 + 全噪声文档级汇总 + 人工区
const buildList = () => {
  list.appendChild(mkCard(1, "param_out_of_spec"));
  list.appendChild(mkCard(2, "completeness"));
  list.appendChild(mkCard(3, "handwritten", true));
  list.appendChild(mkGroup([mkCard(4, "completeness"), mkCard(5, "completeness")]));
  list.appendChild(mkGroup([mkCard(6, "completeness"), mkCard(7, "param_out_of_spec")]));
  list.appendChild(mkDocScope([mkCard(8, "completeness"), mkCard(9, "handwritten", true)]));
  const manual = document.createElement("details");
  manual.id = "manual-check-list";
  list.appendChild(manual);
};
const inNoise = (i) => {
  const n = list.querySelector("#finding-" + i);
  return !!(n && n.closest("#noise-findings"));
};
"""


def _probe(body: str):
    return run_js_async(FILES, _PRE + "\n" + body, stub=_STUB)


class TestCollapseNoise:
    def test_noise_collapses_substantive_stays_top(self):
        out = _probe(
            """
buildList();
F.collapseNoise();
const wrap = list.querySelector("#noise-findings");
console.log(JSON.stringify({
  wrap: !!wrap,
  closed: wrap ? wrap.open !== true : false,
  moved: [2, 3, 4, 5, 8, 9].map(inNoise),
  kept: [1, 6, 7].map((i) => !inNoise(i)),
  cards: list.querySelectorAll(".finding-card").length,
  summary: wrap ? wrap.querySelector("summary").textContent : "",
}));
"""
        )
        assert out["wrap"] is True, "噪声折叠区未创建"
        assert out["closed"] is True, "折叠区必须默认收起"
        assert all(out["moved"]), "噪声单卡/全噪声组/全噪声文档级汇总必须入折叠区"
        assert all(out["kept"]), "实质卡与混合组必须留在顶层（实质发现置顶）"
        assert out["cards"] == 9, "折叠不得丢条目（9 张卡一张不少）"
        # 2 单卡 + 2 组内 + 2 文档级 = 6
        assert "6" in out["summary"], "summary 必须报折叠区内真实卡数"

    def test_noise_sits_before_manual_check(self):
        out = _probe(
            """
buildList();
F.collapseNoise();
const ids = list.children.map((n) => n.id).filter(Boolean);
console.log(JSON.stringify({
  noise: ids.indexOf("noise-findings"),
  manual: ids.indexOf("manual-check-list"),
}));
"""
        )
        assert out["noise"] >= 0 and out["manual"] >= 0
        assert out["noise"] < out["manual"], "折叠区应在实质发现之后、人工核对区之前"

    def test_idempotent(self):
        out = _probe(
            """
buildList();
F.collapseNoise();
F.collapseNoise();
const wrap = list.querySelector("#noise-findings");
console.log(JSON.stringify({
  wraps: list.querySelectorAll("#noise-findings").length,
  cards: list.querySelectorAll(".finding-card").length,
  summary: wrap.querySelector("summary").textContent,
}));
"""
        )
        assert out["wraps"] == 1
        assert out["cards"] == 9, "重复调用不得复制或丢失条目"
        assert "6" in out["summary"]

    def test_annotation_mode_expands_noise_and_doc_scope(self):
        out = _probe(
            """
buildList();
F.collapseNoise();
F.annotations.setMode(true);
const wrap = list.querySelector("#noise-findings");
const doc = list.querySelector("#doc-scope-findings");
console.log(JSON.stringify({
  noiseOpen: wrap.open === true,
  docOpen: doc.open === true,
}));
"""
        )
        assert out["noiseOpen"] is True, "标注模式下折叠区必须展开（键盘选中项要可见）"
        assert out["docOpen"] is True, "折叠区内的文档级汇总也要展开"

    def test_mixed_doc_scope_stays_open_and_in_place(self):
        out = _probe(
            """
const scope = mkDocScope([mkCard(1, "param_out_of_spec"), mkCard(2, "completeness")]);
list.appendChild(scope);
F.collapseNoise();
console.log(JSON.stringify({
  wrap: !!list.querySelector("#noise-findings"),
  open: scope.open === true,
  inPlace: scope.parentNode === list,
}));
"""
        )
        assert out["wrap"] is False, "混合文档级汇总不该触发折叠"
        assert out["open"] is True and out["inPlace"] is True

    def test_empty_list_creates_nothing(self):
        out = _probe(
            """
F.collapseNoise();
console.log(JSON.stringify({ wrap: !!list.querySelector("#noise-findings") }));
"""
        )
        assert out["wrap"] is False


class TestStructuredMarkers:
    def test_render_writes_markers(self):
        """data-type / data-readability 由渲染层写入（折叠判据的唯一来源）。"""
        out = _probe(
            """
const fs = [
  { id: 1, page: 1, type: "completeness", severity: "warning", source: "rule",
    description: "栏位留白", status: "pending", tier: "rule" },
  { id: 2, page: 1, type: "handwritten", severity: "info", source: "llm",
    description: "手写可读性汇总", status: "pending", tier: "llm",
    ocr_text: "aggregated kind=handwritten",
    aggregate_meta: { readability: true, scope: "document", count: 3, pages: [1] } },
  { id: 3, page: 1, type: "param_out_of_spec", severity: "error", source: "rule",
    description: "温度超限", status: "pending", tier: "rule" },
];
F.renderFindings(fs, false, fs.length);
const html = list.innerHTML;
console.log(JSON.stringify({
  completeness: html.includes('data-type="completeness"'),
  handwritten: html.includes('data-type="handwritten"'),
  oos: html.includes('data-type="param_out_of_spec"'),
  readabilityOnce: (html.match(/data-readability="1"/g) || []).length === 1,
}));
"""
        )
        assert out["completeness"] and out["handwritten"] and out["oos"]
        assert out["readabilityOnce"] is True, "只有可读性汇总带 data-readability"

    def test_ssr_macro_writes_same_markers(self):
        """SSR 宏与 JS 同源写入标记 —— 首屏折叠依赖它（口径漂移锁）。"""
        src = (_PROJECT_ROOT / "templates" / "review.html").read_text(encoding="utf-8")
        macro = src.split("{% macro finding_card(")[1].split("{% endmacro %}")[0]
        assert 'data-type="{{ f.type }}"' in macro
        assert 'data-readability="1"' in macro
        assert "f.aggregate_meta and f.aggregate_meta.readability" in macro


class TestDocScopeDefaultClosed:
    """F-9 补充（2026-12-08）：文档级汇总默认收起 + summary 实质计数。

    混合汇总区（噪声+实质跨页条目）不在 collapseNoise 的整区折叠判据内，
    渲染层若默认 open，同一面跨页汇总墙会在每页置顶展开（信息爆炸）。
    锁：渲染层默认收起；含实质条目时 summary 明示条数（不静默藏实质发现）。
    """

    def test_render_doc_scope_closed_with_real_count(self):
        out = _probe(
            """
F.renderFindings([
  { id: 1, page: 1, type: "completeness", severity: "info", source: "rule",
    description: "签名聚合", status: "pending", tier: "rule",
    aggregate_meta: { scope: "document", readability: true, count: 2, pages: [1], members: [] } },
  { id: 2, page: 1, type: "suspicious_date", severity: "warning", source: "llm_cross",
    description: "跨页日期存疑", status: "pending", tier: "llm",
    aggregate_meta: { scope: "document", count: 2, pages: [1], members: [] } },
], false, 2);
const html = list.innerHTML;
console.log(JSON.stringify({
  closed: html.indexOf('<details id="doc-scope-findings" class="border-b border-border py-2 px-1">') === 0,
  real: html.includes("含 1 条实质发现，展开核对"),
  count: html.includes("2 条跨页汇总"),
}));
"""
        )
        assert out["closed"] is True, "文档级汇总默认收起（每页重复展开=信息爆炸）"
        assert out["real"] is True, "含实质条目时 summary 必须明示条数"
        assert out["count"] is True

    def test_render_all_noise_doc_scope_no_real_suffix(self):
        out = _probe(
            """
F.renderFindings([
  { id: 1, page: 1, type: "completeness", severity: "info", source: "rule",
    description: "签名聚合", status: "pending", tier: "rule",
    aggregate_meta: { scope: "document", count: 2, pages: [1], members: [] } },
], false, 1);
const html = list.innerHTML;
console.log(JSON.stringify({
  closed: html.indexOf('<details id="doc-scope-findings" class="border-b border-border py-2 px-1">') === 0,
  suffix: html.includes("实质发现"),
}));
"""
        )
        assert out["closed"] is True
        assert out["suffix"] is False, "全噪声汇总不挂实质计数（文案不得误导）"

    def test_ssr_doc_scope_default_closed_same_wording(self):
        """SSR 与 AJAX 同源锁：模板默认收起 + 实质计数文案与 JS 一致。"""
        src = (_PROJECT_ROOT / "templates" / "review.html").read_text(encoding="utf-8")
        assert '<details id="doc-scope-findings" class="border-b border-border py-2 px-1">' in src
        assert "含 {{ doc_real_count }} 条实质发现，展开核对" in src
        js = (_PROJECT_ROOT / "static" / "review-findings.js").read_text(encoding="utf-8")
        assert "含 ${docReal} 条实质发现，展开核对" in js
