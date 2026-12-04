-- BatchSentry — SQLite schema v2

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    finished_at TIMESTAMP,
    total_pages INTEGER,
    md5 TEXT,                       -- MD5 content hash of uploaded PDF (duplicate-upload detection)
    failed_pages TEXT,              -- JSON array of page numbers that failed LLM analysis
    stage1_ms INTEGER,              -- OCR stage duration
    stage2_ms INTEGER,              -- per-page LLM analysis duration
    stage3_ms INTEGER,              -- cross-page analysis duration
    error_message TEXT,
    pdf_path TEXT,
    ocr_progress TEXT,              -- OCR 轮询进度 JSON {"done":N,"total":M}（Stage 1 实时）
    ocr_backend_used TEXT,          -- 实际执行 OCR 的后端（双 OCR 主备切换后的审计记录）
    last_activity_at TIMESTAMP,     -- v12: 最后"真实推进"时刻（状态迁移 / 进度更新 / 单页分析完成）
                                    -- 运行时看门狗据此判定停滞。**故意不设 DEFAULT**：
                                    -- ALTER 加列不允许用 datetime('now','localtime') 作默认，
                                    -- 而 CURRENT_TIMESTAMP 是 UTC，与全库 localtime 口径冲突；
                                    -- 故由代码在写入点显式赋值，新库与迁移库行为一致。
                                    -- NULL = 不可判定 → 看门狗跳过（宁缺勿错，绝不误杀）
    deleted_at TIMESTAMP,           -- v16: 软删除标记（0-18）。非 NULL = 用户已删除：
                                    -- 列表/详情/报告/PDF 等**用户可见读端点**一律按
                                    -- `deleted_at IS NULL` 过滤；`audit_log` 与
                                    -- `llm_call_audit` **永不随删除销毁**（GMP：记录
                                    -- 销毁动作本身必须可追溯，11.10(e)）。
                                    -- page_cache / findings 仍物理删除（数据最小化）。
    allow_external INTEGER          -- v23: 任务级 LLM 外溢授权（NULL=跟随全局默认；1=显式允许；0=显式禁止）
);

CREATE TABLE IF NOT EXISTS page_cache (
    job_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    raw_html TEXT,
    ocr_diagnostics TEXT,          -- 页级 OCR 完整性证据（JSON）
    regions_json TEXT,             -- v11: 区域级证据锚（P0-3）{"space":[w,h],"regions":[{label,bbox,text}]}
    structured_json TEXT,
    analyzed_at TIMESTAMP,
    PRIMARY KEY (job_id, page),
    FOREIGN KEY (job_id) REFERENCES jobs(id)
);

CREATE TABLE IF NOT EXISTS findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    type TEXT NOT NULL,
    severity TEXT NOT NULL,
    description TEXT NOT NULL,
    ocr_text TEXT,
    operator TEXT,
    reviewer_note TEXT,
    status TEXT DEFAULT 'pending',
    corrected_text TEXT,
    source TEXT DEFAULT 'rule',  -- Phase 3: rule | llm_page | llm_fallback | llm_cross | vlm
    user_rule_id TEXT,           -- Phase 11: 命中的用户规则 id（source='user_rule' 时，GMP 溯源）
    rule_id TEXT,                -- v21: 内置规则 id（R1a/R3/…，规则层落库溯源；非规则来源为 NULL）
    gmp_basis TEXT,
    kb_refs TEXT,                -- v8: 知识库引用 JSON [{entry_id,label,excerpt,score}]              -- v7: 法规依据引用（GMP 2010/ALCOA+ 等知识库映射，gmp_basis.py）
    confidence REAL,             -- v10: 写入期置信度 [0.30,0.95]（core.finding_quality），旧行 NULL 时读取期兜底
    raw_type TEXT,               -- v10: 归一前的原始 type（LLM 输出留痕；GMP 可追溯，仅在归一发生时写入）
    guard_reason TEXT,           -- v15: 收权/降级理由（**内部语**，供审计与"为什么改了结论"；绝不拼进 description）
    evidence_strength TEXT,      -- v18/B12-2: absent(确认空白) | unreadable(证据不足/未识别到)；NULL=未标注，按主清单处理
    aggregate_meta TEXT,         -- v20/W1: 整单/同页聚合摘要的成员明细 JSON（family/count/pages/page_counts/members）
    created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    reviewed_at TIMESTAMP,
    FOREIGN KEY (job_id) REFERENCES jobs(id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    finding_id INTEGER,
    action TEXT NOT NULL,
    detail TEXT,
    created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    -- v17（0-88）：防篡改哈希链。row_hash = sha256(prev_hash + 本行内容)，
    -- prev_hash = 上一行 row_hash（首行为空串）。**刻意不用触发器**：
    -- 触发器只能覆盖同一个库里的写，无法阻止有人直接改库文件；链本身
    -- 可被离线复算（GET /api/audit/verify），这才是"可验证"的关键。
    -- 写入统一走 db/audit.py::insert_audit；不回填非法行、不自动修复。
    prev_hash TEXT,
    row_hash TEXT,
    -- P2a (v22): 操作者通道（pipeline / local_user）。无认证 ⇒ 归因到
    -- 通道而非自然人；非 NULL 时进入 v2 哈希载荷（防篡改）。
    operator TEXT
);

