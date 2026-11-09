"""api/settings/probe.py 边界分支补测。

补全 test_api_settings.py 未触及的错误/回退路径：
- _audit_llm_test 成功与写库失败
- test_provider：非本地 403、掩码 Key 拒绝、SSRF base_url 拒绝、
  model/protocol 覆盖、adapter 成功、各类错误文案映射
- test_feishu：非本地 403、未知模式、app_bot 缺凭据、审计写失败旁路、
  webhook 未配置 URL
"""
from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient


@pytest_asyncio.fixture
async def client(test_db, tmp_path):
    """Settings API 客户端（重定向 config.json + 本地 Host）。"""
    from main import app
    import api.settings as settings_mod

    test_config = tmp_path / "config.json"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings_mod, "_settings_config_path", lambda: test_config)
        mp.setattr("api.settings._config_path", lambda: test_config)
        mp.setattr("config._config_path", lambda: test_config)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
            headers={"Origin": "http://127.0.0.1:8000"},
        ) as c:
            yield c


class _FakeAdapter:
    def __init__(self, exc: Exception | None = None):
        self.exc = exc

    async def chat(self, **kwargs):
        if self.exc is not None:
            raise self.exc
        return {"ok": True}


@pytest.fixture
def _no_real_network(monkeypatch):
    """test_provider 会先打 `GET /v1/models` —— 单测不得发真实网络请求。"""
    import api.settings.probe as probe

    async def _inconclusive(cfg):
        return None, ""

    monkeypatch.setattr(probe, "_probe_models_endpoint", _inconclusive)


async def _set_real_key(client) -> None:
    """写入一个'真实'格式的 deepseek key，使 test_provider 越过未配置分支。"""
    await client.post("/api/settings", json={
        "llm_provider": "deepseek",
        "deepseek_api_key": "sk-real-deepseek-key-123456",
    })


# ─── _audit_llm_test ───────────────────────────────────────────


class TestAuditLlmTest:
    @pytest.mark.asyncio
    async def test_writes_audit_row(self, test_db):
        from api.settings.probe import _audit_llm_test
        await _audit_llm_test("deepseek", "llm_test_ok", "detail-x")
        cur = await test_db.execute(
            "SELECT detail FROM audit_log WHERE action = 'llm_test_ok'"
        )
        row = await cur.fetchone()
        assert row is not None and row[0] == "detail-x"

    @pytest.mark.asyncio
    async def test_swallows_db_failure(self, monkeypatch):
        """写审计失败只告警，不抛异常。"""
        import api.settings.probe as probe

        async def boom():
            raise RuntimeError("db down")

        monkeypatch.setattr(probe, "get_db", boom)
        await probe._audit_llm_test("deepseek", "llm_test_failed", "x")  # 不抛异常


# ─── test_provider ─────────────────────────────────────────────


@pytest.mark.usefixtures("_no_real_network")
class TestProviderProbeBranches:
    @pytest.mark.asyncio
    async def test_non_local_request_rejected(self, test_db, tmp_path):
        from main import app
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://evil.com:8000"
        ) as c:
            r = await c.post("/api/settings/test_provider", json={"provider": "deepseek"})
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_masked_key_rejected(self, client):
        await _set_real_key(client)
        from api.settings import _mask
        masked = _mask("sk-real-deepseek-key-123456")
        r = await client.post("/api/settings/test_provider", json={
            "provider": "deepseek", "api_key": masked,
        })
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert "掩码" in r.json()["reason"]

    @pytest.mark.asyncio
    async def test_private_base_url_rejected(self, client):
        await _set_real_key(client)
        r = await client.post("/api/settings/test_provider", json={
            "provider": "deepseek",
            "api_key": "sk-another-real-key-999999",
            "base_url": "http://127.0.0.1:9999/v1",
        })
        assert r.status_code == 200
        assert r.json()["ok"] is False

    @pytest.mark.asyncio
    async def test_success_with_model_and_protocol_override(self, client, monkeypatch):
        await _set_real_key(client)
        monkeypatch.setattr("llm.adapters.get_adapter", lambda cfg: _FakeAdapter())
        r = await client.post("/api/settings/test_provider", json={
            "provider": "deepseek",
            "api_key": "sk-another-real-key-999999",
            "model": "override-model",
            "protocol": "openai",
        })
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["model"] == "override-model"
        assert "latency_ms" in data

    @pytest.mark.parametrize("exc,kw", [
        (RuntimeError("HTTP 401 unauthorized"), "API Key 无效"),
        (RuntimeError("403 forbidden"), "访问被拒绝"),
        (RuntimeError("request timed out"), "超时"),
        (RuntimeError("dns resolve failure"), "无法连接"),
        (ValueError("weird internal error sk-secret-xyz"), "测试失败"),
    ])
    @pytest.mark.asyncio
    async def test_error_reason_mapping(self, client, monkeypatch, exc, kw):
        await _set_real_key(client)
        monkeypatch.setattr(
            "llm.adapters.get_adapter", lambda cfg: _FakeAdapter(exc=exc)
        )
        r = await client.post("/api/settings/test_provider", json={
            "provider": "deepseek",
            "api_key": "sk-another-real-key-999999",
        })
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is False
        assert kw in data["reason"]


