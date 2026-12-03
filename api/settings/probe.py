"""Downstream probes — test_provider / test_feishu."""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import Optional

import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel

from config import config, load_feishu_config
from core.security import is_local_request, validate_external_url
from db.client import get_db
from db.audit import insert_audit
from api.settings import router
from api.settings.read import _mask

logger = logging.getLogger(__name__)


class TestProviderRequest(BaseModel):
    """测试指定 provider 请求。

    provider 必填；api_key/base_url/model/protocol 可选 — 用于测试表单中
    尚未保存的配置（填了字段但没点"保存"也能先测连通性），缺省回落到
    已保存配置。
    """
    provider: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    protocol: Optional[str] = None


async def _audit_llm_test(provider: str, action: str, detail: str) -> None:
    """审计：provider 测试结果写 audit_log（job_id='system'，与 feishu_test 同模式）。"""
    try:
        db = await get_db()
        from core.pipeline import db_lock
        async with db_lock:
            await insert_audit(db, "system", action, detail=detail,
                               operator="local_user")
            await db.commit()
    except Exception as e:
        logger.warning(f"[settings] audit write failed ({action}): {e}")


#: `GET /models` 探测的超时（秒）。与 chat ping 的 8s 对齐。
_MODELS_PROBE_TIMEOUT = 8.0


def _models_probe_url(base_url: str) -> str:
    """`<base_url>` → `<base_url>/models`（OpenAI 兼容网关的 base_url 已含 /v1）。"""
    return base_url.strip().rstrip("/") + "/models"


async def _probe_models_endpoint(cfg) -> tuple[bool | None, str]:
    """用 `GET <base_url>/models` 做**只读**连通探测（不消耗生成配额）。

    返回：
      - ``(True, "")``：连通且鉴权通过；
      - ``(False, reason)``：确定性失败（鉴权/网络）—— 不再回落；
      - ``(None, "")``：端点不可用（404/405）或协议非 openai —— 回落 chat ping。

    只发 HEAD 之外的只读请求，且**不记录**返回的模型清单（清单可能含内部
    模型命名，属内部信息，不进审计/日志）。
    """
    base = (cfg.base_url or "").strip()
    if not base or (cfg.protocol or "openai").strip().lower() != "openai":
        return None, ""
    try:
        async with httpx.AsyncClient(
            timeout=_MODELS_PROBE_TIMEOUT, follow_redirects=False,
        ) as client:
            resp = await client.get(
                _models_probe_url(base),
                headers={"Authorization": f"Bearer {cfg.api_key}"},
            )
    except httpx.TimeoutException:
        return False, f"请求超时（{int(_MODELS_PROBE_TIMEOUT)}s）"
    except Exception as e:
        return False, f"无法连接到 Base URL（{e.__class__.__name__}）"
    if resp.status_code == 200:
        return True, ""
    if resp.status_code == 401:
        return False, "API Key 无效或已过期"
    if resp.status_code == 403:
        return False, "访问被拒绝（可能 Key 无此模型权限）"
    # 网关未实现 /models、或返回 5xx：不足以判定，回落真实 chat ping。
    return None, ""


