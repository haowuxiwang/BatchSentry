// 视觉互证 (VLM)：表单回填 + 分区独立保存。
// 依赖 settings-state.js 的 window.PbcSettings（defer 顺序保证先执行）。
(function () {
  "use strict";

  const S = window.PbcSettings;

  const { log, display, esc } = S;

  /**
   * 用 GET payload 的 vision 块回填表单（load() 每次调用）。
   * 假 DOM / 精简页面可能缺元素 —— 所有 getElementById 判空早退。
   */
  function syncVisionForm() {
    const v = (S.state.current && S.state.current.vision) || {};
    const providers = ((S.state.current && S.state.current.llm) || {}).providers || [];
    const providerEl = document.getElementById("vision_provider");
    const modelEl = document.getElementById("vision_model");
    const pagesEl = document.getElementById("vision_max_pages");
    const cellsEl = document.getElementById("vision_max_cells");
    const badgeEl = document.getElementById("vision-badge");
    if (providerEl) {
      // 选项复用 LLM 已注册提供商（同 renderProviders 的"未配置密钥"标注）
      let html = '<option value="">关闭 · 不启用互证</option>';
      for (const p of providers) {
        const suffix = p.configured ? "" : "（未配置密钥）";
        html += `<option value="${esc(p.name)}">${esc(display(p.name))}${suffix}</option>`;
      }
      providerEl.innerHTML = html;
      providerEl.value = v.provider || "";
    }
    if (modelEl) modelEl.value = v.model || "";
    if (pagesEl) pagesEl.value = String(v.max_pages != null ? v.max_pages : 3);
    if (cellsEl) cellsEl.value = String(v.max_cells != null ? v.max_cells : 8);
    if (badgeEl) {
      // enabled 以服务端门禁实际判定为准（provider 缺 Key 时填了也是 False）
      badgeEl.textContent = v.enabled ? "已启用" : "未启用";
      badgeEl.className = "badge " + (v.enabled ? "badge-success" : "badge-muted");
    }
  }

  /**
   * 分区独立保存（同飞书范式）：控件只用 id 不加 name，
   * 避免底部统一保存把空串跳过导致互证"关不掉"。
   */
  async function saveVision() {
    const btn = document.getElementById("vision-save-btn");
    const msg = document.getElementById("vision-msg");
    if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
    try {
      const providerEl = document.getElementById("vision_provider");
      const modelEl = document.getElementById("vision_model");
      const pagesEl = document.getElementById("vision_max_pages");
      const cellsEl = document.getElementById("vision_max_cells");
      const pages = parseInt(pagesEl ? pagesEl.value : "", 10);
      const cells = parseInt(cellsEl ? cellsEl.value : "", 10);
      const body = {
        // 同 saveFeishu：带上当前活跃 provider，避免后端按默认值热切
        llm_provider: S.state.activeProvider,
        vision_provider: providerEl ? providerEl.value : "",
        vision_model: modelEl ? modelEl.value.trim() : "",
        vision_max_pages: Number.isFinite(pages) && pages >= 1 ? pages : 3,
        vision_max_cells: Number.isFinite(cells) && cells >= 1 ? cells : 8,
      };
      const r = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await r.json();
      if (!r.ok) {
        const detail = data.detail;
        const errs = Array.isArray(detail?.errors) ? detail.errors.join("；")
          : (typeof detail === "string" ? detail : "") || data.message || "保存失败";
        if (msg) msg.textContent = "✗ " + errs;
        return;
      }
      if (msg) msg.textContent = `✓ 互证配置已保存（${data.updated} 项）`;
      await S.load();
    } catch (err) {
      if (msg) msg.textContent = "✗ " + err.message;
      log.err("vision save failed", err);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "保存互证配置"; }
    }
  }

  document.getElementById('vision-save-btn')?.addEventListener('click', saveVision);

  Object.assign(S, { syncVisionForm });
})();