# ─── _probe_models_endpoint（只读 /v1/models 探测） ──────────────


class _FakeModelsResp:
    def __init__(self, status_code: int):
        self.status_code = status_code


class _FakeHttpClient:
    def __init__(self, resp=None, exc: Exception | None = None):
        self.resp = resp
        self.exc = exc
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, headers=None):
        self.calls.append((url, headers or {}))
        if self.exc is not None:
            raise self.exc
        return self.resp


def _cfg(**kw):
    from config import ProviderConfig
    base = dict(
        name="internal", protocol="openai", api_key="k-test",
        base_url="http://gw.internal:8080/v1", model="m-test",
    )
    base.update(kw)
    return ProviderConfig(**base)


class TestModelsProbe:
    """只读探测：200 连通 / 401|403 确定性失败 / 其余回落 chat ping。"""

    @pytest.mark.asyncio
    async def test_200_is_connected(self, monkeypatch):
        import api.settings.probe as probe
        fake = _FakeHttpClient(resp=_FakeModelsResp(200))
        monkeypatch.setattr(probe.httpx, "AsyncClient", lambda **kw: fake)
        ok, reason = await probe._probe_models_endpoint(_cfg())
        assert ok is True and reason == ""
        assert fake.calls[0][0] == "http://gw.internal:8080/v1/models"
        assert fake.calls[0][1]["Authorization"] == "Bearer k-test"

    @pytest.mark.asyncio
    async def test_401_is_definitive_failure(self, monkeypatch):
        import api.settings.probe as probe
        monkeypatch.setattr(
            probe.httpx, "AsyncClient",
            lambda **kw: _FakeHttpClient(resp=_FakeModelsResp(401)),
        )
        ok, reason = await probe._probe_models_endpoint(_cfg())
        assert ok is False and "API Key 无效" in reason
        assert "k-test" not in reason  # 密钥不得随错误文案外泄

    @pytest.mark.asyncio
    async def test_403_is_definitive_failure(self, monkeypatch):
        import api.settings.probe as probe
        monkeypatch.setattr(
            probe.httpx, "AsyncClient",
            lambda **kw: _FakeHttpClient(resp=_FakeModelsResp(403)),
        )
        ok, reason = await probe._probe_models_endpoint(_cfg())
        assert ok is False and "访问被拒绝" in reason

    @pytest.mark.parametrize("status", [404, 405, 500, 502])
    @pytest.mark.asyncio
    async def test_other_status_falls_back(self, monkeypatch, status):
        """网关未实现 /models 或 5xx → 不足以判定，回落 chat ping。"""
        import api.settings.probe as probe
        monkeypatch.setattr(
            probe.httpx, "AsyncClient",
            lambda **kw: _FakeHttpClient(resp=_FakeModelsResp(status)),
        )
        assert await probe._probe_models_endpoint(_cfg()) == (None, "")

    @pytest.mark.asyncio
    async def test_timeout_is_definitive(self, monkeypatch):
        import api.settings.probe as probe
        monkeypatch.setattr(
            probe.httpx, "AsyncClient",
            lambda **kw: _FakeHttpClient(exc=probe.httpx.TimeoutException("t")),
        )
        ok, reason = await probe._probe_models_endpoint(_cfg())
        assert ok is False and "超时" in reason

    @pytest.mark.asyncio
    async def test_connection_error_is_definitive(self, monkeypatch):
        import api.settings.probe as probe
        monkeypatch.setattr(
            probe.httpx, "AsyncClient",
            lambda **kw: _FakeHttpClient(exc=probe.httpx.ConnectError("boom")),
        )
        ok, reason = await probe._probe_models_endpoint(_cfg())
        assert ok is False and "无法连接" in reason

    @pytest.mark.asyncio
    async def test_empty_base_url_skips_probe(self):
        import api.settings.probe as probe
        assert await probe._probe_models_endpoint(_cfg(base_url="")) == (None, "")

    @pytest.mark.asyncio
    async def test_non_openai_protocol_skips_probe(self):
        import api.settings.probe as probe
        cfg = _cfg(protocol="anthropic")
        assert await probe._probe_models_endpoint(cfg) == (None, "")

    def test_models_url_strips_trailing_slash(self):
        from api.settings.probe import _models_probe_url
        assert _models_probe_url("http://gw/x/v1/") == "http://gw/x/v1/models"


