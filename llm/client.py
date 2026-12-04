"""LLM client — provider-agnostic, routes through protocol adapters.

The client owns retry/backoff, JSON parsing, and token-usage logging. The
adapter owns the wire-format translation (OpenAI Chat Completions vs
Anthropic Messages). Adding a new provider requires only a config entry —
no code changes here.

Backward compatibility: existing code that reads `client.client` (the raw
AsyncOpenAI instance) or `client.provider` / `client.model` continues to
work for OpenAI-protocol providers. For Anthropic providers, `client.client`
will be the AsyncAnthropic instance instead — callers that only need to
send chat requests should use `client.chat()` / `client.chat_json()`.
"""
import asyncio
import hashlib
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from config import config, dev_config_credential_hint
from llm.adapters import get_adapter
from llm.adapters.base import ContentInput, FINISH_LENGTH, append_text_part

if TYPE_CHECKING:
    from llm.adapters.base import ChatResult

logger = logging.getLogger(__name__)


# ── 判定产出的**采样温度单一真值**
# GMP 判定要求**可复现**：同一份记录两次审核必须得到同一结论。此前页面分析 /
# 跨页语义检查用 temperature=0.1，采样随机性逐页累积成整份记录的 findings 条数
# 漂移（实测同输入两次 41 vs 51，+24%，见 docs/TODO.md 0-15）。greedy 解码（0.0）
# 是结构化抽取 / 合规判定的标准做法：既去掉运行间方差，也让输出落在模型的最高
# 概率路径上。
#
# ⚠️ 不要为“提高召回”把它调高：方差会回来。要提召回应改提示/规则，而不是引入
# 采样噪声。守卫：tests/unit/test_llm_determinism.py
DETERMINISTIC_TEMPERATURE = 0.0


# ── 「配置级故障」判据的**单一来源**（#127 / #143）─────────────────────
# 判为配置级 = 问题在凭据 / 权限 / 请求本身：重试无意义，**且同一进程内
# 每次调用都会以同样方式失败**（调用方据此做 job 级早停）。
#
# 两级判据，**顺序不可颠倒**：
#
# 1) **结构化（优先）**：直接用 SDK 异常自带的 `status_code`。HTTP 层已经
#    给出了权威答案，再去猜错误文本必然误判。实测反例（#143）：
#    限流 `429 Rate limit reached … Limit 40000` 的错误串里恰好含 "400"，
#    子串判据把它读成"请求非法" ⇒ 整份文档早停 + 提示"请检查 API Key"，
#    而用户遇到的只是一次本可自愈的限流。
#
# 2) **文本兜底（仅当拿不到状态码）**：包装层可能只抛
#    `RuntimeError("401 unauthorized")`。此时才退回文本判据，且：
#    - 状态码一律带 `\b` 词边界（裸 "400" 会命中 "40000"）；
#    - **不用裸 `invalid`** —— 它会命中本地
#      `ValueError("invalid literal for int()")`，把代码缺陷报成凭据故障。
_CONFIG_ERROR_STATUS = frozenset({400, 401, 403})
_CONFIG_ERROR_KEYWORDS = (
    r"\b400\b", r"\b401\b", r"\b403\b",
    r"authentication", r"unauthorized", r"forbidden", r"bad request",
    r"invalid api key", r"invalid_api_key", r"invalid token",
    r"invalid key", r"incorrect api key",
    r"permission denied", r"insufficient permission",
)

# 本地编程错误类型：由本项目代码抛出，与凭据/权限无关，且**必然可复现**。
# 这类异常连文本判据都不该走 —— 否则 `KeyError("invalid key: 'choices'")`
# 这种"字典里没有 choices 键"的代码缺陷会被报成"API Key 无效"。
# ⚠️ 不含 RuntimeError / ConnectionError / OSError：包装层可能用它们承载
# 传输与鉴权错误，正是文本兜底要覆盖的场景。
_LOCAL_PROGRAMMING_ERRORS = (
    ValueError, TypeError, LookupError, AttributeError,
    ArithmeticError, NameError,
)


def is_config_error(exc: BaseException) -> bool:
    """配置级故障判定 —— 全局**唯一入口**（#127 / #143）。

    返回 True 才允许提升为 job 级原因并早停；返回 False 的异常一律按
    "可重试 / 页级失败"处理，不再给出"请检查 API Key"这类与真实原因
    不符的处置建议。

    判据顺序（结构化 → 文本）与其理由见上方常量区的注释。
    """
    if isinstance(exc, _LOCAL_PROGRAMMING_ERRORS):
        return False
    status = getattr(exc, "status_code", None)
    if status is None:
        # 部分 SDK / 包装层把状态码放在 response 上（httpx.Response）。
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        try:
            return int(status) in _CONFIG_ERROR_STATUS
        except (TypeError, ValueError):
            pass  # 非数值状态码（少见）→ 落回文本兜底
    err = str(exc).lower()
    return any(re.search(kw, err) for kw in _CONFIG_ERROR_KEYWORDS)


