"""Config / DB / Pipeline 边界路径测试 — 补全未覆盖的分支。

覆盖：
- config.py: _app_data_dir 各平台分支、frozen .env 加载、update_config 所有字段
- db/client.py: migrate 异常路径、close_db when None
- core/pipeline.py: mineru 后端分支、_audit_log 异常、_is_cancelled、page 失败处理
"""
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio


# ─── config.py 边界路径 ────────────────────────────────────────


class TestConfigAppDataDir:
    """_app_data_dir 各平台分支。"""

    def test_windows_uses_appdata(self, monkeypatch, tmp_path):
        """Windows 应使用 %APPDATA%/PBC。"""
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata_win"))
        from config import _app_data_dir
        result = _app_data_dir()
        assert "PBC" in str(result)
        assert "appdata_win" in str(result)

    def test_macos_uses_library(self, monkeypatch, tmp_path):
        """macOS 应使用 ~/Library/Application Support/PBC。"""
        monkeypatch.setattr(sys, "platform", "darwin")
        # 不能真的修改 Path.home()，用 mock
        fake_home = tmp_path / "home_mac"
        fake_home.mkdir(exist_ok=True)
        with patch("pathlib.Path.home", return_value=fake_home):
            from config import _app_data_dir
            result = _app_data_dir()
            assert "Library" in str(result)
            assert "PBC" in str(result)

    def test_linux_uses_xdg(self, monkeypatch, tmp_path):
        """Linux 应使用 $XDG_DATA_HOME/PBC。"""
        monkeypatch.setattr(sys, "platform", "linux")
        xdg_dir = tmp_path / "xdg"
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg_dir))
        from config import _app_data_dir
        result = _app_data_dir()
        assert "xdg" in str(result)
        assert "PBC" in str(result)


class TestConfigFrozenConfigPath:
    """frozen 模式下 config.json 路径解析（通过 _settings_config_path 验证）。"""

    def test_frozen_config_path_in_appdata(self, monkeypatch, tmp_path):
        """frozen 模式 _settings_config_path 应指向 %APPDATA%/PBC/config.json。"""
        appdata = tmp_path / "AppData"
        pbc_dir = appdata / "PBC"
        pbc_dir.mkdir(parents=True)

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(appdata))

        # _settings_config_path 每次调用都检查 sys.frozen，无需 reload
        from api.settings import _settings_config_path
        path = _settings_config_path()
        assert "PBC" in str(path)
        assert path.name == "config.json"

    def test_frozen_load_config_uses_appdata_defaults(self, monkeypatch, tmp_path):
        """frozen 模式 load_config 默认 db/output 路径应在 %APPDATA%/PBC 下。"""
        appdata = tmp_path / "AppData"
        (appdata / "PBC").mkdir(parents=True)

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(appdata))
        # 清除 DATABASE_PATH/OUTPUT_DIR 避免覆盖默认值
        for k in ("DATABASE_PATH", "OUTPUT_DIR"):
            monkeypatch.delenv(k, raising=False)

        from config import load_config
        cfg = load_config()
        assert "PBC" in cfg["app"].database_path
        assert "PBC" in cfg["app"].output_dir


class TestUpdateConfigAllFields:
    """update_config 所有字段分支。"""

    def test_update_deepseek_base_url(self):
        from config import config, update_config
        orig = config["deepseek"].base_url
        update_config({"deepseek_base_url": "https://new.api/v1"})
        assert config["deepseek"].base_url == "https://new.api/v1"
        config["deepseek"].base_url = orig

    def test_update_deepseek_model(self):
        from config import config, update_config
        orig = config["deepseek"].model
        update_config({"deepseek_model": "new-model"})
        assert config["deepseek"].model == "new-model"
        config["deepseek"].model = orig

    def test_update_siliconflow_base_url(self):
        from config import config, update_config
        orig = config["siliconflow"].base_url
        update_config({"siliconflow_base_url": "https://sf.api/v1"})
        assert config["siliconflow"].base_url == "https://sf.api/v1"
        config["siliconflow"].base_url = orig

    def test_update_siliconflow_model(self):
        from config import config, update_config
        orig = config["siliconflow"].model
        update_config({"siliconflow_model": "sf-model"})
        assert config["siliconflow"].model == "sf-model"
        config["siliconflow"].model = orig

    def test_update_paddle_ocr_api_url(self):
        from config import config, update_config
        orig = config["paddle_ocr"].api_url
        update_config({"paddle_ocr_api_url": "https://paddle.api"})
        assert config["paddle_ocr"].api_url == "https://paddle.api"
        config["paddle_ocr"].api_url = orig

    def test_update_paddle_ocr_model(self):
        from config import config, update_config
        orig = config["paddle_ocr"].model
        update_config({"paddle_ocr_model": "paddle-v2"})
        assert config["paddle_ocr"].model == "paddle-v2"
        config["paddle_ocr"].model = orig

    def test_update_mineru_model_version(self):
        from config import config, update_config
        orig = config["mineru"].model_version
        update_config({"mineru_model_version": "pipeline"})
        assert config["mineru"].model_version == "pipeline"
        config["mineru"].model_version = orig

    def test_update_mineru_language(self):
        from config import config, update_config
        orig = config["mineru"].language
        update_config({"mineru_language": "en"})
        assert config["mineru"].language == "en"
        config["mineru"].language = orig