CREATE TABLE IF NOT EXISTS audit_anchor (
    -- v19：审计链尾部锚点（单行）。链的 prev_hash 串联**看不到整段删尾**
    -- （剩余行仍然自洽），故把「已确认的链尾状态」独立存在本表：首行 hash /
    -- 行数 / 尾行 hash。写入由 `db/audit.insert_audit` 随同一事务更新，
    -- 校验由 `db/audit.verify_audit_chain` 在链自洽后核对。
    -- 本表与 audit_log 同库 ⇒ 能改库文件的人可以连锚点一起改；这是没有
    -- 外部可信锚定时的固有上限，不主张能防"整库重写"。
    id INTEGER PRIMARY KEY CHECK (id = 1),
    head_hash TEXT NOT NULL DEFAULT '',
    row_count INTEGER NOT NULL DEFAULT 0,
    last_hash TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS llm_call_audit (
    -- GMP 审计追踪：记录每次 LLM 调用的 provider/model/prompt_version/token 用量
    -- 用于追溯"哪个模型的哪个版本给出了这条 finding"
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    page INTEGER,                       -- NULL = cross-page 调用
    stage TEXT NOT NULL,                -- "page_analysis" | "cross_page_llm"
    provider TEXT NOT NULL,
    protocol TEXT NOT NULL,             -- openai | anthropic
    model TEXT NOT NULL,
    prompt_version TEXT,                -- v3, etc.
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    latency_ms INTEGER,
    success INTEGER NOT NULL DEFAULT 1, -- 0 = exception occurred
    error TEXT,
    -- v13/0-38：归一化的 LLM 结束原因（stop|length|other）—— 区分「自然
    -- 收尾」与「被 max_tokens 截断」。GMP 追溯：能回答"这页为何失败"。
    finish_reason TEXT,
    created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    -- P2a (v22): prompt/响应全文留痕 —— 只存版本号无法复算模型输入输出。
    -- 图像不落 base64，只落 sha256+字节数占位（可由原 PDF 重渲染复现）。
    prompt_text TEXT,
    response_text TEXT,
    FOREIGN KEY (job_id) REFERENCES jobs(id)
);

CREATE INDEX IF NOT EXISTS idx_findings_job ON findings(job_id);
CREATE INDEX IF NOT EXISTS idx_findings_job_page ON findings(job_id, page);
CREATE INDEX IF NOT EXISTS idx_findings_job_status ON findings(job_id, status);
-- v5: 去重索引 — retry 防重复插入 + INSERT OR IGNORE 原子去重
CREATE UNIQUE INDEX IF NOT EXISTS idx_findings_dedup ON findings(job_id, source, page, type, description);
CREATE INDEX IF NOT EXISTS idx_page_cache_job ON page_cache(job_id);
CREATE INDEX IF NOT EXISTS idx_audit_log_job ON audit_log(job_id);
CREATE INDEX IF NOT EXISTS idx_llm_audit_job ON llm_call_audit(job_id);
-- Performance: list_jobs 查询 WHERE status != 'archived' ORDER BY created_at DESC
-- 这两个索引让分页查询走索引而非全表扫描
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at DESC);