class LLMConfigError(RuntimeError):
    """LLM 配置级故障：凭据无效/过期、权限不足、请求非法。

    重试无用 —— 调用方应据此**早停**，并把原因提升到 job 级，
    而不是把它降级成一堆互不相关的页面级失败。

    为什么需要这个类型（#127 根因）：此前只抛字符串化的
    ``RuntimeError("LLM call failed (non-retryable)...")``，Stage 2 只能
    走通用 ``except Exception`` 分支，把"整份文档都分析不了"记成"某几页
    失败"；``jobs.error_message`` 保持 NULL，前端在 partial_review 下无因
    可显，最终呈现为**绿点 + 0 条 finding**，与"记录确实无异常"不可区分。

    继承 ``RuntimeError``：既有 ``except RuntimeError`` 调用方与测试的
    行为完全不变，新增的只是"可被判别的子类"。
    """


# 密钥脱敏，防止 SDK 异常消息把鉴权头/URL 里的密钥带回日志与
# llm_call_audit.error（对抗审查：此前错误串原样落库，密钥可能随异常
# 消息泄露到 error.log / audit 表）。
#
# 覆盖四类凭据模式（对抗审查 cr-14 扩展）：
#   1. sk- 前缀密钥（DeepSeek/SiliconFlow/OpenAI 风格）
#   2. 32 位 hex 访问令牌（PaddleOCR token 格式）
#   3. cli_ 前缀应用 ID（飞书 app_id）
#   4. Bearer 授权头值（Anthropic x-api-key 报错回显场景）
_MASK_PATTERNS = None


def _mask_secrets(text: str) -> str:
    """Redact API keys / tokens appearing in error strings before logging/audit."""
    global _MASK_PATTERNS
    if _MASK_PATTERNS is None:
        import re
        _MASK_PATTERNS = [
            (re.compile(r"sk-[A-Za-z0-9_-]{8,}"), "sk-***"),
            (re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])"), "***"),
            (re.compile(r"cli_[A-Za-z0-9_-]{8,}"), "cli_***"),
            # 飞书 app_id 是 cli- 连字符格式（此前只有 cli_ 下划线模式，
            # health 探测异常回显 URL 中的 app_id 未被脱敏）
            (re.compile(r"cli-[A-Za-z0-9]{10,}"), "cli-***"),
            (re.compile(r"Bearer\s+[A-Za-z0-9._-]{8,}", re.IGNORECASE), "Bearer ***"),
        ]
    for regex, repl in _MASK_PATTERNS:
        text = regex.sub(repl, text)
    return text


def _looks_like_rf_unsupported(err: Exception) -> bool:
    """判断异常是否为 response_format 参数不被网关支持（400 类）。

    各兼容网关报错措辞不一（OpenAI "Unrecognized request argument"、
    部分网关 "Invalid parameter"/"json_object not supported"），取
    参数名 + 通用 400 关键词的宽松组合，宁可误降级（损失一次结构化
    约束）不可误判为其他错误。
    """
    s = str(err).lower()
    has_rf = (
        "response_format" in s
        or "json_object" in s
        or "json mode" in s
    )
    has_bad = (
        "400" in s
        or "bad request" in s
        or "invalid" in s
        or "unrecognized" in s
        or "unknown" in s
        or "not supported" in s
        or "unsupported" in s
    )
    return has_rf and has_bad


def raw_digest(raw: str) -> str:
    """把模型原始输出摘要成「可关联、不泄内容」的短串（#145）。

    **为什么不能写 `raw[:200]`**：模型输出的就是**批记录正文**，而日志会被打包
    外发做支持与排障。此前三处出口都把前 200 字原文写进 `pharma.log`（`llm.client`
    还同时挂 `pipeline.log`），等于把产品数据抄进一个会被拷来拷去的文件。

    保留 `len` + `sha256[:12]` 足以判定「两次失败是不是同一份响应」—— 那才是排障
    真正需要的信息 —— 且**不含任何正文**。`response_length=` 这个 token 刻意保留，
    便于既有排障习惯继续 grep。
    """
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]
    return f"response_length={len(raw)} sha256={digest}"