# ─── test_feishu ───────────────────────────────────────────────


class TestFeishuProbeBranches:
    @pytest.mark.asyncio
    async def test_non_local_request_rejected(self, test_db):
        from main import app
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://evil.com:8000"
        ) as c:
            r = await c.post("/api/settings/test_feishu", json={})
        assert r.status_code == 403

    @pytest.mark.asyncio
    async def test_unknown_mode(self, client):
        r = await client.post("/api/settings/test_feishu", json={"mode": "carrier-pigeon"})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert "未知模式" in r.json()["reason"]

    @pytest.mark.asyncio
    async def test_app_bot_missing_credentials(self, client):
        r = await client.post("/api/settings/test_feishu", json={"mode": "app_bot"})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert "App ID" in r.json()["reason"]

    @pytest.mark.asyncio
    async def test_app_bot_success_survives_audit_failure(self, client, monkeypatch):
        """app_bot 发送成功但审计写库抛异常 → 仍返回 ok=True（旁路）。"""
        monkeypatch.setattr("core.notify._post_app_bot_sync", lambda *a, **k: (True, ""))
        import api.settings.probe as probe

        async def boom():
            raise RuntimeError("db down")

        monkeypatch.setattr(probe, "get_db", boom)
        r = await client.post("/api/settings/test_feishu", json={
            "mode": "app_bot",
            "app_id": "cli_x",
            "app_secret": "sec-real-value-123",
            "open_id": "ou_1",
        })
        assert r.status_code == 200
        assert r.json()["ok"] is True

    @pytest.mark.asyncio
    async def test_app_bot_business_error_hint(self, client, monkeypatch):
        """app_bot 失败带业务码 → 映射为中文提示。"""
        monkeypatch.setattr(
            "core.notify._post_app_bot_sync",
            lambda *a, **k: (False, "code=230006 something"),
        )
        r = await client.post("/api/settings/test_feishu", json={
            "mode": "app_bot",
            "app_id": "cli_x",
            "app_secret": "sec-real-value-123",
            "open_id": "ou_1",
        })
        assert r.status_code == 200
        assert r.json()["ok"] is False

    @pytest.mark.asyncio
    async def test_webhook_missing_url(self, client):
        r = await client.post("/api/settings/test_feishu", json={"mode": "webhook"})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert "webhook" in r.json()["reason"]

    @pytest.mark.asyncio
    async def test_webhook_success_survives_audit_failure(self, client, monkeypatch):
        import api.settings.probe as probe

        async def boom():
            raise RuntimeError("db down")

        monkeypatch.setattr(probe, "get_db", boom)
        monkeypatch.setattr("core.notify._post_sync", lambda *a, **k: (True, ""))
        r = await client.post("/api/settings/test_feishu", json={
            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/tok-x",
        })
        assert r.status_code == 200
        assert r.json()["ok"] is True
