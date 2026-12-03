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