class LLMClient:
    """Unified LLM client that routes through protocol adapters."""

    # 会话级 JSON 模式降级标记：某 provider 网关拒绝 response_format 参数
    # （400）后置 True，本进程内不再尝试（避免每页都白打一次失败请求）。
    # 按 provider 名隔离 — provider A 拒绝不影响 provider B 的 json_mode。
    _json_mode_disabled: dict[str, bool] = {}

    def __init__(self, provider: str | None = None):
        self.provider = provider or config["app"].llm_provider
        providers = config["providers"]
        if self.provider not in providers:
            logger.warning(
                f"Provider '{self.provider}' not in registry "
                f"(available: {list(providers)}); falling back to 'deepseek'."
            )
            self.provider = "deepseek"
        cfg = providers[self.provider]
        self.adapter = get_adapter(cfg)
        # Expose underlying SDK client + model for backward compat
        # (core/health.py probes `client.client.chat.completions.create`).
        self.client = getattr(self.adapter, "client", None)
        self.model = cfg.model
        logger.info(
            f"LLM client initialized: provider={self.provider}, "
            f"protocol={self.adapter.protocol}, model={self.model}"
        )

    async def chat(
        self,
        system_prompt: str,
        user_content: ContentInput,
        max_tokens: int = 4000,
        temperature: float = 0.1,
        retries: int = 3,
        timeout: float = 180.0,
        audit_ctx: dict | None = None,
        response_format: dict | None = None,
    ) -> str:
        """Send a chat completion request and return the assistant **content**.

        向后兼容的薄包装：重试 / 退避 / 审计 / 结构化降级全在 `_chat_result()`
        （**单一真值** —— 一个循环、两个消费者）。需要 `finish_reason` 的调用方
        （`chat_json`）直接调 `_chat_result()`，不另起一份循环（0-38）。
        """
        res = await self._chat_result(
            system_prompt, user_content, max_tokens=max_tokens,
            temperature=temperature, retries=retries, timeout=timeout,
            audit_ctx=audit_ctx, response_format=response_format,
        )
        return res.content

    async def _chat_result(
        self,
        system_prompt: str,
        user_content: ContentInput,
        max_tokens: int = 4000,
        temperature: float = 0.1,
        retries: int = 3,
        timeout: float = 180.0,
        audit_ctx: dict | None = None,
        response_format: dict | None = None,
        on_call_start: Callable[[], Awaitable[None]] | None = None,
    ) -> "ChatResult":
        """H1 混合路由薄包装：首跳 self，失败后按授权有序 fallback。

        无 audit_ctx.job_id（ad-hoc / 健康探测）⇒ 不路由，保持旧行为。
        有 job_id：self 失败（RuntimeError / LLMConfigError）后查任务级
        allow_external + 候选链（fail-closed：未授权只保留内部 provider），
        跳过 open 熔断（half-open 试探除外），每跳前写 llm_fallback 审计；
        全链耗尽 ⇒ 最后异常**原样 raise**（保留 LLMConfigError 类型，
        stage2 的 job 级早停语义不被破坏）。单 provider 重试环不变，
        在 `_chat_result_attempt`。每跳的 llm_call_audit 自动带各自
        client.provider（实例属性）。
        """
        # 异构 kwargs 转发：值类型各异（int/float/dict/回调），显式 Any 口径；
        # 类型安全由 _chat_result_attempt 的签名在调用点保证。
        kwargs: dict[str, Any] = dict(
            max_tokens=max_tokens, temperature=temperature, retries=retries,
            timeout=timeout, audit_ctx=audit_ctx,
            response_format=response_format, on_call_start=on_call_start,
        )
        job_id = (audit_ctx or {}).get("job_id")
        if not job_id:
            return await self._chat_result_attempt(
                system_prompt, user_content, **kwargs)

        from llm import router
        try:
            result = await self._chat_result_attempt(
                system_prompt, user_content, **kwargs)
        except RuntimeError as first_err:  # LLMConfigError 是其子类
            auth = router.is_auth_failure(first_err)
            # 400 类配置错误是请求问题而非 provider 健康问题，不计熔断
            if auth or not isinstance(first_err, LLMConfigError):
                router.breaker.record_failure(self.provider, auth=auth)
            allow_ext = await router.job_allows_external(job_id)
            candidates = router.fallback_candidates(self.provider, allow_ext)
            last_err: RuntimeError = first_err
            for name in candidates:
                if not router.breaker.allow(name, lone=len(candidates) == 1):
                    continue
                await router.audit_fallback(
                    job_id, self.provider, name, last_err)
                try:
                    result = await LLMClient(name)._chat_result_attempt(
                        system_prompt, user_content, **kwargs)
                except RuntimeError as err:
                    auth = router.is_auth_failure(err)
                    if auth or not isinstance(err, LLMConfigError):
                        router.breaker.record_failure(name, auth=auth)
                    last_err = err
                    continue
                router.breaker.record_success(name)
                return result
            raise last_err
        router.breaker.record_success(self.provider)
        return result

    async def _chat_result_attempt(
        self,
        system_prompt: str,
        user_content: ContentInput,
        max_tokens: int = 4000,
        temperature: float = 0.1,
        retries: int = 3,
        timeout: float = 180.0,
        audit_ctx: dict | None = None,
        response_format: dict | None = None,
        on_call_start: Callable[[], Awaitable[None]] | None = None,
    ) -> "ChatResult":
        """Send a chat completion request with retry and exponential backoff.

        Args:
            user_content: 纯文本或多模态片段列表（`list[str | ImagePart]`，
                #159）。协议差异由 adapter 消化，本层只做透传。
            audit_ctx: Optional dict with keys {job_id, page, stage,
                prompt_version}. If provided, the call is recorded in the
                llm_call_audit table for GMP traceability. Set to None for
                ad-hoc calls (health probe, etc.).
            response_format: 结构化输出约束（如 {"type": "json_object"}）。
                网关不支持时自动降级重试一次（无该参数），并置会话级
                禁用标记。
            on_call_start: 每次**发起 HTTP 调用前** awaited 一次（含客户端
                重试与 fix-hint 修复调用）。TODO 0-10：看门狗靠
                `jobs.last_activity_at` 判断"是否停滞"，而一次页分析内部最多
                6 次调用（主调用 + 2 次 JSON 修复 + schema 修复 + 其修复链）
                —— 只在**整页结束时**写心跳，合法静默可达 6×(480×3)=8640s，
                任何阈值都覆盖不住；每次调用前写心跳，合法静默就退回
                "**单次调用**的上界"（480×3=1440s）。回调抛异常会被吞掉：
                心跳只是可观测性，不能因为它把正常管线打断。
        """
        # Build a short context tag for log correlation (e.g. "[job=abc123 page=5 stage=page_analysis]")
        ctx_tag = ""
        if audit_ctx:
            parts = []
            if audit_ctx.get("job_id"):
                parts.append(f"job={audit_ctx['job_id'][:8]}")
            if audit_ctx.get("page") is not None:
                parts.append(f"page={audit_ctx['page']}")
            if audit_ctx.get("stage"):
                parts.append(f"stage={audit_ctx['stage']}")
            ctx_tag = f" [{', '.join(parts)}]" if parts else ""

        # P2a：prompt 全文留痕 —— 循环前序列化一次（重试共享同一输入），
        # 落 llm_call_audit.prompt_text，用于复算"模型当时看到了什么"。
        prompt_full = (
            _serialize_prompt(system_prompt, user_content)
            if audit_ctx is not None else None
        )

        last_error = None
        last_result: "ChatResult | None" = None
        last_latency_ms = 0
        for attempt in range(1, retries + 1):
            # TODO 0-10：调用**发起前**写心跳 —— 见 `on_call_start` 的 docstring。
            # 放在 try 之外：心跳失败不得被当成"调用失败"进重试/审计。
            if on_call_start is not None:
                try:
                    await on_call_start()
                except Exception as hb_err:  # noqa: BLE001 — 心跳绝不打断管线
                    logger.debug(
                        f"on_call_start hook failed{ctx_tag}: "
                        f"{type(hb_err).__name__}: {hb_err}"
                    )
            try:
                start = time.time()
                use_rf = (
                    response_format is not None
                    and not LLMClient._json_mode_disabled
                )
                try:
                    result = await self.adapter.chat(
                        system_prompt=system_prompt,
                        user_content=user_content,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        timeout=timeout,
                        response_format=response_format if use_rf else None,
                    )
                except Exception as rf_err:
                    # 结构化输出参数被网关拒绝 → 降级为普通调用重试一次，
                    # 并置会话级禁用（后续调用不再尝试该参数）。
                    if use_rf and _looks_like_rf_unsupported(rf_err):
                        LLMClient._json_mode_disabled[self.provider] = True
                        logger.warning(
                            f"response_format rejected by provider "
                            f"'{self.provider}'{ctx_tag} — "
                            f"disabling JSON mode for this provider: "
                            f"{_mask_secrets(str(rf_err))[:150]}"
                        )
                        result = await self.adapter.chat(
                            system_prompt=system_prompt,
                            user_content=user_content,
                            max_tokens=max_tokens,
                            temperature=temperature,
                            timeout=timeout,
                            response_format=None,
                        )
                    else:
                        raise
                elapsed = time.time() - start
                last_latency_ms = int(elapsed * 1000)
                last_result = result

                # Log token usage with context tag for correlation
                if result.total_tokens is not None:
                    logger.info(
                        f"LLM {self.model}{ctx_tag}: "
                        f"prompt={result.prompt_tokens} "
                        f"completion={result.completion_tokens} "
                        f"total={result.total_tokens} latency={elapsed:.1f}s"
                    )
                else:
                    logger.info(
                        f"LLM {self.model}{ctx_tag}: latency={elapsed:.1f}s (no usage info)"
                    )

                # Phase 7: GMP audit — record this call for traceability
                if audit_ctx is not None:
                    await _record_llm_call(
                        audit_ctx, self, result, last_latency_ms, success=True,
                        prompt_text=prompt_full,
                    )

                return result
            except Exception as e:
                last_error = e
                # Timeout 类异常（asyncio.TimeoutError / httpx.ReadTimeout /
                # openai.APITimeoutError）跳过完整重试：SDK 内部已有退避重试，
                # 客户端再重试 3 次 × 240s 会让单个页面卡 12+ 分钟，整条
                # pipeline 被拖死。直接失败 → 该页归入 failed_pages 转人工，
                # 符合"快速失败、不阻塞主线"的容错原则。
                if isinstance(e, TimeoutError) or "timeout" in type(e).__name__.lower():
                    # 对抗审查（中文化收尾）：此路径是唯一未脱敏的 LLM 异常
                    # 日志 — 超时异常消息可能携带响应体（偶发回显 key），
                    # 与其他 error 路径对齐 _mask_secrets
                    logger.warning(
                        f"LLM call timed out{ctx_tag}: {type(e).__name__}: "
                        f"{_mask_secrets(str(e))} "
                        f"(skipping client-side retries)"
                    )
                    if audit_ctx is not None:
                        await _record_llm_call(
                            audit_ctx, self, last_result, last_latency_ms,
                            success=False,
                            error=_mask_secrets(str(last_error))[:200],
                            prompt_text=prompt_full,
                        )
                    raise RuntimeError(
                        f"LLM call timed out{ctx_tag}: "
                        f"{_mask_secrets(str(last_error))}"
                    )
                # Distinguish retryable vs config-level errors (#127 / #143).
                # 结构化优先：HTTP 状态码是权威判据，文本匹配只在拿不到
                # 状态码时兜底。判据本体见 is_config_error（单一真值）。
                if is_config_error(e):
                    logger.error(
                        f"LLM call failed (non-retryable){ctx_tag}: "
                        f"{_mask_secrets(f'{type(e).__name__}: {e}')}"
                    )
                    # Record audit and fail immediately
                    if audit_ctx is not None:
                        await _record_llm_call(
                            audit_ctx, self, last_result, last_latency_ms,
                            success=False,
                            error=_mask_secrets(str(last_error))[:200],
                            prompt_text=prompt_full,
                        )
                    raise LLMConfigError(
                        f"LLM call failed (non-retryable){ctx_tag}: "
                        f"{_mask_secrets(str(last_error))}"
                        # B4-3：开发模式下把"你正在用仓库那份 config.json"说出来 ——
                        # 否则 30014 与"凭据真失效"在文案上不可区分。
                        f"{dev_config_credential_hint()}"
                    )
                logger.warning(
                    f"LLM call attempt {attempt}/{retries} failed{ctx_tag}: "
                    f"{_mask_secrets(f'{type(e).__name__}: {e}')}"
                )
                if attempt < retries:
                    import random
                    backoff = (2 ** attempt) * random.uniform(0.5, 1.5)
                    logger.info(f"LLM retry{ctx_tag}: backing off {backoff:.1f}s before attempt {attempt + 1}")
                    await asyncio.sleep(backoff)
        # Final failure — record audit if requested
        if audit_ctx is not None:
            await _record_llm_call(
                audit_ctx, self, last_result, last_latency_ms,
                success=False, error=_mask_secrets(str(last_error))[:200],
                prompt_text=prompt_full,
            )
        raise RuntimeError(
            f"LLM call failed after {retries} attempts{ctx_tag}: "
            f"{_mask_secrets(str(last_error))}"
        )

    async def chat_json(
        self,
        system_prompt: str,
        user_content: ContentInput,
        max_tokens: int = 4000,
        temperature: float = 0.1,
        retries: int = 3,
        timeout: float = 180.0,
        audit_ctx: dict | None = None,
        on_call_start: Callable[[], Awaitable[None]] | None = None,
    ) -> dict | list:
        """Send chat completion and parse JSON from response. Returns dict or list."""
        # 结构化输出（P1-7）：LLM_JSON_MODE 开启 + openai 协议 + 会话未
        # 禁用时，请求 json_object 模式 — 服务端约束输出为合法 JSON，
        # 从源头减少围栏/前导文本/截断三类解析失败。失败自动降级。
        response_format = None
        if (
            getattr(config["app"], "llm_json_mode", False)
            and self.provider not in LLMClient._json_mode_disabled
            and getattr(self.adapter, "protocol", "") == "openai"
        ):
            response_format = {"type": "json_object"}
        res = await self._chat_result(
            system_prompt, user_content,
            max_tokens=max_tokens,
            temperature=temperature,
            retries=retries,
            timeout=timeout,
            audit_ctx=audit_ctx,
            response_format=response_format,
            on_call_start=on_call_start,
        )
        raw = res.content
        result = self._parse_json(raw)

        # Context tag for log correlation (reused by retry + final failure logs)
        ctx_tag = ""
        if audit_ctx:
            parts = []
            if audit_ctx.get("job_id"):
                parts.append(f"job={audit_ctx['job_id'][:8]}")
            if audit_ctx.get("page") is not None:
                parts.append(f"page={audit_ctx['page']}")
            if audit_ctx.get("stage"):
                parts.append(f"stage={audit_ctx['stage']}")
            ctx_tag = f" [{', '.join(parts)}]" if parts else ""

        # robustness: JSON 解析失败重试 — LLM 偶发输出带 ```json 围栏、尾随
        # 文本或非法转义字符，API 调用本身成功（audit 已记 success=1）但内容
        # 不可用。附加"修正提示"后最多重试 2 次单发调用（retries=1，不叠加
        # API 级重试与退避，控制成本）。51 页真实回归中第 19 页正是此类失败。
        # 0-38：**截断型**失败不重试 —— `finish_reason == "length"` 表示输出被
        # max_tokens 硬截断。同 prompt + 同 max_tokens ⇒ 重试**必然**再次打满
        # （实测两次 completion 均 = 8000；fix-hint 那次白烧 903.2s）。市面惯例
        # 亦明确：「length 不得当作成功，且不得盲目重试」；GMP 属高风险域 ⇒
        # fail-closed（该页转 failed_pages / 人工复核），**不**自动续写。
        if res.finish_reason == FINISH_LENGTH:
            if isinstance(result, dict) and result.get("_parse_error"):
                logger.warning(
                    f"LLM output truncated (finish_reason={res.raw_finish_reason!r}"
                    f"{ctx_tag}) — skipping fix-hint retry: same prompt + same "
                    f"max_tokens({max_tokens}) would truncate again"
                )
            else:
                # 截断但解析成功（多为 `_recover_truncated_payload` 补全）⇒ 内容
                # **可能不完整**。静默接受截断内容正是本项目禁止的形态 ⇒ 必须
                # 留痕；下游 `_validate_page_result` 是第二道防线（0-40 已复核）。
                logger.warning(
                    f"LLM output truncated (finish_reason={res.raw_finish_reason!r}"
                    f"{ctx_tag}) but JSON parsed — content may be incomplete"
                )
        parse_attempt = 1
        while (
            isinstance(result, dict)
            and result.get("_parse_error")
            and parse_attempt < 3
            and res.finish_reason != FINISH_LENGTH
        ):
            parse_attempt += 1
            logger.warning(
                f"JSON parse failed{ctx_tag} (attempt {parse_attempt - 1}), "
                f"retrying with fix hint: {raw_digest(raw)}"
            )
            # C1: fix-hint 重试的 audit 记录单独标记 stage（stage:fix_hint）—
            # 原样复用 audit_ctx 会在 llm_call_audit 留下两条无法区分的同
            # stage/page 记录，GMP 追溯时看不出哪条是修复重试。
            fix_audit_ctx = dict(audit_ctx) if audit_ctx else None
            if fix_audit_ctx is not None:
                base_stage = fix_audit_ctx.get("stage", "")
                fix_audit_ctx["stage"] = (
                    f"{base_stage}:fix_hint" if base_stage else "fix_hint"
                )
            res = await self._chat_result(
                system_prompt,
                # 追加修复提示：纯文本路径字节级不变，多模态路径追加一个
                # text 片段（`list + str` 会 TypeError —— 这正是扩展
                # user_content 签名时必须一并改掉的调用点）。
                append_text_part(
                    user_content,
                    "\n\n[系统提示] 你上一次的输出无法解析为合法 JSON"
                    "（可能包含 Markdown 代码块围栏、尾随文本或非法转义字符）。"
                    "请重新输出：只输出一个合法 JSON 对象，不要 Markdown 代码块、"
                    "不要注释、不要多余说明文字。",
                ),
                max_tokens=max_tokens,
                temperature=temperature,
                retries=1,
                timeout=timeout,
                audit_ctx=fix_audit_ctx,
                on_call_start=on_call_start,
            )
            raw = res.content
            result = self._parse_json(raw)

        # Log final parse failures with context for production debugging
        if isinstance(result, dict) and result.get("_parse_error"):
            logger.warning(
                f"JSON parse failed{ctx_tag}: {raw_digest(raw)}"
            )

        return result

    @staticmethod
    def _parse_json(raw: str) -> dict | list:
        """Extract JSON from LLM response. Handles markdown fence, leading text,
        truncated JSON, and both {..} and [..]."""
        text = raw.strip().lstrip("\ufeff")

        # Strip markdown code fence
        if text.startswith("```"):
            lines = text.split("\n")
            if lines[-1].strip() == "```":
                lines = lines[:-1]
            if lines[0].strip().startswith("```"):
                lines = lines[1:]
            text = "\n".join(lines).strip()

        # Try direct parse (handles both {...} and [...])
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Locate the payload: the **first** `{` or `[` (whichever comes first)
        # starts the JSON value; then extract **one complete value** from that
        # offset with `raw_decode`, which ignores trailing prose — so the
        # complete case behaves exactly as the old `find`/`rfind` block scan did.
        #
        # WARNING: never carve a block with `rfind(end_char)`. When the payload
        # is truncated, `rfind` happily returns an *inner* balanced fragment
        # (e.g. just the findings array) and that fragment is then treated as
        # the whole page result — **silent data loss**: no exception, no retry.
        # Measured 2026-10-13 (docs/TODO.md 0-40): a leading-prose response whose
        # outer object was cut mid-string returned the inner findings array.
        # The old scan also skipped truncation recovery entirely for
        # leading-prose responses (0-38's mechanism had been recorded as
        # "=> parse_error"; in fact it usually returned a fragment).
        starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
        if starts:
            payload = text[min(starts):]
            try:
                return json.JSONDecoder().raw_decode(payload)[0]
            except json.JSONDecodeError:
                pass
            recovered = _recover_truncated_payload(payload)
            if recovered is not None:
                return recovered

        logger.warning(
            f"Failed to parse JSON from LLM response: {raw_digest(raw)}"
        )
        # #145：`_raw` 会被 stage2 拼进页级 `_error` → DB → 复核 UI，
        # 原先回传的是模型正文前 500 字。改回摘要：UI 侧真正需要的信号是
        # 「这一页没解析出来」，而不是那段被截断的正文。
        return {"_parse_error": True, "_raw": raw_digest(raw)}


