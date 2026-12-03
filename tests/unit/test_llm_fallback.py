"""H5：LLM 混合路由集成测试 — `_chat_result` 薄包装（H1/H2）。

adapter 层 mock（OpenAIAdapter.chat 按 provider_name 分发），其余走真实
路径：单 provider 重试环 / llm_call_audit 落库 / llm_fallback 链式审计 /
任务级授权查询 / 熔断。规格：research_hybrid_routing.md §D H1/H2。

锁定语义：
  1. 授权时内部失败 ⇒ 有序 fallback 外云成功，每跳 llm_fallback 审计，
     两 provider 各自 llm_call_audit（失败/成功各留痕）；
  2. 未授权 ⇒ 绝不外溢（fail-closed），原异常上抛；
  3. 任务级 0 覆盖全局 on；NULL 跟随全局；
  4. 全链耗尽 ⇒ LLMConfigError **类型保留**（stage2 job 级早停不破坏）；
  5. 无 job ctx（ad-hoc/健康探测）⇒ 不路由，旧行为；
  6. open 熔断候选被跳过；lone 候选受保护恒放行。
"""
import pytest

from config import ProviderConfig, config
from llm import router
from llm.adapters.base import ChatResult
from llm.client import LLMClient, LLMConfigError


def _pc(name: str) -> ProviderConfig:
    return ProviderConfig(
        name=name, protocol="openai", api_key=f"k-{name}",
        base_url="http://127.0.0.1:9/v1", model=f"m-{name}",
    )


@pytest.fixture
def routing_env(test_db, monkeypatch):
    provs = {n: _pc(n) for n in ("internal", "siliconflow", "deepseek")}
    monkeypatch.setitem(config, "providers", provs)
    app = config["app"]
    monkeypatch.setattr(app, "llm_provider", "internal")
    monkeypatch.setattr(app, "llm_external_fallback", False)
    monkeypatch.setattr(app, "llm_fallback_order", "siliconflow,deepseek")
    monkeypatch.setattr(app, "llm_internal_providers", "internal")
    monkeypatch.setattr(app, "llm_breaker_fails", 3)
    monkeypatch.setattr(app, "llm_breaker_cooldown", 60)
    # 进程级熔断单例换成测试实例，避免跨测试/跨套件状态污染
    monkeypatch.setattr(router, "breaker", router.Breaker())
    yield test_db
    # db_lock 跨 loop 残留重置（与 test_pipeline.pipeline_db 同款纪律）
    import core.pipeline as p_mod
    p_mod.db_lock._loop = None
    p_mod.db_lock._waiters = None
    p_mod.db_lock._locked = False


def _patch_adapters(monkeypatch, behavior: dict) -> list[str]:
    """按 provider_name 分发：Exception ⇒ raise；ChatResult ⇒ 返回。"""
    from llm.adapters.openai_adapter import OpenAIAdapter
    calls: list[str] = []

    async def fake_chat(self, **kwargs):
        calls.append(self.provider_name)
        act = behavior[self.provider_name]
        if isinstance(act, Exception):
            raise act
        return act

    monkeypatch.setattr(OpenAIAdapter, "chat", fake_chat)
    return calls


async def _insert_job(db, job_id="j-route", allow_external=None):
    await db.execute(
        "INSERT INTO jobs (id, filename, status, pdf_path, allow_external) "
        "VALUES (?, 't.pdf', 'analyzing', '/tmp/t.pdf', ?)",
        (job_id, allow_external),
    )
    await db.commit()
    return job_id


async def _audit_actions(db, job_id, action):
    cur = await db.execute(
        "SELECT detail FROM audit_log WHERE job_id = ? AND action = ?",
        (job_id, action),
    )
    return [r["detail"] for r in await cur.fetchall()]


async def _llm_calls(db, job_id):
    cur = await db.execute(
        "SELECT provider, success FROM llm_call_audit WHERE job_id = ? "
        "ORDER BY id", (job_id,),
    )
    return [(r["provider"], r["success"]) for r in await cur.fetchall()]


_CTX = {"job_id": "j-route", "page": 1, "stage": "page_analysis"}
_TIMEOUT = TimeoutError("internal gateway read timeout")


class TestAuthorizedFallback:
    @pytest.mark.asyncio
    async def test_fallback_success_with_full_audit_trail(
            self, routing_env, monkeypatch):
        db = routing_env
        await _insert_job(db, allow_external=1)  # 全局 off，任务级显式授权
        calls = _patch_adapters(monkeypatch, {
            "internal": _TIMEOUT,
            "siliconflow": ChatResult(content="ok-sf"),
        })
        res = await LLMClient("internal")._chat_result(
            "sys", "user", retries=1, audit_ctx=dict(_CTX))
        assert res.content == "ok-sf"
        assert calls == ["internal", "siliconflow"]
        # 每跳链式审计：from/to/reason，不含端点/模型名
        fo = await _audit_actions(db, "j-route", "llm_fallback")
        assert len(fo) == 1
        assert "from=internal" in fo[0] and "to=siliconflow" in fo[0]
        assert "m-internal" not in fo[0] and "127.0.0.1" not in fo[0]
        # 两 provider 各自 llm_call_audit：internal 失败 + siliconflow 成功
        assert await _llm_calls(db, "j-route") == [
            ("internal", 0), ("siliconflow", 1),
        ]
        # 成功后熔断闭合、内部失败计数留痕
        snap = router.breaker.snapshot()
        assert snap["siliconflow"]["state"] == "closed"
        assert snap["internal"]["fails"] == 1

    @pytest.mark.asyncio
    async def test_null_follows_global_on(self, routing_env, monkeypatch):
        db = routing_env
        monkeypatch.setattr(config["app"], "llm_external_fallback", True)
        await _insert_job(db, allow_external=None)
        calls = _patch_adapters(monkeypatch, {
            "internal": _TIMEOUT,
            "siliconflow": ChatResult(content="ok"),
        })
        res = await LLMClient("internal")._chat_result(
            "sys", "user", retries=1, audit_ctx=dict(_CTX))
        assert res.content == "ok"
        assert calls == ["internal", "siliconflow"]


