"""Security helpers — URL validation + Settings API guard.

Centralizes the small but critical security checks that are easy to get
wrong inline. Keeping them in one module makes audits easier.
"""
from __future__ import annotations

import ipaddress
import logging
import os
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Hosts we never want the server to fetch from. Even though PBC is a local
# single-user app, a malicious web page (CSRF) or compromised co-user could
# try to point OCR/LLM at internal services to exfiltrate cloud metadata or
# scan the intranet. We block:
#   - link-local 169.254.0.0/16 (AWS/Azure/GCP metadata endpoints)
#   - loopback 127.0.0.0/8 + ::1 (avoid self-triggering local services)
#   - private 10/8, 172.16/12, 192.168/16 (internal network scan)
#   - unspecified 0.0.0.0
#
# Allow IPv6 too (::1, fc00::/7, fe80::/10).
_BLOCKED_PREFIXES = (
    "169.254.",       # link-local
    "127.",            # loopback v4
    "10.",             # private 10/8
    "192.168.",        # private 192.168/16
    "0.0.0.0",         # unspecified
)

#: 企业内网部署的显式逃生开关（默认关）。
#:
#: 默认拒绝私网/环回是 SSRF 纵深：`validate_external_url` 把关的是**用户填写的**
#: base_url，放行私网等于允许"让服务端带着 token 请求本机/内网服务"。
#: 但私有化部署的诉求恰恰相反 —— 模型与 OCR 都在企业内网（如
#: `http://10.0.0.8:8000/v1` 的 vLLM、`http://127.0.0.1:11434` 的 Ollama），
#: 数据不出企业。二者只能靠**显式 opt-in** 区分：默认保持拒绝，管理员
#: 设置 `PBC_ALLOW_PRIVATE_ENDPOINTS=1` 后才放行私网/环回。
#: link-local（169.254/16、fe80::/10）是云元数据端点，**任何模式下都拒**。
_ALLOW_PRIVATE_ENV = "PBC_ALLOW_PRIVATE_ENDPOINTS"