@router.post("/api/settings/test_provider")
async def test_provider(req: TestProviderRequest, request: Request):
    """测试指定 provider 的连通性 — 用临时构建的 LLMClient 真实调用。

    与 /api/health/downstream 区别：
    - downstream 测试当前 active provider
    - 本端点测试指定 provider（即使非 active）
    用于每个 provider 卡片独立的"测试连接"按钮。
    """
    if not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")

    name = req.provider.strip().lower()
    providers = config["providers"]
    if name not in providers:
        raise HTTPException(404, f"提供商 {name!r} 不存在")
    logger.info(f"[settings] test_provider: provider={name} "
                f"override={'yes' if (req.api_key or req.base_url or req.model or req.protocol) else 'no'}")

    # 表单未保存配置覆盖（测试"填了但没保存"的候选配置）。
    # api_key 掩码判定：已保存密钥以 sk-abcd…wxyz 形式回读，用户未粘贴新值
    # 时 input 为空、不会走到这里；若前端误传掩码则明确拒绝（与 test_feishu
    # 的掩码保护一致，避免用占位符当真实密钥发请求）。ProviderConfig 是
    # dataclass — 用 replace 生成副本，不污染 config 单例。
    saved_cfg = providers[name]
    cfg = replace(saved_cfg)
    if req.api_key:
        if req.api_key.strip() == _mask(saved_cfg.api_key):
            return {"ok": False, "provider": name, "reason": "密钥为掩码，请粘贴完整值"}
        cfg.api_key = req.api_key.strip()
    if req.base_url:
        # 对抗审查 P2：与保存路径（settings/write.py）同款 SSRF 校验 —
        # 测试连接会携带 Bearer key 发真实请求，表单覆盖的 base_url 指向
        # loopback/内网时同样必须拒绝
        from core.security import validate_external_url

        ok, err = validate_external_url(req.base_url.strip(), kind="LLM base_url")
        if not ok:
            return {"ok": False, "provider": name, "reason": err}
        cfg.base_url = req.base_url.strip()
    if req.model:
        cfg.model = req.model.strip()
    if req.protocol:
        cfg.protocol = req.protocol.strip()

    if not cfg.api_key:
        return {
            "ok": False,
            "provider": name,
            "reason": "API 密钥未配置",
        }

    # 优先只读探测：GET <base_url>/models 不消耗生成配额（内网网关常见需求：
    # 27B 级模型的每次 chat 都有实测延迟）。端点不可用时再回落 chat ping。
    probe_start = time.time()
    models_ok, models_reason = await _probe_models_endpoint(cfg)
    if models_ok is not None:
        elapsed_ms = int((time.time() - probe_start) * 1000)
        if models_ok:
            await _audit_llm_test(
                name, "llm_test_ok",
                f"provider={name} model={cfg.model} probe=models "
                f"latency_ms={elapsed_ms}",
            )
            return {
                "ok": True,
                "provider": name,
                "model": cfg.model,
                "latency_ms": elapsed_ms,
                "probe": "models",
                "reason": "",
            }
        await _audit_llm_test(
            name, "llm_test_failed",
            f"provider={name} model={cfg.model} probe=models "
            f"reason={models_reason[:200]}",
        )
        return {
            "ok": False,
            "provider": name,
            "probe": "models",
            "reason": models_reason,
        }

    # 用临时 adapter 测试，不影响全局单例（LLMClient 从 config 读配置，
    # 无法注入覆盖值 — 这里直接用覆盖后的 cfg 构建 adapter）
    from llm.adapters import get_adapter
    try:
        probe_adapter = get_adapter(cfg)
        start = time.time()
        await probe_adapter.chat(
            system_prompt="",
            user_content="ping",
            max_tokens=1,
            temperature=0,
            timeout=8,
        )
        elapsed_ms = int((time.time() - start) * 1000)
        await _audit_llm_test(name, "llm_test_ok",
                              f"provider={name} model={cfg.model} "
                              f"latency_ms={elapsed_ms}")
        return {
            "ok": True,
            "provider": name,
            "model": cfg.model,
            "latency_ms": elapsed_ms,
            "probe": "chat",
            "reason": "",
        }
    except Exception as e:
        err_str = str(e).lower()
        if any(kw in err_str for kw in ["401", "authentication", "unauthorized"]):
            reason = "API Key 无效或已过期"
        elif any(kw in err_str for kw in ["403", "forbidden"]):
            reason = "访问被拒绝（可能 Key 无此模型权限）"
        elif any(kw in err_str for kw in ["timeout", "timed out"]):
            reason = "请求超时（8s）"
        elif any(kw in err_str for kw in ["connection", "dns", "resolve"]):
            reason = "无法连接到 Base URL"
        else:
            # P0-1/P1-8: fallback 消息经 _mask_secrets 脱敏（防止 URL 签名/
            # 密钥随异常回显到设置页），中文化前缀便于用户理解
            from llm.client import _mask_secrets
            reason = f"测试失败：{e.__class__.__name__}: {_mask_secrets(str(e))[:200]}"
        # P1-8: 测试结果同样写审计（llm_call_audit 走 LLMClient 内部路径，但
        # 设置页直接调 adapter.chat 不经 client — 此处显式记录 provider 测试
        # 的成败，满足 GMP 追溯要求的完整操作记录）
        await _audit_llm_test(name, "llm_test_failed",
                              f"provider={name} model={cfg.model} reason={reason[:200]}")
        return {
            "ok": False,
            "provider": name,
            "probe": "chat",
            "reason": reason,
        }


class TestFeishuRequest(BaseModel):
    """飞书通知测试请求（字段可选—缺省用已保存配置）。

    mode: "webhook" 群机器人 | "app_bot" 自建应用私聊。
    """
    mode: Optional[str] = None
    webhook_url: Optional[str] = None
    secret: Optional[str] = None
    app_id: Optional[str] = None
    app_secret: Optional[str] = None
    open_id: Optional[str] = None
    mobile: Optional[str] = None