class TestFailClosed:
    @pytest.mark.asyncio
    async def test_unauthorized_never_leaks_external(
            self, routing_env, monkeypatch):
        db = routing_env
        await _insert_job(db, allow_external=None)  # 全局 off
        calls = _patch_adapters(monkeypatch, {
            "internal": _TIMEOUT,
            "siliconflow": ChatResult(content="should-not-happen"),
        })
        with pytest.raises(RuntimeError):
            await LLMClient("internal")._chat_result(
                "sys", "user", retries=1, audit_ctx=dict(_CTX))
        assert calls == ["internal"]  # 外云 adapter 从未被调用
        assert await _audit_actions(db, "j-route", "llm_fallback") == []
        assert await _llm_calls(db, "j-route") == [("internal", 0)]

    @pytest.mark.asyncio
    async def test_job_deny_overrides_global_on(
            self, routing_env, monkeypatch):
        db = routing_env
        monkeypatch.setattr(config["app"], "llm_external_fallback", True)
        await _insert_job(db, allow_external=0)
        calls = _patch_adapters(monkeypatch, {
            "internal": _TIMEOUT,
            "siliconflow": ChatResult(content="no"),
        })
        with pytest.raises(RuntimeError):
            await LLMClient("internal")._chat_result(
                "sys", "user", retries=1, audit_ctx=dict(_CTX))
        assert calls == ["internal"]

    @pytest.mark.asyncio
    async def test_no_job_ctx_keeps_legacy_behavior(
            self, routing_env, monkeypatch):
        """ad-hoc / 健康探测（无 audit_ctx.job_id）不路由。"""
        calls = _patch_adapters(monkeypatch, {
            "internal": _TIMEOUT,
            "siliconflow": ChatResult(content="no"),
        })
        with pytest.raises(RuntimeError):
            await LLMClient("internal")._chat_result("sys", "user", retries=1)
        assert calls == ["internal"]


class TestErrorSemantics:
    @pytest.mark.asyncio
    async def test_config_error_type_preserved_when_chain_exhausted(
            self, routing_env, monkeypatch):
        """全链 401/403 ⇒ 最后异常仍是 LLMConfigError（stage2 早停判据）。"""
        db = routing_env
        await _insert_job(db, allow_external=1)
        calls = _patch_adapters(monkeypatch, {
            "internal": RuntimeError("401 unauthorized"),
            "siliconflow": RuntimeError("403 forbidden"),
            "deepseek": RuntimeError("401 unauthorized"),
        })
        with pytest.raises(LLMConfigError):
            await LLMClient("internal")._chat_result(
                "sys", "user", retries=1, audit_ctx=dict(_CTX))
        assert calls == ["internal", "siliconflow", "deepseek"]
        # 凭据故障 ⇒ 三个 provider 熔断全部立即 open
        snap = router.breaker.snapshot()
        assert all(
            snap[n]["state"] == "open"
            for n in ("internal", "siliconflow", "deepseek")
        )
        fo = await _audit_actions(db, "j-route", "llm_fallback")
        assert len(fo) == 2  # 每跳各一条


class TestBreakerRouting:
    @pytest.mark.asyncio
    async def test_open_candidate_skipped(self, routing_env, monkeypatch):
        db = routing_env
        await _insert_job(db, allow_external=1)
        router.breaker.record_failure("siliconflow", auth=True)  # open
        calls = _patch_adapters(monkeypatch, {
            "internal": _TIMEOUT,
            "siliconflow": ChatResult(content="must-skip"),
            "deepseek": ChatResult(content="ok-ds"),
        })
        res = await LLMClient("internal")._chat_result(
            "sys", "user", retries=1, audit_ctx=dict(_CTX))
        assert res.content == "ok-ds"
        assert calls == ["internal", "deepseek"]
        fo = await _audit_actions(db, "j-route", "llm_fallback")
        assert len(fo) == 1 and "to=deepseek" in fo[0]

    @pytest.mark.asyncio
    async def test_lone_candidate_protected_from_breaker(
            self, routing_env, monkeypatch):
        """唯一授权候选即使 open 也放行（lone 保护，防整组全灭）。"""
        db = routing_env
        monkeypatch.setattr(config["app"], "llm_fallback_order", "siliconflow")
        await _insert_job(db, allow_external=1)
        router.breaker.record_failure("siliconflow", auth=True)
        calls = _patch_adapters(monkeypatch, {
            "internal": _TIMEOUT,
            "siliconflow": ChatResult(content="ok-probe"),
        })
        res = await LLMClient("internal")._chat_result(
            "sys", "user", retries=1, audit_ctx=dict(_CTX))
        assert res.content == "ok-probe"
        assert calls == ["internal", "siliconflow"]
        assert router.breaker.snapshot()["siliconflow"]["state"] == "closed"