_NUM_TOKEN_RE = __import__("re").compile(
    r"-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?"
)


def re_fullmatch_number(token: str) -> bool:
    """True when token reads as a (possibly BPE-cut) JSON number literal."""
    return _NUM_TOKEN_RE.fullmatch(token) is not None


def _recover_truncated_payload(payload: str) -> dict | list | None:
    """对**载荷**（必以 `{` 或 `[` 开头）做截断恢复；修不回来返回 None。

    这是截断恢复的**唯一实现** —— `_parse_json` 不再自己复制一份（单一真值）。
    只尝试与载荷首字符**匹配**的那一对定界符：载荷以 `{` 开头时去数 `[`/`]`
    毫无意义，而"再试另一种定界符"正是旧实现返回内层片段的入口（见 0-40）。
    """
    for start_char, end_char in [("{", "}"), ("[", "]")]:
        if not payload.startswith(start_char):
            continue
        open_count = payload.count(start_char)
        close_count = payload.count(end_char)
        if open_count <= close_count:
            continue
        repaired = _repair_truncated_json(payload)
        if repaired is not None:
            try:
                result = json.loads(repaired)
                logger.info(
                    f"Recovered truncated JSON "
                    f"(added {repaired.count(end_char) - close_count} closing braces)"
                )
                if isinstance(result, dict):
                    result["_truncated_recovered"] = True
                return result
            except json.JSONDecodeError:
                pass
        # Legacy path: pure brace padding (covers cut-between-values, which
        # _repair_truncated_json also handles, but keep as last resort for
        # exotic shapes)
        recovered = payload + end_char * (open_count - close_count)
        try:
            result = json.loads(recovered)
            logger.info(
                f"Recovered truncated JSON "
                f"(added {open_count - close_count} closing braces)"
            )
            if isinstance(result, dict):
                result["_truncated_recovered"] = True
            return result
        except json.JSONDecodeError:
            pass
    return None


