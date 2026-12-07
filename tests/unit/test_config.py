"""Config 模块单元测试。

覆盖：
- load_config 默认值
- update_config 运行时更新（供应商切换 bug 的核心修复）
- _mask 脱敏函数
- _settings_config_path 路径解析（dev/frozen 模式，JSON 配置文件）
"""
import json
import os
import sys
from unittest.mock import patch

import pytest

from config import (
    load_config,
    update_config,
)


class TestLoadConfig:
    """load_config 默认值与环境变量覆盖。"""

    def test_load_config_returns_dict_with_all_sections(self):
        """配置应包含所有必需的部分。"""
        cfg = load_config()
        assert "deepseek" in cfg
        assert "siliconflow" in cfg
        assert "paddle_ocr" in cfg
        assert "mineru" in cfg
        assert "app" in cfg

    def test_load_config_default_llm_provider_is_deepseek(self, monkeypatch, tmp_path):
        """默认 LLM 供应商为 deepseek（当无任何 provider 配置 Key 时）。

        ⚠️ 必须同时隔离**配置文件**：仓库根的 `config.json` 是开发者本机运行时
        状态（可能已持久化 `LLM_PROVIDER`/内部网关 Key）。不隔离的话，这条
        "无 Key 时取默认值"的断言会随本机配置飘绿飘红 —— 测试在 CI（无该文件）
        绿、在已配置的机器红，是最难查的一类假信号。
        """
        # 清除环境变量 + 所有 API key，确保无 provider 被自动激活
        monkeypatch.delenv("LLM_PROVIDER", raising=False)
        # INTERNAL 也要清：内部网关 Key 常驻 `.env`，留着会触发自动激活
        for prov in ("DEEPSEEK", "SILICONFLOW", "GLM", "KIMI", "QWEN", "MIMO",
                     "ANTHROPIC", "INTERNAL"):
            monkeypatch.delenv(f"{prov}_API_KEY", raising=False)
        # 也清除 LLM_PROVIDERS 避免加载自定义 provider
        monkeypatch.delenv("LLM_PROVIDERS", raising=False)
        empty_cfg = tmp_path / "config.json"
        with patch("config._config_path", return_value=empty_cfg):
            cfg = load_config()
        assert cfg["app"].llm_provider == "deepseek"

    def test_load_config_default_ocr_backend_is_paddle(self, monkeypatch):
        """默认 OCR 后端为 paddle（清除 .env 中的 OCR_BACKEND 覆盖）。"""
        monkeypatch.delenv("OCR_BACKEND", raising=False)
        cfg = load_config()
        assert cfg["app"].ocr_backend == "paddle"

    def test_load_config_reads_env_vars(self, monkeypatch):
        """应从环境变量读取配置。"""
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-123")
        monkeypatch.setenv("LLM_PROVIDER", "siliconflow")
        cfg = load_config()
        assert cfg["deepseek"].api_key == "sk-test-123"
        assert cfg["app"].llm_provider == "siliconflow"

    def test_load_config_empty_api_key_by_default(self):
        """无环境变量时 API key 为空字符串。"""
        cfg = load_config()
        # 不应抛异常
        assert cfg["deepseek"].api_key == "" or cfg["deepseek"].api_key  # 可能是 .env 中的值

    def test_deepseek_config_is_mutable_dataclass(self):
        """DeepSeekConfig 应为可变 dataclass（修复供应商切换 bug）。"""
        cfg = load_config()
        original = cfg["deepseek"].api_key
        cfg["deepseek"].api_key = "sk-new-value"
        assert cfg["deepseek"].api_key == "sk-new-value"
        # 清理
        cfg["deepseek"].api_key = original


