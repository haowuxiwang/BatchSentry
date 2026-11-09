"""内部模型支持护栏：思考开关（extra_body） + Anthropic base_url 归一化。

背景（实测 2026-11-04，内网 vLLM 网关）：
  - OpenAI SDK 必须把 `chat_template_kwargs` 放进 `extra_body`，否则静默忽略；
  - Anthropic SDK 自己在 base_url 后拼 `/v1/messages`，而设置页习惯填 `.../v1`
    ⇒ `/v1/v1/messages` 404。
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from config import ProviderConfig, _env_tristate, config
from llm.adapters.openai_adapter import OpenAIAdapter


def _cfg(**kw):
    return ProviderConfig(
        name=kw.get("name", "internal"),
        protocol=kw.get("protocol", "openai"),
        api_key=kw.get("api_key", "sk-test"),
        base_url=kw.get("base_url", "http://gw:8080/v1"),
        model=kw.get("model", "qwen-test"),
    )


def _fake_resp(content="ok"):
    resp = MagicMock()
    resp.choices = [MagicMock(message=MagicMock(content=content), finish_reason="stop")]
    resp.usage = MagicMock(prompt_tokens=1, completion_tokens=1, total_tokens=2)
    return resp


class TestThinkingToggle:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag,expected", [(True, True), (False, False)])
    async def test_extra_body_carries_switch(self, monkeypatch, flag, expected):
        monkeypatch.setattr(config["app"], "llm_enable_thinking", flag)
        adapter = OpenAIAdapter(_cfg())
        adapter.client.chat.completions.create = AsyncMock(return_value=_fake_resp())
        await adapter.chat("sys", "user")
        kw = adapter.client.chat.completions.create.await_args.kwargs
        assert kw["extra_body"] == {
            "chat_template_kwargs": {"enable_thinking": expected}
        }

    @pytest.mark.asyncio
    async def test_external_provider_never_gets_private_extension(self, monkeypatch):
        """对抗审查：vLLM 私有字段不得发给公网厂商（会 400），即使全局开关为 True。"""
        monkeypatch.setattr(config["app"], "llm_enable_thinking", True)
        adapter = OpenAIAdapter(_cfg(name="deepseek"))
        adapter.client.chat.completions.create = AsyncMock(return_value=_fake_resp())
        await adapter.chat("sys", "user")
        kw = adapter.client.chat.completions.create.await_args.kw
        assert "extra_body" not in kw

    @pytest.mark.asyncio
    async def test_auto_does_not_send_extra_body(self, monkeypatch):
        """None = auto：不得给真实 OpenAI/云厂商塞未知字段（会 400）。"""
        monkeypatch.setattr(config["app"], "llm_enable_thinking", None)
        adapter = OpenAIAdapter(_cfg())
        adapter.client.chat.completions.create = AsyncMock(return_value=_fake_resp())
        await adapter.chat("sys", "user")
        kw = adapter.client.chat.completions.create.await_args.kwargs
        assert "extra_body" not in kw


class TestSettingsWhitelist:
    """设置页边界：只接受 true/false/auto，非法串不得静默落盘。"""

    def _build(self, req):
        from api.settings.write import SettingsUpdate, _build_env_updates

        return _build_env_updates(SettingsUpdate(**req))

    def test_valid_values_are_persisted(self):
        for raw in ("true", "false", "auto"):
            env, mem, errors, *_ = self._build({"llm_enable_thinking": raw})
            assert env["LLM_ENABLE_THINKING"] == raw
            assert mem["llm_enable_thinking"] == raw
            assert errors == []

    def test_invalid_value_is_rejected_with_message(self):
        env, _mem, errors, *_ = self._build({"llm_enable_thinking": "yes please"})
        assert "LLM_ENABLE_THINKING" not in env
        assert any("llm_enable_thinking" in e for e in errors)


class TestEnvTristate:
    @pytest.mark.parametrize("raw,expected", [
        ("", None), ("auto", None), ("1", True), ("true", True),
        ("0", False), ("false", False), ("bogus", None),
    ])
    def test_parse(self, monkeypatch, raw, expected):
        monkeypatch.setenv("X_TRISTATE", raw)
        assert _env_tristate("X_TRISTATE") is expected


def _capture_anthropic_base_url(monkeypatch, base_url: str):
    """构造 adapter 并返回 AsyncAnthropic 收到的 base_url。

    ⚠️ adapter 在 `__init__` 里**局部导入** `AsyncAnthropic`（SDK 可选依赖），
    所以要 patch 上游 `anthropic` 模块的属性，而不是本模块的全局名。
    """
    import anthropic
    from llm.adapters import anthropic_adapter

    captured = {}

    class FakeClient:
        def __init__(self, **kw):
            captured.update(kw)

    monkeypatch.setattr(anthropic, "AsyncAnthropic", FakeClient)
    anthropic_adapter.AnthropicAdapter(_cfg(protocol="anthropic", base_url=base_url))
    return captured["base_url"]


class TestAnthropicBaseUrl:
    def test_trailing_v1_is_stripped(self, monkeypatch):
        """Anthropic SDK 自带 /v1/messages ⇒ 配置里的 /v1 必须剥离。"""
        assert _capture_anthropic_base_url(monkeypatch, "http://gw:8080/v1") == "http://gw:8080"

    def test_custom_prefix_is_preserved(self, monkeypatch):
        got = _capture_anthropic_base_url(monkeypatch, "https://proxy/anthropic")
        assert got == "https://proxy/anthropic"

    def test_empty_base_url_stays_none(self, monkeypatch):
        assert _capture_anthropic_base_url(monkeypatch, "") is None