def allow_private_endpoints() -> bool:
    """是否允许把外部端点指向私网/环回（企业内网部署开关，默认 False）。"""
    return os.getenv(_ALLOW_PRIVATE_ENV, "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _parse_host_as_ip(host: str):
    """Parse `host` as an IP address, including non-dotted literals.

    urllib/yyparse 会原样通过 "2130706433"（十进制 127.0.0.1）、
    "0x7f000001"（十六进制）、"017700000001"（八进制）等非点分 IP 字面量，
    而底层 httpx/socket.getaddrinfo 会解析到 127.0.0.1 或内网地址——
    仅用 ipaddress.ip_address() 会把它们当 hostname 放行（对抗审查 cr-2）。
    Returns: ipaddress.IPv4Address/IPv6Address or None.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    # Non-dotted numeric literals; base 0 handles 0x / 0o prefixes
    try:
        n = int(host, 0)
    except ValueError:
        # Python 3 int(,0) rejects legacy octal (leading 0, no 0o prefix)
        # e.g. 017700000001 = 127.0.0.1 — DNS resolvers accept this form.
        if len(host) > 1 and host[0] == "0" and host.isdigit():
            try:
                n = int(host, 8)
            except ValueError:
                return None
        else:
            return None
    # int() with base 0 also accepts "+5"/"-5"; reject signed forms
    if host and host[0] in "+-":
        return None
    if 0 <= n <= 0xFFFFFFFF:
        return ipaddress.ip_address(n)
    return None


def _is_blocked_host(host: str) -> bool:
    """Return True if `host` is a blocked (internal/link-local) address."""
    if not host:
        return True
    host = host.lower().strip("[]")
    allow_private = allow_private_endpoints()
    # localhost 字面量是 loopback 最常用别名，IP 字面量拦截之外的常见绕过
    # （对抗审查：此前仅拦 IP 字面量，http://localhost:8080 保存时放行，
    # 后续 ocr_client 携带 token 以服务端身份请求本机服务）。
    # 只拦字面量不做 DNS 解析 — 保持既有威胁模型（防 IP 字面量/别名，
    # 不防 DNS rebinding）。
    if host == "localhost" or host.endswith(".localhost"):
        # 企业内网部署时本机模型（Ollama/vLLM）就在 localhost，须放行。
        return not allow_private
    # Bare hostname check (fast path for IPv4 strings)
    if not allow_private:
        for prefix in _BLOCKED_PREFIXES:
            if host.startswith(prefix):
                return True
    # IPv4 in ipaddress form: 172.16/12 is tricky to prefix-match, so parse.
    ip = _parse_host_as_ip(host)
    if ip is not None:
        # link-local = 云元数据端点（169.254.169.254 等），**任何模式都拒**：
        # 它与企业内网模型无关，放行只会扩大 SSRF 面。
        if ip.is_link_local:
            return True
        if ip.is_loopback or ip.is_private or ip.is_unspecified:
            return not allow_private
    return False


#: 精确主机白名单（企业内网部署的最小权限逃生口，默认空）。
#:
#: `PBC_ALLOW_PRIVATE_ENDPOINTS=1` 是**全量**放行（所有私网/环回都过），
#: 而企业实际往往只需要放行**一台**推理网关。本开关按条目**精确匹配**
#: 主机（可带端口），未登记的主机仍按默认 SSRF 策略拒绝。
#: 条目形如 `10.0.0.8:8000`（只放行该端口）或 `10.0.0.8`（任意端口）；
#: IPv6 用方括号 `[fd00::1]:8000`。link-local（云元数据）**登记了也拒**。
_ALLOWED_PRIVATE_HOSTS_ENV = "PBC_ALLOWED_PRIVATE_HOSTS"


def allowed_private_hosts() -> set[str]:
    """读取 `PBC_ALLOWED_PRIVATE_HOSTS`（逗号分隔，默认空 ⇒ 一个都不放行）。"""
    raw = os.getenv(_ALLOWED_PRIVATE_HOSTS_ENV, "") or ""
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def _split_host_entry(entry: str) -> tuple[str, str | None]:
    """白名单条目 → (host, port|None)。支持 `[v6]:port` / `host:port` / `host`。"""
    e = entry.strip().lower()
    if e.startswith("["):
        end = e.find("]")
        if end == -1:
            return e.strip("[]"), None
        rest = e[end + 1:]
        return e[1:end], (rest[1:] if rest.startswith(":") and rest[1:] else None)
    if ":" in e:
        host, _, port = e.rpartition(":")
        return host, (port or None)
    return e, None


def _matches_private_allowlist(host: str, port: int | None) -> bool:
    """`host:port` 是否被精确登记在 `PBC_ALLOWED_PRIVATE_HOSTS` 中。"""
    h = (host or "").lower().strip("[]").rstrip(".")
    if not h:
        return False
    p = str(port) if port is not None else None
    for entry in allowed_private_hosts():
        e_host, e_port = _split_host_entry(entry)
        if e_host.rstrip(".") != h:
            continue
        if e_port is None or (p is not None and e_port == p):
            return True
    return False


def validate_external_url(url: str, *, require_https: bool = False,
                          kind: str = "url") -> tuple[bool, str]:
    """Validate that `url` points to a non-internal endpoint.

    Args:
        url: The URL to validate.
        require_https: If True, only https:// URLs are allowed.
        kind: Label for error messages (e.g. "OCR API URL", "LLM base_url").

    Returns:
        (True, "") if valid, else (False, reason).
    """
    if not url or not url.strip():
        return False, f"{kind} 不能为空"
    url = url.strip()
    try:
        parsed = urlparse(url)
    except ValueError as e:
        return False, f"{kind} 解析失败: {e}"
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"{kind} 必须是 http(s):// 开头（当前: {scheme or '无协议'}）"
    if require_https and scheme != "https":
        return False, f"{kind} 必须 https://（当前: {scheme}）"
    host = parsed.hostname or ""
    try:
        port = parsed.port
    except ValueError:
        return False, f"{kind} 端口非法"
    if port is None:
        port = 443 if scheme == "https" else 80
    # link-local 是云元数据端点：即便管理员误登记到白名单，也必须拒。
    ip = _parse_host_as_ip(host.lower().strip("[]"))
    if ip is not None and ip.is_link_local:
        return False, (
            f"{kind} 指向内部地址 {host}（link-local，云元数据端点，任何模式都不放行）"
        )
    # 精确登记的内网主机：只放行这一台，其余私网仍被拒绝（最小权限）。
    if _matches_private_allowlist(host, port):
        return True, ""
    if _is_blocked_host(host):
        return False, (
            f"{kind} 指向内部地址 {host}，已被安全策略阻止"
            f"（不允许 link-local/loopback/private 网段；"
            f"企业内网端点请在 PBC_ALLOWED_PRIVATE_HOSTS 中精确登记）"
        )
    return True, ""


# ── 反向代理部署的 Host 白名单（TODO 0-84） ─────────────────────────────
# 单机默认只接受 localhost/127.0.0.1/[::1]。企业前置代理（Nginx/Traefik
# + SSO）会把 Host 改成对外域名 ⇒ 写接口（设置保存、/api/shutdown）全部
# 403，"读得到、改不了"。这里给管理员一个**显式、精确匹配**的逃生口：
# 把对外域名填进 `PBC_ALLOWED_HOSTS`（逗号分隔，默认空）。
# 刻意**不**读 `X-Forwarded-Host` / `X-Forwarded-For` —— 这两个头由客户端
# 可伪造，信任它们等于把写接口暴露给整段内网。代理只改 Host 到白名单值
# 即可；未配置时行为与单机逐字一致（零放宽）。
_ALLOWED_HOSTS_ENV = "PBC_ALLOWED_HOSTS"


def allowed_hosts() -> set[str]:
    """企业代理部署的 Host 白名单（小写、精确匹配）。

    条目可写域名（匹配任意端口）或 `域名:端口`（只匹配该端口）；
    默认空集 ⇒ 仅本机地址可用。
    """
    raw = os.getenv(_ALLOWED_HOSTS_ENV, "") or ""
    return {h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip()}


def _host_name(host: str) -> str:
    """去掉端口，保留 IPv6 方括号形态（"[::1]:8000" → "[::1]"）。"""
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    return host.rsplit(":", 1)[0] if ":" in host else host


def is_local_request(request) -> bool:
    """Return True if `request` originated from the local machine.

    Used by Settings API and /api/shutdown to allow mutation ONLY from the
    local Electron renderer or localhost dev server, blocking CSRF from
    arbitrary origins.

    威胁模型：本地单用户应用。Host=localhost 已足以确认同源。
    旧版硬编码端口白名单 (8000/58765) 是过度设计——端口变更或
    Electron 动态端口时会导致 403，前端收到 403 后显示通用"失败"
    而非真实错误，排查极困难。

    Checks (in order):
      1. Host header 是本机（localhost / 127.0.0.1 / [::1]，任意端口），
         或**精确命中** `PBC_ALLOWED_HOSTS`（企业代理部署，TODO 0-84）
      2. Origin header 如果存在，其主机必须是本机或同一白名单
         Origin 为空时（Electron 内部请求或非浏览器）允许通过，
         因为 Host 已验证
    """
    host = (request.headers.get("host") or "").lower()
    if not host:
        return False
    allowed = allowed_hosts()
    local = any(host.startswith(p) for p in ("localhost:", "127.0.0.1:", "[::1]:"))
    if not local and not (host in allowed or _host_name(host) in allowed):
        return False
    origin = (request.headers.get("origin") or "").lower()
    if not origin:
        # 非浏览器请求（如 Electron 内部 fetch、curl）— Host 已验证
        return True
    # Origin 存在时，必须是本机或白名单主机（防第三方页面 CSRF）
    try:
        from urllib.parse import urlparse
        parsed = urlparse(origin)
        origin_host = (parsed.hostname or "").lower()
        return (
            origin_host in ("localhost", "127.0.0.1", "::1")
            or origin_host in allowed
            or f"[{origin_host}]" in allowed
        )
    except ValueError:
        return False


# ── 签名 URL 反刍脱敏（P1-7） ────────────────────────────────────────────
# OCR 服务的 result URL 是签名 CDN 地址（query 携带签名 token）。requests
# 的 MaxRetryError 等异常消息会回显完整 URL（含 query），这些消息一路
# 进入 jobs.error_message → 报告/飞书通知 → 反刍泄露。所有进入异常消息
# /日志的 URL 必须经 redact_urls() 过滤后再传递。
_URL_RE = None


def _build_url_re():
    global _URL_RE
    if _URL_RE is None:
        import re as _re
        # 两类形态：
        # 1) 完整 URL：https://host/path?query
        # 2) relative path + query（requests 的 MaxRetryError str 回显
        #    "with url: /zip/out.zip?X-Amz-Signature=..." — 无 scheme）
        _URL_RE = _re.compile(
            r"""\b(?:https?://[^\s"'<>]+|/[^\s"'<>?]*\?[^\s"'<>]+)""", _re.I
        )
    return _URL_RE


def redact_urls(text: str) -> str:
    """Strip query strings (signed tokens) from URLs embedded in arbitrary text.

    规则：
    - 匹配完整 URL（https?://...）与 requests 异常回显的相对路径带 query
      两种形态（`with url: /zip/out.zip?X-Amz-Signature=...`）
    - 有 query → 保留 scheme://netloc+path（或无 scheme 的相对 path），
      query 整体替换为 ?<redacted>
    - path 超长（签名也可能藏在 path 尾部）→ 截前 120 字符 + ...
    - 无 query 的普通 URL/路径原样保留（配置类 URL 泄露面为 0，保留排障）

    用于：OCR 客户端 raise 前（源头）、pipeline error_message 入库前（兜底）。
    """
    if not text or ("http" not in text.lower() and "?" not in text):
        return text
    regex = _build_url_re()

    def _redact(m):
        url = m.group(0)
        try:
            from urllib.parse import urlsplit
            p = urlsplit(url)
        except ValueError:
            return "<redacted-url>"
        if p.query:
            return f"{p.path}?<redacted>" if not p.scheme else f"{p.scheme}://{p.netloc}{p.path}?<redacted>"
        path = p.path[:120]
        if len(p.path) > 120:
            path += "..."
        return f"{p.path}" if not p.scheme else f"{p.scheme}://{p.netloc}{path}"

    return regex.sub(_redact, text)
