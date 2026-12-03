/* ============================================================
   复核页 — 证据并排抽屉（W2）

   目的：复核员判断一条 finding 时，不必再翻 PDF 找那一行。
   左：原页高 DPI 区域裁剪（区域级，非单元格级）；
   右：系统读数 / 结构化值 / 双读复读 / 聚合明细 / 原文证据。

   边界：
   - 只读展示，不自动判定；复读结果为空时如实写"暂无复读"。
   - 所有动态文本走 escapeHtml()；裁剪 URL 只接受同源 /api/ 前缀。
   - 不引入框架/构建步骤，与 review-*.js 模块保持一致。
   ============================================================ */
(function (global) {
  "use strict";

  const R = (global.PbcReview = global.PbcReview || {});
  const log = R.log || function () {};

  let current = null; // { findingId, payload }
  let lastFocused = null;
  let cropZoom = 100;

  // 复用 review 页唯一的 esc 真值（findings-map.js 导出）；不新增第 4 份
  // 副本 —— test_esc_single_source 会拦，且多副本必然漂移。
  // 兜底仅在 findings-map.js 未加载时使用（正常脚本顺序不会走到）。
  const escapeHtml =
    (global.PbcFindingsMap && global.PbcFindingsMap.esc) ||
    function (value) {
      return String(value == null ? "" : value);
    };

  function row(label, value) {
    if (value == null || value === "") return "";
    return (
      `<div class="flex items-start gap-2 text-body">` +
      `<span class="w-20 shrink-0 text-muted-foreground">${escapeHtml(label)}</span>` +
      `<span class="min-w-0 break-words text-foreground">${escapeHtml(value)}</span>` +
      `</div>`
    );
  }

  function card(title, body) {
    if (!body) return "";
    return (
      `<section class="border border-border rounded-sm p-3 space-y-1.5">` +
      `<h3 class="text-meta font-medium uppercase tracking-wider text-muted-foreground">${escapeHtml(title)}</h3>` +
      `${body}</section>`
    );
  }

  function drawerEl() {
    return document.getElementById("evidence-drawer");
  }

  function setFooter(finding) {
    const footer = document.getElementById("evidence-actions");
    if (!footer) return;
    const pending = (finding.status || "pending") === "pending";
    const FM = global.PbcFindingsMap;
    const statusLabel =
      FM && FM.findingStatusZh ? FM.findingStatusZh(finding.status) : finding.status;
    footer.innerHTML =
      `<span class="text-meta text-muted-foreground">← / → 切换 · Enter 确认</span>` +
      (pending
        ? `<span class="ml-auto flex items-center gap-2">` +
          `<button type="button" data-evidence-action="confirmed" class="btn-press focus-ring text-meta font-medium text-foreground hover:text-muted-foreground">确认</button>` +
          `<span class="text-muted-foreground/30">·</span>` +
          `<button type="button" data-evidence-action="rejected" class="btn-press focus-ring text-meta font-medium text-muted-foreground hover:text-foreground">拒绝</button>` +
          `<span class="text-muted-foreground/30">·</span>` +
          `<button type="button" data-evidence-action="corrected" class="btn-press focus-ring text-meta font-medium text-muted-foreground hover:text-foreground">修正</button>` +
          `</span>`
        : `<span class="ml-auto text-meta text-muted-foreground">该条已处理（${escapeHtml(statusLabel)}）</span>`);
    footer.querySelectorAll("[data-evidence-action]").forEach((btn) => {
      btn.addEventListener("click", () => decide(btn.dataset.evidenceAction, btn));
    });
  }

  function renderCrop(payload) {
    const pane = document.getElementById("evidence-crop-pane");
    if (!pane) return;
    const crop = payload.crop;
    if (!crop || !crop.url || !crop.url.startsWith("/api/")) {
      pane.innerHTML =
        `<p class="text-meta text-muted-foreground leading-relaxed">` +
        `该条无法定位到具体版面区域（缺少版面定位信息）。请用"定位原图"查看整页，或直接对照 PDF 原页核对。` +
        `</p>`;
      return;
    }
    cropZoom = 100;
    pane.innerHTML =
      `<div class="flex items-center gap-2 mb-2">` +
      `<span class="text-meta text-muted-foreground">${escapeHtml(crop.label || "区域级裁剪")}</span>` +
      `<span class="ml-auto flex items-center gap-1">` +
      `<button type="button" data-crop-zoom="-50" class="btn-press focus-ring text-meta text-muted-foreground hover:text-foreground" title="缩小">−</button>` +
      `<span data-crop-zoom-label class="text-meta tabular-nums text-muted-foreground w-10 text-center">100%</span>` +
      `<button type="button" data-crop-zoom="50" class="btn-press focus-ring text-meta text-muted-foreground hover:text-foreground" title="放大">＋</button>` +
      `</span></div>` +
      `<div class="overflow-auto border border-border rounded-sm bg-muted/20">` +
      `<img data-crop-img src="${escapeHtml(crop.url)}" alt="原页区域裁剪" class="block max-w-none" style="width:100%">` +
      `</div>`;
    const img = pane.querySelector("[data-crop-img]");
    const label = pane.querySelector("[data-crop-zoom-label]");
    const applyZoom = () => {
      if (img) img.style.width = cropZoom + "%";
      if (label) label.textContent = cropZoom + "%";
    };
    pane.querySelectorAll("[data-crop-zoom]").forEach((btn) => {
      btn.addEventListener("click", () => {
        cropZoom = Math.min(400, Math.max(100, cropZoom + Number(btn.dataset.cropZoom)));
        applyZoom();
      });
    });
    if (img) {
      img.addEventListener("error", () => {
        pane.innerHTML =
          `<p class="text-meta text-warning leading-relaxed">` +
          `裁剪图加载失败（PDF 可能已删除或该页无法渲染）。请用"定位原图"查看整页。</p>`;
      });
    }
  }

  function renderMeta(payload) {
    const pane = document.getElementById("evidence-meta-pane");
    if (!pane) return;
    const f = payload.finding || {};
    const values = payload.values || {};
    const structured = payload.structured;
    const aggregate = payload.aggregate;

    const FM = global.PbcFindingsMap;
    const typeLabel = FM && FM.typeZh ? FM.typeZh(f.type) : f.type || "";
    const badges =
      `<div class="flex items-center gap-2 flex-wrap">` +
      `<span class="text-body font-medium text-foreground">${escapeHtml(typeLabel)}</span>` +
      `<span class="text-meta px-1 py-0.5 rounded bg-muted text-muted-foreground">${escapeHtml(FM && FM.severityZh ? FM.severityZh(f.severity) : (f.severity || ""))}</span>` +
      (f.evidence_strength === "unreadable"
        ? `<span class="text-meta px-1 py-0.5 rounded bg-warning/10 text-warning">证据不足</span>`
        : "") +
      `</div>`;

    const valueBody =
      row("目标", values.target || values.raw) +
      row("时间/位置", values.where) +
      row("规格", values.spec) +
      row("系统读数", values.value);

    let structuredBody = "";
    if (structured) {
      structuredBody =
        row("参数名", structured.name) +
        row("规格", structured.spec) +
        row("系统记录值", structured.value) +
        row("单位", structured.unit) +
        row("来源", structured.value_source) +
        row("是否在规格内", structured.in_spec) +
        row("关键参数", structured.key_param);
      // 只提示差异，不替代人判断：值不同不等于系统结论错误，可能是同页
      // 多条记录或结构化字段抓到了相邻单元格。
      const a = String(values.value == null ? "" : values.value).replace(/\s/g, "");
      const b = String(structured.value == null ? "" : structured.value).replace(/\s/g, "");
      if (a && b && a !== b) {
        structuredBody +=
          `<p class="text-meta text-warning leading-relaxed pt-1">` +
          `系统读数与系统记录值不同（${escapeHtml(a)} ≠ ${escapeHtml(b)}），请以原页裁剪为准核对。</p>`;
      }
    } else {
      structuredBody =
        `<p class="text-meta text-muted-foreground leading-relaxed">未在系统记录中匹配到同名字段。</p>`;
    }

    const reread = Array.isArray(payload.reread) ? payload.reread : [];
    let rereadBody = "";
    if (reread.length === 0) {
      rereadBody =
        `<p class="text-meta text-muted-foreground leading-relaxed">暂无复读结果。当前请以原页裁剪为准。</p>`;
    } else {
      rereadBody = reread
        .map(
          (r) =>
            `<div class="flex items-start gap-2 text-body">` +
            `<span class="w-20 shrink-0 text-muted-foreground">${escapeHtml(r.engine || "复读")}</span>` +
            `<span class="min-w-0 break-words text-foreground">${escapeHtml(r.value)}` +
            (r.agreement ? ` <span class="text-meta text-muted-foreground">(${escapeHtml(r.agreement)})</span>` : "") +
            `</span></div>`,
        )
        .join("");
    }

    let aggregateBody = "";
    if (aggregate && Array.isArray(aggregate.pages)) {
      aggregateBody =
        row("同类缺口", `${aggregate.count} 处`) +
        row("涉及页", aggregate.pages.map((p) => `第${p}页`).join("、"));
    }

    pane.innerHTML =
      badges +
      `<p class="text-body text-muted-foreground leading-relaxed">${escapeHtml(f.description || "")}</p>` +
      card("系统读数", valueBody) +
      card("结构化值", structuredBody) +
      card("双读复读", rereadBody) +
      (aggregateBody ? card("聚合摘要", aggregateBody) : "") +
      (f.guard_reason ? card("系统判定说明", `<p class="text-meta text-muted-foreground leading-relaxed">${escapeHtml(f.guard_reason)}</p>`) : "") +
      (values.raw
        ? card(
            "原文证据",
            `<pre class="text-meta text-muted-foreground whitespace-pre-wrap break-words font-mono leading-relaxed">${escapeHtml(values.raw)}</pre>`,
          )
        : "");
  }

  function render(payload) {
    current = { findingId: payload.finding && payload.finding.id, payload };
    const subtitle = document.getElementById("evidence-subtitle");
    if (subtitle) {
      const page = payload.page || {};
      subtitle.textContent =
        page.n != null
          ? `第 ${page.n}${page.total ? " / " + page.total : ""} 页`
          : "";
    }
    renderCrop(payload);
    renderMeta(payload);
    setFooter(payload.finding || {});
    log("evidence:render", { findingId: current.findingId });
  }

  function showLoading() {
    const cropPane = document.getElementById("evidence-crop-pane");
    const metaPane = document.getElementById("evidence-meta-pane");
    const subtitle = document.getElementById("evidence-subtitle");
    if (cropPane) {
      cropPane.innerHTML =
        `<p class="text-meta text-muted-foreground">正在加载原页裁剪 …</p>`;
    }
    if (metaPane) {
      metaPane.innerHTML =
        `<p class="text-meta text-muted-foreground">正在加载系统读数 …</p>`;
    }
    if (subtitle) subtitle.textContent = "";
  }

  function logEvidenceOpen(findingId) {
    const jobId = R.state && R.state.jobId;
    if (!jobId) return;
    // 判断速度度量：只记录"打开过证据"，不参与判定。失败静默。
    fetch(`/api/jobs/${encodeURIComponent(jobId)}/review-events`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "evidence_open", finding_id: findingId }),
      keepalive: true,
    }).catch(() => {});
  }

  async function openFindingEvidence(event, findingId) {
    if (event && event.stopPropagation) event.stopPropagation();
    const jobId = R.state && R.state.jobId;
    if (!jobId) return;
    lastFocused = document.activeElement;
    const drawer = drawerEl();
    if (!drawer) return;
    drawer.classList.remove("hidden");
    document.body.style.overflow = "hidden";
    showLoading();
    try {
      const resp = await fetch(
        `/api/jobs/${encodeURIComponent(jobId)}/findings/${Number(findingId)}/evidence`,
      );
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const payload = await resp.json();
      render(payload);
      logEvidenceOpen(Number(findingId));
      const closeBtn = drawer.querySelector("button[title^='关闭']");
      if (closeBtn) closeBtn.focus();
    } catch (err) {
      const metaPane = document.getElementById("evidence-meta-pane");
      if (metaPane) {
        metaPane.innerHTML =
          `<p class="text-body text-warning leading-relaxed">证据加载失败（${escapeHtml(err.message)}）。请稍后重试，或直接对照 PDF 原页核对。</p>`;
      }
      log("evidence:error", { findingId, error: String(err) });
    }
  }

  function closeFindingEvidence() {
    const drawer = drawerEl();
    if (drawer) drawer.classList.add("hidden");
    document.body.style.overflow = "";
    current = null;
    if (lastFocused && lastFocused.focus) lastFocused.focus();
  }

  function visibleCards() {
    return Array.from(document.querySelectorAll(".finding-card[id^='finding-']"));
  }

  function navFinding(delta) {
    if (!current) return;
    const cards = visibleCards();
    const idx = cards.findIndex(
      (c) => c.id === `finding-${current.findingId}`,
    );
    const next = cards[idx + delta];
    if (!next) return;
    const fid = next.id.replace("finding-", "");
    openFindingEvidence(null, Number(fid));
  }

  async function decide(status, btn) {
    if (!current) return;
    const fid = current.findingId;
    if (btn) btn.disabled = true;
    const fakeEvent = {
      currentTarget: btn,
      stopPropagation: function () {},
      preventDefault: function () {},
    };
    try {
      if (status === "corrected" && typeof global.correctFinding === "function") {
        await global.correctFinding(fakeEvent, fid);
      } else if (typeof global.updateFinding === "function") {
        await global.updateFinding(fakeEvent, fid, status);
      }
      closeFindingEvidence();
    } catch (err) {
      if (btn) btn.disabled = false;
      log("evidence:decide-error", { findingId: fid, status, error: String(err) });
    }
  }

  document.addEventListener("keydown", (ev) => {
    const drawer = drawerEl();
    if (!drawer || drawer.classList.contains("hidden")) return;
    const tag = (ev.target && ev.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA") return;
    if (ev.key === "Escape") {
      ev.preventDefault();
      closeFindingEvidence();
    } else if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      navFinding(-1);
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      navFinding(1);
    } else if (ev.key === "Enter") {
      const btn = drawer.querySelector("[data-evidence-action='confirmed']");
      if (btn) {
        ev.preventDefault();
        decide("confirmed", btn);
      }
    }
  });

  R.openFindingEvidence = openFindingEvidence;
  R.closeFindingEvidence = closeFindingEvidence;
  global.openFindingEvidence = openFindingEvidence;
  global.closeFindingEvidence = closeFindingEvidence;
})(window);
