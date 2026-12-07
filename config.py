"""Configuration management — loads from JSON config file, exposes typed config.

Phase 5B: supports PyInstaller frozen mode. When bundled, data files (DB,
output) are redirected to %APPDATA%/PBC on Windows so the app survives
upgrades and doesn't require write access to Program Files.

Phase 7: LLM provider registry. Providers are NO LONGER hardcoded — they
are loaded from env vars. The built-in providers (deepseek, siliconflow)
remain available for backward compatibility, plus any provider declared via
LLM_PROVIDERS env var (e.g. "glm,kimi,qwen,mimo,anthropic").

Each provider is configured by 4 env vars (prefix = UPPER(name)):
  <PREFIX>_PROTOCOL: "openai" (default) | "anthropic"
  <PREFIX>_API_KEY: API key (required for the provider to be enabled)
  <PREFIX>_BASE_URL: base URL
  <PREFIX>_MODEL: model identifier

Config persistence: Settings API writes to a JSON file (config.json) in
the app data directory. On startup, JSON values are loaded into os.environ
so the rest of this module reads them via os.getenv() unchanged.
If config.json doesn't exist but a legacy .env does, it's auto-migrated.
"""
import json
import logging
import os
import sys
from pathlib import Path
from dataclasses import dataclass
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


def _app_data_dir() -> Path:
    """Get writable per-user data directory for the app.

    Returns %APPDATA%/PBC on Windows, ~/Library/Application Support/PBC on
    macOS, ~/.local/share/PBC on Linux. Created if missing.
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    pbc_dir = base / "PBC"
    pbc_dir.mkdir(parents=True, exist_ok=True)
    return pbc_dir


def _is_frozen() -> bool:
    """True when running inside PyInstaller bundle."""
    return getattr(sys, "frozen", False)


# 配置来源标签（B4-3）：两份文件装的**不是同一把凭据**，必须能区分。
CONFIG_SOURCE_REPO = "repo"        # 开发模式：仓库根 config.json
CONFIG_SOURCE_APPDATA = "appdata"  # 冻结版：%APPDATA%/PBC/config.json


def config_source() -> tuple[str, Path]:
    """当前生效配置的 ``(来源标签, 路径)`` —— **唯一**实现点。

    frozen 模式: ``%APPDATA%/PBC/config.json``
    开发模式: 仓库根 ``config.json``

    ⚠️ 为什么要标签：实测两份文件装的**不是同一把凭据** —— 仓库那份是已吊销的
    K1（报 ``401 {"code":30014,"message":"Token is invalid."}``），
    ``%APPDATA%`` 那份才可用。只报"凭据错误"会让用户无法区分
    "凭据真有问题"与"你用的是仓库里那份死 key"（B4-3）。
    """
    if _is_frozen():
        return CONFIG_SOURCE_APPDATA, _app_data_dir() / "config.json"
    return CONFIG_SOURCE_REPO, Path("config.json")


def config_search_paths(repo: Path | None = None) -> list[tuple[str, Path]]:
    """**所有**可能装凭据的 config 路径（两条都要查）。

    安全护栏若只读其中一条，在"只按装版使用"的机器上会把**生效值**判成
    "不存在" ⇒ **漏报**（安全护栏的漏报比假阳性更糟，B4-3）。
    "两条都要看"这件事收敛在这一处，脚本与自查都调它。
    """
    base = Path(repo) if repo is not None else Path(".")
    return [
        (CONFIG_SOURCE_REPO, base / "config.json"),
        (CONFIG_SOURCE_APPDATA, _app_data_dir() / "config.json"),
    ]


def dev_config_credential_hint() -> str:
    """开发模式下的显式提示；无需提示时返回空串（B4-3）。

    开发模式报 ``30014``（Token is invalid）时，用户无从知道是凭据失效还是
    "正在用仓库里那份已吊销的 key" —— 这条把两种情况**在文案上分开**，
    而不是笼统报一个凭据错误。
    """
    label, path = config_source()
    if label != CONFIG_SOURCE_REPO:
        return ""
    return (f"（开发模式正在使用仓库 {path} 中的凭据，它可能已吊销；"
            f"冻结版使用的是 {_app_data_dir() / 'config.json'}）")


def _config_path() -> Path:
    """返回 JSON 配置文件路径 —— 委托 :func:`config_source`（单一实现点）。"""
    return config_source()[1]


def _persist_env_to_config(env_key: str, value: str) -> None:
    """原子写入单个字段到 config.json + 同步 os.environ。

    用于启动时自动激活迁移：当 active provider 未配置 Key 时，
    自动切换到已配置的 provider 并持久化，避免每次启动重复迁移。
    """
    import json as _json
    import uuid as _uuid
    config_path = _config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, str] = {}
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                existing = _json.load(f)
        except (ValueError, OSError):
            existing = {}
    existing[env_key] = value
    tmp = config_path.parent / f"config.json.tmp.{os.getpid()}.{_uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(existing, f, indent=2, ensure_ascii=False)
        tmp.replace(config_path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        # 持久化失败不阻塞启动 — 内存已更新，下次启动会再次迁移
    os.environ[env_key] = value


def _env_path_legacy() -> Path:
    """返回旧版 .env 文件路径（仅用于自动迁移）。"""
    if _is_frozen():
        return _app_data_dir() / ".env"
    return Path(".env")


def _migrate_env_to_json(env_path: Path, json_path: Path) -> None:
    """一次性迁移：读取 .env 文件内容，写入 JSON 配置文件。

    保留 .env 文件原样（不删除，不重命名），仅创建 JSON 副本。
    迁移后 config.py 只读 JSON，.env 不再生效。

    对抗审查 P2-I：原实现用简易正则 ^([A-Z_]+)=..."?(.*)"?$ 解析，三个缺陷：
    (a) 行内注释 `KEY=sk-xxx # comment` 整段进 value → 迁移后密钥带垃圾
        尾巴，LLM/OCR 认证神秘失败；(b) `export KEY=...` 行首字母小写
        不匹配 → 配置静默丢失；(c) 写盘非原子。改用 dotenv 官方解析器
        （项目本就依赖 python-dotenv）+ tmp+replace 原子写盘。
    """
    import uuid
    from dotenv import dotenv_values
    config_data = dotenv_values(str(env_path))
    if not config_data:
        logger.info(f"No parseable keys in {env_path} — skipping migration")
        return
    json_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = json_path.parent / f"config.json.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(config_data, f, indent=2, ensure_ascii=False)
        tmp.replace(json_path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise  # 迁移失败上抛，由调用方决定是否继续
    logger.info(f"Migrated {len(config_data)} keys from {env_path} → {json_path}")


def _load_json_config() -> None:
    """加载 JSON 配置文件到 os.environ。

    优先级（从高到低）：
      1. JSON 配置文件（config.json）— 设置页面管理的正式配置
      2. OS 环境变量 / .env — 无 config.json 时的部署/迁移来源
      3. 代码默认值
      注意：1 优先于 2 — 设置页保存只写 config.json（os.environ 只是
      进程级镜像）；若 OS 环境变量残留旧值（如 LLM_PROVIDER 曾 export），
      JSON 必须压过它，否则每次启动设置被回滚（对抗审查 cr-17）。

    迁移逻辑：JSON 不存在但 .env 存在 → 读取 .env 写入 JSON，
    后续只读 JSON。
    """
    json_path = _config_path()

    if json_path.exists():
        # 对抗审查 P1-C：config.json 损坏（PowerShell 5.1 BOM / 手改语法
        # 错误 / 半写文件）此前在模块导入期 json.load 直接崩 → 应用无法
        # 启动（frozen 模式 exit code 1，无任何降级）。与 load_user_rules
        # 同款防御：utf-8-sig 吞 BOM + 解析失败回退空配置并告警。
        config_data: dict = {}
        try:
            with open(json_path, "r", encoding="utf-8-sig") as f:
                config_data = json.load(f)
        except (ValueError, OSError) as e:
            logger.warning(f"config.json unreadable ({e}) — starting with defaults")
        if not isinstance(config_data, dict):
            config_data = {}
        for key, value in config_data.items():
            # 无条件载入（覆盖 OS 环境变量）：设置页只写 config.json，
            # env 是进程级镜像 — 残留 env 值（重启回滚 bug 根因）必须
            # 被 JSON 压过。非标量值（user_rules 列表等）不进入
            # os.environ，由 load_user_rules() 等专用读取器直接从
            # JSON 文件获取。
            if isinstance(value, (str, int, float, bool)):
                os.environ[key] = str(value)
        logger.info(f"Loaded {len(config_data)} config keys from {json_path}")
        return

    # JSON 不存在 — 检查是否有旧版 .env 需要迁移
    env_path = _env_path_legacy()
    if env_path.exists():
        logger.info(f"Config JSON not found, migrating from {env_path}")
        try:
            _migrate_env_to_json(env_path, json_path)
        except Exception as e:
            # 对抗审查：迁移失败（磁盘满/权限/畸形 .env）此前直接上抛 —
            # 模块导入期崩溃，frozen 模式 exit code 1。迁移只是便利功能，
            # 失败不应阻断启动（用户可稍后手工修复或重跑迁移）。
            logger.warning(
                f".env migration failed ({e}) — continuing with defaults; "
                f"review {env_path} manually"
            )
        # 迁移后重新加载 JSON
        config_data = {}
        try:
            with open(json_path, "r", encoding="utf-8-sig") as f:
                config_data = json.load(f)
        except (ValueError, OSError) as e:
            logger.warning(f"config.json unreadable after migration ({e})")
        if not isinstance(config_data, dict):
            config_data = {}
        for key, value in config_data.items():
            if isinstance(value, (str, int, float, bool)):
                os.environ[key] = str(value)
        logger.info(f"Loaded {len(config_data)} config keys from {json_path} (after migration)")
        return

    # JSON 和 .env 都不存在 — 开发模式尝试 load_dotenv（项目根 .env）
    if not _is_frozen():
        load_dotenv()
    # else: frozen 模式无配置文件，依赖 OS 环境变量或默认值


# 加载配置到 os.environ
_load_json_config()


# ============================================================
# User-defined compliance rules (Phase 10)
# ============================================================

_USER_RULES_KEY = "user_rules"

# 用户规则上限 — 单一来源（T2.4：settings API 校验与 load_user_rules 截断
# 共用，此前两处各写一遍，调整上限时容易改一处漏一处）
USER_RULES_MAX = 100
USER_RULES_TEXT_MAX = 1000


def load_user_rules() -> list[dict]:
    """读取用户在设置页填写的合规规则（config.json 的 user_rules 数组）。

    规则结构: {"id": str, "text": str, "active": bool, "created_at": str}
    过滤掉结构不合法或 text 为空的条目。active 缺省视为启用。
    返回的列表用于跨页分析时注入 LLM prompt（工厂/产品专属合规约束）。
    """
    json_path = _config_path()
    if not json_path.exists():
        return []
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        rules = data.get(_USER_RULES_KEY, [])
    except (json.JSONDecodeError, OSError, TypeError):
        logger.warning(f"Failed to read user_rules from {json_path}")
        return []
    if not isinstance(rules, list):
        return []
    valid = []
    for r in rules:
        if not isinstance(r, dict):
            continue
        text = r.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        valid.append({
            "id": str(r.get("id", "")) or uuid_str(),
            "text": text.strip(),
            "active": bool(r.get("active", True)),
            "created_at": str(r.get("created_at", "")),
        })
    return valid[: USER_RULES_MAX]


def uuid_str() -> str:
    """生成短 UUID（规则 id 等使用）。"""
    import uuid as _uuid
    return _uuid.uuid4().hex[:12]


# 规则开关（M4/T4.0）：config.json 顶层 rules.disabled 数组，按规则 id 关闭。
_RULES_KEY = "rules"


_KB_KEY = "kb"


def load_disabled_kb_sources() -> list[str]:
    """读取被关闭的知识库来源 id（config.json 的 `kb.disabled_sources`）。

    供 core.kb.retriever.enabled_source_ids() 使用：允许按来源关闭语料
    （如现场只认中国法规、不需要 FDA/EU 条款）。与 load_disabled_rule_ids
    同构：读取失败/结构非法一律返回空列表（= 全部启用）——知识库是增强项，
    绝不因配置问题而静默清空检索结果。
    """
    json_path = _config_path()
    if not json_path.exists():
        return []
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError, TypeError):
        logger.warning(f"Failed to read kb config from {json_path}")
        return []
    kb = data.get(_KB_KEY, {})
    if not isinstance(kb, dict):
        return []
    disabled = kb.get("disabled_sources", [])
    if not isinstance(disabled, list):
        return []
    return [str(x) for x in disabled if isinstance(x, (str, int))]


def load_disabled_rule_ids() -> list[str]:
    """读取被关闭的规则 id（config.json 的 `rules.disabled` 数组）。

    供 core.rules.registry.enabled_rule_specs() 使用：允许按 id 关闭某条规则
    （如现场无该工艺），使"规则是否合理"可配置可审计（T4.0）。
    读取失败/结构非法一律返回空列表（= 全部启用）—— 绝不因配置问题而
    静默禁用规则（合规检查宁可多报不可漏检）。
    """
    json_path = _config_path()
    if not json_path.exists():
        return []
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError, TypeError):
        logger.warning(f"Failed to read rules config from {json_path}")
        return []
    rules = data.get(_RULES_KEY, {})
    if not isinstance(rules, dict):
        return []
    disabled = rules.get("disabled", [])
    if not isinstance(disabled, list):
        return []
    return [str(x) for x in disabled if isinstance(x, (str, int))]


# ============================================================
# Feishu notification (Phase 12)

# 通知触发状态白名单 — 单一来源（T2.4：load_feishu_config 过滤与
# settings API 校验共用；此前两份同义 set，改白名单要同步两处）
FEISHU_ALLOWED_EVENTS = ("review", "partial_review", "error", "cancelled")

_FEISHU_DEFAULTS: dict = {
    "enabled": False,
    "mode": "webhook",        # "webhook" (group custom bot) | "app_bot" (self-built app DM)
    "webhook_url": "",
    "secret": "",
    "app_id": "",
    "app_secret": "",
    "open_id": "",            # receiver open_id (app-scoped, ou_ prefix)
    "mobile": "",             # receiver mobile (optional helper to resolve open_id)
    "events": ["review", "partial_review", "error"],
    # 复核页基础地址（卡片按钮跳转用，仅展示不 fetch）。空 = 回退本机
    # http://127.0.0.1:{app.port}；局域网共享复核时填可访问的主机地址。
    "review_base_url": "",
}


def _feishu_bool_flag(data: dict, key: str, default: bool = False) -> bool:
    """Parse a possibly-string boolean from raw config.json."""
    raw = data.get(key, default)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(raw)


def load_feishu_config() -> dict:
    """读取飞书通知配置（config.json 顶层键，Settings 页可编辑）。

    键: feishu_enabled / feishu_mode / feishu_webhook_url / feishu_secret /
        feishu_app_id / feishu_app_secret / feishu_open_id / feishu_mobile /
        feishu_events
    mode 支持两种通道：
      - "webhook": 自定义群机器人（发到群里，附签名/关键词）
      - "app_bot": 企业自建应用机器人（发单聊给个人，需 app_id +
        app_secret + 接收者 open_id 或手机号）
    events 为逗号分隔的触发状态白名单（默认 review,partial_review,error）。
    读取失败时返回默认值（与 load_user_rules 同款防御式读取）。
    """
    json_path = _config_path()
    out = dict(_FEISHU_DEFAULTS)
    if not json_path.exists():
        return out
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError, TypeError):
        logger.warning(f"Failed to read feishu config from {json_path}")
        return out
    out["enabled"] = _feishu_bool_flag(data, "feishu_enabled", False)
    mode = str(data.get("feishu_mode", "webhook")).strip().lower()
    out["mode"] = mode if mode in ("webhook", "app_bot") else "webhook"
    out["webhook_url"] = str(data.get("feishu_webhook_url", "")).strip()
    out["secret"] = str(data.get("feishu_secret", "")).strip()
    out["app_id"] = str(data.get("feishu_app_id", "")).strip()
    # ② 落盘加密（P3）：密文在此解密；存量明文前缀感知原样返回
    from core.secret_store import unprotect
    out["app_secret"] = unprotect(str(data.get("feishu_app_secret", "")).strip())
    out["open_id"] = str(data.get("feishu_open_id", "")).strip()
    out["mobile"] = str(data.get("feishu_mobile", "")).strip()
    out["review_base_url"] = str(data.get("feishu_review_base_url", "")).strip()
    events = data.get("feishu_events")
    # 对抗审查：feishu_events 理论上应是逗号分隔字符串；若 config.json
    # 被手改/旧版写入成 list/bool，str() 会把它变成 "['a', 'b']" 之类的
    # 垃圾事件名（触发条件误判）。非字符串按未配置处理。
    if isinstance(events, str) and events.strip():
        parsed_events = [e.strip() for e in events.split(",") if e.strip()]
        # 白名单：非法状态名直接丢弃（防脏数据进通知开关）
        parsed_events = [e for e in parsed_events if e in FEISHU_ALLOWED_EVENTS]
        if parsed_events:
            out["events"] = parsed_events
    return out


def migrate_feishu_app_secret() -> bool:
    """一次性迁移：存量明文 feishu_app_secret → DPAPI 密文（幂等、原子写）。

    实现在叶子模块 ``core.secret_store.migrate_json_secret``；启动时调用。
    """
    from core.secret_store import migrate_json_secret
    return migrate_json_secret(_config_path(), "feishu_app_secret",
                               env_key="feishu_app_secret")


# ============================================================
# Provider configuration (Phase 7)
# ============================================================

@dataclass
class ProviderConfig:
    """Generic LLM provider configuration.

    protocol:
      - "openai": OpenAI Chat Completions API (/v1/chat/completions).
        Used by DeepSeek, SiliconFlow, GLM (Zhipu), Kimi (Moonshot),
        Qwen (DashScope compatible mode), MiMo (Xiaomi), OpenAI itself.
      - "anthropic": Anthropic Messages API (/v1/messages) with x-api-key
        auth + anthropic-version header + top-level system field.
        Used by Claude models via the native Anthropic SDK.
    """
    name: str
    protocol: str = "openai"
    api_key: str = ""
    base_url: str = ""
    model: str = ""


# Backward-compatible aliases (so existing config["deepseek"] etc. keep working
# but are now instances of the same ProviderConfig type).
DeepSeekConfig = ProviderConfig
SiliconFlowConfig = ProviderConfig


@dataclass
class PaddleOCRConfig:
    api_url: str
    token: str
    model: str


# MinerU 可配置取值（T2.2 集中单一来源；settings API 后端 + 前端下拉共用）
MINERU_MODEL_VERSIONS = {"pipeline", "vlm", "MinerU-HTML"}
MINERU_LANGUAGES = {"ch", "en"}


@dataclass
class MinerUConfig:
    """MinerU 精准解析 API 配置。

    Token 在 https://mineru.net/apiManage 页面创建。
    base_url: 默认官方 https://mineru.net/api/v4；私有化/代理场景覆盖。
    model_version: pipeline (默认) / vlm (推荐,精度更高) / MinerU-HTML
    language: ch / en
    """
    token: str
    base_url: str
    model_version: str
    language: str
    enable_formula: bool
    enable_table: bool


@dataclass
class AppConfig:
    host: str
    port: int
    database_path: str
    output_dir: str
    llm_provider: str
    ocr_backend: str  # "paddle" | "mineru"
    llm_concurrency: int  # Stage 2 并发 LLM 页面分析数
    ocr_slices: int  # MinerU 分片 OCR 页数/片（1=不分片，流式逐片分析）
    llm_context_window: int  # LLM 上下文窗口（tokens）— Round 7 跨页摘要预算推导依据
    ocr_dual_compare: bool  # 门禁 3：主后端成功后用备选后端复跑并对比（成本翻倍，opt-in）
    kb_prompt_inject: bool  # KB-2：知识库条文参考注入（RAG grounding，默认开）
    llm_json_mode: bool  # 结构化输出：openai 协议 json_object 模式（网关不支持自动降级）
    # vLLM 类网关的思考模式开关（`extra_body.chat_template_kwargs.enable_thinking`）。
    # None = 不发送该参数（走网关默认）；True/False = 显式开启/关闭。
    # 只对 openai 协议有效；发给不支持该字段的云厂商会 400，故默认 None。
    llm_enable_thinking: bool | None
    # ── 混合路由（H0，Round46）：LLM 内外部切换策略 ──────────────────
    # 默认 False = fail-closed：内部 provider 失败时受限数据（真实批记录）
    # **绝不静默外溢**到外部云；须显式授权（全局 env/settings 或任务级
    # allow_external）后才允许有序 fallback，且每跳写 llm_fallback 审计。
    llm_external_fallback: bool = False
    llm_fallback_order: str = ""  # 逗号分隔 provider 名；空 = 注册表顺序
    llm_internal_providers: str = "internal"  # 数据驻留内的 provider 名集合
    llm_breaker_fails: int = 3  # per-provider 熔断：连续失败阈值
    llm_breaker_cooldown: int = 60  # 熔断 open TTL（秒），到期 half-open 试探


def _load_provider(name: str) -> ProviderConfig:
    """Load a single provider from env vars by name.

    Env vars follow the pattern <UPPER(name)>_{PROTOCOL,API_KEY,BASE_URL,MODEL}.
    """
    prefix = name.upper()
    return ProviderConfig(
        name=name,
        protocol=os.getenv(f"{prefix}_PROTOCOL", "openai").lower(),
        api_key=os.getenv(f"{prefix}_API_KEY", ""),
        base_url=os.getenv(f"{prefix}_BASE_URL", ""),
        model=os.getenv(f"{prefix}_MODEL", ""),
    )


#: 内置（不可经设置页删除）的 provider。`internal` 是内网/私有部署网关的
#: 空白占位：只提供名字与 openai 协议，端点/模型/密钥由运行时注入。
BUILTIN_PROVIDERS: tuple[str, ...] = ("deepseek", "siliconflow", "internal")


def _load_all_providers() -> dict[str, ProviderConfig]:
    """Load all configured providers from env vars.

    Strategy:
      1. Built-in defaults for deepseek + siliconflow (backward compatible).
      2. Additional providers declared in LLM_PROVIDERS env var
         (comma-separated list, e.g. "glm,kimi,qwen,mimo,anthropic").
      3. Any provider with an API key set is registered; providers without
         a key are still registered but flagged as "not configured" via
         the empty api_key (the Settings UI displays this state).
    """
    providers: dict[str, ProviderConfig] = {}

    # Built-in providers with sensible defaults (legacy behavior)
    providers["deepseek"] = ProviderConfig(
        name="deepseek",
        protocol=os.getenv("DEEPSEEK_PROTOCOL", "openai").lower(),
        api_key=os.getenv("DEEPSEEK_API_KEY", ""),
        base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"),
        model=os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
    )
    providers["siliconflow"] = ProviderConfig(
        name="siliconflow",
        protocol=os.getenv("SILICONFLOW_PROTOCOL", "openai").lower(),
        api_key=os.getenv("SILICONFLOW_API_KEY", ""),
        base_url=os.getenv("SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1"),
        model=os.getenv("SILICONFLOW_MODEL", "deepseek-ai/DeepSeek-V3.2"),
    )

    # 企业内网 / 私有部署网关（OpenAI 兼容）。
    #
    # 这里**只注册名字与协议，base_url / model / key 一律留空** —— 内网地址、
    # 模型名与密钥都是内部信息，不得写进仓库（运行时经设置页写入 config.json，
    # 或经 INTERNAL_* 环境变量注入；两者都已被 .gitignore 覆盖）。
    providers["internal"] = _load_provider("internal")

    # Custom providers via LLM_PROVIDERS env var
    custom_list = os.getenv("LLM_PROVIDERS", "")
    if custom_list:
        for raw_name in custom_list.split(","):
            name = raw_name.strip().lower()
            if not name or name in providers:
                continue
            providers[name] = _load_provider(name)

    return providers


# 对抗审查(cr-11): env 中的非法整数值（误配置）不应导致 import 崩溃
def _env_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, str(default)))
    except (TypeError, ValueError):
        logger.warning(f"Invalid {key} in env, using default {default}")
        return default


def _env_tristate(key: str) -> bool | None:
    """三态开关：``auto``/空 ⇒ None（不下发参数），真/假 ⇒ True/False。

    非法值按 None 处理（与 `_env_int` 同策略：误配置不崩导入，只是不生效）。
    """
    raw = os.getenv(key, "").strip().lower()
    if raw in ("", "auto", "default"):
        return None
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    logger.warning(f"Invalid {key}={raw!r} (expected true/false/auto), using auto")
    return None


# ============================================================
# Vision cross-check gate (P1a / #159) — opt-in，默认关闭
# ============================================================

@dataclass
class VisionConfig:
    """定向视觉互证配置。

    provider 是临时 ProviderConfig：复用某个**已注册** provider 的
    protocol/base_url/api_key，模型独立指定（VISION_MODEL）——
    文本主力模型未必能读图，互证模型必须单独选。
    """
    provider: ProviderConfig
    max_pages: int
    max_cells: int


def load_vision_config() -> VisionConfig | None:
    """读取视觉互证配置；缺任一必填项返回 None（整个门禁 no-op）。

    env:
      VISION_PROVIDER: 已注册 provider 名（复用其端点与 Key）
      VISION_MODEL:    视觉模型标识（必填）
      VISION_MAX_PAGES / VISION_MAX_CELLS: 成本上限（默认 3 页 / 每页 8 格）

    与 _env_int 同策略：误配置不崩、只是不生效。日志不打印端点/模型名。
    """
    name = os.getenv("VISION_PROVIDER", "").strip().lower()
    model = os.getenv("VISION_MODEL", "").strip()
    if not name or not model:
        return None
    base = _load_all_providers().get(name)
    if base is None or not base.api_key:
        logger.warning(
            "VISION_PROVIDER 未注册或缺少 API Key — 视觉互证不启用"
        )
        return None
    return VisionConfig(
        provider=ProviderConfig(
            name="_vision_gate",
            protocol=base.protocol,
            api_key=base.api_key,
            base_url=base.base_url,
            model=model,
        ),
        max_pages=max(1, _env_int("VISION_MAX_PAGES", 3)),
        max_cells=max(1, _env_int("VISION_MAX_CELLS", 8)),
    )


# ── 上传限额（单一真值）──────────────────────────────────────────────
#
# **三处都由这里派生**：后端强制（api/jobs）、前端预检（static/upload.js）、
# 页面文案（templates/upload.html）。历史缺陷：200MB 被分别写死在
# `api/jobs/__init__._MAX_PDF_BYTES`、`api/jobs/upload.py` 的错误消息、
# `static/upload.js` 的比较式、`templates/upload.html` 的提示文字 —— 四处
# 各自独立，任一处调整都会静默漂移（前端放行、后端拒绝，反之亦然）。
#
# 页数上限的**定标依据**（实测推导，非照抄云厂商）：
#   实测真实 51 页批记录（job 95a27d88-52b，Paddle）：
#     Stage1 OCR   460.5s（9.0 s/页）
#     Stage2 逐页 LLM 分析 1163.7s（22.8 s/页）
#     全链 1889s（32.7 s/页）
#   ① 云厂商的 1,000~3,000 页**不可移植** —— 页数上限是"单页成本"的函数，不是
#      可移植的常量。有出处的对照（2026-08 公开牌价，见 docs/UPLOAD_LIMITS.md §2）：
#      三大云纯文本抽取统一约 $1.50/1,000 页（=$0.0015/页）；结构化/生成式抽取
#      $10~50/1,000 页，两者相差 10~30 倍。本链路每页要跑手写体 OCR + 一次逐页
#      LLM 生成，**按调用性质属后者（最贵档）**，故同页数的代价远高于云厂商的
#      纯文本档。**可移植的量是"墙钟时间预算"，不是页数。**
#   ② 既有的 core/ocr_client.POLL_TIMEOUT_MAX=3600s 在 100 页即封顶
#      （600 + 30×页数）。按 OCR 9.0 s/页，400 页即打满 1 小时；而拥堵日
#      单页可达数十秒（见 static/eta.js 注释中"单页排队 500-1000s"的记载），
#      故不能贴边取值。
#   ③ 取 200 页 = OCR 预估 1800s，对 3600s 上限留 **2× 余量**，同时高于任何
#      单批记录的合理规模（典型 20~120 页，本样本 51 页）。200 页全链预估
#      ≈ 1.8 小时，已属"必须事先告知用户"的量级。
#
# 两者正交：体积上限挡"巨文件"，页数上限挡"低密度但极长"的 PDF
# （数字排版件可能 50KB/页，200MB 能装下数千页而体积检查毫无察觉）。
#
# ⚠️ 页数读取失败时（pdf_page_count==0，见 upload.py 的容错分支）**不得**
# 以此为据拒绝 —— 部分损坏 PDF 云端 OCR 可能仍能处理。
UPLOAD_LIMITS = {
    "max_bytes": _env_int("MAX_UPLOAD_BYTES", 200 * 1024 * 1024),
    "max_pages": _env_int("MAX_UPLOAD_PAGES", 200),
    "warn_pages": _env_int("WARN_UPLOAD_PAGES", 80),
    # 单页耗时先验（秒）— 用于软告警里的"预估耗时"，取自上述实测。
    # 随上游拥堵波动，故表述为"预估"而非承诺。
    "sec_per_page_ocr": 9.0,
    "sec_per_page_total": 32.7,
}


def _normalize_upload_limits(limits: dict) -> dict:
    """把误配置的限额收敛到自洽区间（非法值不崩溃、不产生荒谬语义）。

    - 页数上限必须 ≥2：1 页上限等于拒绝一切多页批记录，必是误配置；
    - 软告警阈值必须落在 [1, max_pages)：等于或超过硬上限会让告警永不触发，
      小于 1 会每份文件都告警。
    """
    out = dict(limits)
    max_pages = out.get("max_pages", 200)
    if not isinstance(max_pages, int) or max_pages < 2:
        logger.warning(f"Invalid max_pages={max_pages!r}, using 200")
        max_pages = 200
    out["max_pages"] = max_pages
    warn = out.get("warn_pages", 80)
    if not isinstance(warn, int) or not (1 <= warn < max_pages):
        logger.warning(
            f"Invalid warn_pages={warn!r} (max_pages={max_pages}), using default"
        )
        warn = min(80, max_pages - 1)
    out["warn_pages"] = warn
    return out


UPLOAD_LIMITS = _normalize_upload_limits(UPLOAD_LIMITS)


def check_upload_page_limits(
    page_count: int, limits: dict | None = None
) -> tuple[str | None, str | None]:
    """页数限额判定 —— 返回 ``(reject_detail, warn_text)``。

    **纯函数**：上下限文案与判定留在一处（与数值同源），既避免"数值改了、
    文案没改"的漂移，也让策略语义可脱离 HTTP 层直接单测（无需构造真实 PDF）。

    - ``page_count <= 0``：页数未知 / 读取失败 → 一律放行。部分损坏 PDF 云端
      OCR 可能仍能处理，拦掉等于把"可能成功"变成"必然失败"（既有行为，
      见 upload.py 的容错分支）。
    - 超硬上限：拒绝，提示含真实页数与上限，并给出可执行动作（按批次拆分）。
    - 超软阈值：放行并返回预估耗时文案 —— 对常态文件不吭声，否则等于没告警。
    """
    lim = limits if limits is not None else UPLOAD_LIMITS
    if page_count <= 0:
        return None, None
    if page_count > lim["max_pages"]:
        return (
            f"PDF 共 {page_count} 页，超过单文件上限 {lim['max_pages']} 页。"
            f"请按批次拆分后分别上传。",
            None,
        )
    if page_count > lim["warn_pages"]:
        est_minutes = page_count * lim["sec_per_page_total"] / 60
        return None, (
            f"页数较多（{page_count} 页），预估耗时约 {est_minutes:.0f} 分钟，"
            f"并会消耗较多 OCR / LLM 配额。"
        )
    return None, None


# 测试/占位 Key —— **单一来源**（settings API 的 configured 标志与此共用）。
#
# 🔴 B4-4：**不得用子串匹配**。旧实现是
#     `not any(p in key.lower() for p in TEST_KEY_PATTERNS)`
# 于是**真实 key 只要恰好含 `placeholder` / `xxxxx` / `test-key` 等子串**
# 就会被判成"未配置"，进而触发启动期的 provider 自动改写
# （`load_config` 的 auto-activate）⇒ **生产环境静默换模型**：
# 「你以为的模型 ≠ 实际跑的模型」，且事后难追溯（GMP 硬伤）。
#
# 改为**精确校验**：
#   1. `_PLACEHOLDER_VALUES` —— 与占位值**整串相等**（大小写无关）；
#   2. `_PLACEHOLDER_PREFIXES` —— **模板前缀**（`sk-your-...` / `sk-test...` 这类
#      前缀只可能来自 `.env.example`，真实 key 不会以它开头）。
# ⚠️ 刻意**不**加"长度阈值"：`api/settings/read.py` 的历史注释已记录过
#   `len(key) >= 20` 的教训 —— 它把真实但较短的 token 判成"未配置"，
#   造成"界面说未配置、后端实际能调通"的状态矛盾。同理也**不**要求 `sk-` 前缀
#   （自建网关 / OCR token 未必是 OpenAI 形态）。
_PLACEHOLDER_VALUES = frozenset({
    "",
    "placeholder",
    "changeme",
    "change-me",
    "xxxxx",
    "xxxx",
    "your-api-key",
    "your-api-key-here",
    "your_api_key",
    # `sk-your-...` 是**词模板**（后接字母，如 `sk-your-api-key`），
    # 与真实 key 无法用"前缀后接非字母"区分 ⇒ 只能列成**精确值**，
    # 不能放进 `_PLACEHOLDER_PREFIXES`（否则 `sk-yourkey-real-123` 会被误杀）。
    "sk-your-api-key",
    "sk-your-api-key-here",
    "sk-your-key",
    "sk-your-token",
    "none",
    "null",
})

#: 模板前缀 —— **必须后接非字母**（串尾 / `-` / `_` / `.`）才判定为占位。
#: 只收"前缀之后一定是分隔符"的形态；词模板（`sk-your-<words>`）请走精确值。
_PLACEHOLDER_PREFIXES = (
    "sk-test",
    "sk-glm-test",
    "sk-ant-test",
    "sk-example",
    "sk-placeholder",
    "test-key",
    "placeholder-",
)

#: 向后兼容别名**已移除**（B4-4）：旧名 `TEST_KEY_PATTERNS` 的子串语义本身就是
#: 缺陷来源，且改名后**零消费点**（`api/settings/read.py` 已改为共用
#: `_is_real_key`）⇒ 按"零消费的公开 API 即负债"删除，避免有人再拿去写子串匹配。


def _is_real_key(key: str) -> bool:
    """**精确格式校验**：key 是否像一个真实凭据（而非占位值）。

    🔴 B4-4：**唯一实现点** —— `api/settings/read.py` 曾手抄一份同逻辑
    （`_is_real_api_key`，同样子串匹配）；两处必须共用本函数，否则
    "UI 的 configured 标志"与"启动期的切换判定"会各自漂移。

    判定（全部为精确/锚定比较，**不含任何子串包含判断**）：
      1. 非空，且**首尾无空白**（含空白的值一定是粘贴事故）；
      2. 不**整串等于** `_PLACEHOLDER_VALUES` 里的占位值；
      3. 不以 `_PLACEHOLDER_PREFIXES` 里的模板前缀开头。

    ⇒ 「真实 key 含 `placeholder` 子串但格式合法」必须返回 ``True``
    （否则会触发生产环境静默换 provider，见 B4-4 的验收 ②）。

    ⚠️ **前缀必须后接"非字母"**（串尾 / `-` / `_` / `.`）——
    这是本函数**唯一**容易再犯一次同类错误的地方：朴素 `startswith("sk-ant-test")`
    会把真实 key `sk-ant-testing-...` 判成占位（实测被护栏当场抓住）。
    `.env.example` 里的占位值是 `sk-test` / `sk-test-1234` / `sk-your-api-key`
    这类形态，前缀之后必是分隔符或串尾；真实 key 则继续是字母。
    判不准时**偏保守地当作"真"** —— 误判为"真"只是少提示一次，
    误判为"假"却会在生产环境换掉模型。
    """
    if not key:
        return False
    k = key.strip()
    if not k or k != key:
        return False
    kl = k.lower()
    if kl in _PLACEHOLDER_VALUES:
        return False
    for p in _PLACEHOLDER_PREFIXES:
        if kl == p:
            return False
        if kl.startswith(p) and not kl[len(p)].isalpha():
            return False
    return True


#: 最近一次 `load_config()` 的「provider 自动改写」事实 —— **界面可见性的唯一来源**。
#:
#: 🔴 B4-4 ②：切换发生在 **import 期**（`load_config()` → `config = load_config()`），
#: 比前端加载**更早**，所以前端"自己再切一次并提示"的那条路径会被**绕过**
#: （后端已把 provider 换成有 Key 的那个 ⇒ 前端条件不再成立 ⇒ 冒泡不出任何提示）
#: ⇒ 用户看到的就是"provider 被静默换掉"。
#: 解决办法：把这次决策**记在这里**，由 `GET /api/settings` 回传给前端显示。
#: `None` = 本次启动没有发生需要提示的事。
AUTO_ACTIVATE_NOTICE: dict | None = None


def _resolve_active_provider(providers: dict) -> tuple[str, dict | None]:
    """决定 active provider；必要时回退，并返回 ``(name, notice)``。

    🔴 B4-4：本函数是 "provider 自动改写" 的**唯一实现点**。
    （前端 `static/settings.js` 曾**也**做一遍同样的切换 —— 两份实现，
    且前端那份用的是"占位判定"结果 ⇒ 两处都可能改用户的选择。现已移除前端那份。）

    **回退只允许在一种情况下发生**（B4-4 ①）：

    - 用户**没有显式选择**过 provider（`LLM_PROVIDER` 在配置里不存在 ⇒ 用的是默认值），
    - **且** active provider 的 Key **字面为空**（不是"看起来像占位值"），
    - **且** 另有 provider 的 Key **字面非空**。

    ⚠️ **不得用"测试/占位判定"（`_is_real_key`）做生产切换**：
    启发式一旦误判（真实 key 含 `placeholder` 子串等），就会在**生产环境静默换模型**。
    这里只做**字面空/非空**判断 —— 那是可证伪、可复现的；启发式不是。
    `_is_real_key` 现在只服务于 UI 的 `configured` 标志（显示层）。

    Returns:
        ``(provider 名, notice)``。``notice`` 为 ``None`` = 无事发生；
        否则形如 ``{"applied": bool, "from": str, "to": str | None, "reason": str}``，
        其中 ``applied=False`` 表示"**本可以回退但按规则没有回退**"（需提示用户）。
    """
    raw = (os.getenv("LLM_PROVIDER") or "").strip()
    explicit = bool(raw)          # 配置里写了 LLM_PROVIDER ⇒ 用户显式选过
    llm_provider = raw.lower() or "deepseek"
    if llm_provider not in providers:   # 拼写错误 / 未注册 ⇒ 回退默认
        llm_provider = "deepseek"

    active = providers.get(llm_provider)
    if active is None or (active.api_key or "").strip():
        return llm_provider, None          # 已配置（或无处可判）⇒ 不干预

    if explicit:
        # 用户**显式选过** ⇒ 绝不改写（B4-4 验收 ①）。只如实上报，由界面提示。
        logger.warning(
            "Provider %r has no API key configured, but LLM_PROVIDER was set "
            "explicitly — NOT auto-switching (respecting the explicit choice).",
            llm_provider,
        )
        return llm_provider, {
            "applied": False,
            "from": llm_provider,
            "to": None,
            "reason": (
                f"{llm_provider} 未配置 API Key；因其为显式选择，系统不会自动改为"
                f"其它 provider —— 请在设置页填写 Key 或手动切换。"
            ),
        }

    candidate = next(
        ((n, c) for n, c in providers.items()
         if n != llm_provider and (c.api_key or "").strip()),
        None,
    )
    if candidate is None:
        return llm_provider, None          # 一个 Key 都没配 ⇒ 无处可回退

    name = candidate[0]
    logger.warning(
        "Auto-activating provider %r (active %r has no API key configured, "
        "and LLM_PROVIDER was not explicitly set)", name, llm_provider,
    )
    os.environ["LLM_PROVIDER"] = name
    _persist_env_to_config("LLM_PROVIDER", name)
    return name, {
        "applied": True,
        "from": llm_provider,
        "to": name,
        "reason": f"{llm_provider} 未配置 API Key，已自动切换到 {name}。",
    }


def load_config():
    # Phase 5B: in frozen mode, redirect db/output to per-user APPDATA dir
    # so the bundled exe doesn't need write access to Program Files.
    #
    # E2E fix: the .env file at %APPDATA%/PBC/.env may contain relative
    # DATABASE_PATH / OUTPUT_DIR values (e.g. "data/pharma.db") left over
    # from development sessions or written by the Settings API. In frozen
    # mode these relative paths resolve against the exe's CWD, NOT APPDATA,
    # violating the constraint that data must live in %APPDATA%/PBC/.
    # Fix: in frozen mode, always force APPDATA paths for db/output,
    # ignoring any relative-path override from .env. An absolute path in
    # .env is still respected (intentional user configuration).
    if _is_frozen():
        data_dir = _app_data_dir()
        default_db = str(data_dir / "data.db")
        default_output = str(data_dir / "output")
        _env_db = os.getenv("DATABASE_PATH", "")
        _env_output = os.getenv("OUTPUT_DIR", "")
        # Only respect env override if it's an absolute path (intentional).
        # Relative paths from dev .env are ignored — they'd land in the exe
        # CWD and survive upgrades, defeating the APPDATA redirect.
        db_path = _env_db if (_env_db and os.path.isabs(_env_db)) else default_db
        output_dir = _env_output if (_env_output and os.path.isabs(_env_output)) else default_output
    else:
        db_path = os.getenv("DATABASE_PATH", "data/pharma.db")
        output_dir = os.getenv("OUTPUT_DIR", "output")

    providers = _load_all_providers()
    global AUTO_ACTIVATE_NOTICE
    llm_provider, AUTO_ACTIVATE_NOTICE = _resolve_active_provider(providers)

    return {
        # Backward-compatible top-level entries (singletons of the same dataclass)
        "deepseek": providers.get("deepseek", ProviderConfig(name="deepseek")),
        "siliconflow": providers.get("siliconflow", ProviderConfig(name="siliconflow")),
        # New registry — preferred for LLMClient + Settings UI
        "providers": providers,
        "paddle_ocr": PaddleOCRConfig(
            api_url=os.getenv("PADDLE_OCR_API_URL", ""),
            token=os.getenv("PADDLE_OCR_TOKEN", ""),
            model=os.getenv("PADDLE_OCR_MODEL", "PaddleOCR-VL-1.8"),
        ),
        "mineru": MinerUConfig(
            token=os.getenv("MINERU_TOKEN", ""),
            base_url=os.getenv("MINERU_BASE_URL", "https://mineru.net/api/v4"),
            model_version=os.getenv("MINERU_MODEL_VERSION", "vlm"),
            language=os.getenv("MINERU_LANGUAGE", "ch"),
            enable_formula=os.getenv("MINERU_ENABLE_FORMULA", "true").lower() == "true",
            enable_table=os.getenv("MINERU_ENABLE_TABLE", "true").lower() == "true",
        ),
        "app": AppConfig(
            host=os.getenv("APP_HOST", "127.0.0.1"),
            # Phase 8: prefer PORT (set by Electron + used by server.py) over
            # APP_PORT. Previously /api/settings returned port=8000 even when
            # the server was actually running on 58765 (Electron's default).
            port=_env_int("PORT", _env_int("APP_PORT", 8000)),
            database_path=db_path,
            output_dir=output_dir,
            llm_provider=llm_provider,
            ocr_backend=os.getenv("OCR_BACKEND", "paddle"),
            llm_concurrency=_env_int("LLM_CONCURRENCY", 5),
            # MinerU 分片 OCR：每片 N 页，片完成即分析（流式输出）。
            # 1 = 不分片（整份 PDF 一次提交，等全部 OCR 完成再分析）。
            ocr_slices=_env_int("OCR_SLICES", 1),
            # Round 7: LLM 上下文窗口（tokens）。跨页分析摘要按窗口预算
            # 推导（35% 窗口 × 1.6 字符/token），防止大 job（200 页+）
            # 或小窗口模型（GLM/Kimi 32K）的提示词溢出。默认 128K
            # （DeepSeek-V3.2 / 通用大窗口）。
            llm_context_window=_env_int("LLM_CONTEXT_WINDOW", 128_000),
            # 门禁 3（OCR_GOLDEN_CORPUS.md）：双后端输出对比。默认关闭 —
            # 每个任务多跑一次完整 OCR（分钟级 + 上游配额），按需开启。
            ocr_dual_compare=os.getenv("OCR_DUAL_COMPARE", "false").lower()
            in ("1", "true", "yes"),
            # KB-2: 知识库条文参考注入（RAG grounding）。默认开启；
            # 关闭后仅保留后置引用富集（findings.kb_refs 不受影响）。
            kb_prompt_inject=os.getenv("KB_PROMPT_INJECT", "true").lower()
            in ("1", "true", "yes"),
            # P1-7 结构化输出：**默认开启**（M2/T2.10）—— json_object 显著降低
            # "JSON 修复链"重试开销（实测曾触发 330s fix-hint 重试）。兼容网关
            # 首次 400 会自动降级重试一次并**按 provider 会话内禁用**，故默认开
            # 不会让不支持的网关失败。置 LLM_JSON_MODE=false 可强制关闭。
            llm_json_mode=os.getenv("LLM_JSON_MODE", "true").lower()
            in ("1", "true", "yes"),
            # 思考模式（vLLM 网关常见）：默认 auto = 不下发参数，保持网关默认行为。
            # 27B 级模型开思考会显著拉长延迟/token 数，内部部署可按需关闭。
            llm_enable_thinking=_env_tristate("LLM_ENABLE_THINKING"),
            # 混合路由（H0）：外溢默认 off（fail-closed），显式授权才开。
            llm_external_fallback=os.getenv("LLM_EXTERNAL_FALLBACK", "false").lower()
            in ("1", "true", "yes", "on"),
            llm_fallback_order=os.getenv("LLM_FALLBACK_ORDER", ""),
            llm_internal_providers=os.getenv("LLM_INTERNAL_PROVIDERS", "internal"),
            llm_breaker_fails=max(1, _env_int("LLM_BREAKER_FAILS", 3)),
            llm_breaker_cooldown=max(1, _env_int("LLM_BREAKER_COOLDOWN", 60)),
        ),
    }


config = load_config()


def update_config(updates: dict):
    """运行时更新内存中的 config 对象（写入 config.json 后调用）。

    解决供应商切换 bug：保存后立即生效，无需重启。

    Supports:
      - llm_provider / ocr_backend switches
      - Per-provider fields: <provider>_protocol / _api_key / _base_url / _model
      - PaddleOCR / MinerU fields
      - Adding a NEW provider via 'llm_providers_add' (comma-separated list)

    Args:
        updates: 字段名 -> 新值（与 SettingsUpdate 字段名一致）
    """
    if "llm_provider" in updates:
        config["app"].llm_provider = updates["llm_provider"]
    if "ocr_backend" in updates:
        config["app"].ocr_backend = updates["ocr_backend"]
    if "ocr_slices" in updates:
        try:
            config["app"].ocr_slices = max(1, int(updates["ocr_slices"]))
        except (TypeError, ValueError):
            config["app"].ocr_slices = 1
    if "ocr_dual_compare" in updates:
        config["app"].ocr_dual_compare = str(
            updates["ocr_dual_compare"]
        ).lower() in ("1", "true", "yes")
    if "kb_prompt_inject" in updates:
        config["app"].kb_prompt_inject = str(
            updates["kb_prompt_inject"]
        ).lower() in ("1", "true", "yes")
    if "llm_json_mode" in updates:
        config["app"].llm_json_mode = str(
            updates["llm_json_mode"]
        ).lower() in ("1", "true", "yes")
    if "llm_enable_thinking" in updates:
        raw = updates["llm_enable_thinking"]
        if raw is None or str(raw).strip().lower() in ("", "auto", "default"):
            config["app"].llm_enable_thinking = None
        else:
            config["app"].llm_enable_thinking = str(raw).strip().lower() in (
                "1", "true", "yes", "on",
            )

    # 混合路由（H0）：路由决策每次调用时读 config，无需 reset_llm_client。
    if "llm_external_fallback" in updates:
        config["app"].llm_external_fallback = str(
            updates["llm_external_fallback"]
        ).strip().lower() in ("1", "true", "yes", "on")
    if "llm_fallback_order" in updates:
        config["app"].llm_fallback_order = str(updates["llm_fallback_order"])
    if "llm_internal_providers" in updates:
        config["app"].llm_internal_providers = str(updates["llm_internal_providers"])
    if "llm_breaker_fails" in updates:
        try:
            config["app"].llm_breaker_fails = max(1, int(updates["llm_breaker_fails"]))
        except (TypeError, ValueError):
            config["app"].llm_breaker_fails = 3
    if "llm_breaker_cooldown" in updates:
        try:
            config["app"].llm_breaker_cooldown = max(
                1, int(updates["llm_breaker_cooldown"])
            )
        except (TypeError, ValueError):
            config["app"].llm_breaker_cooldown = 60

    # Add new providers to the registry on the fly (Settings UI "add provider")
    if "llm_providers_add" in updates:
        for raw_name in str(updates["llm_providers_add"]).split(","):
            name = raw_name.strip().lower()
            if name and name not in config["providers"]:
                config["providers"][name] = ProviderConfig(name=name)

    # Remove custom providers from the registry on the fly (Settings UI "remove
    # provider"). Built-in providers stay untouched.
    if "llm_providers_remove" in updates:
        for raw_name in str(updates["llm_providers_remove"]).split(","):
            name = raw_name.strip().lower()
            if (
                name
                and name in config["providers"]
                and name not in BUILTIN_PROVIDERS
            ):
                del config["providers"][name]
                # Keep the "active provider" pointer valid: fall back to deepseek
                if config["app"].llm_provider == name:
                    config["app"].llm_provider = "deepseek"

    # Per-provider updates: walk every registered provider and check for
    # matching <provider>_{protocol,api_key,base_url,model} keys.
    for name, prov_cfg in config["providers"].items():
        if f"{name}_protocol" in updates:
            prov_cfg.protocol = str(updates[f"{name}_protocol"]).lower()
        if f"{name}_api_key" in updates:
            prov_cfg.api_key = updates[f"{name}_api_key"]
        if f"{name}_base_url" in updates:
            prov_cfg.base_url = updates[f"{name}_base_url"]
        if f"{name}_model" in updates:
            prov_cfg.model = updates[f"{name}_model"]

    # Mirror deepseek / siliconflow singletons so legacy code reading
    # config["deepseek"] / config["siliconflow"] stays in sync.
    if "deepseek" in config["providers"]:
        config["deepseek"] = config["providers"]["deepseek"]
    if "siliconflow" in config["providers"]:
        config["siliconflow"] = config["providers"]["siliconflow"]

    # PaddleOCR
    if "paddle_ocr_api_url" in updates:
        config["paddle_ocr"].api_url = updates["paddle_ocr_api_url"]
    if "paddle_ocr_token" in updates:
        config["paddle_ocr"].token = updates["paddle_ocr_token"]
    if "paddle_ocr_model" in updates:
        config["paddle_ocr"].model = updates["paddle_ocr_model"]

    # MinerU
    if "mineru_token" in updates:
        config["mineru"].token = updates["mineru_token"]
    if "mineru_base_url" in updates:
        config["mineru"].base_url = updates["mineru_base_url"]
        # mineru_client 运行时从 env 读取，同步进程镜像使热更新生效
        os.environ["MINERU_BASE_URL"] = str(updates["mineru_base_url"])
    if "mineru_model_version" in updates:
        config["mineru"].model_version = updates["mineru_model_version"]
    if "mineru_language" in updates:
        config["mineru"].language = updates["mineru_language"]
    if "mineru_enable_formula" in updates:
        config["mineru"].enable_formula = updates["mineru_enable_formula"]
    if "mineru_enable_table" in updates:
        config["mineru"].enable_table = updates["mineru_enable_table"]
