"""Async SQLite client using aiosqlite with schema migration."""
import aiosqlite
import asyncio
import logging
from pathlib import Path
from config import config
from db.audit import ANCHOR_DDL, audit_row_hash

logger = logging.getLogger(__name__)

_db: aiosqlite.Connection | None = None
# 对抗审查(cr-5): 启动期并发 get_db()（lifespan 初始化 + recover_stuck_jobs
# 后台任务 + 首个 API 请求）可能重复建连接：_db is None 检查与 connect 之间
# 有 await 间隙，先建者被覆盖（文件句柄泄漏 + row_factory 初始化错位）。
_db_init_lock: asyncio.Lock | None = None


def _get_init_lock() -> asyncio.Lock:
    global _db_init_lock
    if _db_init_lock is None:
        _db_init_lock = asyncio.Lock()
    return _db_init_lock

# Current schema migration level, persisted via PRAGMA user_version.
SCHEMA_VERSION = 25


async def get_db() -> aiosqlite.Connection:
    global _db
    if _db is None:
        async with _get_init_lock():
            if _db is None:
                db_path = config["app"].database_path
                Path(db_path).parent.mkdir(parents=True, exist_ok=True)
                conn = await aiosqlite.connect(db_path)
                conn.row_factory = aiosqlite.Row
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.execute("PRAGMA foreign_keys=ON")
                await conn.execute("PRAGMA busy_timeout=5000")
                await init_schema(conn)
                await migrate(conn)
                _db = conn
    return _db


async def init_schema(db: aiosqlite.Connection):
    # Pre-clean: legacy DBs (user_version < 5) may contain duplicate findings
    # rows written by pre-v5 code (no dedup index then). schema.sql creates the
    # v5 UNIQUE index unconditionally — on a dirty legacy DB that CREATE would
    # fail hard and abort startup (IntegrityError), never reaching the graceful
    # dedupe inside _migrate_v5. Dedupe here first (keep MIN(id) per group) so
    # schema.sql can always complete; idempotent + tolerant for fresh DBs.
    cursor = await db.execute("PRAGMA user_version")
    row = await cursor.fetchone()
    if (int(row[0]) if row else 0) < 5:
        try:
            probe = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='findings'"
            )
            if await probe.fetchone():
                await db.execute("""
                    DELETE FROM findings
                    WHERE id NOT IN (
                        SELECT MIN(id) FROM findings
                        GROUP BY job_id, source, page, type, description
                    )
                """)
                logger.info("Migration: pre-deduped legacy findings before v5 unique index")
        except Exception as e:
            logger.warning(f"Migration: pre-dedup skipped: {e}")
    schema_path = Path(__file__).parent / "schema.sql"
    schema = schema_path.read_text(encoding="utf-8")
    await db.executescript(schema)
    await db.commit()


async def migrate(db: aiosqlite.Connection):
    """Versioned schema migration via PRAGMA user_version.

    Old databases (created before versioning) have user_version=0; the v1
    migration below is probe-based and idempotent, so it safely upgrades them.
    Future changes bump SCHEMA_VERSION and add a guarded migration block.
    """
    cursor = await db.execute("PRAGMA user_version")
    row = await cursor.fetchone()
    current_version = int(row[0]) if row else 0
    if current_version >= SCHEMA_VERSION:
        return

    if current_version < 1:
        await _migrate_v1(db)

    if current_version < 2:
        await _migrate_v2(db)

    if current_version < 3:
        await _migrate_v3(db)

    if current_version < 4:
        await _migrate_v4(db)

    if current_version < 5:
        await _migrate_v5(db)

    if current_version < 6:
        await _migrate_v6(db)

    if current_version < 7:
        await _migrate_v7(db)

    if current_version < 8:
        await _migrate_v8(db)

    if current_version < 9:
        await _migrate_v9(db)

    if current_version < 10:
        await _migrate_v10(db)

    if current_version < 11:
        await _migrate_v11(db)

    if current_version < 12:
        await _migrate_v12(db)

    if current_version < 13:
        await _migrate_v13(db)

    if current_version < 14:
        await _migrate_v14(db)

    if current_version < 15:
        await _migrate_v15(db)

    if current_version < 16:
        await _migrate_v16(db)

    if current_version < 17:
        await _migrate_v17(db)

    if current_version < 18:
        await _migrate_v18(db)

    if current_version < 19:
        await _migrate_v19(db)

    if current_version < 20:
        await _migrate_v20(db)

    if current_version < 21:
        await _migrate_v21(db)

    if current_version < 22:
        await _migrate_v22(db)

    if current_version < 23:
        await _migrate_v23(db)

    if current_version < 24:
        await _migrate_v24(db)

    if current_version < 25:
        await _migrate_v25(db)

    # PRAGMA user_version cannot be parameterized; SCHEMA_VERSION is an int
    # constant defined in this module, so f-string is safe.
    await db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    await db.commit()
    logger.info(f"Migration: database schema upgraded to v{SCHEMA_VERSION}")


