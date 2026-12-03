"""LLM 混合路由（H1/H2，Round46）：有序 fallback + per-provider 熔断。

设计依据 devlogs/_verify/research_hybrid_routing.md §D（LiteLLM/Portkey/
OpenRouter/Azure model router 的成熟口径）：

- **隐私是硬路由约束**：`allow_external=False` 时 fallback 候选只保留
  `llm_internal_providers` 集合内的 provider —— 受限数据绝不静默外溢
  （fail-closed）。显式 active provider 不被本模块改写。
- **熔断三态**（Fowler）：closed → open（连续失败阈值 / 401·403 立即开）
  → half-open（TTL 到期放**一个**试探，成功闭合、失败重开）。
- **单商保护**：唯一授权候选恒放行（lone deployment 不被错误率熔断，
  否则整组全灭）。
- 每跳 fallback 由调用方（llm/client.py）写 `llm_fallback` 链式审计。

本模块不 import llm.client / api.jobs（避免环）；db 与脱敏函数 lazy import。
"""
import logging
import re
import time

from config import config

logger = logging.getLogger(__name__)


def _internal_set() -> set[str]:
    raw = getattr(config["app"], "llm_internal_providers", "internal") or ""
    return {n.strip().lower() for n in raw.split(",") if n.strip()}


def fallback_candidates(active: str, allow_external: bool) -> list[str]:
    """有序 fallback 候选链（不含 active 自身）。

    链 = llm_fallback_order（空 ⇒ 注册表顺序）；过滤：已注册、api_key
    非空、≠active；allow_external=False 时剔除非内部集合成员。
    """
    providers = config["providers"]
    raw = (getattr(config["app"], "llm_fallback_order", "") or "").strip()
    names = (
        [n.strip().lower() for n in raw.split(",") if n.strip()]
        if raw else list(providers)
    )
    internal = _internal_set()
    out: list[str] = []
    seen: set[str] = set()
    for name in names:
        if name in seen or name == active or name not in providers:
            continue
        if not providers[name].api_key:
            continue
        if not allow_external and name not in internal:
            continue
        seen.add(name)
        out.append(name)
    return out


async def job_allows_external(job_id: str | None) -> bool:
    """任务级外溢授权：jobs.allow_external（NULL/查无 ⇒ 跟随全局开关）。

    查询失败 ⇒ False（fail-closed：宁可页失败也不在不确定时外发）。
    """
    if not job_id:
        return bool(config["app"].llm_external_fallback)
    try:
        from db.client import get_db
        db = await get_db()
        async with db.execute(
            "SELECT allow_external FROM jobs WHERE id = ?", (job_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None or row[0] is None:
            return bool(config["app"].llm_external_fallback)
        return bool(row[0])
    except Exception as e:  # noqa: BLE001 — 授权不确定时按拒绝处理
        logger.warning(f"allow_external lookup failed (fail-closed): {e}")
        return False


_AUTH_TEXT_RE = re.compile(
    r"\b401\b|\b403\b|unauthorized|forbidden|authentication"
    r"|invalid api key|invalid_api_key|permission denied",
    re.IGNORECASE,
)


def is_auth_failure(exc: BaseException) -> bool:
    """401/403 类凭据/权限故障 ⇒ 熔断立即 open（重试无意义）。

    结构化状态码优先，文本兜底（与 llm.client.is_config_error 同纪律）。
    400（请求非法）**不算**健康问题，不在此列。
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        try:
            return int(status) in (401, 403)
        except (TypeError, ValueError):
            pass
    return bool(_AUTH_TEXT_RE.search(str(exc)))


class Breaker:
    """per-provider 熔断器（模块级单例 `breaker`）。

    纯同步方法、无 await —— asyncio 单线程下无需锁。
    参数每次读 config（支持 /api/settings 热更新）。
    """

    def __init__(self) -> None:
        self._states: dict[str, dict] = {}

    def _get(self, name: str) -> dict:
        st = self._states.get(name)
        if st is None:
            st = {"state": "closed", "fails": 0,
                  "open_until": 0.0, "probe": False}
            self._states[name] = st
        return st

    def allow(self, name: str, lone: bool = False) -> bool:
        """是否放行一次请求。lone=True（唯一授权候选）恒放行。"""
        if lone:
            return True
        st = self._get(name)
        if st["state"] == "closed":
            return True
        if st["state"] == "open":
            if time.time() < st["open_until"]:
                return False
            st["state"] = "half_open"
            st["probe"] = False
        # half_open：只放一个试探请求
        if st["probe"]:
            return False
        st["probe"] = True
        return True

    def record_success(self, name: str) -> None:
        st = self._get(name)
        st.update(state="closed", fails=0, open_until=0.0, probe=False)

    def record_failure(self, name: str, auth: bool = False) -> None:
        """记一次失败。auth=True（401/403）或 half-open 试探失败 ⇒ 立即 open。"""
        st = self._get(name)
        cooldown = max(1, int(config["app"].llm_breaker_cooldown))
        threshold = max(1, int(config["app"].llm_breaker_fails))
        st["fails"] += 1
        st["probe"] = False
        if auth or st["state"] == "half_open" or st["fails"] >= threshold:
            st["state"] = "open"
            st["open_until"] = time.time() + cooldown
            logger.warning(
                f"LLM breaker OPEN for provider '{name}' "
                f"(fails={st['fails']}, auth={auth}, cooldown={cooldown}s)"
            )

    def snapshot(self) -> dict:
        """健康自述（纯名字/状态/计数，不含端点/模型名）。"""
        now = time.time()
        return {
            name: {
                "state": st["state"],
                "fails": st["fails"],
                "open_remaining_s": (
                    max(0, round(st["open_until"] - now))
                    if st["state"] == "open" else 0
                ),
            }
            for name, st in self._states.items()
        }


#: 进程级单例 —— 熔断状态跨 job 共享（provider 健康是进程级事实）。
breaker = Breaker()


async def audit_fallback(job_id: str, src: str, dst: str, err: BaseException) -> None:
    """每跳 fallback 前写链式审计（best-effort，与 _record_llm_call 同纪律）。

    detail 只含 provider 名 + 异常类型 + 脱敏摘要，不写端点/模型名。
    """
    try:
        from db.client import get_db
        from db.audit import insert_audit
        from core.pipeline import db_lock
        from llm.client import _mask_secrets
        reason = _mask_secrets(f"{type(err).__name__}: {err}")[:150]
        db = await get_db()
        async with db_lock:
            await insert_audit(
                db, job_id, "llm_fallback",
                detail=f"from={src} to={dst} reason={reason}",
                operator="pipeline",
            )
            await db.commit()
    except Exception as e:  # noqa: BLE001 — 审计失败不打断管线
        logger.warning(f"llm_fallback audit failed (non-fatal): {e}")