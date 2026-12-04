"""阶段③ T3-6：驳回必须带理由（前端行为护栏）。

后端 finding_verdicts 对 rejected 硬要求非空理由（CHECK + API 400）。
前端若仍发裸 `status=rejected`，复核员只会看到报错、裁决落不了库 ——
回流链路静默断掉。本文件钉住：

1. 单条驳回：先弹理由框，理由随 reviewer_note 发送；取消/空输入 ⇒ 零请求；
2. 批量驳回：只收一次理由、应用于本组每条；取消 ⇒ 整组零请求；
3. 确认路径不受影响（不弹框、body 不变）。

运行：pytest tests/unit/test_reject_reason_js.py -q
"""
from __future__ import annotations

from tests.js_harness import run_js_async

FILES = ["findings-map.js", "review-state.js", "review-findings.js"]

_STUB = r"""
globalThis.__PBC__ = { job_id: "J1", page: 1, total_pages: 3 };
globalThis.__calls = [];
globalThis.__reloads = 0;
globalThis.__prompts = 0;
globalThis.location = { reload: () => { __reloads += 1; } };
globalThis.fetch = async (url, opts) => {
  __calls.push({ url: String(url), body: opts && opts.body });
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
"""

_PRE = r"""
const F = window.PbcReview.findings;
globalThis.__eps = () => new Promise((r) => setImmediate(r));
async function settle(n) { for (let i = 0; i < (n || 8); i++) await __eps(); }
const list = __el("findings-list", "div");
function addCard(id, status) {
  const c = __el("finding-" + id, "div");
  c.className = "finding-card";
  c.dataset.status = status;
  list.appendChild(c);
  return c;
}
function setReason(text) {
  window.PBC.promptDialog = async () => { __prompts += 1; return text; };
}
function snap() {
  return { calls: __calls.slice(), prompts: __prompts,
           c1: __el("finding-1").dataset.status };
}
"""


def _run(body: str):
    return run_js_async(FILES, _PRE + "\n" + body, stub=_STUB)