-- Valid status transitions (documented, enforced in code):
-- pending → ocr_running → ocr_done → analyzing → review | partial_review
-- any active state → cancelling → cancelled
-- any state → error
-- error → pending (retry)

CREATE TABLE IF NOT EXISTS kb_entries (
    entry_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    chapter TEXT,
    article_label TEXT NOT NULL,
    no INTEGER,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kb_entries_source ON kb_entries(source_id);

-- v11: 抑制留痕（P0-2）— 被降噪规则抑制的候选条目的**不可变台账**。
-- 抑制 ≠ 删除：EU GMP Annex 11 §16 / 中国附录《计算机化系统》第 15/16 条要求
-- 关键数据的修改经批准并记录理由。因此 reason 由 CHECK 强制非空 ——
-- 数据库层直接堵死"无理由的抑制"这种不可抽检的记录。
-- reverted_* 记录"一键回退为正式 finding"的动作（原记录不改写，保持台账完整）。
CREATE TABLE IF NOT EXISTS finding_suppressions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info',
    description TEXT NOT NULL,
    ocr_text TEXT,
    source TEXT NOT NULL DEFAULT 'llm_page',
    -- SQLite 的单参 trim() 默认只去 ASCII 空格，\t / \n / \r 会被留下 →
    -- 一个"看起来有理由"的制表符就能绕过留痕要求。显式给出空白字符集。
    reason TEXT NOT NULL
        CHECK (length(trim(reason, char(32) || char(9) || char(10) || char(13))) > 0),
    evidence TEXT,                 -- JSON：命中的 (名称, 规格, 实测, 判定) 明细
    reverted_finding_id INTEGER,   -- 已回退为正式 finding 时记录其 id
    reverted_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    FOREIGN KEY (job_id) REFERENCES jobs(id)
);
CREATE INDEX IF NOT EXISTS idx_suppress_job ON finding_suppressions(job_id);
CREATE INDEX IF NOT EXISTS idx_suppress_job_page ON finding_suppressions(job_id, page);
-- 重分析/重试幂等：同一页同一指纹只留一条台账
CREATE UNIQUE INDEX IF NOT EXISTS idx_suppress_dedup
    ON finding_suppressions(job_id, page, type, description);