def _repair_truncated_json(text: str) -> str | None:
    """Repair JSON truncated mid-string / mid-value.

    Naive brace padding cannot fix a cut inside a string value ("...16:06,").
    This walker scans char-by-char tracking string/escape state, drops the
    dangling tail (the incomplete value), pads a cut value with null, then
    closes open strings, arrays and objects in the matching order. Returns
    None when the text is not repairable (e.g. not actually truncated).
    """
    out = []
    in_string = False
    escape = False
    stack = []
    i = 0
    n = len(text)
    # value_boundary[i] == True when a complete value ends right before i
    # (we only need to know whether the last emitted char marks a cut point)
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
        elif ch in "{[":
            stack.append(ch)
            out.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
            out.append(ch)
        elif ch in ",:":
            out.append(ch)
        elif ch.isspace():
            out.append(ch)
        else:
            out.append(ch)
        i += 1

    if in_string:
        # dangling unterminated string: cut back to its opening quote
        cut = -1
        for j in range(len(out) - 1, -1, -1):
            if out[j] == '"':
                cut = j
                break
        if cut == -1:
            return None
        out = out[:cut]
        # value was cut mid-string: pad with null if we end after a colon
        stripped = "".join(out).rstrip()
        if stripped.endswith(":"):
            out.append("null")

    # Trailing raw token: keep true/false/null (atomic keywords — a partial
    # cut like "tru" fails the match). Bare numbers are ALWAYS dropped even
    # when they read as complete: BPE tokenization can split mid-number
    # ("25.4" → tokens "25" + ".4"), so a surviving "25" may be a silently
    # wrong VALUE that still passes a numeric regex. Dropping yields null →
    # schema validation flags the missing field → fix-hint retry regenerates.
    # GMP correctness over salvage.
    j = len(out) - 1
    while j >= 0 and (out[j].isspace() or out[j].isalnum() or out[j] in "+-."):
        j -= 1
    tail = "".join(out[j + 1:]).strip()
    if tail:
        import re as _re
        if _re.fullmatch(r"true|false|null", tail):
            pass  # atomic keyword intact - trustworthy, keep it
        else:
            lowered = tail.lower()
            is_number = bool(re_fullmatch_number(tail))
            is_partial_kw = any(
                kw.startswith(lowered) for kw in ("true", "false", "null")
            )
            if not (is_number or is_partial_kw):
                return None  # garbage token, not a cut JSON value
            out = out[:j + 1]
            # mirror the in_string handling: a cut right after "key": needs a
            # null value; a cut right after a comma leaves a dangling separator
            while out and out[-1].isspace():
                out.pop()
            if out and out[-1] == ":":
                out.append(" null")
            elif out and out[-1] == ",":
                out.pop()

    # re-balance brace stack on the trimmed prefix
    stack.clear()
    for ch in out:
        if ch in "{[":
            stack.append(ch)
        elif ch in "}]" and stack:
            stack.pop()
    if not stack:
        return None  # not actually truncated
    if out and out[-1] == ",":
        out.pop()  # trailing comma before the cut value
    for ch in reversed(stack):
        out.append("}" if ch == "{" else "]")
    return "".join(out)