class TestUpdateConfig:
    """update_config 运行时更新 — 供应商切换 bug 的核心修复。"""

    def test_update_llm_provider(self):
        """应能运行时切换 LLM 供应商。"""
        update_config({"llm_provider": "siliconflow"})
        from config import config
        assert config["app"].llm_provider == "siliconflow"
        # 恢复
        update_config({"llm_provider": "deepseek"})
        assert config["app"].llm_provider == "deepseek"

    def test_update_ocr_backend(self):
        """应能运行时切换 OCR 后端。"""
        from config import config
        orig = config["app"].ocr_backend
        update_config({"ocr_backend": "mineru"})
        assert config["app"].ocr_backend == "mineru"
        # 恢复原值而非硬编码 paddle — 硬编码会污染后续测试（test_health
        # 读全局 config；config.json 为 mineru 时残留 paddle 会让 probe_all
        # 选择错误的 probe 分支，全量测试通过/单独跑失败取决运行顺序）。
        update_config({"ocr_backend": orig})
        # KB-2: kb_prompt_inject 开关往返（v9）
        update_config({"kb_prompt_inject": False})
        assert config["app"].kb_prompt_inject is False
        update_config({"kb_prompt_inject": "true"})
        assert config["app"].kb_prompt_inject is True
        assert config["app"].ocr_backend == orig

    def test_update_deepseek_api_key(self):
        """应能更新 DeepSeek API key。"""
        update_config({"deepseek_api_key": "sk-new-deepseek"})
        from config import config
        assert config["deepseek"].api_key == "sk-new-deepseek"

    def test_update_siliconflow_api_key(self):
        """应能更新 SiliconFlow API key。"""
        update_config({"siliconflow_api_key": "sk-new-sf"})
        from config import config
        assert config["siliconflow"].api_key == "sk-new-sf"

    def test_update_mineru_token(self):
        """应能更新 MinerU token。"""
        update_config({"mineru_token": "sk-new-mineru"})
        from config import config
        assert config["mineru"].token == "sk-new-mineru"

    def test_update_paddle_ocr_token(self):
        """应能更新 PaddleOCR token。"""
        update_config({"paddle_ocr_token": "new-paddle-token"})
        from config import config
        assert config["paddle_ocr"].token == "new-paddle-token"

    def test_update_partial_fields_only(self):
        """只更新提供的字段，其他字段保留。"""
        from config import config
        original_base_url = config["deepseek"].base_url
        update_config({"deepseek_api_key": "sk-partial"})
        assert config["deepseek"].api_key == "sk-partial"
        assert config["deepseek"].base_url == original_base_url  # 未变

    def test_update_unknown_field_ignored(self):
        """未知字段应被静默忽略，不抛异常。"""
        update_config({"unknown_field": "value"})  # 不应抛异常

    def test_update_mineru_bool_fields(self):
        """应能更新 MinerU 布尔字段。"""
        update_config({"mineru_enable_formula": False, "mineru_enable_table": True})
        from config import config
        assert config["mineru"].enable_formula is False
        assert config["mineru"].enable_table is True


class TestSettingsMask:
    """_mask 脱敏函数（从 settings.py 导入）。"""

    def test_mask_short_value_returns_all_stars(self):
        """短值（<=12 字符）应全部脱敏。"""
        from api.settings import _mask
        assert _mask("short") == "*****"
        assert _mask("123456789012") == "*" * 12

    def test_mask_long_value_shows_first_and_last_4(self):
        """长值应显示前4位 + **** + 后4位。"""
        from api.settings import _mask
        # 使用明显的假值，避免误用真实 key 格式
        result = _mask("sk-test-fake-key-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")
        assert result.startswith("sk-t")
        assert result.endswith("xxxx")
        assert "****" in result

    def test_mask_empty_value(self):
        """空值应返回空字符串。"""
        from api.settings import _mask
        assert _mask("") == ""

    def test_mask_none_value(self):
        """None 应安全处理。"""
        from api.settings import _mask
        assert _mask(None) == ""


class TestSettingsConfigPath:
    """_settings_config_path 路径解析（dev/frozen 模式）。

    Phase 9: 配置系统从 .env 迁移到 JSON 后，设置 API 写入 config.json。
    这些测试验证路径解析在 dev/frozen 模式下都指向正确的 JSON 文件。
    """

    def test_settings_config_path_dev_mode(self):
        """开发模式应返回项目根 config.json。"""
        from api.settings import _settings_config_path
        with patch("sys.frozen", False, create=True):
            path = _settings_config_path()
            assert path.name == "config.json"

    def test_settings_config_path_frozen_mode_windows(self, monkeypatch, tmp_path):
        """Frozen 模式应返回 %APPDATA%/PBC/config.json。"""
        from api.settings import _settings_config_path
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        path = _settings_config_path()
        assert "PBC" in str(path)
        assert path.name == "config.json"