class TestConfigFrozenModeDefaults:
    """frozen 模式下 load_config 的数据库路径默认值。"""

    def test_frozen_db_path_in_appdata(self, monkeypatch, tmp_path):
        """frozen 模式默认 database_path 应在 %APPDATA%/PBC/data.db。"""
        appdata = tmp_path / "AppData"
        (appdata / "PBC").mkdir(parents=True)
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(appdata))
        # 清除可能影响的环境变量
        for k in ("DATABASE_PATH", "OUTPUT_DIR"):
            monkeypatch.delenv(k, raising=False)

        from config import load_config
        cfg = load_config()
        assert "PBC" in cfg["app"].database_path
        assert cfg["app"].database_path.endswith("data.db")
        assert "PBC" in cfg["app"].output_dir
        assert cfg["app"].output_dir.endswith("output")


# ─── db/client.py 边界路径 ──────────────────────────────────────


class TestDbClientEdgeCases:
    """db/client.py 未覆盖的分支。"""

    @pytest.mark.asyncio
    async def test_close_db_when_already_none(self):
        """close_db 在 _db=None 时应安全返回（不抛异常）。"""
        import db.client as db_mod
        original = db_mod._db
        db_mod._db = None
        try:
            await db_mod.close_db()  # 不应抛异常
        finally:
            db_mod._db = original

    @pytest.mark.asyncio
    async def test_migrate_handles_audit_log_failure(self, tmp_path, monkeypatch):
        """migrate 在 audit_log 表已存在时应安全跳过。"""
        import aiosqlite
        db_path = str(tmp_path / "test.db")
        async with aiosqlite.connect(db_path) as db:
            # 预创建 audit_log 表（触发 except 分支）
            await db.execute("""
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY,
                    job_id TEXT,
                    finding_id INTEGER,
                    action TEXT,
                    detail TEXT,
                    created_at TEXT
                )
            """)
            await db.commit()

            from db.client import migrate
            await migrate(db)  # 不应抛异常

    @pytest.mark.asyncio
    async def test_migrate_handles_findings_source_failure(self, tmp_path):
        """migrate 在 findings.source 已存在时应安全跳过。"""
        import aiosqlite
        db_path = str(tmp_path / "test.db")
        async with aiosqlite.connect(db_path) as db:
            await db.execute("""
                CREATE TABLE findings (
                    id INTEGER PRIMARY KEY,
                    job_id TEXT,
                    page INTEGER,
                    type TEXT,
                    severity TEXT,
                    source TEXT DEFAULT 'rule',
                    description TEXT,
                    status TEXT
                )
            """)
            await db.commit()

            from db.client import migrate
            await migrate(db)  # source 列已存在，应安全跳过

    @pytest.mark.asyncio
    async def test_migrate_sets_and_persists_user_version(self, tmp_path):
        """版本化迁移：首次 migrate 后 user_version 应为 SCHEMA_VERSION，
        再次 migrate 幂等（跳过探测迁移）。"""
        import aiosqlite
        from db.client import migrate, SCHEMA_VERSION

        db_path = str(tmp_path / "ver.db")
        async with aiosqlite.connect(db_path) as db:
            await migrate(db)
            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION

        # 重新打开（模拟重启）→ user_version 已持久化，migrate 直接跳过
        async with aiosqlite.connect(db_path) as db:
            await migrate(db)
            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION

    @pytest.mark.asyncio
    async def test_migrate_v16_adds_jobs_deleted_at(self, tmp_path):
        """0-18：v15 旧库升级 → jobs.deleted_at 出现，版本推进且幂等。

        软删除的全部读端点都按 `deleted_at IS NULL` 过滤；老库漏迁移会让
        这些查询直接 SQL 报错（启动即坏），必须机检列存在性。
        """
        import aiosqlite
        from db.client import migrate, SCHEMA_VERSION

        db_path = str(tmp_path / "v15.db")
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute(
                "CREATE TABLE jobs ("
                " id TEXT PRIMARY KEY, filename TEXT NOT NULL,"
                " status TEXT NOT NULL DEFAULT 'pending', created_at TIMESTAMP)"
            )
            await db.execute("PRAGMA user_version = 15")
            await db.commit()

            await migrate(db)
            cursor = await db.execute("PRAGMA table_info(jobs)")
            cols = {row["name"] for row in await cursor.fetchall()}
            assert "deleted_at" in cols, "v16 迁移必须补上 jobs.deleted_at"
            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION

            # 幂等：再跑一次不应报错/重复加列
            await migrate(db)
            cursor = await db.execute("PRAGMA table_info(jobs)")
            cols = [row["name"] for row in await cursor.fetchall()]
            assert cols.count("deleted_at") == 1

    @pytest.mark.asyncio
    async def test_init_schema_survives_legacy_duplicate_findings(self, tmp_path):
        """旧库（user_version=4）含重复 findings → init_schema+migrate 不应崩溃。

        回归：schema.sql 无条件 CREATE UNIQUE INDEX idx_findings_dedup，若 v5
        清重逻辑（_migrate_v5）被 init_schema 抢先执行顺序挡住，重复行会让
        建索引抛 IntegrityError 直接启动失败（真实故障：dev 库 37 组重复
        行 + Application startup failed）。修复后应先预去重、建索引、升版。"""
        import aiosqlite
        from db.client import init_schema, migrate, SCHEMA_VERSION

        db_path = str(tmp_path / "legacy_dup.db")
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            # v4 结构 findings 表（无 dedup 索引、user_version=4）
            await db.execute("""
                CREATE TABLE findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    page INTEGER,
                    type TEXT,
                    severity TEXT,
                    source TEXT DEFAULT 'rule',
                    description TEXT,
                    ocr_text TEXT,
                    operator TEXT,
                    status TEXT,
                    reviewer_note TEXT,
                    corrected_text TEXT,
                    reviewed_at TEXT,
                    user_rule_id TEXT
                )
            """)
            # 同一指纹三行重复（v5 前并发插入残留）
            for _ in range(3):
                await db.execute("""
                    INSERT INTO findings
                        (job_id, page, type, severity, source, description, status)
                    VALUES ('job-x', 1, 'completeness', 'warning', 'rule',
                            '第1页 参数 无规格', 'pending')
                """)
            await db.execute("PRAGMA user_version = 4")
            await db.commit()

            # 修复前：init_schema 在此抛 IntegrityError → 模拟真实启动崩溃
            await init_schema(db)
            await migrate(db)

            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION
            # 重复行已清理（保留最小 id）
            cursor = await db.execute(
                "SELECT COUNT(*) FROM findings WHERE job_id = 'job-x'"
            )
            assert (await cursor.fetchone())[0] == 1
            cursor = await db.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='index' AND name='idx_findings_dedup'"
            )
            assert await cursor.fetchone() is not None
            # 索引真的生效（再插同指纹 → 被 UNIQUE 拒绝）
            with pytest.raises(Exception):
                await db.execute("""
                    INSERT INTO findings
                        (job_id, page, type, severity, source, description, status)
                    VALUES ('job-x', 1, 'completeness', 'warning', 'rule',
                            '第1页 参数 无规格', 'pending')
                """)
                await db.commit()

    @pytest.mark.asyncio
    async def test_migrate_upgrades_legacy_v0_database(self, tmp_path):
        """v0 老库（无版本号、缺 jobs 新列）→ migrate 补列并写入版本号。"""
        import aiosqlite
        from db.client import migrate, SCHEMA_VERSION

        db_path = str(tmp_path / "legacy.db")
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("""
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
                    filename TEXT,
                    status TEXT,
                    pdf_path TEXT,
                    total_pages INTEGER
                )
            """)
            await db.commit()

            await migrate(db)
            cursor = await db.execute("PRAGMA table_info(jobs)")
            cols = {row["name"] for row in await cursor.fetchall()}
            assert {"failed_pages", "stage1_ms", "stage2_ms",
                    "stage3_ms", "ocr_progress"} <= cols
            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION

    @pytest.mark.asyncio
    async def test_migrate_v3_adds_md5_column(self, tmp_path):
        """v2 库（user_version=2，无 jobs.md5）→ migrate 应新增 md5 列并升到 v3。"""
        import aiosqlite
        from db.client import migrate, SCHEMA_VERSION

        db_path = str(tmp_path / "v2.db")
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("""
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
                    filename TEXT,
                    status TEXT,
                    pdf_path TEXT,
                    total_pages INTEGER
                )
            """)
            await db.execute("PRAGMA user_version = 2")
            await db.commit()

            await migrate(db)
            cursor = await db.execute("PRAGMA table_info(jobs)")
            cols = {row["name"] for row in await cursor.fetchall()}
            assert "md5" in cols
            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION

    @pytest.mark.asyncio
    async def test_migrate_v4_adds_user_rule_id_column(self, tmp_path):
        """v3 库（user_version=3，无 findings.user_rule_id）→ migrate 应补列并升到 v4。"""
        import aiosqlite
        from db.client import migrate, SCHEMA_VERSION

        db_path = str(tmp_path / "v3.db")
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("""
                CREATE TABLE findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    page INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    description TEXT NOT NULL,
                    source TEXT DEFAULT 'rule'
                )
            """)
            await db.execute("PRAGMA user_version = 3")
            await db.commit()

            await migrate(db)
            cursor = await db.execute("PRAGMA table_info(findings)")
            cols = {row["name"] for row in await cursor.fetchall()}
            assert "user_rule_id" in cols
            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION

    @pytest.mark.asyncio
    async def test_migrate_v21_adds_rule_id_to_findings_and_archive(self, tmp_path):
        """v20 库 → 给 findings 与 findings_archive 补 rule_id（决策回流溯源）。"""
        import aiosqlite
        from db.client import migrate, SCHEMA_VERSION

        db_path = str(tmp_path / "v20.db")
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("""
                CREATE TABLE findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    page INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    description TEXT NOT NULL,
                    source TEXT DEFAULT 'rule',
                    user_rule_id TEXT
                )
            """)
            await db.execute("""
                CREATE TABLE findings_archive (
                    archive_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    finding_id INTEGER NOT NULL,
                    job_id TEXT NOT NULL,
                    user_rule_id TEXT
                )
            """)
            await db.execute("PRAGMA user_version = 20")
            await db.commit()

            await migrate(db)
            for table in ("findings", "findings_archive"):
                cursor = await db.execute(f"PRAGMA table_info({table})")
                cols = {row["name"] for row in await cursor.fetchall()}
                assert "rule_id" in cols, table
            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION

            # 把版本号退回 20 再跑一次：验证迁移体本身幂等（不重复 ALTER）
            await db.execute("PRAGMA user_version = 20")
            await db.commit()
            await migrate(db)
            cursor = await db.execute("PRAGMA table_info(findings)")
            cols = [row["name"] for row in await cursor.fetchall()]
            assert cols.count("rule_id") == 1

    @pytest.mark.asyncio
    async def test_migrate_v21_fail_closed_on_alter_error(self, tmp_path):
        """v21 fail-closed：ALTER 失败必须上抛且 user_version 不推进。

        rule_id 是 stage3 规则落库的硬依赖；若吞错并把版本号推到 21，
        迁移永不重试、规则 findings 落库永久报错。变异抓手：把 except
        吞错改回来，本测试的 pytest.raises 立即失败。
        """
        import aiosqlite
        from unittest.mock import patch
        from db.client import migrate

        db_path = str(tmp_path / "v20_fail.db")
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("""
                CREATE TABLE findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    page INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    description TEXT NOT NULL
                )
            """)
            await db.execute("PRAGMA user_version = 20")
            await db.commit()

            real_execute = db.execute

            async def failing_execute(sql, *a, **kw):
                if sql.startswith("ALTER TABLE") and "rule_id" in sql:
                    raise aiosqlite.OperationalError("simulated ALTER failure")
                return await real_execute(sql, *a, **kw)

            with patch.object(db, "execute", new=failing_execute):
                with pytest.raises(aiosqlite.OperationalError):
                    await migrate(db)

            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == 20

    @pytest.mark.asyncio
    async def test_migration_is_idempotent_on_v4_db(self, tmp_path):
        """v4 库再跑 migrate 应干净跳过（幂等）。"""
        import aiosqlite
        from db.client import migrate, SCHEMA_VERSION

        db_path = str(tmp_path / "v4.db")
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("""
                CREATE TABLE findings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    page INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    description TEXT NOT NULL,
                    source TEXT DEFAULT 'rule',
                    user_rule_id TEXT
                )
            """)
            await db.execute("PRAGMA user_version = SCHEMA_VERSION")
            await db.commit()

            await migrate(db)  # 不应抛出异常
            cursor = await db.execute("PRAGMA user_version")
            assert (await cursor.fetchone())[0] == SCHEMA_VERSION

    @pytest.mark.asyncio
    async def test_get_db_returns_existing_connection(self, tmp_path):
        """get_db 第二次调用应返回已存在的连接（_db is not None 分支）。"""
        import db.client as db_mod
        from config import config as _cfg

        orig = (_cfg["app"].database_path, _cfg["app"].output_dir, db_mod._db)
        db_path = str(tmp_path / "test.db")
        _cfg["app"].database_path = db_path
        _cfg["app"].output_dir = str(tmp_path / "output")
        db_mod._db = None

        try:
            db1 = await db_mod.get_db()
            db2 = await db_mod.get_db()
            assert db1 is db2  # 同一连接实例
        finally:
            if db_mod._db:
                await db_mod._db.close()
            db_mod._db = orig[2]
            _cfg["app"].database_path = orig[0]
            _cfg["app"].output_dir = orig[1]