-- v14: 重分析归档（0-44 / 对抗审查 F1）— `review → retry` 会全量删 findings。
-- 删之前先把它们搬到这里：**已裁决的复核结论（reviewer_note / reviewed_at /
-- corrected_text）不得因为一次"重新分析"而消失**（GMP 数据完整性：记录可追溯）。
-- 刻意不设外键：原行已被删除，finding_id 只是**历史 id 快照**（与 audit_log.finding_id
-- 同一取舍）；本表只增不改，是台账不是工作集。
CREATE TABLE IF NOT EXISTS findings_archive (
    archive_id INTEGER PRIMARY KEY AUTOINCREMENT,
    finding_id INTEGER NOT NULL,
    job_id TEXT NOT NULL,
    page INTEGER NOT NULL,
    type TEXT NOT NULL,
    severity TEXT NOT NULL,
    description TEXT NOT NULL,
    ocr_text TEXT,
    operator TEXT,
    reviewer_note TEXT,
    status TEXT,
    corrected_text TEXT,
    source TEXT,
    user_rule_id TEXT,
    rule_id TEXT,                -- v21: 与 findings 同名同义（归档保留规则溯源）
    gmp_basis TEXT,
    kb_refs TEXT,
    confidence REAL,
    raw_type TEXT,
    guard_reason TEXT,           -- v15: 与 findings 同名同义（归档要能回答"当时为什么改了结论"）
    created_at TIMESTAMP,
    reviewed_at TIMESTAMP,
    archived_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    archive_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_findings_archive_job ON findings_archive(job_id);

-- v24: 复核裁决台账（阶段③ 0-94，T3-1 拍板 a）：只增不改的显式裁决历史。
-- findings.status/reviewer_note 是「当前态」，改判会覆盖历史；本表每次显式裁决
-- 追加一行（confirmed/rejected/corrected；pending 不入账 —— 拍板 b「只收显式裁决」），
-- 消费侧按 (job_id, finding_id) 取最新一行。fingerprint 为版本化结构指纹
-- （core/finding_fingerprint.py，fp-v1：job 无关、文案变不断主键），供仲裁 xlsx
-- 与 UI 裁决按结构身份合并（同指纹冲突仲裁胜出，消费侧实现）。
-- ⚠️ finding_id 刻意不设外键：retry 会 DELETE 原行（与 audit_log.finding_id /
-- findings_archive 同一取舍）；job_id 外键保留（jobs 只软删不物删）。
-- rejected 必须带非空理由（风险登记「UI 误点裁决污染样本 ⇒ 只收显式裁决+理由」；
-- coalesce 兜住 NULL —— SQLite CHECK 只在表达式为 FALSE 时拒绝，NULL 会放行）。
CREATE TABLE IF NOT EXISTS finding_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    finding_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL CHECK (fingerprint LIKE 'fp-v%:%'),
    page INTEGER NOT NULL,
    source TEXT NOT NULL,
    type TEXT NOT NULL,
    rule_id TEXT,
    user_rule_id TEXT,
    verdict TEXT NOT NULL CHECK (verdict IN ('confirmed','rejected','corrected')),
    reviewer_note TEXT,
    corrected_text TEXT,
    origin TEXT NOT NULL DEFAULT 'ui' CHECK (origin IN ('ui','arbitration')),
    created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    CHECK (verdict <> 'rejected' OR length(trim(coalesce(reviewer_note, ''), char(32) || char(9) || char(10) || char(13))) > 0),
    FOREIGN KEY (job_id) REFERENCES jobs(id)
);
CREATE INDEX IF NOT EXISTS idx_verdicts_job ON finding_verdicts(job_id);
CREATE INDEX IF NOT EXISTS idx_verdicts_fingerprint ON finding_verdicts(fingerprint);

-- v25: 模板规格知识库（Round 144）：从空白批记录模板抽取印刷参数范围，
-- 已填写记录按 page_info.file_code+version 匹配回填缺失 spec_range（R3 判定）。
-- 抽取 fail-closed：_parse_spec 可解析 + 证据原文命中页文本才入库；
-- 人工确认前 status='pending'，**只有 confirmed 参与回填**。
-- ⚠️ 本表可能含第三方受控文件信息（产品名/文件编号/工艺参数范围）：
-- DB 文件在 data/（gitignored），禁止导出到被跟踪路径。
CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    md5 TEXT UNIQUE,                    -- 文件字节哈希：重复副本去重
    filename TEXT,
    file_code TEXT,                     -- 首页正则抽取（可空：抽不到不猜）
    version TEXT,
    title TEXT,
    page_count INTEGER,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','skipped')),
    skip_reason TEXT,                   -- corrupt/scanned/duplicate（弃用留痕）
    created_at TIMESTAMP DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS template_specs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER NOT NULL,
    file_code TEXT,
    version TEXT,
    page INTEGER,
    param_name TEXT NOT NULL,
    spec_raw TEXT NOT NULL,             -- 印刷规格原文（判定权威 _parse_spec 解析）
    unit TEXT,
    record_field TEXT,                  -- 对应记录栏位名（回填匹配键之一）
    critical INTEGER NOT NULL DEFAULT 0,-- 下划线=关键工艺参数 / ★=质量控制点
    evidence TEXT,                      -- 页文本逐字片段（人工核对锚）
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','confirmed','disabled','needs_review')),
    review_reason TEXT,                 -- needs_review 原因（unparseable/evidence_not_found/…）
    reviewer_note TEXT,
    created_at TIMESTAMP DEFAULT (datetime('now','localtime')),
    confirmed_at TIMESTAMP,
    FOREIGN KEY (template_id) REFERENCES templates(id)
);
CREATE INDEX IF NOT EXISTS idx_tspec_match ON template_specs(file_code, version, status);
CREATE INDEX IF NOT EXISTS idx_tspec_template ON template_specs(template_id);
