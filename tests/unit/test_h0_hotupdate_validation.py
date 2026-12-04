"""Round 143 覆盖率补测：H0 混合路由热更新 + 设置写入校验（两块纯逻辑）。

此前全量覆盖率 96.80% < 97 门禁，缺口集中在两处从未被测试触达的校验块：
- config.update_config 的 thinking 三态 / 外溢开关 / breaker 参数解析
  （非法值回退默认 3/60，负值钳到 1）
- api/settings/write._build_env_updates 的 breaker 正整数校验、
  fallback_order/internal_providers 逗号名单校验、ocr_slices 正整数校验

断言真实语义：非法值进 errors（拒绝写入）、合法值进 env/mem、
热更新异常回退默认 —— 不为变绿放宽任何阈值。
"""
from __future__ import annotations

import pytest

from config import config, update_config
from api.settings.write import SettingsUpdate, _build_env_updates


_HOT_FIELDS = (
    "llm_enable_thinking",
    "llm_external_fallback",
    "llm_fallback_order",
    "llm_internal_providers",
    "llm_breaker_fails",
    "llm_breaker_cooldown",
)


@pytest.fixture
def app():
    """暴露 config["app"] 并在测试后精确恢复原值（config 是全局单例，
    残留会污染后续测试 —— 与 test_config.py 的恢复纪律一致）。"""
    a = config["app"]
    saved = {f: getattr(a, f) for f in _HOT_FIELDS}
    yield a
    for f, v in saved.items():
        setattr(a, f, v)


class TestUpdateConfigThinkingTriState:
    """llm_enable_thinking 三态：None（不下发参数）/ True / False。"""

    def test_none_empty_auto_default_all_map_to_none(self, app):
        for raw in (None, "", "  ", "auto", "default", " AUTO "):
            update_config({"llm_enable_thinking": raw})
            assert app.llm_enable_thinking is None, f"raw={raw!r}"

    def test_truthy_family_maps_to_true(self, app):
        for raw in ("true", "1", "yes", "on", "TRUE"):
            update_config({"llm_enable_thinking": raw})
            assert app.llm_enable_thinking is True, f"raw={raw!r}"

    def test_other_strings_map_to_false(self, app):
        for raw in ("false", "0", "no", "off"):
            update_config({"llm_enable_thinking": raw})
            assert app.llm_enable_thinking is False, f"raw={raw!r}"


class TestUpdateConfigRouting:
    """外溢开关真值族解析 + order/internal 字符串透传。"""

    def test_external_fallback_truthy_with_strip(self, app):
        update_config({"llm_external_fallback": " ON "})
        assert app.llm_external_fallback is True

    def test_external_fallback_falsy(self, app):
        for raw in ("false", "0", "off", False):
            update_config({"llm_external_fallback": raw})
            assert app.llm_external_fallback is False, f"raw={raw!r}"

    def test_order_and_internal_passthrough(self, app):
        update_config({
            "llm_fallback_order": "internal,deepseek",
            "llm_internal_providers": "internal",
        })
        assert app.llm_fallback_order == "internal,deepseek"
        assert app.llm_internal_providers == "internal"

    def test_non_string_values_coerced_to_str(self, app):
        update_config({"llm_fallback_order": 123, "llm_internal_providers": 456})
        assert app.llm_fallback_order == "123"
        assert app.llm_internal_providers == "456"


class TestUpdateConfigBreaker:
    """breaker 参数：合法 int 生效、<1 钳到 1、非法回退默认 3/60。"""

    def test_valid_ints_applied(self, app):
        update_config({"llm_breaker_fails": 5, "llm_breaker_cooldown": 120})
        assert app.llm_breaker_fails == 5
        assert app.llm_breaker_cooldown == 120

    def test_below_one_clamped_to_one(self, app):
        update_config({"llm_breaker_fails": 0, "llm_breaker_cooldown": -7})
        assert app.llm_breaker_fails == 1
        assert app.llm_breaker_cooldown == 1

    def test_invalid_falls_back_to_defaults(self, app):
        update_config({"llm_breaker_fails": "abc", "llm_breaker_cooldown": "abc"})
        assert app.llm_breaker_fails == 3
        assert app.llm_breaker_cooldown == 60

    def test_none_falls_back_to_defaults(self, app):
        update_config({"llm_breaker_fails": None, "llm_breaker_cooldown": None})
        assert app.llm_breaker_fails == 3
        assert app.llm_breaker_cooldown == 60