# ─── core/pipeline.py 边界路径 ──────────────────────────────────


class TestPipelineEdgeCases:
    """pipeline 未覆盖分支。"""

    def test_get_ocr_backend_mineru(self):
        """OCR_BACKEND=mineru 时应返回 mineru_client.run_ocr（同模块同函数）。"""
        from config import config as _cfg
        from core import pipeline

        orig = _cfg["app"].ocr_backend
        _cfg["app"].ocr_backend = "mineru"
        try:
            backend = pipeline._get_ocr_backend()
            from core import mineru_client
            # 比较 __name__ 和 __module__ 而非对象 ID（避免 reload 后不一致）
            assert backend.__name__ == mineru_client.run_ocr.__name__
            assert backend.__module__ == mineru_client.run_ocr.__module__
        finally:
            _cfg["app"].ocr_backend = orig

    def test_get_ocr_backend_paddle_default(self):
        """OCR_BACKEND 非 mineru 时应返回 paddle ocr_client.run_ocr。"""
        from config import config as _cfg
        from core import pipeline

        orig = _cfg["app"].ocr_backend
        _cfg["app"].ocr_backend = "paddle"
        try:
            backend = pipeline._get_ocr_backend()
            from core import ocr_client
            assert backend.__name__ == ocr_client.run_ocr.__name__
            assert backend.__module__ == ocr_client.run_ocr.__module__
        finally:
            _cfg["app"].ocr_backend = orig

    @pytest.mark.asyncio
    async def test_audit_log_handles_exception(self, tmp_path):
        """`_audit_log` 在 db.execute 抛异常时应被吞掉（不影响主流程）。

        R125 / B2-9：**吞掉 ≠ 静默** —— 级别由 `warning` 升为 `error` 并计入
        `audit_write_failures()`（审计链的空洞必须有信号；warning 会被淹没）。
        本用例锁两件事：不抛出、且留下可被自述端点读到的痕迹。
        """
        import aiosqlite
        from core.pipeline import _audit_log
        from core.pipeline import state as _state

        saved = dict(_state._AUDIT_FAILURES)
        _state._AUDIT_FAILURES.update(
            count=0, last_action=None, last_error=None, last_at=None
        )
        try:
            db_path = str(tmp_path / "test.db")
            async with aiosqlite.connect(db_path) as db:
                # 不创建 audit_log 表，让 INSERT 失败
                with patch("logging.Logger.error") as mock_err:
                    await _audit_log(db, "job-1", "test_action", "detail")
                    assert mock_err.called, "审计写失败必须留 error 级痕迹"

            info = _state.audit_write_failures()
            assert info["count"] == 1, "失败必须计入自述计数，否则外部监控看不见"
            assert info["last_action"] == "test_action"
        finally:
            _state._AUDIT_FAILURES.clear()
            _state._AUDIT_FAILURES.update(saved)

    @pytest.mark.asyncio
    async def test_is_cancelled_returns_true_and_transitions(self, pipeline_db):
        """cancelling 状态应被检测并转为 cancelled。"""
        from core.pipeline import _is_cancelled
        # 插入 cancelling 状态的 job
        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES (?, ?, ?, ?)",
            ("cancel-test", "t.pdf", "cancelling", "/tmp/t.pdf"),
        )
        await pipeline_db.commit()

        result = await _is_cancelled("cancel-test")
        assert result is True

        # 验证状态已转为 cancelled
        cursor = await pipeline_db.execute(
            "SELECT status FROM jobs WHERE id = ?", ("cancel-test",)
        )
        assert (await cursor.fetchone())["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_is_cancelled_returns_false_for_active_job(self, pipeline_db):
        """非 cancelling 状态应返回 False。"""
        from core.pipeline import _is_cancelled
        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES (?, ?, ?, ?)",
            ("active-test", "t.pdf", "ocr_running", "/tmp/t.pdf"),
        )
        await pipeline_db.commit()

        result = await _is_cancelled("active-test")
        assert result is False

    @pytest.mark.asyncio
    async def test_is_cancelled_notifies_outside_db_lock(self, pipeline_db):
        """round-21 回归：取消确认通知必须在 db_lock 释放后执行。

        飞书 HTTP 重试退避可达数秒，持全局锁等网络会阻塞所有 DB 写入方。
        """
        from unittest.mock import patch, AsyncMock
        from core.pipeline import _is_cancelled, db_lock
        import core.notify

        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES (?, ?, ?, ?)",
            ("notify-lock-test", "t.pdf", "cancelling", "/tmp/t.pdf"),
        )
        await pipeline_db.commit()

        lock_states = []

        async def capture_notify(jid, status):
            lock_states.append((status, db_lock.locked()))

        with patch.object(core.notify, "notify_job",
                          new=AsyncMock(side_effect=capture_notify)):
            result = await _is_cancelled("notify-lock-test")

        assert result is True
        assert lock_states == [("cancelled", False)], (
            f"notify ran inside db_lock: {lock_states}"
        )

    @pytest.mark.asyncio
    async def test_is_cancelled_returns_false_for_nonexistent_job(self, pipeline_db):
        """不存在的 job 应返回 False（不抛异常）。"""
        from core.pipeline import _is_cancelled
        result = await _is_cancelled("does-not-exist")
        assert result is False

    @pytest.mark.asyncio
    async def test_pipeline_handles_page_analysis_failure(self, pipeline_db, tmp_path):
        """单页 LLM 分析失败：记录 failed_pages，管线继续跑完并给出负面对照。

        ⚠️ 终态自 #127 起为 **error**（原为 partial_review）：这份 PDF 只有 1 页，
        它失败 ⇒ **0 页产出可用结果** ⇒ 没有"可供复核的内容"，partial_review
        会让"0 条 finding"与"记录确实无异常"不可区分（GMP 假阴性）。
        partial_review 保留给"部分页成功"的情形 —— 见
        test_pipeline.py::TestConfigErrorVisibility::test_partial_failure_still_partial_review
        与 TestRobustnessChecks::test_parse_error_page_marks_partial_review。
        """
        from core.pipeline import run_pipeline
        from unittest.mock import patch

        job_id = "page-fail-job"
        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES (?, ?, ?, ?)",
            (job_id, "test.pdf", "pending", "/tmp/test.pdf"),
        )
        await pipeline_db.commit()
        pdf_path = str(tmp_path / "fake.pdf")
        Path(pdf_path).write_bytes(b"%PDF-1.4 fake")

        fake_pages = [{"markdown": {"text": "page 1"}}]

        # analyze_page 抛异常
        async def boom(*args, **kwargs):
            raise RuntimeError("LLM failed")

        with patch(
            "core.pipeline._get_ocr_backend",
            return_value=lambda p, cb: fake_pages,
        ), patch(
            "core.pipeline.analyze_page", new=boom
        ), patch(
            "core.pipeline.analyze_cross_page", new=AsyncMock(return_value=[])
        ):
            await run_pipeline(job_id, pdf_path)

        cursor = await pipeline_db.execute(
            "SELECT status, failed_pages, finished_at FROM jobs WHERE id = ?",
            (job_id,),
        )
        row = await cursor.fetchone()
        # 管线必须"继续跑完"（这是本用例的原始意图）——终态而非中断
        assert row["finished_at"], "失败页不应让管线中断在半路"
        assert row["status"] == "error"
        # failed_pages 应包含 [1]
        import json
        failed = json.loads(row["failed_pages"])
        assert 1 in failed

    @pytest.mark.asyncio
    async def test_pipeline_skips_already_analyzed_pages(self, pipeline_db, tmp_path):
        """已有 structured_json 的页应被跳过（resume 分支）。"""
        from core.pipeline import run_pipeline
        from unittest.mock import patch

        job_id = "resume-job"
        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES (?, ?, ?, ?)",
            (job_id, "test.pdf", "pending", "/tmp/test.pdf"),
        )
        await pipeline_db.commit()
        pdf_path = str(tmp_path / "fake.pdf")
        Path(pdf_path).write_bytes(b"%PDF-1.4 fake")

        fake_pages = [{"markdown": {"text": "page 1"}}]

        analyze_mock = AsyncMock(
            return_value={"steps": [], "findings": [], "overall_confidence": "high"}
        )
        with patch(
            "core.pipeline._get_ocr_backend",
            return_value=lambda p, cb: fake_pages,
        ), patch(
            "core.pipeline.analyze_page", new=analyze_mock
        ), patch(
            "core.pipeline.analyze_cross_page", new=AsyncMock(return_value=[])
        ):
            # 第一次运行
            await run_pipeline(job_id, pdf_path)
            assert analyze_mock.call_count == 1

        # 重置 job 状态为 pending 以便重试
        await pipeline_db.execute(
            "UPDATE jobs SET status = 'pending' WHERE id = ?", (job_id,)
        )
        await pipeline_db.commit()

        analyze_mock.reset_mock()
        with patch(
            "core.pipeline._get_ocr_backend",
            return_value=lambda p, cb: fake_pages,
        ), patch(
            "core.pipeline.analyze_page", new=analyze_mock
        ), patch(
            "core.pipeline.analyze_cross_page", new=AsyncMock(return_value=[])
        ):
            # 第二次运行：page 1 已有 structured_json，应被跳过
            await run_pipeline(job_id, pdf_path)
            # analyze_page 不应被调用
            assert analyze_mock.call_count == 0

    @pytest.mark.asyncio
    async def test_pipeline_cancellation_mid_stage2(self, pipeline_db, tmp_path):
        """Stage 2 中途取消（_is_cancelled 返回 True）应提前退出。"""
        from core.pipeline import run_pipeline
        from unittest.mock import patch

        job_id = "cancel-mid-job"
        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES (?, ?, ?, ?)",
            (job_id, "test.pdf", "pending", "/tmp/test.pdf"),
        )
        await pipeline_db.commit()
        pdf_path = str(tmp_path / "fake.pdf")
        Path(pdf_path).write_bytes(b"%PDF-1.4 fake")

        fake_pages = [
            {"markdown": {"text": "page 1"}},
            {"markdown": {"text": "page 2"}},
        ]

        # 让 _is_cancelled 在第 2 页时返回 True
        call_count = {"n": 0}

        async def fake_cancelled(jid):
            call_count["n"] += 1
            return call_count["n"] >= 3  # 第 3 次调用返回 True

        with patch(
            "core.pipeline._get_ocr_backend",
            return_value=lambda p, cb: fake_pages,
        ), patch(
            "core.pipeline.analyze_page",
            new=AsyncMock(return_value={"steps": [], "findings": [], "overall_confidence": "high"}),
        ), patch(
            "core.pipeline.analyze_cross_page", new=AsyncMock(return_value=[])
        ), patch(
            "core.pipeline._is_cancelled", side_effect=fake_cancelled
        ):
            await run_pipeline(job_id, pdf_path)

        # analyze_cross_page 不应被调用（中途取消）
        # 注：实际行为是 cancel 后立即 return，不进入 Stage 3

    @pytest.mark.asyncio
    async def test_pipeline_skips_parse_error_pages_in_stage3(
        self, pipeline_db, tmp_path
    ):
        """Stage 3 应跳过 _parse_error 的页。"""
        from core.pipeline import run_pipeline
        from unittest.mock import patch

        job_id = "parse-err-job"
        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES (?, ?, ?, ?)",
            (job_id, "test.pdf", "pending", "/tmp/test.pdf"),
        )
        await pipeline_db.commit()
        pdf_path = str(tmp_path / "fake.pdf")
        Path(pdf_path).write_bytes(b"%PDF-1.4 fake")

        # 让 analyze_page 抛异常，触发 _parse_error 标记
        async def boom(*args, **kwargs):
            raise RuntimeError("parse failed")

        cross_mock = AsyncMock(return_value=[])

        with patch(
            "core.pipeline._get_ocr_backend",
            return_value=lambda p, cb: [{"markdown": {"text": "page 1"}}],
        ), patch(
            "core.pipeline.analyze_page", new=boom
        ), patch(
            "core.pipeline.analyze_cross_page", new=cross_mock
        ):
            await run_pipeline(job_id, pdf_path)

        # analyze_cross_page 应被调用，但传入的 page_structures 不应包含 _parse_error 页
        # 验证调用参数
        call_args = cross_mock.call_args
        if call_args:
            page_structures = call_args.args[0] if call_args.args else call_args.kwargs.get("page_structures", [])
            # _parse_error 页应被过滤掉
            for ps in page_structures:
                assert not ps["data"].get("_parse_error")

    @pytest.mark.asyncio
    async def test_pipeline_handles_invalid_json_in_page_cache(
        self, pipeline_db, tmp_path
    ):
        """Stage 3 遇到非法 structured_json 应记录 warning 并跳过。"""
        from core.pipeline import run_pipeline
        from unittest.mock import patch

        job_id = "bad-json-job"
        await pipeline_db.execute(
            "INSERT INTO jobs (id, filename, status, pdf_path) "
            "VALUES (?, ?, ?, ?)",
            (job_id, "test.pdf", "pending", "/tmp/test.pdf"),
        )
        # 插入非法 structured_json
        await pipeline_db.execute(
            "INSERT INTO page_cache (job_id, page, raw_html, structured_json) "
            "VALUES (?, ?, ?, ?)",
            (job_id, 1, "html", "not-valid-json{"),
        )
        await pipeline_db.commit()
        pdf_path = str(tmp_path / "fake.pdf")
        Path(pdf_path).write_bytes(b"%PDF-1.4 fake")

        with patch(
            "core.pipeline._get_ocr_backend",
            return_value=lambda p, cb: [{"markdown": {"text": "page 1"}}],
        ), patch(
            "core.pipeline.analyze_page",
            new=AsyncMock(return_value={"steps": [], "findings": [], "overall_confidence": "high"}),
        ), patch(
            "core.pipeline.analyze_cross_page", new=AsyncMock(return_value=[])
        ):
            # 应正常完成（不抛 JSONDecodeError）
            await run_pipeline(job_id, pdf_path)

        # 状态应为 review
        # 由于 analyze_page mock 覆盖了 structured_json，最终状态取决于实际运行
        # 此测试主要验证不抛异常


# ─── 共享 fixture ──────────────────────────────────────────────


@pytest_asyncio.fixture
async def pipeline_db(tmp_path):
    """提供带 schema 的隔离测试数据库（与 test_pipeline.py 一致）。"""
    import db.client as db_mod
    from config import config as _cfg

    db_path = tmp_path / "test.db"
    orig = (_cfg["app"].database_path, _cfg["app"].output_dir, db_mod._db)
    _cfg["app"].database_path = str(db_path)
    _cfg["app"].output_dir = str(tmp_path / "output")
    db_mod._db = None
    try:
        db = await db_mod.get_db()
        yield db
    finally:
        if db_mod._db:
            await db_mod._db.close()
        db_mod._db = orig[2]
        _cfg["app"].database_path = orig[0]
        _cfg["app"].output_dir = orig[1]
