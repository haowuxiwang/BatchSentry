"""P0-2 同页同类型聚合 + 组级批量裁决（前端行为护栏）。

**要防的失效模式**

1. **聚合把条目弄丢**：后端骨架只给 `finding_ids`，前端按 id 回填；一旦某个 id
   匹配不上（分页/排序口径变化、NaN、类型不一致），那张卡就静默消失 —— 对 GMP
   复核来说等于漏检。故骨架未覆盖的条目必须各自成组渲染。
2. **批量裁决只改界面不落库 / 重复落库**：必须逐条 POST（每条各有审计记录），
   且只处理 `data-status="pending"` 的卡片（重复提交会在审计里留下重复记录）。
3. **批量裁决静默部分成功**：任一请求失败必须中止并明确告知成功条数，不能让
   复核员以为整组已处理。
4. **键盘选中项藏在收起的组里**：标注模式必须展开所有聚合组。

⚠️ harness 的 `innerHTML` 只解析**扁平**兄弟节点，嵌套结构查不到子节点 ——
因此结构断言落在 `innerHTML` 字符串上，交互（decideGroup / 展开）用
`createElement` 手工建 DOM。
"""
from __future__ import annotations

from tests.js_harness import run_js_async

FILES = ["findings-map.js", "review-state.js", "review-findings.js"]

_STUB = r"""
globalThis.__PBC__ = { job_id: "J1", page: 1, total_pages: 3 };
globalThis.__toasts = [];
globalThis.PBC = { showToast: (m, t) => __toasts.push({ m: m, t: t }) };
globalThis.__reloads = 0;
globalThis.location = { reload: () => { __reloads += 1; } };
globalThis.__fetchQueue = [];
globalThis.fetch = async (url, opts) => {
  __calls.fetch.push({ url: String(url), body: opts && opts.body });
  const spec = __fetchQueue.length
    ? __fetchQueue.shift()
    : { ok: true, status: 200, json: {} };
  if (!spec.ok) {
    return { ok: false, status: spec.status || 500, text: async () => "boom" };
  }
  return { ok: true, status: 200, json: async () => spec.json || {} };
};
"""

_PRE = r"""
const R = window.PbcReview;
const F = R.findings;
globalThis.__calls = { fetch: [] };
const list = __el("findings-list");

const mk = (i, type, severity, status) => ({
  id: i,
  page: 1,
  type: type,
  severity: severity || "warning",
  source: "rule",
  description: "问题条目 " + i,
  status: status || "pending",
  tier: "rule",
  confidence: 0.9,
});
const meta = (ids, type, severity) => ({
  page: 1,
  type: type,
  severity: severity || "info",
  finding_ids: ids,
});
const settle = async (n) => {
  for (let i = 0; i < (n || 4); i += 1) await new Promise((r) => setImmediate(r));
};
const groupCount = (html) => (html.match(/<details class="finding-group/g) || []).length;
const cardCount = (html) => (html.match(/id="finding-/g) || []).length;
"""


def _probe(body: str):
    return run_js_async(FILES, _PRE + "\n" + body, stub=_STUB)


