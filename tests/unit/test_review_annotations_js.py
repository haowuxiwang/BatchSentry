"""标注模式（人工标注提效）的行为护栏。

**要防的失效模式**

此前复核页逐条标注必须「点按钮 → 整页 reload → 重新找位置」，一页 20 条
就是 20 次刷新；且已裁决条目只是变淡、不会移出列表，复核员要自己在淡条目
里找下一条。标注模式（`static/review-findings.js` 的 `annotations` 段）解决
两件事：只显示待复核条目 + 键盘逐条裁决且**不再整页刷新**。

本文件钉住四个会**静默出错**的点：

1. **过滤口径**：`data-status !== "pending"` 的卡片必须隐藏；计数与提示随
   裁决更新。若过滤写成 `status === "rejected"` 之类，已确认条目会留在待办里
   （复核员重复劳动，且不会报错）。
2. **不刷新**：标注模式下的裁决必须**只更新本页 DOM**（`data-status` + 重过滤），
   不能 `location.reload()` —— 否则"自动前进"与"连续标注"全部失效。
3. **键盘守卫**：`Ctrl/⌘/Alt` 组合键（尤其 `Ctrl+R` 刷新、`Ctrl+C` 复制）、
   输入框/文本域焦点、按钮上的 Enter 都不能被劫持。这几条错了不会报错，
   只会让用户"按了键没反应/意外刷新"。
4. **单飞**：请求未落地前连按不得重复提交同一 finding（审计记录会重复）。
"""
from __future__ import annotations

from pathlib import Path

from tests.js_harness import js_sources, run_js_async

REPO = Path(__file__).resolve().parents[2]
REVIEW_JS = REPO / "static" / "review.js"
REVIEW_HTML = REPO / "templates" / "review.html"

FILES = ["findings-map.js", "review-state.js", "review-findings.js"]

_STUB = r"""
globalThis.__PBC__ = { job_id: "J1", page: 1, total_pages: 3 };
globalThis.__calls = [];
globalThis.__reloads = 0;
globalThis.location = { reload: () => { __reloads += 1; } };
globalThis.fetch = async (url, opts) => {
  __calls.push({ url: String(url), method: opts && opts.method, body: opts && opts.body });
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
"""

_PRE = r"""
const R = window.PbcReview;
const A = R.findings.annotations;
globalThis.__eps = () => new Promise((r) => setImmediate(r));
async function settle(n) { for (let i = 0; i < (n || 6); i++) await __eps(); }

// 首屏 DOM（SSR 渲染的真实形态：卡片带 data-status）
const list = __el("findings-list", "div");
const toggle = __el("annotation-toggle", "button");
const hint = __el("annotation-hint", "div");
const countEl = __el("annotation-pending-count", "span");
const statusEl = __el("annotation-status", "span");
hint.classList.add("hidden");

function addCard(id, status) {
  const c = __el("finding-" + id, "div");
  c.className = "finding-card";
  c.dataset.status = status;
  list.appendChild(c);
  return c;
}
const cards = () => Array.from(list.querySelectorAll(".finding-card"));
function snap() {
  const all = cards();
  return {
    mode: A.isOn(),
    selectedId: A.selectedId(),
    hidden: all.filter((c) => c.classList.contains("hidden")).map((c) => c.id),
    selected: all.filter((c) => c.classList.contains("is-selected")).map((c) => c.id),
    count: countEl.textContent,
    status: statusEl.textContent,
    calls: __calls.slice(),
    reloads: __reloads,
  };
}
"""


def _run(body: str):
    return run_js_async(FILES, _PRE + "\n" + body, stub=_STUB)