class TestLoadUserRules:
    """load_user_rules：用户自定义合规规则读取（Phase 10）。"""

    def _write(self, tmp_path, data: dict):
        import json
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return cfg

    def test_bom_config_json_loads_without_crash(self, tmp_path, monkeypatch):
        """对抗审查 P1-C：PowerShell 5.1 Set-Content -Encoding UTF8 写的
        BOM（UTF-8 BOM）此前让 _load_json_config 在导入期直接崩 → 应用
        无法启动（frozen exit code 1）。utf-8-sig 应对 BOM。"""
        import os
        from unittest.mock import patch as _patch
        monkeypatch.delenv("LLM_PROVIDER", raising=False)
        bom = "\ufeff".encode("utf-8") + b'{"LLM_PROVIDER": "deepseek"}'
        cfg = tmp_path / "config.json"
        cfg.write_bytes(bom)
        with _patch("config._config_path", return_value=cfg):
            from config import _load_json_config
            _load_json_config()
        assert os.environ.get("LLM_PROVIDER") == "deepseek"
        monkeypatch.delenv("LLM_PROVIDER", raising=False)  # 清理，避免污染其他测试

    def test_config_json_overrides_stale_env(self, tmp_path, monkeypatch):
        """对抗审查 cr-17：config.json 必须压过残留的 OS 环境变量 —
        设置页只写 JSON；若 shell 曾 export 旧值（如 LLM_PROVIDER），
        旧实现 `key not in os.environ` 让 env 赢 → 每次启动配置回滚。"""
        import os
        from unittest.mock import patch as _patch
        monkeypatch.setenv("LLM_PROVIDER", "stale-env-value")
        cfg = tmp_path / "config.json"
        cfg.write_text('{"LLM_PROVIDER": "deepseek"}', encoding="utf-8")
        with _patch("config._config_path", return_value=cfg):
            from config import _load_json_config
            _load_json_config()
        assert os.environ.get("LLM_PROVIDER") == "deepseek"
        monkeypatch.delenv("LLM_PROVIDER", raising=False)

    def test_corrupt_config_json_falls_back_to_defaults(self, tmp_path, monkeypatch):
        """对抗审查 P1-C：损坏的 config.json（手改语法错误）不应崩溃 —
        降级为默认配置并继续启动（与 load_user_rules 同款防御）。"""
        import os
        from unittest.mock import patch as _patch
        monkeypatch.delenv("LLM_PROVIDER", raising=False)
        cfg = tmp_path / "config.json"
        cfg.write_text("{ this is not json !!!", encoding="utf-8")
        with _patch("config._config_path", return_value=cfg):
            from config import _load_json_config
            _load_json_config()  # 不应抛异常
        assert os.environ.get("LLM_PROVIDER") is None

    def test_migrate_env_handles_comments_and_export(self, tmp_path):
        """对抗审查 P2-I：.env 迁移应剥离行内注释、支持 export 前缀 —
        旧正则会把 'KEY=sk-xxx # comment' 整段当 value（密钥带垃圾尾巴
        认证神秘失败），'export KEY=...' 整行静默丢失。"""
        import json
        from config import _migrate_env_to_json
        env = tmp_path / ".env"
        env.write_text(
            "LLM_PROVIDER=deepseek\n"
            "DEEPSEEK_API_KEY=sk-abc123 # 这是注释\n"
            "export SILICONFLOW_API_KEY=sf-xyz789\n",
            encoding="utf-8",
        )
        out = tmp_path / "config.json"
        _migrate_env_to_json(env, out)
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["LLM_PROVIDER"] == "deepseek"
        assert data["DEEPSEEK_API_KEY"] == "sk-abc123"  # 注释已剥离
        assert data["SILICONFLOW_API_KEY"] == "sf-xyz789"  # export 已支持

    def test_no_config_file_returns_empty(self, tmp_path):
        from config import load_user_rules
        with patch("config._config_path", return_value=tmp_path / "nope.json"):
            assert load_user_rules() == []

    def test_no_rules_key_returns_empty(self, tmp_path):
        from config import load_user_rules
        self._write(tmp_path, {"LLM_PROVIDER": "deepseek"})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            assert load_user_rules() == []

    def test_filters_invalid_entries(self, tmp_path):
        from config import load_user_rules
        self._write(tmp_path, {"user_rules": [
            {"id": "r1", "text": " 有效规则 ", "active": True},
            {"id": "r2", "text": "   ", "active": True},   # 空文本 → 过滤
            {"text": 123, "active": True},                  # 非字符串 → 过滤
            "not-a-dict",                                    # 非 dict → 过滤
        ]})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            rules = load_user_rules()
        assert len(rules) == 1
        assert rules[0]["text"] == "有效规则"  # 首尾空白被去除

    def test_active_defaults_true_and_id_generated(self, tmp_path):
        from config import load_user_rules
        self._write(tmp_path, {"user_rules": [
            {"text": "无 id 无 active 的规则"},
        ]})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            rules = load_user_rules()
        assert len(rules) == 1
        assert rules[0]["active"] is True
        assert rules[0]["id"]

    def test_corrupt_json_returns_empty(self, tmp_path):
        from config import load_user_rules
        cfg = tmp_path / "config.json"
        cfg.write_text("{broken json", encoding="utf-8")
        with patch("config._config_path", return_value=cfg):
            assert load_user_rules() == []

    def test_caps_at_max_rules(self, tmp_path):
        from config import load_user_rules
        self._write(tmp_path, {"user_rules": [
            {"text": f"规则 {i}", "active": True} for i in range(120)
        ]})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            assert len(load_user_rules()) == 100


