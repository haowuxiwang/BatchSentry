/* 模板规格库确认页 —— 模板列表 + 规格表格 + 逐条确认/停用。
 * 证据原文（evidence）逐字展示供人工核对；全部文本经 textContent 写入防注入。 */
(function () {
    "use strict";

    const state = { templateId: null, status: "" };

    async function fetchJSON(url, opts) {
        const resp = await fetch(url, opts);
        if (!resp.ok) {
            let detail = resp.statusText;
            try { detail = (await resp.json()).detail || detail; } catch (e) { /* ignore */ }
            throw new Error(detail);
        }
        return resp.json();
    }

    function el(tag, text, cls) {
        const node = document.createElement(tag);
        if (text !== undefined && text !== null) node.textContent = String(text);
        if (cls) node.className = cls;
        return node;
    }

    function badge(status) {
        return el("span", status, "tkb-badge " + status);
    }

    async function loadTemplates() {
        const tbody = document.querySelector("#tkb-templates tbody");
        tbody.textContent = "";
        let data;
        try {
            data = await fetchJSON("/api/templates");
        } catch (e) {
            alert("加载模板失败: " + e.message);
            return;
        }
        const templates = data.templates || [];
        document.getElementById("tkb-templates-empty").hidden = templates.length > 0;
        for (const t of templates) {
            const tr = document.createElement("tr");
            if (state.templateId === t.id) tr.classList.add("tkb-selected");
            tr.appendChild(el("td", t.title || t.filename || "(无标题)"));
            tr.appendChild(el("td", (t.file_code || "—") + " / " + (t.version || "—")));
            const c = t.spec_counts || {};
            tr.appendChild(el("td",
                `${c.total || 0}（待${c.pending || 0} 存疑${c.needs_review || 0} 确${c.confirmed || 0}）`));
            tr.style.cursor = "pointer";
            tr.addEventListener("click", () => {
                state.templateId = (state.templateId === t.id) ? null : t.id;
                loadTemplates();
                loadSpecs();
            });
            tbody.appendChild(tr);
        }
    }

    async function act(specId, status) {
        const note = window.prompt(
            (status === "confirmed" ? "确认" : status === "disabled" ? "停用" : "退回待定")
            + "该规格，备注（可空）：", "");
        if (note === null) return;
        try {
            await fetchJSON(`/api/templates/specs/${specId}/status`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ status: status, reviewer_note: note }),
            });
        } catch (e) {
            alert("操作失败: " + e.message);
            return;
        }
        loadTemplates();
        loadSpecs();
    }

    async function loadSpecs() {
        const tbody = document.querySelector("#tkb-specs tbody");
        tbody.textContent = "";
        const params = new URLSearchParams();
        if (state.status) params.set("status", state.status);
        if (state.templateId !== null) params.set("template_id", state.templateId);
        let data;
        try {
            data = await fetchJSON("/api/templates/specs?" + params.toString());
        } catch (e) {
            alert("加载规格失败: " + e.message);
            return;
        }
        const specs = data.specs || [];
        document.getElementById("tkb-specs-empty").hidden = specs.length > 0;
        document.getElementById("tkb-spec-count").textContent = `共 ${specs.length} 条`;
        for (const s of specs) {
            const tr = document.createElement("tr");
            tr.appendChild(el("td", s.page));
            const nameTd = el("td", s.param_name);
            if (s.critical) {
                nameTd.appendChild(el("span", " ★", "tkb-muted"));
            }
            tr.appendChild(nameTd);
            tr.appendChild(el("td", s.spec_raw));
            tr.appendChild(el("td", s.unit || ""));
            tr.appendChild(el("td", s.evidence || "", "tkb-evidence"));
            const statusTd = el("td");
            statusTd.appendChild(badge(s.status));
            tr.appendChild(statusTd);
            tr.appendChild(el("td", s.review_reason || s.reviewer_note || ""));
            const opTd = el("td");
            if (s.status !== "confirmed") {
                const b = el("button", "确认", "tkb-btn confirm");
                b.addEventListener("click", () => act(s.id, "confirmed"));
                opTd.appendChild(b);
            }
            if (s.status !== "disabled") {
                const b = el("button", "停用", "tkb-btn disable");
                b.style.marginLeft = "4px";
                b.addEventListener("click", () => act(s.id, "disabled"));
                opTd.appendChild(b);
            }
            tr.appendChild(opTd);
            tbody.appendChild(tr);
        }
    }

    document.getElementById("tkb-status-filter").addEventListener("change", (ev) => {
        state.status = ev.target.value;
        loadSpecs();
    });
    document.getElementById("tkb-clear-template").addEventListener("click", () => {
        state.templateId = null;
        loadTemplates();
        loadSpecs();
    });

    loadTemplates();
    loadSpecs();
})();