async def _migrate_v1(db: aiosqlite.Connection):
    """v1: baseline probe-based migration (idempotent)."""
    # Check which columns exist in jobs table
    cursor = await db.execute("PRAGMA table_info(jobs)")
    existing_cols = {row["name"] for row in await cursor.fetchall()}

    migrations = [
        ("failed_pages TEXT", "failed_pages"),
        ("stage1_ms INTEGER", "stage1_ms"),
        ("stage2_ms INTEGER", "stage2_ms"),
        ("stage3_ms INTEGER", "stage3_ms"),
        ("ocr_progress TEXT", "ocr_progress"),
    ]

    for col_def, col_name in migrations:
        if col_name not in existing_cols:
            try:
                await db.execute(f"ALTER TABLE jobs ADD COLUMN {col_def}")
                logger.info(f"Migration: added jobs.{col_name}")
            except Exception as e:
                logger.warning(f"Migration skip jobs.{col_name}: {e}")

    # Create audit_log table if not exists
    try:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                finding_id INTEGER,
                action TEXT NOT NULL,
                detail TEXT,
                created_at TIMESTAMP DEFAULT (datetime('now','localtime'))
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_job ON audit_log(job_id)")
        logger.info("Migration: audit_log table ready")
    except Exception as e:
        logger.warning(f"Migration skip audit_log: {e}")

    # Phase 3: add source column to findings (rule | llm_page | llm_fallback | llm_cross)
    try:
        cursor = await db.execute("PRAGMA table_info(findings)")
        finding_cols = {row["name"] for row in await cursor.fetchall()}
        if "source" not in finding_cols:
            await db.execute("ALTER TABLE findings ADD COLUMN source TEXT DEFAULT 'rule'")
            logger.info("Migration: added findings.source")
    except Exception as e:
        logger.warning(f"Migration skip findings.source: {e}")

    await db.commit()


async def _migrate_v2(db: aiosqlite.Connection):
    """v2: jobs.ocr_backend_used — 双 OCR 主备切换的审计记录列。"""
    try:
        cursor = await db.execute("PRAGMA table_info(jobs)")
        existing_cols = {row["name"] for row in await cursor.fetchall()}
        if "ocr_backend_used" not in existing_cols:
            await db.execute(
                "ALTER TABLE jobs ADD COLUMN ocr_backend_used TEXT"
            )
            logger.info("Migration: added jobs.ocr_backend_used")
    except Exception as e:
        logger.warning(f"Migration skip jobs.ocr_backend_used: {e}")
    await db.commit()


async def _migrate_v3(db: aiosqlite.Connection):
    """v3: jobs.md5 — 上传去重的内容摘要列。"""
    try:
        cursor = await db.execute("PRAGMA table_info(jobs)")
        existing_cols = {row["name"] for row in await cursor.fetchall()}
        if "md5" not in existing_cols:
            await db.execute("ALTER TABLE jobs ADD COLUMN md5 TEXT")
            logger.info("Migration: added jobs.md5")
    except Exception as e:
        logger.warning(f"Migration skip jobs.md5: {e}")
    await db.commit()


async def _migrate_v4(db: aiosqlite.Connection):
    """v4: findings.user_rule_id — 用户规则命中溯源列（GMP 可追溯）。"""
    try:
        cursor = await db.execute("PRAGMA table_info(findings)")
        finding_cols = {row["name"] for row in await cursor.fetchall()}
        if "user_rule_id" not in finding_cols:
            await db.execute(
                "ALTER TABLE findings ADD COLUMN user_rule_id TEXT"
            )
            logger.info("Migration: added findings.user_rule_id")
    except Exception as e:
        logger.warning(f"Migration skip findings.user_rule_id: {e}")
    await db.commit()