# Singleton
_default_client: LLMClient | None = None


def get_llm_client() -> LLMClient:
    global _default_client
    if _default_client is None:
        _default_client = LLMClient()
    return _default_client


def reset_llm_client() -> None:
    """Drop the cached singleton so the next get_llm_client() rebuilds it.

    Used by the Settings API after a provider switch — ensures subsequent
    pipeline runs pick up the new adapter / API key without a process restart.
    """
    global _default_client
    _default_client = None


#: P2a：全文留痕的单字段上限（字符）。超限截断并显式标记 —— 留痕是
#: 追溯通道不是无限存储；200K 字符远超正常页分析 prompt（~10K）。
_PROMPT_TEXT_CAP = 200_000


def _cap_text(text: str | None) -> str | None:
    if text is None or len(text) <= _PROMPT_TEXT_CAP:
        return text
    return text[:_PROMPT_TEXT_CAP] + f"…[truncated, original {len(text)} chars]"


def _serialize_prompt(system_prompt: str, user_content: ContentInput) -> str:
    """P2a：prompt 全文序列化（复算模型输入）。

    图像**不落 base64**，只落 sha256 + 字节数 + mime 占位 —— 可由原 PDF
    重渲染复现，与 page_cache 同一隐私口径（DB 已 gitignore）。
    """
    if isinstance(user_content, str):
        body = user_content
    else:
        parts = []
        for p in user_content:
            if isinstance(p, str):
                parts.append(p)
            else:
                digest = hashlib.sha256(p.data).hexdigest()
                parts.append(
                    f"[image sha256={digest} bytes={len(p.data)} "
                    f"mime={p.media_type}]"
                )
        body = "\n".join(parts)
    return f"[system]\n{system_prompt}\n[user]\n{body}"