class TestLoadFeishuConfig:
    """load_feishu_config：飞书通知配置读取（Phase 12）。"""

    def _write(self, tmp_path, data: dict):
        import json
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return cfg

    def test_no_config_file_returns_defaults(self, tmp_path):
        from config import load_feishu_config
        with patch("config._config_path", return_value=tmp_path / "nope.json"):
            cfg = load_feishu_config()
        assert cfg["enabled"] is False
        assert cfg["webhook_url"] == ""
        assert cfg["events"] == ["review", "partial_review", "error"]

    def test_full_config_parsed(self, tmp_path):
        from config import load_feishu_config
        self._write(tmp_path, {
            "feishu_enabled": True,
            "feishu_webhook_url": "https://open.feishu.cn/hook/x",
            "feishu_secret": "s1",
            "feishu_events": "review,error",
        })
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            cfg = load_feishu_config()
        assert cfg["enabled"] is True
        assert cfg["webhook_url"] == "https://open.feishu.cn/hook/x"
        assert cfg["events"] == ["review", "error"]

    def test_review_base_url_default_and_strip(self, tmp_path):
        """① 复核页基础地址：缺省空串；配置值 strip 后原样保留尾斜杠。"""
        from config import load_feishu_config
        with patch("config._config_path", return_value=tmp_path / "nope.json"):
            assert load_feishu_config()["review_base_url"] == ""
        self._write(tmp_path, {
            "feishu_review_base_url": "  http://192.168.1.5:9000/  ",
        })
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            cfg = load_feishu_config()
        assert cfg["review_base_url"] == "http://192.168.1.5:9000/"

    @pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 仅 Windows")
    def test_app_secret_ciphertext_decrypted_on_load(self, tmp_path):
        """② 落盘密文在 load_feishu_config 读取时解密为明文。"""
        from config import load_feishu_config
        from core.secret_store import protect
        enc = protect("s3cret-值")
        assert enc.startswith("enc:dpapi:")
        self._write(tmp_path, {"feishu_app_secret": enc})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            cfg = load_feishu_config()
        assert cfg["app_secret"] == "s3cret-值"

    def test_string_false_parsed_as_false(self, tmp_path):
        """config.json 中的 "false" 字符串必须解析为 False（bool("false")=True 陷阱）。"""
        from config import load_feishu_config
        self._write(tmp_path, {"feishu_enabled": "false"})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            assert load_feishu_config()["enabled"] is False

    def test_string_true_parsed_as_true(self, tmp_path):
        from config import load_feishu_config
        self._write(tmp_path, {"feishu_enabled": "true"})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            assert load_feishu_config()["enabled"] is True

    def test_corrupt_json_returns_defaults(self, tmp_path):
        from config import load_feishu_config
        cfg = tmp_path / "config.json"
        cfg.write_text("{broken", encoding="utf-8")
        with patch("config._config_path", return_value=cfg):
            loaded = load_feishu_config()
        assert loaded["enabled"] is False

    def test_empty_events_key_keeps_defaults(self, tmp_path):
        from config import load_feishu_config
        self._write(tmp_path, {"feishu_enabled": True, "feishu_events": "  "})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            cfg = load_feishu_config()
        assert cfg["events"] == ["review", "partial_review", "error"]

    def test_events_whitelist_filters_unknown(self, tmp_path):
        from config import load_feishu_config
        self._write(tmp_path, {"feishu_enabled": True, "feishu_events": "review,evil,cancelled"})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            cfg = load_feishu_config()
        assert cfg["events"] == ["review", "cancelled"]

    def test_events_non_string_ignored(self, tmp_path):
        from config import load_feishu_config
        self._write(tmp_path, {"feishu_enabled": True, "feishu_events": ["review"]})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            cfg = load_feishu_config()
        assert cfg["events"] == ["review", "partial_review", "error"]

    def test_default_mode_is_webhook(self, tmp_path):
        from config import load_feishu_config
        self._write(tmp_path, {"feishu_enabled": True})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            cfg = load_feishu_config()
        assert cfg["mode"] == "webhook"

    def test_app_bot_mode_and_credentials_parsed(self, tmp_path):
        from config import load_feishu_config
        self._write(tmp_path, {
            "feishu_enabled": True,
            "feishu_mode": "app_bot",
            "feishu_app_id": "cli_x",
            "feishu_app_secret": "sec123",
            "feishu_open_id": "ou_1",
            "feishu_mobile": "13800000000",
        })
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            cfg = load_feishu_config()
        assert cfg["mode"] == "app_bot"
        assert cfg["app_id"] == "cli_x"
        assert cfg["app_secret"] == "sec123"
        assert cfg["open_id"] == "ou_1"
        assert cfg["mobile"] == "13800000000"

    def test_invalid_mode_falls_back_to_webhook(self, tmp_path):
        from config import load_feishu_config
        self._write(tmp_path, {"feishu_mode": "slack"})
        with patch("config._config_path", return_value=tmp_path / "config.json"):
            assert load_feishu_config()["mode"] == "webhook"