class TestSingleReject:
    def test_reject_sends_reason(self):
        out = _run(
            "addCard(1, 'pending'); setReason('模板占位日期');\n"
            "await F.updateFinding(null, 1, 'rejected');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["prompts"] == 1, "驳回必须先收理由"
        assert len(out["calls"]) == 1
        body = out["calls"][0]["body"]
        assert "status=rejected" in body
        assert "reviewer_note=%E6%A8%A1%E6%9D%BF%E5%8D%A0%E4%BD%8D%E6%97%A5%E6%9C%9F" in body, (
            "理由必须 URL 编码后随 reviewer_note 发送"
        )
        assert out["c1"] == "rejected"

    def test_cancel_makes_no_request(self):
        out = _run(
            "addCard(1, 'pending'); setReason(null);\n"
            "await F.updateFinding(null, 1, 'rejected');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["calls"] == [], "取消理由框不得产生裁决请求"
        assert out["c1"] == "pending"

    def test_whitespace_reason_makes_no_request(self):
        out = _run(
            "addCard(1, 'pending'); setReason('   ');\n"
            "await F.updateFinding(null, 1, 'rejected');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["calls"] == [] and out["c1"] == "pending"

    def test_confirm_does_not_prompt(self):
        out = _run(
            "addCard(1, 'pending'); setReason('不该被用到');\n"
            "await F.updateFinding(null, 1, 'confirmed');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["prompts"] == 0, "确认路径不得弹理由框"
        assert out["calls"][0]["body"] == "status=confirmed"


class TestBatchReject:
    def _group(self, statuses):
        lines = [
            'const d = __el("grp", "details"); d.className = "finding-group"; list.appendChild(d);',
            'const btn = __el("batch-btn", "button"); d.appendChild(btn);',
        ]
        for i, st in enumerate(statuses, start=1):
            lines.append(
                f'const c{i} = __el("finding-{i}", "div"); c{i}.className = "finding-card"; '
                f'c{i}.dataset.status = "{st}"; d.appendChild(c{i});'
            )
        return "\n".join(lines)

    def test_batch_reject_prompts_once_and_sends_note_to_each(self):
        out = _run(
            self._group(["pending", "pending", "confirmed"])
            + "\nsetReason('同页模板占位');\n"
            "await F.decideGroup(null, btn, 'rejected');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["prompts"] == 1, "批量驳回只收一次理由"
        assert len(out["calls"]) == 2, "只提交 pending 两条"
        for c in out["calls"]:
            assert "status=rejected" in c["body"]
            assert "reviewer_note=" in c["body"], "每条都必须带理由"

    def test_batch_reject_cancel_makes_no_request(self):
        out = _run(
            self._group(["pending", "pending"])
            + "\nsetReason(null);\n"
            "await F.decideGroup(null, btn, 'rejected');\n"
            "await settle();\n"
            "console.log(JSON.stringify(snap()));"
        )
        assert out["calls"] == [], "取消 ⇒ 整组不动"
        assert out["c1"] == "pending"


class TestFetchFailureRollback:
    """R141 盲区补强：旧 stub 的 fetch 恒 ok ⇒ 删掉 .catch 里的失败回滚不红。

    钉住：请求失败（网络 reject / HTTP 非 ok）⇒ 卡片 data-status 与 class
    均未写、行内按钮恢复可用、出 err toast、不整页刷新。
    """

    _CARD = (
        "const c = addCard(1, 'pending');\n"
        "const bar = __makeEl('div'); bar.className = 'action-btns'; c.appendChild(bar);\n"
        "const b = __makeEl('button'); bar.appendChild(b);\n"
    )
    _SNAP = (
        "console.log(JSON.stringify({calls: __calls.length, reloads: __reloads,\n"
        "  status: c.dataset.status, rejectedClass: c.classList.contains('rejected'),\n"
        "  btnDisabled: b.disabled, toasts: __toasts}));"
    )

    def test_network_reject_rolls_back(self):
        out = _run(
            "globalThis.fetch = async (url, opts) => {\n"
            "  __calls.push({url: String(url), body: opts && opts.body});\n"
            "  throw new Error('synthetic network error');\n"
            "};\n"
            + self._CARD
            + "setReason('合成驳回理由');\n"
            "await F.updateFinding(null, 1, 'rejected');\n"
            "await settle();\n"
            + self._SNAP
        )
        assert out["calls"] == 1
        assert out["status"] == "pending", "失败不得写 data-status"
        assert out["rejectedClass"] is False, "失败不得加裁决 class"
        assert out["btnDisabled"] is False, "失败必须恢复行内按钮（删回滚 ⇒ 此断言红）"
        assert out["reloads"] == 0
        assert any(t["type"] == "err" for t in out["toasts"]), "失败必须出 err toast"

    def test_http_error_rolls_back(self):
        out = _run(
            "globalThis.fetch = async (url, opts) => {\n"
            "  __calls.push({url: String(url), body: opts && opts.body});\n"
            "  return {ok: false, status: 500, text: async () => 'synthetic error body'};\n"
            "};\n"
            + self._CARD
            + "setReason('合成驳回理由');\n"
            "await F.updateFinding(null, 1, 'rejected');\n"
            "await settle();\n"
            + self._SNAP
        )
        assert out["calls"] == 1
        assert out["status"] == "pending" and out["rejectedClass"] is False
        assert out["btnDisabled"] is False, "HTTP 失败同样必须恢复行内按钮"
        assert any(
            t["type"] == "err" and "HTTP 500" in t["msg"] for t in out["toasts"]
        ), "err toast 必须带上 HTTP 状态码"


class TestSingleFlightDiscardToast:
    """R141：单条路径的单飞检查在理由弹窗**之后** —— 用户填完理由点确认时
    若已有动作在飞，旧实现静默丢弃（理由白填、无请求、无提示）。
    钉住：丢弃分支必须出 toast 说明「未提交」，且零请求、零状态写入。
    """

    def test_discarded_reject_shows_toast(self):
        out = _run(
            "globalThis.fetch = (url, opts) => {\n"
            "  __calls.push({url: String(url), body: opts && opts.body});\n"
            "  return new Promise(() => {});\n"  # 首个请求永不结算 ⇒ 一直占单飞位
            "};\n"
            "addCard(1, 'pending'); addCard(2, 'pending');\n"
            "F.updateFinding(null, 1, 'confirmed');\n"
            "await settle();\n"
            "setReason('合成驳回理由');\n"
            "await F.updateFinding(null, 2, 'rejected');\n"
            "await settle();\n"
            "console.log(JSON.stringify({calls: __calls.length, prompts: __prompts,\n"
            "  c2: __el('finding-2').dataset.status,\n"
            "  rejectedClass: __el('finding-2').classList.contains('rejected'),\n"
            "  toasts: __toasts}));"
        )
        assert out["calls"] == 1, "被丢弃的驳回不得产生第二个请求"
        assert out["prompts"] == 1, "理由框确实弹过（丢弃发生在弹窗之后）"
        assert out["c2"] == "pending" and out["rejectedClass"] is False
        assert any("未提交" in t["msg"] for t in out["toasts"]), (
            "单飞丢弃必须 toast 告知本次未提交（删提示分支 ⇒ 此断言红）"
        )