async def _record_llm_call(
    ctx: dict,
    llm_client: "LLMClient",
    result: "ChatResult | None",
    latency_ms: int,
    success: bool = True,
    error: str | None = None,
    prompt_text: str | None = None,
) -> None:
    """Persist a row to llm_call_audit for GMP traceability.

    Best-effort: if the DB write fails, we log but do NOT propagate — the
    user's pipeline should still complete even if audit recording is broken.
    Avoids circular import: db.client imported lazily here, not at module top.

    P-C4 修复：execute + commit 包在 core.pipeline.db_lock 内，与 _analyze_one
    / transition_status / _audit_log 共享同一锁，避免并发写入触发 aiosqlite
    "Recursive use of cursors" 错误。
    """
    try:
        from db.client import get_db
        # 延迟导入避免循环依赖（core.pipeline 不在 module top 引入 llm.client，
        # 但 llm.adapters 可能间接被 core 引入，保险起见在此 lazy import）
        from core.pipeline import db_lock
        db = await get_db()
        client = llm_client
        async with db_lock:
            await db.execute(
                """INSERT INTO llm_call_audit
                   (job_id, page, stage, provider, protocol, model,
                    prompt_version, prompt_tokens, completion_tokens,
                    total_tokens, latency_ms, success, error, kb_used,
                    finish_reason, prompt_text, response_text, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           datetime('now','localtime'))""",
                (
                    ctx.get("job_id", ""),
                    ctx.get("page"),
                    ctx.get("stage", ""),
                    client.provider,
                    client.adapter.protocol,
                    client.model,
                    ctx.get("prompt_version"),
                    result.prompt_tokens if result else None,
                    result.completion_tokens if result else None,
                    result.total_tokens if result else None,
                    latency_ms,
                    1 if success else 0,
                    error,
                    # v9 KB-2：RAG 审计留痕（注入条目 id + 知识库版本）
                    (
                        json.dumps(ctx["kb_used"], ensure_ascii=False)
                        if ctx.get("kb_used") else None
                    ),
                    # v13/0-38：归一化结束原因（stop|length|other）；
                    # None = 未采集（异常路径）或上游未报 ⇒ 与「正常收尾」区分。
                    (result.finish_reason or None) if result else None,
                    # P2a：prompt/响应全文留痕（200K 截断；图像只留占位）。
                    _cap_text(prompt_text),
                    _cap_text(result.content if result else None),
                ),
            )
            await db.commit()
    except Exception as e:
        logger.warning(f"LLM audit record failed (non-fatal): {e}")