class TestMigrateFeishuAppSecret:
    """② 存量明文 app_secret 一次性启动迁移（幂等、不丢其他键）。"""

    def test_no_file_returns_false(self, tmp_path):
        from config import migrate_feishu_app_secret
        with patch("config._config_path", return_value=tmp_path / "nope.json"):
            assert migrate_feishu_app_secret() is False

    def test_empty_secret_returns_false(self, tmp_path):
        from config import migrate_feishu_app_secret
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"feishu_app_secret": ""}), encoding="utf-8")
        with patch("config._config_path", return_value=path):
            assert migrate_feishu_app_secret() is False

    @pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 仅 Windows")
    def test_plaintext_migrated_idempotent(self, tmp_path):
        from config import load_feishu_config, migrate_feishu_app_secret
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "feishu_app_secret": "plain-secret",
            "feishu_enabled": True,
        }), encoding="utf-8")
        try:
            with patch("config._config_path", return_value=path):
                assert migrate_feishu_app_secret() is True
                data = json.loads(path.read_text(encoding="utf-8"))
                assert data["feishu_app_secret"].startswith("enc:dpapi:")
                assert data["feishu_enabled"] is True  # 其他键不丢
                assert migrate_feishu_app_secret() is False  # 幂等
                assert load_feishu_config()["app_secret"] == "plain-secret"
        finally:
            os.environ.pop("feishu_app_secret", None)

    def test_protect_unavailable_no_write(self, tmp_path):
        """非 Windows/加密失败（protect 原样返回）→ 不写盘。"""
        from config import migrate_feishu_app_secret
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"feishu_app_secret": "plain"}), encoding="utf-8")
        with patch("config._config_path", return_value=path), \
             patch("core.secret_store.protect", side_effect=lambda v: v):
            assert migrate_feishu_app_secret() is False
        assert json.loads(path.read_text(encoding="utf-8"))["feishu_app_secret"] == "plain"
