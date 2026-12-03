"""H5：llm/router 单元测试 — fallback 候选过滤 + 熔断三态 + 授权判定。

规格：devlogs/_verify/research_hybrid_routing.md §D H1/H2。
锁定成熟口径（LiteLLM/Portkey/OpenRouter/Azure model router）：
  1. 隐私是硬路由约束：未授权时候选只保留内部集合（fail-closed）；
  2. 有序 fallback：llm_fallback_order 优先，空则注册表顺序；
  3. 熔断三态：N 次失败开 / 401·403 立即开 / TTL 后 half-open 单试探；
  4. lone 保护：唯一授权候选恒放行（单商不被错误率熔断全灭）；
  5. 任务级授权：NULL 跟随全局，显式 1/0 覆盖全局，查询失败按拒绝。
"""
import types

import pytest

from config import ProviderConfig, config
from llm import router


def _pc(name: str, key: str = "k") -> ProviderConfig:
    return ProviderConfig(
        name=name, protocol="openai", api_key=key,
        base_url="http://127.0.0.1:9/v1", model="m",
    )


@pytest.fixture
def fake_providers(monkeypatch):
    """隔离注册表 + 路由参数（不依赖真实 config.json 凭据）。"""
    provs = {
        "internal": _pc("internal"),
        "siliconflow": _pc("siliconflow"),
        "deepseek": _pc("deepseek"),
        "nokey": _pc("nokey", key=""),
    }
    monkeypatch.setitem(config, "providers", provs)
    app = config["app"]
    monkeypatch.setattr(app, "llm_fallback_order", "")
    monkeypatch.setattr(app, "llm_internal_providers", "internal")
    monkeypatch.setattr(app, "llm_external_fallback", False)
    monkeypatch.setattr(app, "llm_breaker_fails", 3)
    monkeypatch.setattr(app, "llm_breaker_cooldown", 60)
    return provs


# ─── 1. fallback_candidates ──────────────────────────────────────


class TestFallbackCandidates:
    def test_fail_closed_by_default(self, fake_providers):
        """未授权：外部 provider 一律剔除，内部只有 active 自己 ⇒ 空链。"""
        assert router.fallback_candidates("internal", False) == []

    def test_authorized_includes_external_in_registry_order(self, fake_providers):
        assert router.fallback_candidates("internal", True) == [
            "siliconflow", "deepseek",
        ]

    def test_explicit_order_wins(self, fake_providers, monkeypatch):
        monkeypatch.setattr(
            config["app"], "llm_fallback_order", "deepseek, siliconflow")
        assert router.fallback_candidates("internal", True) == [
            "deepseek", "siliconflow",
        ]

    def test_filters_active_unregistered_nokey_and_dedup(
            self, fake_providers, monkeypatch):
        monkeypatch.setattr(
            config["app"], "llm_fallback_order",
            "deepseek,deepseek,ghost,internal,nokey",
        )
        assert router.fallback_candidates("internal", True) == ["deepseek"]

    def test_internal_set_is_configurable(self, fake_providers, monkeypatch):
        """数据驻留集合可扩：siliconflow 声明为内部后未授权也可作候选。"""
        monkeypatch.setattr(
            config["app"], "llm_internal_providers", "internal,siliconflow")
        assert router.fallback_candidates("internal", False) == ["siliconflow"]

    def test_external_active_not_rewritten(self, fake_providers):
        """显式 active=外云不被改写；未授权时候选仍只回内部。"""
        assert router.fallback_candidates("siliconflow", False) == ["internal"]


# ─── 2. is_auth_failure ──────────────────────────────────────────


class TestIsAuthFailure:
    @pytest.mark.parametrize("status,expected", [
        (401, True), (403, True), (400, False), (429, False), (500, False),
    ])
    def test_structured_status_first(self, status, expected):
        exc = RuntimeError("some opaque message")
        exc.status_code = status
        assert router.is_auth_failure(exc) is expected

    def test_response_status_fallback(self):
        exc = RuntimeError("opaque")
        exc.response = types.SimpleNamespace(status_code=403)
        assert router.is_auth_failure(exc) is True

    def test_text_fallback_word_boundary(self):
        assert router.is_auth_failure(RuntimeError("401 Unauthorized")) is True
        # #143 同款反例：限流文案里的 "40000" 不得命中 401/403/400
        assert router.is_auth_failure(
            RuntimeError("429 Rate limit reached, Limit 40000")) is False
        assert router.is_auth_failure(
            RuntimeError("invalid literal for int()")) is False


