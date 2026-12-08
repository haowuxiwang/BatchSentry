/* ============================================================
   Review 页 — findings 列表渲染与裁决操作（拆分自 review.js，R63 P1-A）

   中文映射（severity/source/type/finding-status）走共享件
   static/findings-map.js（R63 P2 收敛：此前内建在本渲染函数里，
   与 SSR 模板各持一份，新增枚举漏改一处即首屏/翻页文案不同源）。

   Security: escape all attacker-controlled text before injecting as
   HTML. f.type / f.description / f.ocr_text come from LLM or rule
   output and could contain <script> tags otherwise（esc 走共享件）。
   ============================================================ */
(function (global) {
  "use strict";

  const R = global.PbcReview;
  const log = R.log;
  const FM = global.PbcFindingsMap;

  // 三色复核分级（M6/T6.4）计数条刷新 —— 红/蓝为本页口径，与下方清单一致；
  // 绿色（系统校验通过）是全批次口径，由 SSR 渲染，翻页不重算。
  function updateTierCounts(findings) {
    const tally = { rule: 0, llm: 0 };
    for (const f of findings || []) {
      const t = f && f.tier === "llm" ? "llm" : "rule"; // 未知/缺省 → 规则（保守同后端）
      tally[t] += 1;
    }
    const rEl = document.getElementById("tier-count-rule");
    const lEl = document.getElementById("tier-count-llm");
    if (rEl) rEl.textContent = String(tally.rule);
    if (lEl) lEl.textContent = String(tally.llm);
  }

  // N2 三层保障计数（免复核/建议采纳/需复核）—— 与 SSR 首屏同一口径：
  // 只统计本次渲染的 findings（后端已附 assurance，读时推导）。
  function updateAssuranceCounts(findings) {
    const tally = { auto: 0, suggest: 0, manual: 0 };
    for (const f of findings || []) {
      const a = f && f.assurance;
      if (a && tally[a] !== undefined) tally[a] += 1;
    }
    const el = document.getElementById("assurance-counts");
    if (el) {
      el.textContent = `免复核 ${tally.auto} · 建议 ${tally.suggest} · 需复核 ${tally.manual}`;
    }
  }

  // ============================================================
  // 标注模式（人工标注提效）
  // ============================================================
  //
  // 动机：逐页复核时每条 finding 都要「点按钮 → 整页 reload → 重新找位置」，
  // 一页 20 条就是 20 次整页刷新，且列表里已裁决条目只是变淡、不会移出，
  // 复核员还要自己在一堆淡条目里找下一条待办。
  //
  // 做法：DOM 级过滤（只显示 `data-status="pending"` 的卡片）+ 键盘逐条裁决。
  // **不引入第二份 findings 数据源** —— SSR 首屏的卡片不经过
  // `renderFindings`，若把可见集合建立在模块内的 JS 数组上，首屏一开标注模式
  // 就会把服务端渲染的清单当成"空"、然后渲染成"本页无问题"（假阴性）。
  // 真值始终是 DOM 上的卡片（`data-status` 由模板与 renderFindings 同源写入）。
  //
  // 这些是**模块局部**变量，不进 `PbcReview.state`：页内其他模块不读它，
  // 而 `state` 键面被 tests/unit/test_review_state_js.py 快照锁定。
  let annotationMode = false;
  let selectedIndex = -1;
  // 单飞守卫：一次裁决请求未落地前不接受第二次（键盘长按/连点会重复提交，
  // 同一 finding 两次 PATCH 的审计记录会重复）。
  let actionInFlight = false;

  function findingsListEl() {
    return document.getElementById("findings-list");
  }

  function cardStatus(card) {
    // 缺 `data-status` 时按 pending 处理（与后端"未裁决"默认一致）
    return (card.dataset && card.dataset.status) || "pending";
  }

  function visibleCards() {
    const list = findingsListEl();
    if (!list) return [];
    return Array.from(list.querySelectorAll(".finding-card")).filter(
      (c) => !c.classList.contains("hidden"),
    );
  }

  function applyAnnotationSelection() {
    const list = findingsListEl();
    if (!list) return;
    const cards = Array.from(list.querySelectorAll(".finding-card"));
    cards.forEach((c) => c.classList.remove("is-selected"));
    if (!annotationMode) {
      selectedIndex = -1;
      return;
    }
    const visible = cards.filter((c) => !c.classList.contains("hidden"));
    if (!visible.length) {
      selectedIndex = -1;
      return;
    }
    if (selectedIndex < 0) selectedIndex = 0;
    if (selectedIndex > visible.length - 1) selectedIndex = visible.length - 1;
    const card = visible[selectedIndex];
    card.classList.add("is-selected");
    // 长列表里键盘移动必须让选中项可见（块级 nearest 不打断阅读位置）
    if (typeof card.scrollIntoView === "function") {
      card.scrollIntoView({ block: "nearest" });
    }
  }

  function applyAnnotationFilter() {
    const list = findingsListEl();
    if (!list) return;
    // B12-2：标注模式逐条走 DOM 卡片（含「需人工核对」折叠区）。折叠区
    // 默认收起，键盘选中到里面的卡片时用户看不到 —— 标注模式下一律展开。
    const manual = document.getElementById("manual-check-list");
    if (manual && annotationMode) manual.open = true;
    // F-9：完整性/可读性折叠区与其中的文档级汇总同理 —— 键盘选中项若在
    // 收起的 <details> 里，复核员看不到自己正在裁决哪一条。
    if (annotationMode) {
      const noise = list.querySelector("#noise-findings");
      if (noise) noise.open = true;
      const doc = list.querySelector("#doc-scope-findings");
      if (doc) doc.open = true;
    }
    // P0-2：同页同类型聚合组同理 —— 键盘选中项若在收起的 <details> 里，
    // 复核员看不到自己正在裁决哪一条。标注模式一律展开；退出标注不强制收起
    //（用户手动展开的状态要保留）。
    if (annotationMode) {
      list.querySelectorAll("details.finding-group").forEach((d) => {
        d.open = true;
      });
    }
    list.querySelectorAll(".finding-card").forEach((card) => {
      card.classList.toggle(
        "hidden",
        annotationMode && cardStatus(card) !== "pending",
      );
    });
    syncGroupSummaries();
    applyAnnotationSelection();
    syncAnnotationStatus();
  }

  /** 组 summary 的待办数随裁决就地更新（不刷新页面，不重排列表）。 */
  function syncGroupSummaries() {
    const list = findingsListEl();
    if (!list) return;
    list.querySelectorAll("details.finding-group").forEach((group) => {
      const pending = group.querySelectorAll(
        '.finding-card[data-status="pending"]',
      ).length;
      const el = group.querySelector(".finding-group-pending");
      if (el) el.textContent = pending ? `· ${pending} 条待复核` : "· 已全部处理";
      // 已无待办时收起批量按钮（留着也能点，但点了只会得到"没有待复核条目"）
      const actions = group.querySelector(".finding-group-actions");
      if (actions) actions.style.display = pending ? "" : "none";
    });
  }

  // ── F-9 完整性/可读性噪声折叠（纯呈现层）──────────────────────────────
  //
  // 复核页的 completeness 条目与聚合可读性提示（手写/勾选/置信度）数量大、
  // 单条信息量低，混在实质发现里把真正的偏差淹没。这里只做**呈现**收敛：
  //   · 判据是卡片上的结构化标记（data-type / data-readability，SSR 宏与
  //     mainCardHtml 同源写入）——不做描述关键词匹配；
  //   · 噪声卡片/全噪声组/全噪声文档级汇总移入底部默认收起的折叠区，
  //     实质发现保持原有顺序置顶；
  //   · **一条不删**：id / data-status / 裁决按钮 / 聚合明细全部保留，
  //     展开即可逐条裁决；标注模式一律展开（键盘选中项必须可见）。
  // 混合组（含实质条目）与混合文档级汇总不动 —— 宁可少折叠，不可把
  // 实质发现藏起来。
  function isNoiseCard(card) {
    const d = (card && card.dataset) || {};
    return d.type === "completeness" || d.readability === "1";
  }

  function collapseNoise() {
    const list = findingsListEl();
    if (!list) return;
    const moved = [];
    // 顶层单卡（未聚组的条目）
    Array.from(list.children).forEach((node) => {
      if (
        node.classList &&
        node.classList.contains("finding-card") &&
        isNoiseCard(node)
      ) {
        moved.push(node);
      }
    });
    // 全噪声聚合组：组内每一张卡都是噪声才整组移入
    list.querySelectorAll("details.finding-group").forEach((g) => {
      if (g.closest("#noise-findings")) return;
      const cards = g.querySelectorAll(".finding-card");
      if (cards.length && Array.from(cards).every(isNoiseCard)) moved.push(g);
    });
    // 文档级汇总（全份记录）：全部为噪声时整节移入并收起；
    // 含实质条目则原样保留（计数文案不随之失真）。
    const doc = list.querySelector("#doc-scope-findings");
    if (doc && !doc.closest("#noise-findings")) {
      const cards = doc.querySelectorAll(".finding-card");
      if (cards.length && Array.from(cards).every(isNoiseCard)) {
        doc.open = false;
        moved.push(doc);
      }
    }
    if (!moved.length) return;
    let wrap = list.querySelector("#noise-findings");
    if (!wrap) {
      wrap = document.createElement("details");
      wrap.id = "noise-findings";
      wrap.className = "border-b border-border py-2 px-1";
      const summary = document.createElement("summary");
      summary.className =
        "cursor-pointer select-none text-body font-medium text-muted-foreground hover:text-foreground";
      wrap.appendChild(summary);
      const note = document.createElement("p");
      note.className = "mt-1 text-meta text-muted-foreground leading-relaxed";
      note.textContent =
        "完整性与可读性类条目默认收起（含跨页汇总）。折叠不等于删除：展开可逐条核对与裁决。";
      wrap.appendChild(note);
      // 放在实质发现之后、"需人工核对"区之前
      const manual = list.querySelector("#manual-check-list");
      if (manual) list.insertBefore(wrap, manual);
      else list.appendChild(wrap);
    }
    moved.forEach((n) => {
      // 显式摘离原父节点再挂入（浏览器 appendChild 自带移动语义，这里
      // 显式写出来，行为等价且可在简化 DOM 桩里验证）。
      if (n.parentNode) n.parentNode.removeChild(n);
      wrap.appendChild(n);
    });
    const summary = wrap.querySelector("summary");
    if (summary) {
      const count = wrap.querySelectorAll(".finding-card").length;
      summary.textContent = `完整性 / 可读性提示（${count} 条 · 默认收起）`;
    }
  }

  // 头部计数与提示状态。计数**只报本页已渲染的卡片**（与清单同一口径，
  // 单页 >200 条的截断提示由 hasMore 文案承担）。
  function syncAnnotationStatus() {
    const list = findingsListEl();
    const cards = list ? Array.from(list.querySelectorAll(".finding-card")) : [];
    const pending = cards.filter((c) => cardStatus(c) === "pending").length;
    const countEl = document.getElementById("annotation-pending-count");
    const statusEl = document.getElementById("annotation-status");
    if (countEl) countEl.textContent = pending ? `（${pending}）` : "";
    if (statusEl) {
      // 页内一条卡片都没有（空页 / 分析失败）时留给 emptyFindingsNote 说明原因，
      // 这里不能报"已全部处理"——那是把失败页伪装成合规页（GMP 假阴性）。
      statusEl.textContent =
        !annotationMode || cards.length === 0
          ? ""
          : pending
            ? `待复核 ${pending} 条`
            : "本页待复核已全部处理，可翻页继续";
    }
  }

  function setAnnotationMode(on) {
    const next = !!on;
    // 与跨页总览互斥：总览会隐藏本页清单，两者并存时键盘语义会分裂
    if (next && overviewOpen) setOverviewOpen(false);
    annotationMode = next;
    selectedIndex = next ? 0 : -1;
    const toggle = document.getElementById("annotation-toggle");
    if (toggle) {
      toggle.setAttribute("aria-pressed", next ? "true" : "false");
      toggle.classList.toggle("is-on", next);
    }
    const hint = document.getElementById("annotation-hint");
    if (hint) hint.classList.toggle("hidden", !next);
    applyAnnotationFilter();
    return annotationMode;
  }

  function moveSelection(delta) {
    if (!annotationMode) return false;
    const cards = visibleCards();
    if (!cards.length) return false;
    if (selectedIndex < 0) selectedIndex = 0;
    else selectedIndex = Math.max(0, Math.min(cards.length - 1, selectedIndex + delta));
    applyAnnotationSelection();
    return true;
  }

  function selectedId() {
    const card = visibleCards()[selectedIndex];
    if (!card) return null;
    const m = String(card.id || "").match(/^finding-(\d+)$/);
    return m ? Number(m[1]) : null;
  }

  // 对选中项执行裁决。`skip` 只移动选中位（不产生裁决记录）。
  function act(action) {
    if (!annotationMode) return false;
    const cards = visibleCards();
    const card = cards[selectedIndex];
    if (!card) return false;
    const idMatch = String(card.id || "").match(/^finding-(\d+)$/);
    if (!idMatch) return false;
    const fid = Number(idMatch[1]);
    if (action === "confirm") { updateFinding(null, fid, "confirmed"); return true; }
    if (action === "reject") { updateFinding(null, fid, "rejected"); return true; }
    if (action === "correct") { correctFinding(null, fid); return true; }
    if (action === "skip") {
      if (cards.length < 2) return true;
      selectedIndex = (selectedIndex + 1) % cards.length;
      applyAnnotationSelection();
      return true;
    }
    return false;
  }

  /** 键盘映射 —— 返回 true 表示**已消费**该按键（调用方不得再落到翻页逻辑）。
   *
   * 守卫分四层（调用方 review.js 已做前两层，这里重做一遍是为了本函数可被
   * 单测；防御式双写比"依赖调用顺序"更可靠）：
   *   1. 输入框/文本域/下拉框/可编辑区不劫持（否则 R 键会打断输入）；
   *   2. Ctrl/⌘/Alt 组合键不劫持（`Ctrl+R` 是刷新，`Ctrl+C` 是复制）；
   *   3. 焦点在按钮/链接上时的 Enter 交给原生语义（否则一次回车会触发两次）；
   *   4. 输入法组合中不劫持（R/Enter 在中文输入法里可能是候选词确认）。
   */
  function handleKey(e) {
    if (!annotationMode || !e) return false;
    if (e.ctrlKey || e.metaKey || e.altKey) return false;
    // 输入法组合中不劫持（中文输入法里 R/Enter 可能是候选词确认）
    if (e.isComposing) return false;
    const tag = e.target && e.target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return false;
    if (e.target && e.target.isContentEditable) return false;
    const prevent = () => {
      if (typeof e.preventDefault === "function") e.preventDefault();
    };
    switch (e.key) {
      case "ArrowUp":
        moveSelection(-1); prevent(); return true;
      case "ArrowDown":
        moveSelection(1); prevent(); return true;
      case "Escape":
        setAnnotationMode(false); return true;
      case "Enter":
        // 焦点在可激活元素（按钮/链接）上时，Enter 有原生语义（点击/跳转），
        // 再处理一次就会"既跳转又裁决"
        if (tag === "BUTTON" || tag === "A") return false;
        act("confirm"); prevent(); return true;
      case "r": case "R":
        act("reject"); prevent(); return true;
      case "c": case "C":
        act("correct"); prevent(); return true;
      case "s": case "S":
        act("skip"); prevent(); return true;
      default:
        return false;
    }
  }

  function initAnnotations() {
    const toggle = document.getElementById("annotation-toggle");
    if (toggle) {
      toggle.addEventListener("click", () => setAnnotationMode(!annotationMode));
    }
    // 首屏卡片由 SSR 渲染：进来先把计数填上（清单本身不动）
    syncAnnotationStatus();
  }

  // 空 findings 的文案（#136）。**单一副本**：SSR 首屏（模板）与 AJAX 翻页
  // 走同一判据（分析失败 / 空页 / 确实无问题），否则两套标记必然漂移。
  // 依据的是**当前页**的结构化标记（`currentPageFlags`，由 updatePageLevelUI
  // 每次刷新时写入）—— 不能用 ctx（那是首屏注入的，翻页后已过期）。
  function emptyFindingsNote() {
    const flags = R.state.currentPageFlags || {};
    const base = "py-8 text-center text-body text-muted-foreground";
    if (flags.parseError) {
      return (
        `<div class="${base}" id="findings-empty-note">本页未能分析（LLM 解析失败），` +
        `<span class="text-foreground">问题清单为空不代表本页无问题</span>，` +
        `请以 PDF 原图人工核对</div>`
      );
    }
    if (flags.ocrEmpty) {
      return (
        `<div class="${base}" id="findings-empty-note">` +
        `本页无 OCR 内容（空白页或扫描质量过低），未执行分析</div>`
      );
    }
    return `<div class="${base}" id="findings-empty-note">本页无问题</div>`;
  }

  // B12-2「未识别到 ≠ 缺失」：证据不足条目的折叠区（与 SSR 模板同款）。
  // **不删除**（防假删）—— 独立计数、可裁决；判据来自后端 needs_manual_check，
  // 前端不做描述关键词匹配（同一句话改标点不该换通道）。
  function manualCheckHtml(manual) {
    const typeZh = FM.TYPE_ZH;
    const severityZh = FM.SEVERITY_ZH;
    const zhOrUnknown = FM.zhOrUnknown;
    const esc = FM.esc;
    const rows = manual
      .map((f) => {
        const fid = Number(f.id);
        const sevDot =
          f.severity === "critical"
            ? "bg-destructive"
            : f.severity === "warning"
              ? "bg-warning"
              : "bg-info";
        const opacity =
          f.status === "confirmed"
            ? "opacity-50"
            : f.status === "rejected"
              ? "opacity-40"
              : "";
        const actions =
          f.status === "pending"
            ? `<div class="action-btns mt-1.5 flex items-center gap-2">` +
              `<button onclick="updateFinding(event, ${fid}, 'confirmed')" class="btn-press text-meta font-medium text-foreground hover:text-muted-foreground">确认</button>` +
              `<span class="text-muted-foreground/30">·</span>` +
              `<button onclick="updateFinding(event, ${fid}, 'rejected')" class="btn-press text-meta font-medium text-muted-foreground hover:text-foreground">拒绝</button>` +
              `</div>`
            : "";
        // CR-23：证据行用「证据：」（非实现语"OCR："），且**不截断** ——
        // 规格与单位常落在原文后半段（全量可悬停查看）。
        const ocr = f.ocr_text
          ? `<p class="text-meta text-muted-foreground font-mono mt-1 truncate" title="${esc(f.ocr_text)}">证据：${esc(FM.humanizeEvidence(f.ocr_text))}</p>`
          : "";
        // W2：证据并排同样适用于"需人工核对"区 —— 恰恰是这些条目最需要
        // 原页裁剪与系统读数同屏，避免复核员在 PDF 里逐页找手写签名。
        const evidence =
          f.region_ref && Array.isArray(f.region_ref.page_bbox) && !f.aggregated
            ? `<div class="mt-1.5"><button onclick="openFindingEvidence(event, ${fid})" class="btn-press text-meta font-medium text-muted-foreground hover:text-foreground" title="打开证据并排：左侧原页裁剪，右侧系统读数与结构化值">证据并排</button></div>`
            : "";
        return (
          `<div id="finding-${fid}" class="finding-card tier-${f.tier === "llm" ? "llm" : "rule"} hover-lift border-b border-border last:border-b-0 ${opacity} py-2.5 px-1"` +
          ` data-tier="${f.tier === "llm" ? "llm" : "rule"}" data-status="${esc(f.status || "pending")}"` +
          ` data-ocr="${esc(f.ocr_text || "")}" data-manual-check="1">` +
          `<div class="flex items-start gap-2">` +
          `<span class="w-1.5 h-1.5 rounded-full ${sevDot} mt-[7px] shrink-0"></span>` +
          `<div class="flex-1 min-w-0">` +
          `<div class="flex items-center gap-2 mb-0.5">` +
          `<span class="text-body font-medium text-foreground">${esc(zhOrUnknown(typeZh, f.type))}</span>` +
          `<span class="text-meta px-1 py-0.5 rounded bg-warning/10 text-warning" title="证据不足：OCR 未能确认该栏的真实状态">待核对</span>` +
          `<span class="text-meta text-muted-foreground uppercase tracking-wider ml-auto">${esc(zhOrUnknown(severityZh, f.severity))}</span>` +
          `</div>` +
          `<p class="text-body text-muted-foreground leading-relaxed">${FM.renderBold(f.description)}</p>` +
          ocr +
          evidence +
          actions +
          `</div></div></div>`
        );
      })
      .join("");
    return (
      `<details id="manual-check-list" class="border-b border-border py-2 px-1">` +
      `<summary class="cursor-pointer select-none text-body font-medium text-muted-foreground hover:text-foreground">` +
      `需人工核对（${manual.length} 条，证据不足 / 未识别到）</summary>` +
      `<p class="mt-1 text-meta text-muted-foreground leading-relaxed">` +
      `以下条目系统<span class="text-foreground font-medium">未能确认</span>签名/勾选的真实状态（手写漏识别、手绘勾选无法判读等），` +
      `不代表记录存在缺陷。请对照 PDF 原页逐条核对后再判定。</p>` +
      rows +
      `</details>`
    );
  }

  // ── P0-2 同页同类型聚合（呈现层降噪）────────────────────────────────────
  //
  // 复核页的主要噪声不是"误报多"，而是**粒度碎 + 同页重复**：同一页的
  // completeness / param_out_of_spec 各报七八条，逐条肉眼扫视的边际信息趋近于零。
  // 聚合只改**呈现**：组内的 finding 一条不少（各自的 id / data-status / 审计
  // 记录都保留），summary 上给组级批量裁决 —— 节省的是"重复点击与重复阅读"，
  // 不是"把条目藏起来"。分组规则由后端 `core.finding_quality.group_findings`
  // 单一实现，AJAX 响应只回传骨架（page/type/severity/finding_ids），前端不
  // 另写一套分组键 —— 双端分组口径漂移会让 SSR 首屏与翻页后的清单结构不同。

  /** 单张主清单卡片（SSR `finding_card` 宏的 JS 同源实现）。 */
  function mainCardHtml(f, i) {
    // 映射走共享件（R63 P2）：severity/source/type/status 的中文与
    // SSR 模板由机检锁定逐值一致（tests/unit/test_findings_map_js.py）。
    const severityZh = FM.SEVERITY_ZH;
    const sourceZh = FM.SOURCE_ZH;
    const typeZh = FM.TYPE_ZH;
    const statusZh = FM.FINDING_STATUS_ZH;
    const zhOrUnknown = FM.zhOrUnknown;
    const esc = FM.esc;
        const sevDot =
          f.severity === "critical"
            ? "bg-destructive"
            : f.severity === "warning"
              ? "bg-warning"
              : "bg-info";
        const statusOpacity =
          f.status === "confirmed"
            ? "opacity-50"
            : f.status === "rejected"
              ? "opacity-40"
              : "";
        // 三色分级（M6/T6.4）：tier 由后端 core.finding_quality 单一来源计算，
        // 前端只读不做映射 —— 避免 SSR/AJAX 两套颜色漂移。
        const tier = f.tier === "llm" ? "llm" : "rule";
        const statusTag =
          f.status !== "pending"
            ? `<span class="text-meta text-muted-foreground">· ${esc(zhOrUnknown(statusZh, f.status))}</span>`
            : "";
        const sourceTag =
          f.source && f.source !== "rule"
            ? `<span class="text-meta text-muted-foreground">· ${esc(zhOrUnknown(sourceZh, f.source))}</span>`
            : "";
        // #8 字段级置信度：低置信条目显式标记（LLM 生成 + 所在页带
        // 完整性警告 → 评分下降），提示复核员优先对照原图
        const lowConfTag =
          typeof f.confidence === "number" && f.confidence < 0.6
            ? `<span class="text-meta px-1 py-0.5 rounded bg-warning/10 text-warning" title="置信度 ${Math.round(f.confidence * 100)}%（综合来源可靠性与页面完整性）">低置信</span>`
            : "";
        // CR-23（R100）：这条是**证据行**，复核员要拿它对照 PDF 原页。
        // 两个改动：① 标签从 "OCR：" 改为 "证据：" —— "OCR" 是实现语，
        // 复核员看的是"系统凭什么这么判"；② 不再 slice(0,100) 静默截断
        // （规格与单位常落在 90 字之后，截掉后恰好把判据本身丢了），
        // 改为视觉省略 + title 悬停给全量。数据本身不截断。
        // 聚合摘要的 ocr_text 是机器标记（"aggregated kind=… count=… pages=…"，
        // 后端 api/review.py 以 LIKE 'aggregated %' 识别历史行）—— 不是给复核员
        // 看的证据原文。计数/页码/逐条明细已在下方"聚合明细"折叠区给出，这里
        // 不再把调试串摆到正文。普通条目的证据行仍全量显示（CR-23）。
        const isAggregateMarker =
          typeof f.ocr_text === "string" && f.ocr_text.indexOf("aggregated ") === 0;
        const ocrSnippet = f.ocr_text && !isAggregateMarker
          ? `<p class="text-meta text-muted-foreground font-mono mt-1 truncate" title="${esc(f.ocr_text)}">证据：${esc(FM.humanizeEvidence(f.ocr_text))}</p>`
          : "";
        // W1：聚合摘要的可追溯明细（与 SSR 宏同款结构与文案）。
        // 页链接必须带当前 jobId（AJAX 渲染没有 Jinja 变量可用）。
        let aggregateInfo = "";
        if (f.aggregate_meta && Array.isArray(f.aggregate_meta.pages)) {
          const meta = f.aggregate_meta;
          const pages = meta.pages
            .map(
              (p) =>
                `<a href="/jobs/${encodeURIComponent(R.state.jobId)}/review?page=${Number(p)}" class="underline decoration-dotted underline-offset-2 hover:text-foreground">第${Number(p)}页</a>`,
            )
            .join(" · ");
          const members = (meta.members || [])
            .map(
              (m) =>
                `<p class="text-meta text-muted-foreground leading-relaxed">第${esc(m.page)}页 · ${FM.renderBold(m.description)}</p>`,
            )
            .join("");
          const truncated = meta.members_truncated
            ? `<p class="text-meta text-muted-foreground">… 条目超过 200 条，摘要仅保留前 200 条</p>`
            : "";
          aggregateInfo =
            `<details class="mt-1 group"><summary class="text-meta text-muted-foreground cursor-pointer select-none hover:text-foreground">` +
            `聚合明细（${esc(meta.count)} 处 / ${meta.pages.length} 页）</summary>` +
            `<div class="mt-1 space-y-1 border-l-2 border-border pl-1.5">` +
            `<p class="text-meta text-muted-foreground">涉及页：${pages}</p>` +
            `${members}${truncated}</div></details>`;
        }
        // GMP 依据引用（v7）：法规知识库映射（gmp_basis.py），复核员可
        // 直接引用到复核记录；无映射（ocr_noise/user_rule）不显示
        const basisInfo = f.gmp_basis
          ? `<p class="text-meta text-muted-foreground mt-1 border-l-2 border-border pl-1.5">依据：${esc(f.gmp_basis)}</p>`
          : "";
        // 知识库条文引用（v8）：kb_refs 为 JSON 字符串，坏数据安全退化
        let kbRefsInfo = "";
        if (f.kb_refs) {
          let refs = [];
          try {
            const parsed = JSON.parse(f.kb_refs);
            if (Array.isArray(parsed)) refs = parsed.filter((x) => x && x.label);
          } catch {
            /* ignore malformed */
          }
          if (refs.length) {
            const rowsHtml = refs
              .map(
                (r) =>
                  `<p class="text-meta text-muted-foreground leading-relaxed">` +
                  `<span class="font-medium text-foreground">${esc(r.label)}</span>：${esc(r.excerpt || "")}</p>`,
              )
              .join("");
            kbRefsInfo =
              `<details class="mt-1 group"><summary class="text-meta text-muted-foreground ` +
              `cursor-pointer select-none hover:text-foreground">依据条文（${refs.length}）</summary>` +
              `<div class="mt-1 space-y-1 border-l-2 border-border pl-1.5">${rowsHtml}</div></details>`;
          }
        }
        // UX P1-2: AJAX 渲染补齐人工复核信息 — SSR 模板有 corrected_text /
        // reviewer_note（review.html:359-364），JS 渲染此前缺失：用户修正
        // 或备注后详情从视图中消失，复核记录审计不可见。
        const correctedInfo =
          f.status === "corrected" && f.corrected_text
            ? `<p class="text-meta text-foreground mt-1">修正：${esc(f.corrected_text)}</p>`
            : "";
        const noteInfo = f.reviewer_note
          ? `<p class="text-meta text-muted-foreground mt-1">备注：${esc(f.reviewer_note)}</p>`
          : "";
        // CR-1 ④（R120）：**系统判定说明**。
        // `guard_reason` 是"为什么这条被降级/收权"的机器理由 —— R97 起它与用户
        // 文案**分离**（不再拼进 description，因为理由全是内部语），落库后
        // 只在审计里。可复核员看到的是一张 info 卡片，**看不到为什么是 info**
        // （GMP 要求结论变更可解释）。这里默认折叠：不折叠会把"L2 溯源失败"
        // 这类内部语摆到正文，正是 R97 要消掉的东西。
        const guardInfo = f.guard_reason
          ? `<details class="mt-1 group"><summary class="text-meta text-muted-foreground ` +
            `cursor-pointer select-none hover:text-foreground">系统判定说明</summary>` +
            `<p class="mt-1 text-meta text-muted-foreground leading-relaxed ` +
            `border-l-2 border-border pl-1.5">${esc(f.guard_reason)}</p></details>`
          : "";
        // f.id is INTEGER from DB; coerce to Number to prevent string injection
        const fid = Number(f.id);
        // P0-3：区域级证据锚（后端读时推导；锚不上则无此入口）。
        // 内联 onclick 传不了对象，先把锚存进 regionRefs 再按 id 取。
        // 画的是 page_bbox（后端已按服务端上报的 angle 做旋转逆映射的
        // **页面空间**坐标）；bbox 是 OCR 空间原始框，仅留痕不回显。
        if (f.region_ref && Array.isArray(f.region_ref.page_bbox)) {
          R.state.regionRefs[fid] = f.region_ref;
        } else {
          delete R.state.regionRefs[fid];
        }
        const locateBtn = f.region_ref && Array.isArray(f.region_ref.page_bbox)
          ? `<button onclick="locateRegion(event, ${fid})" class="btn-press text-meta font-medium text-muted-foreground hover:text-foreground" title="在左侧页面上高亮该问题所在的 OCR 版面区域（区域级定位，非单元格级）">定位原图</button>`
          : "";
        // W2：证据并排入口（原页裁剪 + 结构化值同屏）。聚合摘要无单一
        // 裁剪区域，不显示；其余条目与"定位原图"同一区域锚条件。
        const evidenceBtn =
          f.region_ref && Array.isArray(f.region_ref.page_bbox) && !f.aggregated
            ? `<span class="text-muted-foreground/30">·</span>` +
              `<button onclick="openFindingEvidence(event, ${fid})" class="btn-press text-meta font-medium text-muted-foreground hover:text-foreground" title="打开证据并排：左侧原页裁剪，右侧系统读数与结构化值">证据并排</button>`
            : "";
        const actionBtns =
          f.status === "pending"
            ? `
                <div class="action-btns mt-1.5 flex items-center gap-2">
                    <button onclick="updateFinding(event, ${fid}, 'confirmed')" class="btn-press text-meta font-medium text-foreground hover:text-muted-foreground">确认</button>
                    <span class="text-muted-foreground/30">·</span>
                    <button onclick="updateFinding(event, ${fid}, 'rejected')" class="btn-press text-meta font-medium text-muted-foreground hover:text-foreground">拒绝</button>
                    <span class="text-muted-foreground/30">·</span>
                    <button onclick="correctFinding(event, ${fid})" class="btn-press text-meta font-medium text-muted-foreground hover:text-foreground">修正</button>
                </div>`
            : "";
        return `
                <div id="finding-${fid}" class="finding-card tier-${tier} stagger-in hover-lift border-b border-border last:border-b-0 ${statusOpacity} py-2.5 px-1" data-tier="${tier}" data-status="${esc(f.status || "pending")}" data-type="${esc(f.type || "")}"${f.aggregate_meta && f.aggregate_meta.readability ? ' data-readability="1"' : ""} data-ocr="${esc(f.ocr_text || "")}" style="--i: ${i}">
                    <div class="flex items-start gap-2">
                        <span class="w-1.5 h-1.5 rounded-full ${sevDot} mt-[7px] shrink-0"></span>
                        <div class="flex-1 min-w-0">
                            <div class="flex items-center gap-2 mb-0.5">
                                <span class="text-body font-medium text-foreground">${esc(zhOrUnknown(typeZh, f.type))}</span>
                                ${f.aggregate_meta && f.aggregate_meta.readability
                                  ? `<span class="text-meta px-1 py-0.5 rounded bg-info/10 text-info" title="工具可读性提示：手写/勾选 OCR 未能识别，不计为记录缺陷">可读性提示</span>`
                                  : ""}
                                ${f.assurance === "auto"
                                  ? `<span class="text-meta px-1 py-0.5 rounded bg-muted text-success" title="${esc(f.assurance_reason || "")}">免复核</span>`
                                  : f.assurance === "manual"
                                  ? `<span class="text-meta px-1 py-0.5 rounded bg-warning/10 text-warning" title="${esc(f.assurance_reason || "")}">需复核</span>`
                                  : f.assurance === "suggest"
                                  ? `<span class="text-meta px-1 py-0.5 rounded bg-muted text-muted-foreground" title="${esc(f.assurance_reason || "")}">建议采纳</span>`
                                  : ""}
                                ${f.extraction_uncertain
                                  ? `<span class="text-meta px-1 py-0.5 rounded bg-warning/10 text-warning" title="本页 OCR 不完整，缺失值可能只是抽取失败，请对照 PDF 原文">抽取存疑</span>`
                                  : ""}
                                ${statusTag}
                                ${sourceTag}
                                ${lowConfTag}
                                <span class="text-meta text-muted-foreground uppercase tracking-wider ml-auto">${esc(zhOrUnknown(severityZh, f.severity))}</span>
                            </div>
                            <p class="text-body text-muted-foreground leading-relaxed">${FM.renderBold(f.description)}</p>
                            ${aggregateInfo}
                            ${ocrSnippet}
                            ${basisInfo}
                            ${kbRefsInfo}
                            ${correctedInfo}
                            ${noteInfo}
                            ${guardInfo}
                            ${locateBtn || evidenceBtn
                              ? `<div class="mt-1.5 flex items-center gap-2">${locateBtn}${evidenceBtn}</div>`
                              : ""}
                            ${actionBtns}
                        </div>
                    </div>
                </div>`;
  }

  /** 把后端分组骨架还原成组（骨架只带 finding_ids，避免载荷翻倍）。
   *
   * **绝不丢条目**：骨架未覆盖的条目各自成组 —— 正常情况必然全覆盖（骨架按
   * 后端返回的**最终切片**计算），这里是防御式兜底：一旦分页/排序口径变化，
   * 少渲染一张卡就是 GMP 漏检。
   */
  function groupMainCards(main, meta) {
    if (!Array.isArray(meta) || !meta.length) {
      return main.map((f) => ({ type: f && f.type, severity: f && f.severity, items: [f] }));
    }
    const byId = new Map();
    for (const f of main) {
      if (f && f.id !== undefined && f.id !== null) byId.set(Number(f.id), f);
    }
    const used = new Set();
    const out = [];
    for (const g of meta) {
      const ids = g && Array.isArray(g.finding_ids) ? g.finding_ids : [];
      const items = ids.map((id) => byId.get(Number(id))).filter(Boolean);
      if (!items.length) continue;
      items.forEach((f) => used.add(Number(f.id)));
      out.push({ type: g.type, severity: g.severity, items });
    }
    for (const f of main) {
      if (!f) continue;
      if (f.id !== undefined && used.has(Number(f.id))) continue;
      out.push({ type: f.type, severity: f.severity, items: [f] });
    }
    return out;
  }

  /** 聚合组标记：summary 报「类型 / 条数 / 严重度 / 待办数」+ 组级批量裁决。
   *
   * 严重度取后端给的组级最高值（critical 不会藏在 info 组的折叠区里）；
   * 批量按钮只在还有待复核条目时出现，且只响应点击（不绑快捷键，防误触）。
   */
  function groupHtml(g, startIndex, cardHtml) {
    const severityZh = FM.SEVERITY_ZH;
    const typeZh = FM.TYPE_ZH;
    const esc = FM.esc;
    const zhOrUnknown = FM.zhOrUnknown;
    const sev = g.severity || (g.items[0] && g.items[0].severity) || "info";
    const dot =
      sev === "critical" ? "bg-destructive" : sev === "warning" ? "bg-warning" : "bg-info";
    const pending = g.items.filter(
      (f) => ((f && f.status) || "pending") === "pending",
    ).length;
    const actions = pending
      ? `<span class="finding-group-actions ml-auto flex items-center gap-2" onclick="event.preventDefault(); event.stopPropagation()">` +
        `<button type="button" onclick="decideGroup(event, this, 'confirmed')" class="btn-press focus-ring text-meta font-medium text-foreground hover:text-muted-foreground">全部确认</button>` +
        `<span class="text-muted-foreground/30">·</span>` +
        `<button type="button" onclick="decideGroup(event, this, 'rejected')" class="btn-press focus-ring text-meta font-medium text-muted-foreground hover:text-foreground">全部驳回</button>` +
        `</span>`
      : "";
    return (
      `<details class="finding-group border-b border-border">` +
      `<summary class="flex items-center gap-2 py-2.5 px-1 cursor-pointer select-none text-body font-medium text-muted-foreground hover:text-foreground">` +
      `<span class="w-1.5 h-1.5 rounded-full ${dot} shrink-0"></span>` +
      `<span class="text-foreground">${esc(zhOrUnknown(typeZh, g.type))}</span>` +
      `<span class="tabular-nums">· ${g.items.length} 条</span>` +
      `<span class="text-meta uppercase tracking-wider">${esc(zhOrUnknown(severityZh, sev))}</span>` +
      `<span class="text-meta finding-group-pending tabular-nums">` +
      (pending ? `· ${pending} 条待复核` : `· 已全部处理`) +
      `</span>` +
      actions +
      `</summary>` +
      `<div class="pl-2">` +
      g.items.map((f, i) => cardHtml(f, startIndex + i)).join("") +
      `</div></details>`
    );
  }

  // 渲染 findings 列表
  // total：后端返回的**当前过滤集**总数（本页问题总数）。截断提示要报真实
  // 缺口就离不开它，故为可选第三参（旧调用点缺省时降级为不报数字）。
  // groups：后端同页同类型聚合骨架（P0-2）；缺省/为空时退回"一条一卡"。
  function renderFindings(findings, hasMore, total, groups) {
    const list = document.getElementById("findings-list");
    if (!list) return;
    // 文档级摘要（aggregate_meta.scope=document）跨页汇总，不属于本页 ——
    // 与"本页问题清单"分开置顶（SSR 同口径，判据来自后端 aggregate_meta）。
    // 历史行（W1 早期/自指摘要）没有 scope：按 `ocr_text` 的机器前缀判定，
    // 同页合并显式写着 scope=page，其余 `aggregated …` 摘要均为文档级。
    const isDocScope = (f) => {
      if (!f) return false;
      const meta = f.aggregate_meta;
      if (meta && meta.scope) return meta.scope === "document";
      const marker = String(f.ocr_text || "").trim();
      return marker.indexOf("aggregated ") === 0 && marker.indexOf("scope=page") < 0;
    };
    const docScope = findings.filter(isDocScope);
    const rest = findings.filter((f) => !isDocScope(f));
    // B12-2：主清单 / 需人工核对 两路（后端已打 needs_manual_check）
    const manual = rest.filter((f) => f && f.needs_manual_check);
    const main = rest.filter((f) => !(f && f.needs_manual_check));

    if (main.length === 0 && manual.length === 0 && docScope.length === 0) {
      // #136：空 findings 的**原因**必须区分，三种情况视觉上不能相同：
      //   - 分析失败（_parse_error）→ "未能分析，清单为空不代表无问题"
      //   - 空页（_ocr_empty）      → "无 OCR 内容，未执行分析"
      //   - 其余                     → "本页无问题"（确实检查过）
      // 只按 `findings.length === 0` 判断会把失败页伪装成合规页（GMP 假阴性）。
      list.innerHTML = emptyFindingsNote();
      updateTierCounts(findings);
      updateAssuranceCounts(findings);
      // 新页/空页也要把标注模式的计数与选中位收敛到当前 DOM
      applyAnnotationFilter();
      return;
    }

    let html = "";
    let cardIndex = 0;
    // 文档级摘要置顶：带"整份记录"说明，避免把跨页汇总读成本页缺陷。
    // 默认收起（与 SSR 同源，F-9 补充 2026-12-08）：混合汇总区不在
    // collapseNoise 整区折叠判据内，默认 open 会让同一面跨页汇总墙在每页
    // 置顶展开；含实质条目时 summary 明示条数，避免实质发现被静默藏掉
    // （标注模式自动展开）。实质判据与模板 doc_real_count 同源。
    if (docScope.length) {
      const docReal = docScope.filter(
        (f) =>
          f.type !== "completeness" &&
          !(f.aggregate_meta && f.aggregate_meta.readability),
      ).length;
      html +=
        `<details id="doc-scope-findings" class="border-b border-border py-2 px-1">` +
        `<summary class="cursor-pointer select-none text-body font-medium text-muted-foreground hover:text-foreground">` +
        `全份记录（${docScope.length} 条跨页汇总 · 不计入本页${docReal ? ` · 含 ${docReal} 条实质发现，展开核对` : ""}）</summary>` +
        `<p class="mt-1 text-meta text-muted-foreground leading-relaxed">` +
        `以下条目的范围是<span class="text-foreground font-medium">整份记录</span>` +
        `（同一事实在多个页面重复出现），不是当前页的独立问题；逐页明细见各条的「聚合明细」。</p>` +
        docScope.map((f, i) => mainCardHtml(f, i)).join("") +
        `</details>`;
      cardIndex += docScope.length;
    }
    for (const g of groupMainCards(main, groups)) {
      if (g.items.length === 1) {
        html += mainCardHtml(g.items[0], cardIndex);
        cardIndex += 1;
      } else {
        html += groupHtml(g, cardIndex, mainCardHtml);
        cardIndex += g.items.length;
      }
    }
    list.innerHTML = html
      // P2-3: has_more 时追加提示 — 后端 limit（复核页现固定传 200）之外
      // 的部分被截断；静默截断会让复核者误以为本页全部问题就是这些（GMP 漏检）。
      // 对抗审查：has_more 按当前过滤集（页/状态）统计，不再被全局总数误触发。
      //
      // ⚠️ 旧文案「请逐页翻页或处理后刷新」**两句都是无效指引**，已删除：
      //   · findings 是**页内**集合，翻页离开再回来仍是同一批前 N 条；
      //   · 已裁决的 finding 只在渲染时变淡（opacity-50），**不会移出列表**
      //     （见上方 statusOpacity），"处理后刷新"也换不出被截断的条目。
      // 真正含**全部** findings 的出口是报告导出（api/report.py 的查询无
      // LIMIT），故改指向它 —— 指路必须指向真能到的地方。
      .concat(
        hasMore
          ? (() => {
              const shown = main.length;
              const missing =
                typeof total === "number" && total > shown ? total - shown : null;
              const detail =
                missing === null
                  ? `本页已显示 ${shown} 条，仍有多条未显示`
                  : `本页共 ${total} 条问题，按置信度仅显示前 ${shown} 条，尚有 ${missing} 条未显示`;
              return (
                `<div class="py-2 px-1 text-meta text-muted-foreground text-center">` +
                `${detail}（超出单页显示上限；全部问题可在报告导出中查看）</div>`
              );
            })()
          : "",
      )
      // B12-2：证据不足条目折叠区（不删除；独立计数，可裁决）
      .concat(manual.length ? manualCheckHtml(manual) : "");
    // 三色计数条随本页清单同步（AJAX 翻页后红/蓝数字必须跟上）
    updateTierCounts(findings);
    // F-9：完整性/可读性噪声移入底部折叠区（纯呈现，一条不删）
    collapseNoise();
    // 标注模式下新渲染的卡片要立即套用过滤与选中态（翻页/SSE 刷新路径都会到这里）
    applyAnnotationFilter();
  }

  async function updateFinding(e, findingId, status) {
    log("updateFinding() called", { findingId, status });
    // T3-6：驳回必须带理由（后端 finding_verdicts 的 CHECK 硬要求，空理由
    // 会 400）。与 correctFinding 同款：先弹窗、关闭后才占单飞位 —— 弹窗
    // 期间由 isDialogOpen 守卫键盘，取消/空输入 ⇒ 不产生任何请求。
    let note = null;
    if (status === "rejected") {
      const input = await window.PBC.promptDialog({
        title: "输入驳回理由（必填）：",
        message: "理由将写入审计记录与裁决台账，用于规则校准回流。",
        placeholder: "例如：该日期为打印模板占位，非实际记录缺陷",
        confirmText: "确认驳回",
        cancelText: "取消",
      });
      if (!input || !input.trim()) {
        log("updateFinding — reject cancelled (empty reason)");
        return;
      }
      note = input.trim();
    }
    // P2 修复：单飞检查在理由弹窗**之后** —— 用户填完理由点确认时若已有
    // 动作在飞，旧实现静默 return：理由被丢弃、无请求、无提示，复核员会
    // 以为驳回已落库（审计链路静默断掉）。与批量路径对齐：明确 toast 告知。
    if (actionInFlight) {
      window.PBC.showToast("已有操作进行中，本次未提交，请稍后重试", "info");
      return;
    }
    actionInFlight = true;
    const btn = e && e.currentTarget ? e.currentTarget : null;
    R.setButtonLoading(btn, true);
    // 同时禁用同行其他操作按钮，防止交叉操作
    const row = document.getElementById("finding-" + findingId);
    if (row) {
      row
        .querySelectorAll(".action-btns button")
        .forEach((b) => (b.disabled = true));
    }
    postStatus(findingId, status, note)
      .then((data) => {
        log("updateFinding — success", data);
        const el = document.getElementById("finding-" + findingId);
        if (el) {
          el.classList.add(status);
          // data-status 是标注模式的唯一真值（列表过滤按它判定）
          el.dataset.status = status;
          log("updateFinding — class applied", {
            id: "finding-" + findingId,
            classAdded: status,
          });
        } else {
          log.warn("updateFinding — element not found", "finding-" + findingId);
        }
        // 标注模式：**不**整页刷新 —— 刷新会丢掉选中位、打断连续标注，
        // 而且用户刚看的 PDF/OCR 面板也会重载。就地把它移出待办集合，
        // 选中位原地停住即自动前进到下一条。
        if (annotationMode) {
          applyAnnotationFilter();
          return;
        }
        log("updateFinding — reloading page");
        location.reload();
      })
      .catch((err) => {
        log.err("updateFinding — fetch failed", err);
        // 恢复按钮
        if (row) {
          row
            .querySelectorAll(".action-btns button")
            .forEach((b) => (b.disabled = false));
        }
        R.setButtonLoading(btn, false, status === "confirmed" ? "确认" : "拒绝");
        window.PBC.showToast(
          "更新失败: " + err.message + "\n请刷新页面后重试",
          "err",
        );
      })
      .finally(() => {
        actionInFlight = false;
      });
  }

  /** 提交单条裁决（唯一写入口：单条裁决与组级批量都走它）。
   * `note` 仅驳回时有值（T3-6），随 reviewer_note 表单字段发送。 */
  function postStatus(findingId, status, note) {
    const url = "/api/jobs/" + R.state.jobId + "/findings/" + findingId;
    const body =
      "status=" + status +
      (note ? "&reviewer_note=" + encodeURIComponent(note) : "");
    log("postStatus — fetch", { url, method: "POST", body });
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: body,
    }).then((r) => {
      log("postStatus — response", { status: r.status, ok: r.ok });
      if (!r.ok) {
        return r.text().then((txt) => {
          log.err("postStatus — HTTP error body", txt);
          throw new Error("HTTP " + r.status);
        });
      }
      return r.json();
    });
  }

  /** 组级批量裁决：逐条 POST（每条各有审计记录），就地更新 DOM。
   *
   * 只处理 `data-status="pending"` 的卡片 —— 已裁决条目不再重复提交（否则
   * 审计里会出现重复的 finding_update 记录）。任一请求失败即中止：**已成功的
   * 保留、剩余不动**，并明确告知成功/剩余条数（静默"部分成功"会让复核员
   * 以为整组已处理）。
   */
  async function decideGroup(e, btn, status) {
    if (e) {
      e.preventDefault();
      e.stopPropagation();
    }
    if (actionInFlight) return;
    if (btn && btn.disabled) return;
    const group = btn && btn.closest ? btn.closest("details.finding-group") : null;
    if (!group) return;
    const cards = Array.from(
      group.querySelectorAll('.finding-card[data-status="pending"]'),
    );
    if (!cards.length) {
      window.PBC.showToast("本组已无待复核条目", "info");
      return;
    }
    // T3-6：批量驳回同样必须带理由 —— 收一次、应用于本组每条（每条各有
    // 审计与台账行）。取消/空输入 ⇒ 整组不动，不产生任何请求。
    let note = null;
    if (status === "rejected") {
      const input = await window.PBC.promptDialog({
        title: `输入批量驳回理由（必填，将应用于本组 ${cards.length} 条）：`,
        message: "理由将写入每条的审计记录与裁决台账。",
        placeholder: "例如：同页模板占位日期，非实际记录缺陷",
        confirmText: "确认批量驳回",
        cancelText: "取消",
      });
      if (!input || !input.trim()) {
        window.PBC.showToast("批量驳回已取消：必须填写理由", "info");
        return;
      }
      note = input.trim();
    }
    actionInFlight = true;
    const buttons = Array.from(
      group.querySelectorAll(".finding-group-actions button"),
    );
    buttons.forEach((b) => (b.disabled = true));
    let ok = 0;
    let failed = false;
    for (const card of cards) {
      const m = String(card.id || "").match(/^finding-(\d+)$/);
      if (!m) continue;
      try {
        await postStatus(Number(m[1]), status, note);
        card.dataset.status = status;
        card.classList.add(status);
        card
          .querySelectorAll(".action-btns button")
          .forEach((b) => (b.disabled = true));
        ok += 1;
      } catch (err) {
        log.err("decideGroup — failed", err);
        failed = true;
        break;
      }
    }
    actionInFlight = false;
    buttons.forEach((b) => (b.disabled = false));
    const label = status === "confirmed" ? "确认" : "驳回";
    if (failed) {
      window.PBC.showToast(
        `批量${label}中断：成功 ${ok} 条，剩余条目未处理`,
        "err",
      );
    } else {
      window.PBC.showToast(`已批量${label} ${ok} 条`, "info");
    }
    // 标注模式：就地重过滤（不刷新，选中位与阅读位置都保留）；
    // 普通模式：整页刷新一次取回权威计数（此前每条裁决刷新一次）。
    if (annotationMode) {
      applyAnnotationFilter();
      return;
    }
    syncGroupSummaries();
    if (typeof location !== "undefined" && location.reload) location.reload();
  }

  async function correctFinding(e, findingId) {
    log("correctFinding() called", { findingId });
    const text = await window.PBC.promptDialog({
      title: "输入修正后的文本：",
      confirmText: "确认修正",
      cancelText: "取消",
    });
    log("correctFinding — prompt result", {
      text: text ? text.slice(0, 80) + (text.length > 80 ? "…" : "") : null,
    });
    if (!text) {
      log("correctFinding — user cancelled (empty input)");
      return;
    }
    // 弹窗关闭后才占单飞位：弹窗期间由 isDialogOpen 守卫键盘，无需这里拦
    if (actionInFlight) return;
    actionInFlight = true;
    const jobId = R.state.jobId;
    const btn = e && e.currentTarget ? e.currentTarget : null;
    R.setButtonLoading(btn, true);
    const row = document.getElementById("finding-" + findingId);
    if (row) {
      row
        .querySelectorAll(".action-btns button")
        .forEach((b) => (b.disabled = true));
    }
    const url = "/api/jobs/" + jobId + "/findings/" + findingId;
    const body = "status=corrected&corrected_text=" + encodeURIComponent(text);
    log("correctFinding — fetch", {
      url,
      method: "POST",
      bodyLength: body.length,
    });
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: body,
    })
      .then((r) => {
        log("correctFinding — response", { status: r.status, ok: r.ok });
        if (!r.ok) {
          return r.text().then((txt) => {
            log.err("correctFinding — HTTP error body", txt);
            throw new Error("HTTP " + r.status);
          });
        }
        return r.json();
      })
      .then((data) => {
        log("correctFinding — success", data);
        const el = document.getElementById("finding-" + findingId);
        if (el) {
          el.dataset.status = "corrected";
        }
        // 同 updateFinding：标注模式不整页刷新，就地前进
        if (annotationMode) {
          applyAnnotationFilter();
          return;
        }
        log("correctFinding — reloading page");
        location.reload();
      })
      .catch((err) => {
        log.err("correctFinding — fetch failed", err);
        if (row) {
          row
            .querySelectorAll(".action-btns button")
            .forEach((b) => (b.disabled = false));
        }
        R.setButtonLoading(btn, false, "修正");
        window.PBC.showToast(
          "修正失败: " + err.message + "\n请刷新页面后重试",
          "err",
        );
      })
      .finally(() => {
        actionInFlight = false;
      });
  }

  // ============================================================
  // 跨页问题总览（对抗审查 P1）
  // ============================================================
  //
  // 为什么是**独立视图**而不是给 `#findings-list` 加"全部"模式：
  //   · `#findings-list` 是**页内**语义的宿主 —— `loadPageData` 与
  //     `refreshCurrentPageFindings`（SSE 每次进度帧）都会重渲染它；给它加模式
  //     就要在每个刷新点插分支，漏一个就会"翻页把总览冲掉"。
  //   · `#tier-bar` 的图例文案明确写着"本页"（`title` 属性亦然）。总览若复用
  //     它，就会出现"图例标着本页、数字却是全批"的误导。
  //   · 独立容器是**纯增量**：翻页与 SSE 照旧刷新页内清单，两者互不干扰。
  //
  // 为什么必须用 offset 分页、而不是"把 limit 提到 200"：
  //   后端 `order=confidence` 分支先取回（≤2000 行）再 `[offset:offset+limit]`
  //   切片，**前端此前从不传 offset** ⇒ limit 就是硬天花板。只抬高 limit 只是
  //   把天花板从 50 挪到 200；`offset` 续读才是**彻底**解法（排序键
  //   `(confidence, id)` 确定，故续读安全）。
  //
  // 作用域标记是**模块局部**变量，不进 `PbcReview.state`：它没有任何跨模块读取方
  // （页内渲染路径不需要知道总览是否展开），而 `state` 的键面由
  // `tests/unit/test_review_state_js.py` 快照锁定 —— 为纯呈现状态去动那份契约不划算。
  const OVERVIEW_LIMIT = 200;
  let overviewOpen = false;
  let overviewOffset = 0;
  let overviewTotal = 0;
  let overviewBusy = false;

  /** 共享映射别名包。**调用期**解析（不是模块加载期）：
   *
   * `findings-map.js` 若缺席，`renderFindings` / `overviewRow` 会在**函数内**抛错，
   * 被各自的调用方兜住（页内渲染由 review.js 的 try/catch，总览由 loadOverviewPage
   * 的 try/catch ⇒ 界面上报"加载失败"）。
   *
   * ⚠️ 绝不能"FM 缺席时降级成不转义"—— 那会把 LLM/规则产出当 HTML 注入（XSS）。
   * 失败必须**可见**，不能静默放行。
   */
  function fm() {
    return {
      esc: FM.esc,
      zhOrUnknown: FM.zhOrUnknown,
      severityZh: FM.SEVERITY_ZH,
      sourceZh: FM.SOURCE_ZH,
      typeZh: FM.TYPE_ZH,
      statusZh: FM.FINDING_STATUS_ZH,
    };
  }

  function overviewEl(id) {
    return document.getElementById(id);
  }

  /** 总览行 —— **只读**视图，故意比页内行简单。
   *
   * 页内行带裁决/修正/定位按钮，那是**权威操作面**；总览的作用是"看见 + 跳过去"，
   * 若在这里复制一套操作按钮，就会多出一个必须与页内保持同步的操作面（漂移源）。
   * 中文映射仍走共享件 `findings-map.js`（与页内同源），不自带映射表。
   */
  function overviewRow(f) {
    const { esc, zhOrUnknown, severityZh, sourceZh, typeZh, statusZh } = fm();
    const sevDot =
      f.severity === "critical"
        ? "bg-destructive"
        : f.severity === "warning"
          ? "bg-warning"
          : "bg-info";
    const tierZh = f.tier === "llm" ? "LLM 辅助" : "规则命中";
    // B12-2：总览是全量清单（含证据不足条目），逐行标出"待核对"，
    // 避免读者把它当主清单里的确定性结论。
    const manualTag = f.needs_manual_check
      ? `<span class="text-meta px-1 py-0.5 rounded bg-warning/10 text-warning">待核对</span>`
      : "";
    const statusTag =
      f.status && f.status !== "pending"
        ? ` · ${esc(zhOrUnknown(statusZh, f.status))}`
        : "";
    // 页码必须归一成整数后再插进 onclick 属性 —— 属性里绝不放未净化的值。
    const page = Number(f.page) || 0;
    return (
      `<div class="border-b border-border last:border-b-0 py-2 px-1 flex items-start gap-2">` +
      `<span class="mt-1.5 w-1.5 h-1.5 rounded-full ${sevDot} shrink-0"></span>` +
      `<div class="min-w-0 flex-1">` +
      `<div class="flex items-center gap-2 flex-wrap">` +
      `<span class="text-meta font-medium text-foreground">${esc(zhOrUnknown(typeZh, f.type))}</span>` +
      `<span class="text-meta text-muted-foreground">${esc(zhOrUnknown(severityZh, f.severity))}</span>` +
      manualTag +
      `<span class="text-meta text-muted-foreground">${tierZh}</span>` +
      `<span class="text-meta text-muted-foreground">${esc(zhOrUnknown(sourceZh, f.source))}${statusTag}</span>` +
      `</div>` +
      `<div class="text-body text-foreground leading-relaxed mt-0.5"` +
      // R120：总览是**导航列表**，塞一个可展开块会把行高撑乱 ⇒ 这里只挂 title
      // 提示（悬停可见）；完整说明在页内卡片（`renderFindings`）里。
      (f.guard_reason ? ` title="${esc(f.guard_reason)}"` : "") +
      `>${FM.renderBold(f.description || "")}</div>` +
      `</div>` +
      (page > 0
        ? `<button type="button" class="shrink-0 text-meta text-muted-foreground hover:text-foreground underline decoration-dotted underline-offset-2" onclick="goPage(${page})">第 ${page} 页</button>`
        : "") +
      `</div>`
    );
  }

  function overviewSummaryText() {
    const shown = overviewOffset;
    if (overviewTotal > shown) {
      return `已显示 ${shown} / 共 ${overviewTotal} 条 · 按风险优先（来源优先级，非概率）`;
    }
    return `共 ${shown} 条 · 按风险优先（来源优先级，非概率）`;
  }

  function syncOverviewChrome() {
    const list = overviewEl("all-findings-list");
    const summary = overviewEl("all-findings-summary");
    const more = overviewEl("all-findings-more");
    if (summary) summary.textContent = overviewSummaryText();
    if (more) {
      // has_more 才显示"加载更多"；否则按钮会点了没反应（假承诺）
      more.classList.toggle("hidden", !(overviewTotal > overviewOffset));
    }
    return list;
  }

  /** 拉一页总览并**追加**渲染（append，不是 replace）。 */
  async function loadOverviewPage() {
    const state = R.state;
    const jobId = state.jobId;
    if (overviewBusy) return;
    overviewBusy = true;
    // 映射在 try **内**解析：FM 缺席时抛出并被 catch 兜住（显性报错）。
    // ⚠️ 不要在 catch 里直接调 `fm().esc` —— 那会让"错误处理"本身抛错，
    // 失败随之**完全静默**（本文件首版即踩此坑，被
    // `test_failure_is_visible_never_silent` 抓住）。
    let esc = null;
    try {
      esc = fm().esc;
      const url =
        `/api/jobs/${jobId}/findings?order=confidence` +
        `&limit=${OVERVIEW_LIMIT}&offset=${overviewOffset}`;
      const r = await fetch(url);
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      const rows = data.findings || [];
      const list = overviewEl("all-findings-list");
      if (list) {
        const html = rows.map(overviewRow).join("");
        // 首页 replace、续读 append —— 否则"加载更多"会把已读的冲掉
        if (overviewOffset === 0) list.innerHTML = html;
        else list.innerHTML = list.innerHTML + html;
      }
      overviewOffset += rows.length;
      // total 由后端给（当前过滤集总数）；缺失时退回"已读条数"避免报假数字
      overviewTotal =
        typeof data.total === "number" ? data.total : overviewOffset;
      if (rows.length === 0 && overviewOffset === 0) {
        if (list) {
          list.innerHTML =
            `<div class="py-8 text-center text-body text-muted-foreground">本任务没有问题记录</div>`;
        }
      }
      syncOverviewChrome();
      log("loadOverviewPage — loaded", {
        got: rows.length,
        offset: overviewOffset,
        total: overviewTotal,
      });
    } catch (err) {
      log.err("loadOverviewPage failed", err);
      const list = overviewEl("all-findings-list");
      // 失败必须**可见**：静默失败会让复核者以为"全批就这些问题"（GMP 假阴性）。
      // esc 可能因 FM 缺席而拿不到 —— 那时**不渲染**动态文本（fail-closed），
      // 绝不为了显示一句错误而注入未转义内容。
      if (list && overviewOffset === 0) {
        const detail = esc
          ? esc(String(err && err.message ? err.message : err))
          : "";
        list.innerHTML = detail
          ? `<div class="py-8 text-center text-body text-destructive">` +
            `跨页总览加载失败（${detail}），请重试或改用逐页复核</div>`
          : `<div class="py-8 text-center text-body text-destructive">` +
            `跨页总览加载失败，请重试或改用逐页复核</div>`;
      }
      if (window.PBC && window.PBC.showToast) {
        window.PBC.showToast("跨页总览加载失败，请重试", "err");
      }
    } finally {
      overviewBusy = false;
    }
  }

  /** 展开/收起总览。展开时**隐藏**页内清单与 tier 图例 —— 图例文案是"本页"口径，
   *  与总览并排显示会自相矛盾。收起时原样恢复（不重算页内清单）。 */
  function setOverviewOpen(open) {
    // 与标注模式互斥：总览隐藏本页清单，而标注键盘语义只对页内清单成立
    if (open && annotationMode) setAnnotationMode(false);
    overviewOpen = !!open;
    const panel = overviewEl("all-findings-panel");
    const toggle = overviewEl("all-findings-toggle");
    const pageList = overviewEl("findings-list");
    const tierBar = overviewEl("tier-bar");
    if (panel) panel.classList.toggle("hidden", !overviewOpen);
    if (pageList) pageList.classList.toggle("hidden", overviewOpen);
    if (tierBar) tierBar.classList.toggle("hidden", overviewOpen);
    if (toggle) {
      toggle.setAttribute("aria-expanded", overviewOpen ? "true" : "false");
      toggle.textContent = overviewOpen ? "返回本页" : "全部页";
    }
    if (overviewOpen && overviewOffset === 0) {
      loadOverviewPage();
    }
  }

  function initOverview() {
    const toggle = overviewEl("all-findings-toggle");
    if (toggle) {
      toggle.addEventListener("click", () => setOverviewOpen(!overviewOpen));
    }
    const more = overviewEl("all-findings-more");
    if (more) {
      more.addEventListener("click", () => loadOverviewPage());
    }
  }

  const findings = (global.PbcReview = global.PbcReview || {});
  findings.findings = {
    renderFindings: renderFindings,
    collapseNoise: collapseNoise,
    updateTierCounts: updateTierCounts,
    emptyFindingsNote: emptyFindingsNote,
    updateFinding: updateFinding,
    correctFinding: correctFinding,
    // P0-2：组级批量裁决（逐条落库；单飞守卫与单条裁决共用）
    decideGroup: decideGroup,
    // 标注模式（人工标注提效）：开关、选中位、键盘映射
    annotations: {
      init: initAnnotations,
      setMode: setAnnotationMode,
      isOn: () => annotationMode,
      move: moveSelection,
      act: act,
      handleKey: handleKey,
      selectedId: selectedId,
      refresh: applyAnnotationFilter,
    },
    // 跨页总览（P1）
    overviewRow: overviewRow,
    overviewSummaryText: overviewSummaryText,
    setOverviewOpen: setOverviewOpen,
    loadOverviewPage: loadOverviewPage,
    initOverview: initOverview,
  };

  // 暴露到全局（onclick 处理器需要）
  global.updateFinding = updateFinding;
  global.correctFinding = correctFinding;
  global.decideGroup = decideGroup;
})(typeof window !== "undefined" ? window : globalThis);