class TestBuildEnvUpdatesBreaker:
    """写入侧 breaker 校验：非法值必须进 errors，不得落盘。"""

    def test_valid_values_reach_env_and_mem(self):
        env, mem, errors, skipped, dropped = _build_env_updates(
            SettingsUpdate(llm_breaker_fails=5, llm_breaker_cooldown=120)
        )
        assert errors == []
        assert env["LLM_BREAKER_FAILS"] == "5"
        assert env["LLM_BREAKER_COOLDOWN"] == "120"
        assert mem["llm_breaker_fails"] == 5
        assert mem["llm_breaker_cooldown"] == 120

    def test_zero_rejected(self):
        env, mem, errors, _, _ = _build_env_updates(
            SettingsUpdate(llm_breaker_fails=0)
        )
        assert any("llm_breaker_fails" in e and ">= 1" in e for e in errors)
        assert "LLM_BREAKER_FAILS" not in env
        assert "llm_breaker_fails" not in mem

    def test_negative_cooldown_rejected(self):
        env, _, errors, _, _ = _build_env_updates(
            SettingsUpdate(llm_breaker_cooldown=-1)
        )
        assert any("llm_breaker_cooldown" in e and ">= 1" in e for e in errors)
        assert "LLM_BREAKER_COOLDOWN" not in env

    def test_non_int_defensive_layer(self):
        """防御层：pydantic 正常会拦下非 int，但函数自身的 int() 兜底
        必须独立成立（model_construct 绕过模型校验直达该分支）。"""
        env, _, errors, _, _ = _build_env_updates(
            SettingsUpdate.model_construct(llm_breaker_fails="abc")
        )
        assert any(
            "llm_breaker_fails" in e and "positive integer" in e for e in errors
        )
        assert "LLM_BREAKER_FAILS" not in env


class TestBuildEnvUpdatesProviderLists:
    """fallback_order / internal_providers 逗号名单校验。"""

    def test_valid_names_normalized(self):
        env, mem, errors, _, _ = _build_env_updates(
            SettingsUpdate(
                llm_fallback_order=" Internal , DeepSeek ",
                llm_internal_providers="internal",
            )
        )
        assert errors == []
        assert env["LLM_FALLBACK_ORDER"] == "internal,deepseek"
        assert env["LLM_INTERNAL_PROVIDERS"] == "internal"
        assert mem["llm_fallback_order"] == "internal,deepseek"

    def test_invalid_name_in_order_rejected(self):
        env, mem, errors, _, _ = _build_env_updates(
            SettingsUpdate(llm_fallback_order="internal,bad name!")
        )
        assert any(
            "llm_fallback_order" in e and "bad name!" in e for e in errors
        )
        assert "LLM_FALLBACK_ORDER" not in env
        assert "llm_fallback_order" not in mem

    def test_single_char_name_in_internal_rejected(self):
        env, _, errors, _, _ = _build_env_updates(
            SettingsUpdate(llm_internal_providers="x")
        )
        assert any("llm_internal_providers" in e for e in errors)
        assert "LLM_INTERNAL_PROVIDERS" not in env


class TestBuildEnvUpdatesOcrSlices:
    """ocr_slices 正整数校验。"""

    def test_valid_value_reaches_env_and_mem(self):
        env, mem, errors, _, _ = _build_env_updates(SettingsUpdate(ocr_slices=4))
        assert errors == []
        assert env["OCR_SLICES"] == "4"
        assert mem["ocr_slices"] == 4

    def test_zero_rejected(self):
        env, _, errors, _, _ = _build_env_updates(SettingsUpdate(ocr_slices=0))
        assert any("ocr_slices" in e and ">= 1" in e for e in errors)
        assert "OCR_SLICES" not in env

    def test_non_int_defensive_layer(self):
        env, _, errors, _, _ = _build_env_updates(
            SettingsUpdate.model_construct(ocr_slices="abc")
        )
        assert any("ocr_slices" in e and "positive integer" in e for e in errors)
        assert "OCR_SLICES" not in env