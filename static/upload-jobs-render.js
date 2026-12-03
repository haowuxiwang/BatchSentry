/* ============================================================
   Upload 页 — Job 行渲染层（TODO 0-86 拆分自 upload-jobs.js）

   职责边界：**纯渲染** —— 把 job 数据 / SSE 快照渲染成 DOM 节点，不持有
   任何可变状态、不发请求、不订阅 SSE。状态编排（历史加载 / 实时订阅 /
   降级轮询 / 归档删除 / 分页 / 额度登记）仍在 upload-jobs.js。

   为什么单独成文件：这里的每一处改动只影响"数据 → 文案 / 节点"，与运行时
   状态机互不牵连；`buildMetaLine` 被**静态渲染**与**实时刷新**两条路径共用
   （#134），放在同一文件里可一眼看出它们没有分叉。

   对外契约：window.PbcJobRows（见文件尾导出）。
   依赖（upload.html 按序加载）：status.js → 本文件 → upload-jobs.js。
   仅读 window.PbcStatus（缺失时降级为不显色，而非整页报错）。
   ============================================================ */
(function () {
  "use strict";

  const warn = (...args) =>
    console.warn("%c[PBC]", "color:#f59e0b;font-weight:bold", ...args);

  // 状态 → 中文 / 状态点颜色：**单一真值在 static/status.js**（缺陷 #133/#139）。
  // 保留 PbcStatus 缺失时的兜底，是为了"共享件没加载"时不至于整页崩掉
  // （降级为不显色，而非报错）。
  const PbcStatus = window.PbcStatus || null;
  if (!PbcStatus) {
    warn("PbcStatus 未加载 — 状态徽章将退化为兜底显示（检查 status.js 是否引入）");
  }

  function statusZh(st) {
    return PbcStatus
      ? PbcStatus.statusZh(st)
      : (st || "");
  }

  function statusDotClass(st) {
    return PbcStatus ? PbcStatus.statusDotClass(st) : "bg-muted-foreground/40";
  }

  // 状态点的**完整** class（含 `.status-dot` 定位标记）。
  //
  // 这个标记是 renderJobRow（产出方）与 updateJobRowLive（消费方）之间的**契约**：
  // 实时更新靠 `li.querySelector(".status-dot")` 找回圆点。此前两处各自拼 class，
  // 实时那处**漏掉了标记** ⇒ 第一帧之后圆点就再也找不到，颜色从此冻结在首帧状态
  // （而 `.status-text` 仍在正常变化 ⇒ 文案与颜色互相矛盾，对复核者是主动误导：
  // 例如红点旁边写着"可复核"）。收敛为单一函数后，标记不可能再被漏掉 ——
  // 与 buildMetaLine 收敛"静态/实时两条路径"是同一个理由。
  function statusDotClassName(st) {
    return `w-1.5 h-1.5 rounded-full ${statusDotClass(st)} status-dot`;
  }

  // 从行上取回 created_at：SSE 快照**不带**该字段，只能从既有行继承。
  //
  // R114：改为读 `data-created-at`。此前是**从可见文案里反解**
  // （`textContent.split("· ")[1]`）—— 那等于让"渲染格式"和"数据读取"耦合：
  // 摘要行一旦改版（R114 就把任务号从首段移走了），parts[1] 就从 created_at
  // 变成"失败页 …"，实时帧重建时时间会**静默变成失败页文案**。
  // 现在原始值挂在 dataset 上，格式化怎么改都不会影响读取。
  //
  // 兜底分支留给"不是本模块渲染出来的行"（例如别处克隆的节点）：按新格式
  // created_at 在**首段**。
  function createdAtFromMeta(li) {
    if (li && li.dataset && li.dataset.createdAt) return li.dataset.createdAt;
    const meta = li && li.querySelector(".job-meta");
    const parts = ((meta && meta.textContent) || "").split(" · ");
    return (parts[0] || "").trim();
  }

  // 与后端 _ACTIVE_STATUSES 对齐：运行中状态禁用删除（防孤儿 pipeline task）。
  // 真值源 static/status.js（PbcStatus.ACTIVE_STATUSES），同样避免多份副本漂移。
  const ACTIVE_STATUSES = (PbcStatus && PbcStatus.ACTIVE_STATUSES) || [
    "pending",
    "ocr_running",
    "ocr_done",
    "analyzing",
    "cancelling",
  ];

  /* R114：把 `created_at` 渲染成"人能读的时间"。
   *
   * 原来摘要行直接拼 `${job.id} · ${job.created_at}` —— 用户看到的是
   * `4cffb358-3b3 · 2026-10-26 10:47:12`：一串数字+英文（UUID）占了摘要行
   * 最显眼的位置，却对用户没有任何意义。
   *
   * ⚠️ **不用 `new Date(raw)`**：`"2026-10-26 10:47:12"` 不是 ISO 8601，
   * 各引擎对它是否本地时间、是否合法并不一致（会得到 Invalid Date ⇒ 界面
   * 出现 "NaN月NaN日"）。这里手工按正则拆，是**纯函数**。
   *
   * 为什么**总是**带年份、不做"今天/昨天"：相对时间要读时钟，一旦读时钟，
   * 界面文案就随运行时刻变化 —— 测试要么跟着变成"今天跑绿、跨年跑红"，
   * 要么得把 Date 全局打桩（会连带影响定时器）。GMP 场景里明确日期本来
   * 也比"昨天"有用。纯函数换确定性，这个交易划算。
   */
  function fmtWhen(raw) {
    const s = String(raw == null ? "" : raw);
    const m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/.exec(s);
    if (!m) return s; // 认不出来就原样显示 —— 宁可难看，也别把时间吞掉
    const [, y, mo, d, hh, mi] = m;
    return `${y}年${Number(mo)}月${Number(d)}日 ${hh}:${mi}`;
  }

  /* 遗留 DB 行的错误文案人性化（V6 视觉精修）。
   *
   * 后端文案已在 R103 修复（core/pipeline/state.py _interruption_message），
   * 但修复**之前**写入数据库的旧行仍是开发术语（内部状态枚举、看门狗阈值
   * 秒数），列表会原样透传给用户。这里只做**显示层**兜底：识别两种旧模式
   * 换成人话，其余消息逐字透传（新文案与后端单一真值保持一致）；原始文案
   * 保留在 title 上，报障时仍可取到。纯函数，无状态。
   */
  function humanizeError(msg) {
    const s = String(msg == null ? "" : msg);
    if (/^运行时看门狗：/.test(s))
      return "任务长时间无进展，已自动停止。点「重试」可重新开始分析。";
    if (/^应用重启恢复：/.test(s))
      return "任务被中断。点「重试」可从中断处继续，已完成的分析不会丢失。";
    return s;
  }

  /* 摘要行文案（时间 · 失败页 N 页（…））。
   *
   * #134(P0)：抽成单一函数 —— 之前"静态渲染"与"实时更新"各写一份，
   * 而实时那份**压根没写 meta**（`updateJobRowLive` 只动 `.job-pages`），
   * 于是任务一进入实时更新，失败页数就消失，用户再也看不到哪几页失败。
   * 两条路径共用本函数后，这种漂移在结构上不可能再发生。
   *
   * R114：任务号从这一行**移除**（改挂 `title`，见 renderJobRow），
   * 页数也不在这里 —— 行尾 `job-pages` 已经显示了，重复只是噪声。
   */
  function buildMetaLine(job) {
    const failedPages = Array.isArray(job.failed_pages) ? job.failed_pages : [];
    return (
      fmtWhen(job.created_at) +
      (failedPages.length
        ? ` · 失败页 ${failedPages.length} 页（${failedPages
            .slice()
            .sort((a, b) => a - b)
            .slice(0, 12)
            .join(",")}${failedPages.length > 12 ? "…" : ""}）`
        : "")
    );
  }

  function renderJobRow(job, i) {
    const st = job.status;
    const stZh = statusZh(st);
    const canArchive = [
      "review",
      "partial_review",
      "error",
      "cancelled",
      "done",
    ].includes(st);
    // 与后端 _ACTIVE_STATUSES 对齐：运行中状态禁用删除（防孤儿 pipeline task）
    const isActive = ACTIVE_STATUSES.includes(st);
    // Security: build DOM via createElement + textContent to fully neutralize
    // XSS from job.id / job.filename.  Previous version used innerHTML with
    // inline onclick="archiveJob('${esc(...)}')" — esc() encoded ' as &#39;
    // but the HTML parser decodes entities BEFORE the JS engine parses the
    // attribute, so a filename like `x');alert(document.cookie);//.pdf`
    // broke out of the JS string literal.  In Electron this would be RCE.
    const li = document.createElement("li");
    li.className = "stagger-in group hover:bg-muted/60 transition-colors";
    li.style.setProperty("--i", String(i + 3));
    li.dataset.jobId = job.id;
    li.dataset.filename = job.filename;
    li.dataset.status = st;
    // R114：原始 created_at 挂在行上 —— 实时帧重建时从这里取，不再从可见文案反解
    // （见 createdAtFromMeta 的注释）。
    li.dataset.createdAt = job.created_at || "";

    const row = document.createElement("div");
    row.className = "flex items-center gap-4 px-5 py-3.5";

    const link = document.createElement("a");
    link.href = `/jobs/${encodeURIComponent(job.id)}/review`;
    link.className = "flex-1 min-w-0 flex items-center gap-4";

    const info = document.createElement("div");
    info.className = "flex-1 min-w-0";
    const titleEl = document.createElement("div");
    titleEl.className = "text-body font-medium truncate";
    titleEl.textContent = job.filename;
    const metaEl = document.createElement("div");
    metaEl.className =
      "text-meta text-muted-foreground mt-0.5 tabular-nums job-meta";
    // #127：失败页数直接进摘要行 —— 接口一直在返回 failed_pages
    // （api/jobs/status.py），但界面此前**零处**渲染，用户看不到是哪几页。
    // #134：抽成 buildMetaLine 供实时路径复用 —— 否则"静态行有失败页数、
    // 实时更新后消失"这种漂移会一直存在（本缺陷的成因就是两条路径各写各的）。
    metaEl.textContent = buildMetaLine(job);
    // R114：任务号不进可见文案（对用户无意义），但报障时需要 —— 挂 title。
    metaEl.title = `任务号 ${job.id}`;
    // cr-19：出错任务行直接显示失败原因（快照已透传 error_message，
    // 旧实现 renderJobRow 不渲染 — 用户看不到错误，只能点进复核页）
    // #127：partial_review 也显示 —— 这是"0 条 finding 到底是记录没问题、
    // 还是压根没分析成功"能否被正确解读的关键。
    const errEl = document.createElement("div");
    errEl.className =
      "job-error text-meta text-destructive mt-0.5 truncate";
    errEl.textContent = humanizeError(job.error_message);
    errEl.title = job.error_message || "";
    if (!["error", "partial_review"].includes(st) || !job.error_message)
      errEl.classList.add("hidden");
    info.appendChild(titleEl);
    info.appendChild(metaEl);
    info.appendChild(errEl);

    const statusWrap = document.createElement("div");
    statusWrap.className = "flex items-center gap-3 shrink-0";
    const statusEl = document.createElement("span");
    statusEl.className =
      "inline-flex items-center gap-1.5 text-meta text-muted-foreground";
    const dot = document.createElement("span");
    // status-dot / status-text / job-pages: live SSE updates locate these
    dot.className = statusDotClassName(st);
    statusEl.appendChild(dot);
    const stTextSpan = document.createElement("span");
    stTextSpan.className = "status-text";
    stTextSpan.textContent = stZh;
    statusEl.appendChild(stTextSpan);
    const pagesEl = document.createElement("span");
    pagesEl.className =
      "text-meta text-muted-foreground tabular-nums job-pages";
    // OCR 进行中且有实时进度时显示 "OCR 12/51"（后端 jobs.ocr_progress）
    const prog = job.ocr_progress || {};
    const sh = job.self_heal_progress;
    if (
      (st === "ocr_running" || st === "ocr_done") &&
      sh && sh.total > 0
    ) {
      pagesEl.textContent = `自动恢复 ${sh.done}/${sh.total}`;
    } else if ((st === "ocr_running" || st === "ocr_done") && prog.total > 0) {
      // 分片模式（MinerU + OCR_SLICES>1）下分析与 OCR 并行 — 同时显示两路进度
      pagesEl.textContent =
        (job.pages_analyzed || 0) > 0
          ? `OCR ${prog.done}/${prog.total} · 分析 ${job.pages_analyzed || 0}/${job.total_pages || "?"}`
          : `OCR ${prog.done}/${prog.total}`;
    } else if (st === "analyzing" && job.phase === "cross") {
      pagesEl.textContent = `跨页分析中 · ${job.pages_analyzed || 0}/${job.total_pages || "?"} 页`;
    } else {
      pagesEl.textContent = job.total_pages ? `${job.total_pages} 页` : "";
    }
    // cr-19：实际使用的 OCR 后端标签（failover 后与配置不同，GMP 追溯可见）
    const ocrTagEl = document.createElement("span");
    ocrTagEl.className =
      "job-ocr-backend text-meta px-1.5 py-0.5 rounded bg-muted text-muted-foreground ml-2";
    ocrTagEl.textContent = job.ocr_backend_used
      ? `OCR: ${job.ocr_backend_display || job.ocr_backend_used}`
      : "";
    if (!job.ocr_backend_used) ocrTagEl.classList.add("hidden");
    statusWrap.appendChild(statusEl);
    statusWrap.appendChild(pagesEl);
    statusWrap.appendChild(ocrTagEl);

    link.appendChild(info);
    link.appendChild(statusWrap);

    const actions = document.createElement("div");
    actions.className =
      "flex items-center gap-1 shrink-0 opacity-0 group-hover:opacity-100 transition-opacity";

    const archiveBtn = document.createElement("button");
    archiveBtn.type = "button";
    archiveBtn.textContent = "归档";
    archiveBtn.className = `btn-press text-meta px-2 py-1 rounded ${canArchive ? "text-muted-foreground hover:text-foreground hover:bg-muted" : "text-muted-foreground/30 cursor-not-allowed"}`;
    archiveBtn.title = canArchive
      ? "归档（保留数据，从列表移除）"
      : "任务处理中，无法归档";
    archiveBtn.disabled = !canArchive;
    archiveBtn.dataset.action = "archive";

    const deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.textContent = "删除";
    // 运行中任务（pending/analyzing 等）：禁用删除，避免孤儿 pipeline task
    // 与归档按钮 canArchive 逻辑对齐，hover tooltip 说明原因和操作路径
    if (isActive) {
      deleteBtn.className =
        "btn-press text-meta px-2 py-1 rounded text-muted-foreground/30 cursor-not-allowed";
      deleteBtn.title = `任务当前为「${stZh}」，请先取消并等待进入终态后再删除`;
      deleteBtn.disabled = true;
    } else {
      deleteBtn.className =
        "btn-press text-meta px-2 py-1 rounded text-muted-foreground hover:text-destructive hover:bg-destructive/5 transition-colors";
      deleteBtn.title = "彻底删除（含 PDF 文件，不可恢复）";
    }
    deleteBtn.dataset.action = "delete";

    actions.appendChild(archiveBtn);
    actions.appendChild(deleteBtn);

    row.appendChild(link);
    row.appendChild(actions);
    li.appendChild(row);
    return li;
  }

  function renderArchivedRow(job) {
    const li = document.createElement("li");
    li.className = "group hover:bg-muted/60 transition-colors";
    li.dataset.jobId = job.id;
    li.dataset.filename = job.filename;
    li.dataset.createdAt = job.created_at || "";

    const row = document.createElement("div");
    row.className = "flex items-center gap-4 px-5 py-3";

    const link = document.createElement("a");
    link.href = `/jobs/${encodeURIComponent(job.id)}/review`;
    link.className = "flex-1 min-w-0 flex items-center gap-4";

    const info = document.createElement("div");
    info.className = "flex-1 min-w-0";
    const titleEl = document.createElement("div");
    titleEl.className =
      "text-body font-medium truncate text-muted-foreground";
    titleEl.textContent = job.filename;
    const metaEl = document.createElement("div");
    metaEl.className =
      "text-meta text-muted-foreground mt-0.5 tabular-nums job-meta";
    // R114：与在册列表共用同一份摘要文案（时间 + 失败页），任务号同样降级到 title。
    metaEl.textContent = buildMetaLine(job);
    metaEl.title = `任务号 ${job.id}`;
    info.appendChild(titleEl);
    info.appendChild(metaEl);

    const pagesEl = document.createElement("span");
    pagesEl.className = "text-meta text-muted-foreground";
    pagesEl.textContent = job.total_pages ? `${job.total_pages} 页` : "";

    link.appendChild(info);
    link.appendChild(pagesEl);

    const actions = document.createElement("div");
    actions.className =
      "flex items-center gap-1 shrink-0 opacity-0 group-hover:opacity-100 transition-opacity";

    const unarchiveBtn = document.createElement("button");
    unarchiveBtn.type = "button";
    unarchiveBtn.textContent = "恢复";
    unarchiveBtn.className =
      "btn-press text-meta px-2 py-1 rounded text-muted-foreground hover:text-foreground hover:bg-muted transition-colors";
    unarchiveBtn.title = "取消归档，恢复到列表";
    unarchiveBtn.dataset.action = "unarchive";

    const deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.textContent = "删除";
    deleteBtn.className =
      "btn-press text-meta px-2 py-1 rounded text-muted-foreground hover:text-destructive hover:bg-destructive/5 transition-colors";
    deleteBtn.title = "彻底删除（不可恢复）";
    deleteBtn.dataset.action = "delete-archived";

    actions.appendChild(unarchiveBtn);
    actions.appendChild(deleteBtn);

    row.appendChild(link);
    row.appendChild(actions);
    li.appendChild(row);
    return li;
  }

  // 显式导出（upload-jobs.js 通过 window.PbcJobRows 消费）。
  window.PbcJobRows = {
    ACTIVE_STATUSES: ACTIVE_STATUSES,
    statusZh: statusZh,
    statusDotClass: statusDotClass,
    statusDotClassName: statusDotClassName,
    createdAtFromMeta: createdAtFromMeta,
    fmtWhen: fmtWhen,
    humanizeError: humanizeError,
    buildMetaLine: buildMetaLine,
    renderJobRow: renderJobRow,
    renderArchivedRow: renderArchivedRow,
  };
})();