async def _migrate_v5(db: aiosqlite.Connection):
    """v5: findings 去重 UNIQUE 索引 — retry 防重复插入 + 批量写入性能。

    旧代码先查后插无索引保护，重复运行 Stage 3 可能产生完全相同的行
    （rule 确定性生成）。UNIQUE 索引让 INSERT OR IGNORE 原子去重，
    同时避免重复行残留在历史库中（先删后建）。
    """
    try:
        # 1) 清掉历史重复行（保留每指纹的最小 id）
        await db.execute("""
            DELETE FROM findings
            WHERE id NOT IN (
                SELECT MIN(id) FROM findings
                GROUP BY job_id, source, page, type, description
            )
        """)
        # 2) 建 UNIQUE 索引（重复行已清，可安全创建）
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_findings_dedup
            ON findings(job_id, source, page, type, description)
        """)
        logger.info("Migration: findings dedup UNIQUE index ready")
    except Exception as e:
        logger.warning(f"Migration skip findings dedup index: {e}")
    await db.commit()


async def _migrate_v6(db: aiosqlite.Connection):
    """v6: persist page-level OCR integrity evidence for GMP review."""
    try:
        cursor = await db.execute("PRAGMA table_info(page_cache)")
        existing_cols = {row["name"] for row in await cursor.fetchall()}
        if "ocr_diagnostics" not in existing_cols:
            await db.execute(
                "ALTER TABLE page_cache ADD COLUMN ocr_diagnostics TEXT"
            )
            logger.info("Migration: added page_cache.ocr_diagnostics")
        # Backfill the known MinerU table-degradation signature so historical
        # review pages do not continue presenting a silent false success.
        await db.execute(
            "UPDATE page_cache SET ocr_diagnostics = ? "
            "WHERE ocr_diagnostics IS NULL AND raw_html LIKE '%simple_table%'",
            ('{"source":"historical","integrity":"incomplete",'
             '"reasons":["检测到 OCR 缺失内容占位"]}',),
        )
    except Exception as e:
        logger.warning(f"Migration skip page_cache.ocr_diagnostics: {e}")
    await db.commit()


async def _migrate_v7(db: aiosqlite.Connection):
    """v7: GMP 法规依据引用 — findings.gmp_basis（gmp_basis.py 映射）。"""
    try:
        cursor = await db.execute("PRAGMA table_info(findings)")
        existing_cols = {row["name"] for row in await cursor.fetchall()}
        if "gmp_basis" not in existing_cols:
            await db.execute(
                "ALTER TABLE findings ADD COLUMN gmp_basis TEXT"
            )
            logger.info("Migration: added findings.gmp_basis")
    except Exception as e:
        logger.warning(f"Migration skip findings.gmp_basis: {e}")
    await db.commit()


async def _migrate_v8(db: aiosqlite.Connection):
    """v8: knowledge base - kb_entries mirror + findings.kb_refs citations."""
    await db.execute(
        "CREATE TABLE IF NOT EXISTS kb_entries ("
        "entry_id TEXT PRIMARY KEY,"
        "source_id TEXT NOT NULL,"
        "chapter TEXT,"
        "article_label TEXT NOT NULL,"
        "no INTEGER,"
        "text TEXT NOT NULL)"
    )
    try:
        cur = await db.execute("PRAGMA table_info(findings)")
        cols = {row["name"] for row in await cur.fetchall()}
        if "kb_refs" not in cols:
            await db.execute("ALTER TABLE findings ADD COLUMN kb_refs TEXT")
            logger.info("Migration: added findings.kb_refs")
    except Exception as e:
        logger.warning(f"Migration skip findings.kb_refs: {e}")
    await db.commit()


async def _migrate_v9(db: aiosqlite.Connection):
    """v9: KB-2 RAG provenance - llm_call_audit.kb_used (injected entries)."""
    try:
        cur = await db.execute("PRAGMA table_info(llm_call_audit)")
        cols = {row["name"] for row in await cur.fetchall()}
        if "kb_used" not in cols:
            await db.execute(
                "ALTER TABLE llm_call_audit ADD COLUMN kb_used TEXT")
            logger.info("Migration: added llm_call_audit.kb_used")
    except Exception as e:
        logger.warning(f"Migration skip llm_call_audit.kb_used: {e}")
    await db.commit()


async def _migrate_v10(db: aiosqlite.Connection):
    """v10: findings.confidence + findings.raw_type（M2 质量可度量/类型白名单）。

    - confidence：写入期置信度，支持 SQL 排序/阈值筛选。旧行保持 NULL →
      读取期（api/review.py）现算兜底，历史 job 无需回填、功能不降级。
    - raw_type：类型归一前的原始 type，仅在发生归一时写入（GMP 可追溯）。
    """
    wanted = (
        ("confidence", "confidence REAL"),
        ("raw_type", "raw_type TEXT"),
    )
    try:
        cur = await db.execute("PRAGMA table_info(findings)")
        cols = {row["name"] for row in await cur.fetchall()}
        for name, col_def in wanted:
            if name not in cols:
                await db.execute(f"ALTER TABLE findings ADD COLUMN {col_def}")
                logger.info(f"Migration: added findings.{name}")
    except Exception as e:
        logger.warning(f"Migration skip findings v10 columns: {e}")
    await db.commit()


async def _migrate_v11(db: aiosqlite.Connection):
    """v11: 抑制留痕 + 区域级证据锚（P0-2 / P0-3）。

    - ``page_cache.regions_json``：OCR 原始区域 bbox（表/块级）。两个后端都
      **不提供单元格级 bbox**（见 docs/NOISE_REDUCTION_SPIKE.md），故只存区域
      级；坐标必须连同其所在坐标系 {"space":[w,h]} 一并保存 —— 裸坐标无法
      归一化，也就无法与渲染页对齐，属禁止写入的形态。
    - ``finding_suppressions`` 台账的建表语句**不在此处**：`init_db()` 每次启动
      都先跑 ``schema.sql``（`CREATE TABLE IF NOT EXISTS`），旧库同样会被补建，
      故 schema.sql 是它的**唯一**声明处。迁移体里复制一份 = 两处 DDL 各自演化
      → 静默漂移（本项目明令禁止）。此处仅保留 schema.sql 无法表达的"给已存在
      表加列"。
    """
    try:
        cur = await db.execute("PRAGMA table_info(page_cache)")
        cols = {row["name"] for row in await cur.fetchall()}
        if "regions_json" not in cols:
            await db.execute("ALTER TABLE page_cache ADD COLUMN regions_json TEXT")
            logger.info("Migration: added page_cache.regions_json")
    except Exception as e:
        logger.warning(f"Migration skip page_cache.regions_json: {e}")
    await db.commit()


async def _migrate_v12(db: aiosqlite.Connection):
    """v12: ``jobs.last_activity_at`` —— 运行时看门狗所需的"最后推进时刻"。

    为什么需要它：看门狗要回答"这个 job 还在动吗"，而此前**没有任何一列**
    能表达这件事 —— ``created_at`` 只有起点、``finished_at`` 非终态为空、
    ``ocr_progress`` 只有值没有时间戳、``audit_log`` 在 51 页分析期间可能
    数十分钟无写入（粒度不足，任何基于它的阈值都会误杀长任务）。

    为什么**不给默认值**：``ALTER TABLE ... ADD COLUMN`` 的默认值必须是常量，
    唯二允许的表达式默认 ``CURRENT_TIMESTAMP`` 是 **UTC** —— 与本项目全库
    ``datetime('now','localtime')`` 的口径冲突，混用会让"停滞多久"算错时区
    偏移。故列本身无默认，由代码在写入点显式赋值；``NULL`` 一律视为
    **不可判定 → 看门狗跳过**（宁缺勿错）。

    为什么能确定代码会写：写入点集中在 ``core/pipeline/state.py`` 的
    ``touch_activity``（状态迁移 / OCR 进度 / 自愈进度 / 跨页进度）+ Stage 2
    逐页分析完成 + ``api/jobs/upload.py`` 创建 job，均有回归用例覆盖。
    """
    try:
        cur = await db.execute("PRAGMA table_info(jobs)")
        cols = {row["name"] for row in await cur.fetchall()}
        if "last_activity_at" not in cols:
            await db.execute("ALTER TABLE jobs ADD COLUMN last_activity_at TIMESTAMP")
            logger.info("Migration: added jobs.last_activity_at")
    except Exception as e:
        logger.warning(f"Migration skip jobs.last_activity_at: {e}")
    await db.commit()


async def _migrate_v13(db: aiosqlite.Connection):
    """v13: ``llm_call_audit.finish_reason`` —— LLM 结束原因（TODO 0-38）。

    为什么需要：这是**唯一**能区分「模型自然收尾」与「被 max_tokens 硬截断」
    的信号。此前全库未采集它 ⇒ 事后无法回答"这一页为什么失败"，而 fix-hint
    重试对截断型失败是**纯浪费**（实测单次白烧 903.2s + 8000 token）。

    归一化值（stop|length|other），原始枚举另见调用日志；旧行保持 NULL ⇒
    读取期视为「未采集」，不参与任何判定（历史 job 无需回填、功能不降级）。
    """
    try:
        cur = await db.execute("PRAGMA table_info(llm_call_audit)")
        cols = {row["name"] for row in await cur.fetchall()}
        if "finish_reason" not in cols:
            await db.execute(
                "ALTER TABLE llm_call_audit ADD COLUMN finish_reason TEXT")
            logger.info("Migration: added llm_call_audit.finish_reason")
    except Exception as e:
        logger.warning(f"Migration skip llm_call_audit.finish_reason: {e}")
    await db.commit()



async def _migrate_v14(db: aiosqlite.Connection):
    """v14: ``findings_archive`` —— 重分析前的 findings 归档台账（TODO 0-44）。

    为什么需要：``review → retry`` 是**全量重新分析**，会 ``DELETE FROM findings``。
    此前没有归档 ⇒ 已裁决行的 ``reviewer_note`` / ``reviewed_at`` / ``corrected_text``
    连同 ``analysis_reset`` 的固定文案一起消失，事后无法回答"清空前有几条被确认过、
    驳回理由是什么"（GMP 数据完整性要求记录可追溯）。

    ⚠️ 刻意**不设外键**：原行已被删除，``finding_id`` 只是历史 id 快照 ——
    与 ``audit_log.finding_id`` 同一取舍。本表只增不改，是台账不是工作集。

    ⚠️ 本函数**刻意不写 DDL** —— 表结构只声明在 ``db/schema.sql``（与 ``_migrate_v11``
    对 ``finding_suppressions`` 的同一取舍）。这不是风格偏好，是可核的事实：
    ``get_db()`` 是 ``migrate()`` 的**唯一**调用方，且它**先**跑 ``init_schema()``
    （``schema.sql`` 全量执行，全是 ``IF NOT EXISTS``）⇒ 走到这里时表**一定已存在**，
    迁移体里的 ``CREATE TABLE`` 只会被静默跳过 —— 那是**死代码**，却让读代码的人
    以为"表是迁移建的"，还会与 schema.sql 各自演化成静默漂移（本项目明令禁止）。
    这里只留一条日志：排查"老库为什么没有这张表"时，答案永远是「``schema.sql`` 没跑」。

    （``_migrate_v1`` 的 ``audit_log``、``_migrate_v7`` 的 ``kb_entries`` 里各有一份
    历史遗留的 ``CREATE TABLE`` —— 那是 v11 把"唯一声明处"定为规矩**之前**的产物，
    本函数不复制那个做法，也不在本次改动里回头动它们。）
    """
    logger.info("Migration: v14 findings_archive declared in schema.sql (no DDL here)")


async def _migrate_v15(db: aiosqlite.Connection):
    """v15: ``findings.guard_reason`` —— 收权/降级理由与用户文案**分离**（CR-1）。

    为什么需要：``apply_review`` 此前把护栏理由以 ``｜理由`` **追加到 description**，
    于是复核页正文里出现「v4 prompt 已禁止此类表述」「L2 溯源失败」「LLM 独断 critical」
    这类**内部语**。用户明确：提示里返回后端代码/系统提示词是不可接受的。
    更坏的一种形态（实测 p22 的 ``1563``）：业务正文本身为空，追加后**整条只剩理由**
    —— 用户看到的就是一句后端日志。

    所以理由必须另存一列：结论变更仍可解释（GMP），但不污染业务文案。
    旧行保持 NULL ⇒ 读取期视为"未采集"，不参与判定；历史 job 无需回填。
    """
    for table in ("findings", "findings_archive"):
        try:
            # 先确认表存在：`findings_archive` 是 v14 才声明的，构造性/极旧库
            # 可能没有它。靠 `PRAGMA table_info` 抛异常来兜底会让"表不存在"
            # 和"迁移失败"混成同一条 warning（排查时看不出区别）。
            cur = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            )
            if await cur.fetchone() is None:
                continue
            cur = await db.execute(f"PRAGMA table_info({table})")
            cols = {row["name"] for row in await cur.fetchall()}
            if "guard_reason" not in cols:
                await db.execute(
                    f"ALTER TABLE {table} ADD COLUMN guard_reason TEXT")
                logger.info(f"Migration: added {table}.guard_reason")
        except Exception as e:
            logger.warning(f"Migration skip {table}.guard_reason: {e}")
    await db.commit()

async def _migrate_v16(db: aiosqlite.Connection):
    """v16: ``jobs.deleted_at`` —— 删除改为**软删除**（0-18，GMP 审计留存）。

    为什么需要：旧实现删 job 时把 ``audit_log`` / ``llm_call_audit`` 一并
    ``DELETE``（被删记录**自己的**轨迹也被销毁），违反 21 CFR Part 11
    11.10(e)「不得掩盖此前记录的信息 + 审计追踪至少与被审计记录同寿命」。
    改为：``jobs`` 行保留并打 ``deleted_at``，审计两表永不随删除销毁；
    ``page_cache`` / ``findings`` 仍物理删除（分析产物不再需要，数据最小化）。

    旧库升级：列不存在才 ``ALTER``；构造性/极旧库可能连 ``jobs`` 表都没有
    （单测只建 findings 表），先探表再动，避免把"表不存在"混成迁移失败。
    """
    try:
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='jobs'")
        if await cur.fetchone() is None:
            return
        cur = await db.execute("PRAGMA table_info(jobs)")
        cols = {row["name"] for row in await cur.fetchall()}
        if "deleted_at" not in cols:
            await db.execute("ALTER TABLE jobs ADD COLUMN deleted_at TIMESTAMP")
            logger.info("Migration: added jobs.deleted_at")
    except Exception as e:
        logger.warning(f"Migration skip jobs.deleted_at: {e}")
    await db.commit()

async def _migrate_v17(db: aiosqlite.Connection):
    """v17: ``audit_log`` 防篡改哈希链（0-88）。

    为什么需要：审计行此前**没有任何完整性校验** —— 直接 `UPDATE audit_log
    SET detail = ...` 或删掉一行，端点与报告都不会察觉。21 CFR Part 11
    11.10(e) 要求审计追踪「不得掩盖此前记录的信息」，而"能改而不被发现"
    与"可掩盖"等价。这里给每行加 ``prev_hash`` / ``row_hash``，把整张表变成
    一条链；``GET /api/audit/verify`` 按 id ASC 复算，任何改写/插入/断链都
    定位到第一处异常行。

    实现取舍：
    - 只用 ``ALTER TABLE ADD COLUMN``（SQLite 不支持带默认值的 ALTER 约束），
      列声明同时写进 ``schema.sql``（新库直接带列，迁移只服务旧库）。
    - 历史行**只补缺失的 row_hash**（按 id ASC 串起来），**不**重算已有哈希：
      重算会覆盖篡改证据，是"自动修复"的反面教材。
    - 幂等：列已存在且全部行已回填时，本函数只做两次 SELECT。
    - 缺表/构造性库安全跳过（单测会只建 findings 表）。
    """
    try:
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='audit_log'")
        if await cur.fetchone() is None:
            return
        cur = await db.execute("PRAGMA table_info(audit_log)")
        cols = {row["name"] for row in await cur.fetchall()}
        for col in ("prev_hash", "row_hash"):
            if col not in cols:
                await db.execute(f"ALTER TABLE audit_log ADD COLUMN {col} TEXT")
                logger.info(f"Migration: added audit_log.{col}")

        cur = await db.execute(
            "SELECT id, job_id, finding_id, action, detail, created_at, "
            "prev_hash, row_hash FROM audit_log ORDER BY id ASC")
        rows = [dict(r) for r in await cur.fetchall()]
        prev = ""
        backfilled = 0
        for r in rows:
            if r.get("row_hash"):
                prev = r["row_hash"]
                continue
            old_prev = prev
            row_hash = audit_row_hash(
                prev_hash=old_prev,
                job_id=r.get("job_id"),
                finding_id=r.get("finding_id"),
                action=r.get("action"),
                detail=r.get("detail"),
                created_at=r.get("created_at"),
            )
            await db.execute(
                "UPDATE audit_log SET prev_hash = ?, row_hash = ? WHERE id = ?",
                (old_prev, row_hash, r.get("id")),
            )
            prev = row_hash
            backfilled += 1
        if backfilled:
            logger.info(
                f"Migration: backfilled audit chain for {backfilled} historical rows")
    except Exception as e:
        logger.warning(f"Migration skip audit_log hash chain: {e}")
    await db.commit()


async def _migrate_v18(db: aiosqlite.Connection):
    """v18: ``findings.evidence_strength``（B12-2「未识别到 ≠ 缺失」）。

    **为什么需要**：规则把"OCR 没读到签名/勾选"与"记录上确实空白"写成同一张
    卡片，复核员无法区分"该去改记录"还是"该对照原页核对"。分流不能靠描述
    关键词（同一句话改个标点就换通道），必须是结构化字段。

    取值约定（写入端唯一来源 `core.rules.rule_doc`）：

    - ``absent``    = 有同角色具名签署作证的**确认空白**（仍进主清单）；
    - ``unreadable``= 证据不足/未识别到（OCR 漏识别、手绘勾选无法判读）
      ⇒ 进「需人工核对」集合，**不删除**（D-B12-a）；
    - ``NULL``      = 未打标（LLM 产出/历史行），按主清单处理（保守）。

    SQLite 不支持带默认值的 ALTER 约束 → 只加 NULL 列；新库由 ``schema.sql``
    直接带列。幂等：列已存在时只做一次 PRAGMA。
    """
    try:
        cur = await db.execute("PRAGMA table_info(findings)")
        cols = {row["name"] for row in await cur.fetchall()}
        if not cols:
            return  # 构造性库（未建 findings）安全跳过
        if "evidence_strength" not in cols:
            await db.execute("ALTER TABLE findings ADD COLUMN evidence_strength TEXT")
            logger.info("Migration: added findings.evidence_strength")
        await db.commit()
    except Exception as e:
        logger.warning(f"Migration skip findings.evidence_strength: {e}")


async def _migrate_v19(db: aiosqlite.Connection):
    """v19: ``audit_anchor`` 尾部锚点（补上"整段删尾"看不见的洞）。

    **为什么需要**：v17 的 `prev_hash` 串联只能发现"中间被删/被改"——把
    **最后 N 行**直接删掉，剩余行仍逐行自洽，``verify_audit_chain`` 会返回
    ok（21 CFR Part 11 11.10(e) 要求不得掩盖此前记录的信息，\"能删而不被
    发现\"与\"可掩盖\"等价）。本迁移创建单行锚点表，按当前已提交的链**一次性**
    初始化：首行 hash / 行数 / 尾行 hash。此后由 ``insert_audit`` 随写入
    增量维护，``verify_audit_chain`` 在链自洽后核对。

    实现取舍：
    - 初始化是**一次性**的：迁移只服务"首次升级到 v19"，不承担日常修复；
      已有锚点时 ``INSERT OR IGNORE`` 不覆盖（否则会把截断洗白）。
    - 缺 ``audit_log`` 的构造性库：仍写入空锚点（0 行），之后任何绕过
      ``insert_audit`` 的补行都会被 verify 判为不一致（fail-closed）。
    - 幂等：迁移由 ``user_version`` 守卫，不重复执行。
    """
    try:
        await db.execute(ANCHOR_DDL)
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='audit_log'")
        if await cur.fetchone() is None:
            await db.execute(
                "INSERT OR IGNORE INTO audit_anchor "
                "(id, head_hash, row_count, last_hash) VALUES (1, '', 0, '')")
        else:
            # COUNT(*) 在空表上仍返回一行 ⇒ 空链也落一条 0 行锚点。
            await db.execute(
                "INSERT OR IGNORE INTO audit_anchor "
                "(id, head_hash, row_count, last_hash) "
                "SELECT 1,"
                " COALESCE((SELECT row_hash FROM audit_log ORDER BY id ASC LIMIT 1), ''),"
                " COUNT(*),"
                " COALESCE((SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1), '')"
                " FROM audit_log")
        logger.info("Migration: audit_anchor ready")
    except Exception as e:
        logger.warning(f"Migration skip audit_anchor: {e}")
    await db.commit()


async def _migrate_v20(db: aiosqlite.Connection):
    """v20: ``findings.aggregate_meta``（W1 模板级 completeness 折叠明细）。

    **为什么需要**：整单/同页聚合后，摘要卡片必须仍能展开到"哪几页、几条、
    原文是什么"。只把条数写进 description 会让复核员无法追溯，等于用降噪
    换掉了可审计性。该列存 JSON：``{family,count,pages,page_counts,members}``。

    SQLite 不支持带默认值的 ALTER 约束 → 只加 NULL 列；新库由 ``schema.sql``
    直接带列。幂等：列已存在时只做一次 PRAGMA。
    """
    try:
        cur = await db.execute("PRAGMA table_info(findings)")
        cols = {row["name"] for row in await cur.fetchall()}
        if not cols:
            return  # 构造性库（未建 findings）安全跳过
        if "aggregate_meta" not in cols:
            await db.execute("ALTER TABLE findings ADD COLUMN aggregate_meta TEXT")
            logger.info("Migration: added findings.aggregate_meta")
        await db.commit()
    except Exception as e:
        logger.warning(f"Migration skip findings.aggregate_meta: {e}")


async def _migrate_v21(db: aiosqlite.Connection):
    """v21: ``findings.rule_id`` —— 内置规则的落库溯源（决策回流的前提）。

    **为什么需要**：findings 此前只有 ``type``，同一 type 由多条规则产出
    （如 completeness = R6/R8/R8b/R-M2）。复核员的 confirm/reject 只能聚合成
    "按 type/按来源"的粗粒度比率，无法回答"哪条规则在制造噪声"，也就无法
    做规则级阈值调优。``rule_id`` 由规则执行入口统一盖章（engine.py），
    在写入期随行落库；历史行保持 NULL（不按 type 猜规则 —— 猜错会污染
    审计口径），统计中归入 ``unattributed``。

    同步给 ``findings_archive``：归档要能回答"当时这条结论是哪条规则发的"。
    取 ``_migrate_v15`` 的同一做法（探表 → 探列 → ALTER）；幂等。

    与 v15/v20 不同，本迁移 **fail-closed**：``rule_id`` 是 stage3 规则
    findings 落库的硬依赖（INSERT 显式带该列），ALTER 失败若被吞掉，
    ``user_version`` 仍会推进到 21 ⇒ 永不重迁移、规则落库永久报错。
    因此异常直接上抛，迁移中止、版本号不推进，下次启动重试。
    """
    for table in ("findings", "findings_archive"):
        cur = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        )
        if await cur.fetchone() is None:
            continue
        cur = await db.execute(f"PRAGMA table_info({table})")
        # row[1] = name 列：兼容 tuple 与 aiosqlite.Row 两种行工厂
        # （fail-closed 后不能再靠吞错掩盖行类型差异）。
        cols = {row[1] for row in await cur.fetchall()}
        if "rule_id" not in cols:
            await db.execute(
                f"ALTER TABLE {table} ADD COLUMN rule_id TEXT")
            logger.info(f"Migration: added {table}.rule_id")
    await db.commit()


async def _migrate_v22(db: aiosqlite.Connection):
    """v22: P2a 追溯完整性 —— LLM 全文留痕 + 审计操作者通道。

    - ``llm_call_audit.prompt_text / response_text``：此前只存 prompt_version，
      无法复算"模型当时看到了什么、答了什么"。全文落本地库（gitignore），
      与 page_cache.raw_html 同一隐私口径。
    - ``audit_log.operator``：操作者通道（pipeline / local_user）。无认证 ⇒
      只能归因到通道，不能归因到自然人（诚实边界，见 db/audit.py）。
      非 NULL 时进入 v2 哈希载荷 —— 链外字段等于可被无痕篡改。

    与 v21 同纪律 **fail-closed**：两处 INSERT 都显式带新列，ALTER 失败
    若被吞掉，user_version 仍推进 ⇒ 永不重迁移、写入永久报错。异常上抛，
    版本号不推进，下次启动重试。
    """
    cur = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='llm_call_audit'")
    if await cur.fetchone() is not None:
        cur = await db.execute("PRAGMA table_info(llm_call_audit)")
        cols = {row[1] for row in await cur.fetchall()}
        for col in ("prompt_text", "response_text"):
            if col not in cols:
                await db.execute(
                    f"ALTER TABLE llm_call_audit ADD COLUMN {col} TEXT")
                logger.info(f"Migration: added llm_call_audit.{col}")
    cur = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='audit_log'")
    if await cur.fetchone() is not None:
        cur = await db.execute("PRAGMA table_info(audit_log)")
        cols = {row[1] for row in await cur.fetchall()}
        if "operator" not in cols:
            await db.execute("ALTER TABLE audit_log ADD COLUMN operator TEXT")
            logger.info("Migration: added audit_log.operator")
    await db.commit()


async def _migrate_v23(db: aiosqlite.Connection):
    """v23: H0 混合路由 —— 任务级外溢授权 ``jobs.allow_external``。

    NULL = 跟随全局 llm_external_fallback（默认 False，fail-closed）；
    1/0 = 上传时显式授权/禁止该任务的 LLM 外溢。外发 = 数据出境事件，
    授权本身随 upload 审计留痕（GMP：谁/何时/为何外发可追溯）。

    与 v21/v22 同纪律 **fail-closed**：upload INSERT 显式带该列，ALTER
    失败若被吞掉，user_version 仍推进 ⇒ 永不重迁移、上传永久报错。
    异常上抛，版本号不推进，下次启动重试。
    """
    cur = await db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='jobs'")
    if await cur.fetchone() is not None:
        cur = await db.execute("PRAGMA table_info(jobs)")
        cols = {row[1] for row in await cur.fetchall()}
        if "allow_external" not in cols:
            await db.execute("ALTER TABLE jobs ADD COLUMN allow_external INTEGER")
            logger.info("Migration: added jobs.allow_external")
    await db.commit()


async def _migrate_v24(db: aiosqlite.Connection):
    """v24: ``finding_verdicts`` 裁决台账（阶段③ 0-94，T3-1 拍板 a）。

    为什么新表不复用 findings 列：裁决历史须可追溯、可多次改判 ——
    ``findings.status``/``reviewer_note`` 是「当前态」，覆盖即丢历史。
    台账只增不改，每次**显式**裁决追加一行，消费侧按 (job_id, finding_id)
    取最新一行；pending 不入账（拍板 b「只收显式裁决」），表级 CHECK 拒绝。

    与 ``_migrate_v14`` 同一取舍：**表结构只声明在 db/schema.sql**，本函数
    不写 DDL —— ``get_db()`` 先跑 ``init_schema()``（schema.sql 全量执行）
    ⇒ 走到这里表一定已存在，迁移体里的 CREATE 是死代码，还会与 schema.sql
    各自演化成静默漂移。fail-closed 由 ``init_schema`` 保证：``executescript``
    外无 try/except，DDL 失败即中止启动，``user_version`` 不前进、下次重试。
    """
    logger.info("Migration: v24 finding_verdicts declared in schema.sql (no DDL here)")


async def _migrate_v25(db: aiosqlite.Connection):
    """v25: 模板规格知识库 ``templates`` / ``template_specs``（Round 144）。

    与 ``_migrate_v24`` 同一取舍：**表结构只声明在 db/schema.sql**，本函数
    不写 DDL —— ``get_db()`` 先跑 ``init_schema()``（schema.sql 全量执行）
    ⇒ 走到这里表一定已存在。fail-closed 由 ``init_schema`` 保证：DDL 失败
    即中止启动，``user_version`` 不前进、下次重试。
    """
    logger.info("Migration: v25 templates/template_specs declared in schema.sql (no DDL here)")


async def close_db():
    global _db, _db_init_lock
    if _db:
        await _db.close()
        _db = None
    # 重置初始化锁：asyncio.Lock 绑定事件循环，跨 loop 复用会在 acquire 时报错。
    # 单例连接关闭后必须一并重置，否则测试/重启场景出现潜伏 flake。
    _db_init_lock = None