@router.post("/api/settings/test_feishu")
async def test_feishu(req: TestFeishuRequest, request: Request):
    """发送一条测试消息验证飞书通知可用性（真实调用，非假端点）。

    校验顺序：模式识别 → 必要配置存在 → 私网地址拦截（SSRF）→
    签名 + 发送 → 解析业务 code（HTTP 200 不等于成功）。
    失败原因中文化便于设置页提示。
    """
    if not is_local_request(request):
        raise HTTPException(403, "Forbidden (non-local request)")

    saved = load_feishu_config()
    mode = (req.mode or "").strip().lower() or saved.get("mode", "webhook")
    logger.info(f"[settings] test_feishu: mode={mode} "
                f"override={'yes' if (req.webhook_url or req.app_id or req.app_secret) else 'no'}")
    if mode not in ("webhook", "app_bot"):
        return {"ok": False, "reason": f"未知模式 {mode!r}"}

    import asyncio as _asyncio
    from core.notify import (
        _post_app_bot_sync, _post_sync, app_bot_error_zh, build_text_message,
    )
    test_text = "【BatchSentry】飞书通知测试消息 — 配置成功 ✅"

    if mode == "app_bot":
        app_id = (req.app_id or "").strip() or saved.get("app_id", "")
        app_secret = (req.app_secret or "").strip() or saved.get("app_secret", "")
        open_id = (req.open_id or "").strip() or saved.get("open_id", "")
        mobile = (req.mobile or "").strip() or saved.get("mobile", "")
        if not app_id or not app_secret:
            return {"ok": False, "reason": "未配置 App ID / App Secret"}
        if app_secret == _mask(saved.get("app_secret", "")):
            return {"ok": False, "reason": "App Secret 为掩码，请粘贴完整值"}
        if not open_id and not mobile:
            return {"ok": False, "reason": "未配置接收者 open_id 或手机号"}
        ok, detail = await _asyncio.to_thread(
            _post_app_bot_sync, app_id, app_secret, open_id, mobile, test_text
        )
        # 失败时把业务码映射成中文提示
        if not ok:
            for code_str in ("230006", "230013", "230027", "230028", "230034", "230053", "230101", "99991661", "99991663"):
                if f"code={code_str}" in detail:
                    hint = app_bot_error_zh(int(code_str))
                    detail = f"code={code_str} {hint}"
                    break
        try:
            from db.client import get_db
            from core.pipeline import db_lock
            db = await get_db()
            async with db_lock:
                await insert_audit(
                    db, "system", "feishu_test",
                    detail=f"mode=app_bot ok={ok} {detail}",
                    operator="local_user",
                )
                await db.commit()
        except Exception:
            pass
        if ok:
            return {"ok": True, "reason": ""}
        return {"ok": False, "reason": f"发送失败: {detail}"}

    url = (req.webhook_url or "").strip() or saved.get("webhook_url", "")
    secret = (req.secret or "").strip() or saved.get("secret", "")
    if not url:
        return {"ok": False, "reason": "未配置 webhook URL"}
    # 掩码回填保护：掩码本身不是合法 URL，先拦截给出明确提示（避免先落入 URL 格式报错）
    if url == _mask(saved.get("webhook_url", "")):
        return {"ok": False, "reason": "填写的 URL 与掩码一致，请粘贴完整 webhook URL"}
    # 与 app_secret 一致（:884）：secret 为掩码时拒绝 — 否则签名校验失败提示具有误导性
    if secret and secret == _mask(saved.get("secret", "")):
        return {"ok": False, "reason": "Secret 为掩码，请粘贴完整值"}
    ok, reason = validate_external_url(url, kind="Feishu webhook")
    if not ok:
        return {"ok": False, "reason": reason}

    payload = build_text_message("（测试消息）", "review", 0, None, "")
    payload["content"]["text"] = test_text
    ok, detail = await _asyncio.to_thread(_post_sync, url, payload, secret)
    try:
        from db.client import get_db
        from core.pipeline import db_lock
        db = await get_db()
        async with db_lock:
            await insert_audit(
                db, "system", "feishu_test",
                detail=f"mode=webhook ok={ok} {detail}",
                operator="local_user",
            )
            await db.commit()
    except Exception:
        pass
    if ok:
        return {"ok": True, "reason": ""}
    hint_map = {
        "code=19021": "签名校验失败（检查 secret 与本机时间）",
        "code=19024": "消息不含群关键词（请在群机器人里加关键词 BatchSentry）",
        "code=19022": "IP 白名单校验失败（改用签名校验）",
        "code=9499": "消息体超过 20KB（请联系开发者）",
        "code=11232": "触发频率限制（稍后再试）",
    }
    for k, v in hint_map.items():
        if k in detail:
            detail = v
            break
    return {"ok": False, "reason": f"发送失败: {detail}"}