class TestGroupRendering:
    def test_same_type_items_become_one_details(self):
        out = _probe(
            """
const fs = [mk(1, "completeness"), mk(2, "completeness"), mk(3, "param_out_of_spec")];
F.renderFindings(fs, false, fs.length, [
  meta([1, 2], "completeness", "critical"),
  meta([3], "param_out_of_spec", "warning"),
]);
const html = list.innerHTML;
console.log(JSON.stringify({
  groups: groupCount(html),
  cards: cardCount(html),
  has1: html.includes("问题条目 1"),
  has2: html.includes("问题条目 2"),
  has3: html.includes("问题条目 3"),
  batch: html.includes("全部确认") && html.includes("全部驳回"),
  maxSev: html.includes("严重"),
}));
"""
        )
        assert out["groups"] == 1, "同页同型 2 条应聚成 1 组"
        assert out["cards"] == 3, "聚合不得丢条目（应为 3 张卡）"
        assert out["has1"] and out["has2"] and out["has3"]
        assert out["batch"] is True, "组 summary 上必须有批量裁决入口"
        assert out["maxSev"] is True, "组级严重度应取最高（critical）"

    def test_without_meta_renders_flat_cards(self):
        """旧响应（无 finding_groups）必须退回一条一卡，不能白屏。"""
        out = _probe(
            """
const fs = [mk(1, "completeness"), mk(2, "completeness")];
F.renderFindings(fs, false, 2);
const html = list.innerHTML;
console.log(JSON.stringify({ groups: groupCount(html), cards: cardCount(html) }));
"""
        )
        assert out["groups"] == 0 and out["cards"] == 2

    def test_uncovered_ids_are_not_dropped(self):
        """骨架漏了 id（例如后端分页口径变化）→ 该条目仍须单独渲染。"""
        out = _probe(
            """
const fs = [mk(1, "completeness"), mk(2, "completeness"), mk(3, "completeness")];
// 骨架只覆盖 1、2；3 必须由前端兜底成单条
F.renderFindings(fs, false, 3, [meta([1, 2], "completeness")]);
const html = list.innerHTML;
console.log(JSON.stringify({
  cards: cardCount(html),
  has3: html.includes("问题条目 3"),
}));
"""
        )
        assert out["cards"] == 3, "骨架未覆盖的条目被静默丢弃（GMP 漏检）"
        assert out["has3"] is True

    def test_annotation_mode_expands_groups(self):
        out = _probe(
            """
const fs = [mk(1, "completeness"), mk(2, "completeness")];
F.renderFindings(fs, false, 2, [meta([1, 2], "completeness")]);
const d = __el("grp1", "details");
d.className = "finding-group";
list.appendChild(d);
const before = d.open === true;
F.annotations.setMode(true);
console.log(JSON.stringify({ before: before, open: d.open === true }));
"""
        )
        assert out["before"] is False
        assert out["open"] is True, "标注模式必须展开聚合组（否则键盘选中项不可见）"


def _build_group(card_statuses: list[str]) -> str:
    """手工建 DOM：一个 details.finding-group + 若干卡片 + 一个批量按钮。"""
    lines = [
        'const d = __el("grp", "details"); d.className = "finding-group"; list.appendChild(d);',
        'const btn = __el("batch-btn", "button"); d.appendChild(btn);',
    ]
    for i, status in enumerate(card_statuses, start=11):
        lines.append(
            f'const c{i} = __el("finding-{i}", "div"); c{i}.className = "finding-card"; '
            f'c{i}.dataset.status = "{status}"; d.appendChild(c{i});'
        )
    return "\n".join(lines)


class TestDecideGroup:
    def test_posts_each_pending_card_once(self):
        out = _probe(
            _build_group(["pending", "pending", "confirmed"])
            + """
await F.decideGroup(null, btn, "confirmed");
console.log(JSON.stringify({
  calls: __calls.fetch,
  c11: __el("finding-11").dataset.status,
  c12: __el("finding-12").dataset.status,
  replies: __toasts.length,
  reloads: __reloads,
}));
"""
        )
        # 只提交两条 pending；已 confirmed 的 13 不重复提交
        assert len(out["calls"]) == 2
        assert all("confirmed" in c["body"] for c in out["calls"])
        assert out["calls"][0]["url"].endswith("/findings/11")
        assert out["calls"][1]["url"].endswith("/findings/12")
        assert out["c11"] == "confirmed" and out["c12"] == "confirmed"
        # 普通模式：整组只刷新一次（不是每条一次）
        assert out["reloads"] == 1

    def test_failure_stops_and_reports_remaining(self):
        out = _probe(
            _build_group(["pending", "pending"])
            + """
__fetchQueue.push({ ok: false, status: 500 });
// T3-6：批量驳回必须先给理由（harness 默认 promptDialog 返回 null=取消）
window.PBC.promptDialog = async () => "模板占位日期，非实际缺陷";
await F.decideGroup(null, btn, "rejected");
console.log(JSON.stringify({
  calls: __calls.fetch.length,
  c11: __el("finding-11").dataset.status,
  c12: __el("finding-12").dataset.status,
  toast: __toasts.length ? __toasts[__toasts.length - 1] : null,
}));
"""
        )
        assert out["calls"] == 1, "失败后必须中止，不得继续提交剩余条目"
        assert out["c11"] == "pending" and out["c12"] == "pending"
        assert out["toast"] and out["toast"]["t"] == "err"
        assert "1 条" in out["toast"]["m"] or "中断" in out["toast"]["m"]

    def test_no_pending_cards_makes_no_request(self):
        out = _probe(
            _build_group(["confirmed", "rejected"])
            + """
await F.decideGroup(null, btn, "confirmed");
console.log(JSON.stringify({ calls: __calls.fetch.length, toast: __toasts.length }));
"""
        )
        assert out["calls"] == 0
        assert out["toast"] == 1