# ─── 3. Breaker 三态 ─────────────────────────────────────────────


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(router, "time", types.SimpleNamespace(time=lambda: now[0]))
    return now


class TestBreaker:
    def test_threshold_opens_after_n_fails(self, fake_providers, clock):
        b = router.Breaker()
        assert b.allow("p") is True
        b.record_failure("p")
        b.record_failure("p")
        assert b.allow("p") is True  # 2 < 3，仍 closed
        b.record_failure("p")
        assert b.allow("p") is False  # 第 3 次 ⇒ open

    def test_auth_failure_opens_immediately(self, fake_providers, clock):
        b = router.Breaker()
        b.record_failure("p", auth=True)
        assert b.allow("p") is False

    def test_half_open_single_probe_then_close(self, fake_providers, clock):
        b = router.Breaker()
        b.record_failure("p", auth=True)
        clock[0] += 61  # TTL 到期
        assert b.allow("p") is True   # half-open 放一个试探
        assert b.allow("p") is False  # 第二个不放
        b.record_success("p")
        assert b.allow("p") is True   # 试探成功 ⇒ closed
        assert b.snapshot()["p"]["state"] == "closed"

    def test_half_open_probe_failure_reopens(self, fake_providers, clock):
        b = router.Breaker()
        b.record_failure("p", auth=True)
        clock[0] += 61
        assert b.allow("p") is True
        b.record_failure("p")  # 试探失败 ⇒ 重开 + 重置 TTL
        assert b.allow("p") is False
        clock[0] += 61
        assert b.allow("p") is True  # 新 TTL 到期再放试探

    def test_lone_candidate_always_allowed(self, fake_providers, clock):
        b = router.Breaker()
        b.record_failure("p", auth=True)
        assert b.allow("p") is False
        assert b.allow("p", lone=True) is True

    def test_success_resets_fail_counter(self, fake_providers, clock):
        b = router.Breaker()
        b.record_failure("p")
        b.record_failure("p")
        b.record_success("p")
        b.record_failure("p")
        assert b.allow("p") is True  # 计数已清零，1 < 3

    def test_snapshot_only_names_states_counts(self, fake_providers, clock):
        b = router.Breaker()
        b.record_failure("p", auth=True)
        snap = b.snapshot()
        assert set(snap) == {"p"}
        assert set(snap["p"]) == {"state", "fails", "open_remaining_s"}
        assert snap["p"]["state"] == "open"
        assert snap["p"]["open_remaining_s"] == 60


# ─── 4. job_allows_external（真实 SQLite）────────────────────────


async def _insert(db, job_id, allow_external=None):
    await db.execute(
        "INSERT INTO jobs (id, filename, status, pdf_path, allow_external) "
        "VALUES (?, 't.pdf', 'pending', '/tmp/t.pdf', ?)",
        (job_id, allow_external),
    )
    await db.commit()


class TestJobAllowsExternal:
    @pytest.mark.asyncio
    async def test_null_follows_global(self, test_db, fake_providers, monkeypatch):
        await _insert(test_db, "j-null", None)
        assert await router.job_allows_external("j-null") is False
        monkeypatch.setattr(config["app"], "llm_external_fallback", True)
        assert await router.job_allows_external("j-null") is True

    @pytest.mark.asyncio
    async def test_explicit_grant_overrides_global_off(
            self, test_db, fake_providers):
        await _insert(test_db, "j-yes", 1)
        assert await router.job_allows_external("j-yes") is True

    @pytest.mark.asyncio
    async def test_explicit_deny_overrides_global_on(
            self, test_db, fake_providers, monkeypatch):
        monkeypatch.setattr(config["app"], "llm_external_fallback", True)
        await _insert(test_db, "j-no", 0)
        assert await router.job_allows_external("j-no") is False

    @pytest.mark.asyncio
    async def test_missing_job_and_no_job_follow_global(
            self, test_db, fake_providers):
        assert await router.job_allows_external("ghost") is False
        assert await router.job_allows_external(None) is False

    @pytest.mark.asyncio
    async def test_lookup_failure_is_fail_closed(
            self, test_db, fake_providers, monkeypatch):
        monkeypatch.setattr(config["app"], "llm_external_fallback", True)

        async def _boom():
            raise RuntimeError("db gone")

        import db.client as db_mod
        monkeypatch.setattr(db_mod, "get_db", _boom)
        assert await router.job_allows_external("j-any") is False