class TestFilterAndSelection:
    def test_init_fills_pending_count_from_ssr_cards(self):
        """首屏卡片由 SSR 渲染，进页面时计数必须能直接读出来（无需先翻页）。"""
        out = _run(
            "addCard(1, 'pending'); addCard(2, 'confirmed'); addCard(3, 'pending');\n"
            "A.init();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["count"] == "（2）", "SSR 首屏待复核计数未填充"
        assert out["hidden"] == [] and out["mode"] is False

    def test_mode_hides_adjudicated_and_selects_first_pending(self):
        out = _run(
            "addCard(1, 'confirmed'); addCard(2, 'pending');\n"
            "addCard(3, 'rejected'); addCard(4, 'pending');\n"
            "A.setMode(true);\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["hidden"] == ["finding-1", "finding-3"], (
            "标注模式必须只显示待复核条目，已裁决条目仍留在清单里"
        )
        assert out["selectedId"] == 2, "开启后应选中第一条待复核"
        assert out["selected"] == ["finding-2"]
        assert out["status"] == "待复核 2 条"
        assert out["count"] == "（2）"

    def test_mode_off_restores_full_list(self):
        out = _run(
            "addCard(1, 'confirmed'); addCard(2, 'pending');\n"
            "A.setMode(true); A.setMode(false);\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["hidden"] == [], "退出标注模式必须恢复完整清单"
        assert out["selected"] == [], "退出后不应保留选中高亮"
        assert out["status"] == ""

    def test_move_clamps_at_ends(self):
        out = _run(
            "addCard(1, 'pending'); addCard(2, 'rejected'); addCard(3, 'pending');\n"
            "A.setMode(true); const seen = [A.selectedId()];\n"
            "A.move(1); seen.push(A.selectedId());\n"
            "A.move(1); seen.push(A.selectedId());\n"
            "A.move(-1); seen.push(A.selectedId());\n"
            "A.move(-1); seen.push(A.selectedId());\n"
            "console.log(JSON.stringify(seen));"
        )
        assert out == [1, 3, 3, 1, 1], "选中位越界必须夹紧，不得回绕/丢选"

    def test_empty_page_reports_nothing_instead_of_all_done(self):
        """无卡片（空页/分析失败）不能报"已全部处理"——那是把失败页当合规页。"""
        out = _run(
            "A.setMode(true);\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["mode"] is True
        assert out["status"] == "", "空页不能报'已全部处理'（GMP 假阴性）"


class TestActions:
    def test_confirm_posts_and_advances_without_reload(self):
        out = _run(
            "addCard(1, 'pending'); addCard(2, 'pending');\n"
            "A.setMode(true);\n"
            "A.act('confirm');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["calls"], "确认操作未发出请求"
        assert out["calls"][0]["url"] == "/api/jobs/J1/findings/1"
        assert out["calls"][0]["body"] == "status=confirmed"
        assert out["reloads"] == 0, "标注模式下不得整页刷新（会打断连续标注）"
        assert "finding-1" in out["hidden"], "已裁决条目必须移出待办集合"
        assert out["selectedId"] == 2, "选中位应原地停住，自动前进到下一条"

    def test_last_item_advances_to_previous_pending(self):
        out = _run(
            "addCard(1, 'pending'); addCard(3, 'pending');\n"
            "A.setMode(true); A.move(1);\n"
            # T3-6：驳回必须先给理由（harness 默认 promptDialog 返回 null=取消）
            "window.PBC.promptDialog = async () => '模板占位日期，非实际缺陷';\n"
            "A.act('reject');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["calls"][0]["url"] == "/api/jobs/J1/findings/3"
        assert "reviewer_note=" in out["calls"][0]["body"], "驳回理由必须随请求发送"
        assert "finding-3" in out["hidden"]
        assert out["selectedId"] == 1, "末条裁决后应回到仍在待办的那条"

    def test_skip_moves_without_posting(self):
        out = _run(
            "addCard(1, 'pending'); addCard(2, 'pending');\n"
            "A.setMode(true);\n"
            "A.act('skip');\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["calls"] == [], "跳过不得产生裁决记录"
        assert out["selectedId"] == 2

    def test_actions_are_single_flight(self):
        """请求未落地前连按两次只能发一次（防重复审计记录）。"""
        out = _run(
            "addCard(1, 'pending'); addCard(2, 'pending');\n"
            "A.setMode(true);\n"
            "A.act('confirm'); A.act('confirm');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert len(out["calls"]) == 1, "连按重复提交：同一 finding 会写两条审计"


class TestKeyboardGuards:
    def test_no_op_when_mode_off(self):
        out = _run(
            "addCard(1, 'pending');\n"
            "const handled = A.handleKey({ key: 'r' });\n"
            "await settle();\n"
            "console.log(JSON.stringify({ handled, snap: snap() }));"
        )
        assert out["handled"] is False
        assert out["snap"]["calls"] == []

    def test_modifier_keys_are_never_hijacked(self):
        """Ctrl+R 是刷新、Ctrl+C 是复制 —— 被劫持会造成意外操作。"""
        out = _run(
            "addCard(1, 'pending');\n"
            "A.setMode(true);\n"
            "const rs = [\n"
            "  A.handleKey({ key: 'r', ctrlKey: true }),\n"
            "  A.handleKey({ key: 'c', metaKey: true }),\n"
            "  A.handleKey({ key: 's', altKey: true }),\n"
            "];\n"
            "await settle();\n"
            "console.log(JSON.stringify({ rs, snap: snap() }));"
        )
        assert out["rs"] == [False, False, False]
        assert out["snap"]["calls"] == []
        assert out["snap"]["selectedId"] == 1

    def test_typing_targets_are_ignored(self):
        out = _run(
            "addCard(1, 'pending');\n"
            "A.setMode(true);\n"
            "const rs = ['INPUT', 'TEXTAREA', 'SELECT'].map((tag) =>\n"
            "  A.handleKey({ key: 'r', target: { tagName: tag } }));\n"
            "const ce = A.handleKey({ key: 'r', target: { isContentEditable: true } });\n"
            "await settle();\n"
            "console.log(JSON.stringify({ rs, ce, snap: snap() }));"
        )
        assert out["rs"] == [False, False, False]
        assert out["ce"] is False
        assert out["snap"]["calls"] == []

    def test_enter_on_focused_button_or_link_defers_to_native_action(self):
        """焦点在按钮/链接上时 Enter 有原生语义，再处理一次 = 双触发。"""
        out = _run(
            "addCard(1, 'pending');\n"
            "A.setMode(true);\n"
            "const btn = A.handleKey({ key: 'Enter', target: { tagName: 'BUTTON' } });\n"
            "const link = A.handleKey({ key: 'Enter', target: { tagName: 'A' } });\n"
            "await settle();\n"
            "console.log(JSON.stringify({ btn, link, snap: snap() }));"
        )
        assert out["btn"] is False and out["link"] is False
        assert out["snap"]["calls"] == []

    def test_ime_composition_is_not_hijacked(self):
        """中文输入法组合中 R/Enter 可能是候选词确认，不能当成裁决快捷键。"""
        out = _run(
            "addCard(1, 'pending');\n"
            "A.setMode(true);\n"
            "const r = A.handleKey({ key: 'r', isComposing: true });\n"
            "const enter = A.handleKey({ key: 'Enter', isComposing: true });\n"
            "await settle();\n"
            "console.log(JSON.stringify({ r, enter, snap: snap() }));"
        )
        assert out["r"] is False and out["enter"] is False
        assert out["snap"]["calls"] == []

    def test_enter_confirms_and_escape_exits(self):
        out = _run(
            "addCard(1, 'pending'); addCard(2, 'pending');\n"
            "A.setMode(true);\n"
            "const enterHandled = A.handleKey({ key: 'Enter' });\n"
            "await settle();\n"
            "const escHandled = A.handleKey({ key: 'Escape' });\n"
            "console.log(JSON.stringify({ enterHandled, escHandled, snap: snap() }));"
        )
        assert out["enterHandled"] is True
        assert out["snap"]["calls"][0]["body"] == "status=confirmed"
        assert out["escHandled"] is True
        assert out["snap"]["mode"] is False, "Esc 必须退出标注模式"


class TestWiringContracts:
    """静态接线：拆分/改名后这些锚点失效不会抛错，只会静默失灵。"""

    def test_review_js_routes_keys_to_annotations(self):
        src = REVIEW_JS.read_text(encoding="utf-8")
        assert "R.findings.annotations.handleKey(e)" in src, (
            "review.js 的 keydown 未把按键交给标注模式 —— 快捷键全部失效"
        )
        assert "R.findings.annotations.init()" in src, (
            "review.js 未在 DOMContentLoaded 初始化标注模式开关"
        )

    def test_review_findings_exports_annotations(self):
        src = (REPO / "static" / "review-findings.js").read_text(encoding="utf-8")
        for name in ("init", "setMode", "handleKey", "selectedId"):
            assert f"{name}:" in src, f"annotations 导出缺 {name}"

    def test_template_has_toggle_hint_and_status_attribute(self):
        html = REVIEW_HTML.read_text(encoding="utf-8")
        assert 'id="annotation-toggle"' in html, "复核页缺少标注模式开关"
        assert 'id="annotation-hint"' in html, "复核页缺少键位提示容器"
        assert 'data-status="' in html, (
            "SSR 卡片缺 data-status —— 首屏开标注模式无法过滤"
        )

    def test_no_second_findings_array_source(self):
        """标注模式的可见集合只能来自 DOM —— 模块内不得再存一份 findings 数组。

        第二份数据源与 AJAX/SSE 重渲染必然漂移（首屏 SSR 卡片更不在其中），
        典型后果是"首屏开标注模式 → 清单被当成空 → 显示本页无问题"。
        """
        src = js_sources("review*.js")
        assert "let currentFindings" not in src and "var currentFindings" not in src, (
            "出现了第二份 findings 数组状态 —— 与 DOM（SSR/AJAX 渲染产物）漂移"
        )
