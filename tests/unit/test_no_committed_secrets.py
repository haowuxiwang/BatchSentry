"""禁止把真实密钥提交进仓库（源码扫描护栏）。

**由来（真实事故）**：`tests/e2e_frozen.py` / `e2e_manual.py` / `e2e_quick.py` 曾把同一把
真实 DeepSeek key 写死并入库（自 `81964a3` 起在 git 历史中且已推送）。删除文件**不能**
抹掉历史 —— 只能到服务商处轮换（流程见 `DEPLOYMENT.md` 的「Secret 轮换流程」）。
本护栏防的是"下一次"，不是"上一次"。

**与 `DEPLOYMENT.md` 同源**：该文档第 4 步给出的自查命令是 `git grep -nE
"sk-[A-Za-z0-9]{32,}"`，本文件的 `_KEY_RE` **就是该模式**，并由
`test_documented_scan_command_matches_this_guard` 做双向绑定 —— 改一边必须改另一边。
（此前该文档声称"有测试固化此规则"，而护栏确实存在于 `test_e2e_proc_helper.py`；
但两边各自演化、口径可能不一致，复核者照文档自查未必得到与 CI 相同的结论。现已收拢到本文件。）

**口径（刻意收窄，避免假阳性）**：只认 `sk-` 前缀 + 其后 ≥32 个**连续字母数字**。
  - 不认带分隔符的串：`sk-test-fake-key-xxxx…`、`sk-test-key-for-unit-test-only`
    这类夹具天然不命中（`sk-` 后 4 个字符即遇 `-`）。**无需维护"夹具白名单"** ——
    那类白名单一旦用短子串判定就会**漏报**，而安全护栏漏报比假阳性更糟。
  - 不认词中/URL 中的 `sk-`：真实仓库里
    `…/review/risk-controlled-medical-entity-extraction-across-clinical-domains`
    曾被误命中 —— 其 `sk-` 后只有 `controlled` 即遇 `-`，同样靠"连续长度"天然排除。

**漏报风险如实声明**：只认 `sk-` 前缀形态。其他形态（Paddle 40 位无前缀 token、
其他厂商自定义前缀、私钥 PEM 块等）**不在覆盖范围内**。
**不要因为本文件全绿就认为"仓库里没有任何密钥"。**
"""
import hashlib
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]

# 唯一真值：与 DEPLOYMENT.md 第 4 步记录的命令**同一模式**（有测试做绑定）
_KEY_RE = re.compile(r"sk-[A-Za-z0-9]{32,}")

# 曾经随提交进入 git 历史的真实 LLM 密钥（2026-09-15 发现，51 字符）。
# **公开仓库只留 SHA-256 指纹**：R131 实测发现原先"两段拼接"仍把真串放进了公开树 ——
# 拼接只能骗过正则，GitHub secret scanning 与人工审阅都看不见它。存指纹的代价是
# **无法**识别"被拆得更碎"的变体（如逐字符拼接），该边界如实声明。
_LEAKED_KEY_SHA256 = "5d8551434507d608ac377a41059cc09b73c72f4b315d8b27f757894f126e4501"

# 扫描范围：所有"应当无密钥"的源码 / 文档 / 配置模板目录
_SCAN_DIRS = (
    "api", "core", "db", "llm", "models", "scripts", "static", "templates",
    "tests", "tools", "docs", "electron",
)
_SCAN_SUFFIXES = {".py", ".js", ".html", ".ps1", ".bat", ".md", ".json", ".txt", ".sql", ".yml", ".yaml"}
# 产物/缓存目录：精确名 → 集合；成族目录（dist、dist-electron、dist-electron-m8…）
# → 按**前缀**排除。不罗列具体名 —— 构建失败会自愈到备用输出目录，名字会变
# （历史上正是这么积出 4 个 dist-electron* 的）。
_SKIP_DIRS = {"__pycache__", "node_modules", "build", "htmlcov", "output", "devlogs", "logs", ".git"}
_SKIP_DIR_PREFIX = ("dist",)
# 唯一允许持有真实密钥的文件：运行时配置，被 `.gitignore` 忽略。
# 这个"排除"本身是有前提的 —— 由 `test_config_json_is_gitignored` 检查。
_ROOT_EXEMPT = {"config.json"}


def _skip(rel: Path) -> bool:
    """目录部分命中跳过规则即跳过（只看目录，文件名不参与判定）。"""
    parts = rel.parts[:-1]
    return bool(set(parts) & _SKIP_DIRS) or any(pt.startswith(_SKIP_DIR_PREFIX) for pt in parts)


def _scanned_files():
    """产出**应当无密钥**的文件（相对 `_ROOT` 的路径）。"""
    for d in _SCAN_DIRS:
        base = _ROOT / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in _SCAN_SUFFIXES:
                continue
            rel = p.relative_to(_ROOT)
            if _skip(rel):
                continue
            yield rel
    # 仓库根目录**不写白名单** —— 白名单必然漂移（初版就漏了 `server.py` / `ui_e2e.py`，
    # 靠历史扫描才暴露），而根目录下的脚本正是本事故的发生地。改为"根目录下所有相关
    # 后缀的文件，仅排除运行时配置"。
    for p in sorted(_ROOT.iterdir()):
        if not p.is_file() or p.name in _ROOT_EXEMPT:
            continue
        if p.suffix.lower() in _SCAN_SUFFIXES:
            yield Path(p.name)


def find_secrets(text: str) -> list[str]:
    """纯函数：返回文本中形似真实密钥的串。可被单测直接调用。"""
    return [m.group(0) for m in _KEY_RE.finditer(text)]


def _read(rel: Path) -> str | None:
    try:
        return (_ROOT / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


# ── 护栏本体 ────────────────────────────────────────────────────────


def test_no_leaked_key_in_source_tree():
    """工作树任何源文件都不得出现那把**已泄漏的真实密钥**。

    与下面的通用扫描**并列而非重复**：本用例按**指纹**（SHA-256）比对，不依赖
    "角色串长什么样"；即便有人把正则改松（甚至改到认不出 32 位形态），这条仍守得住。
    """
    offenders = []
    for rel in _scanned_files():
        text = _read(rel)
        if text is None:
            continue
        if any(
            hashlib.sha256(tok.encode()).hexdigest() == _LEAKED_KEY_SHA256
            for tok in _KEY_RE.findall(text)
        ):
            offenders.append(rel.as_posix())
    assert not offenders, (
        "以下文件仍硬编码着已泄漏的 LLM 密钥（应改为从环境变量读取）：\n"
        + "\n".join(f"  - {o}" for o in offenders)
        + "\n注意：删除**不能**抹掉 git 历史，唯一补救是到服务商处轮换。"
    )


def test_no_real_looking_secret_in_source_tree():
    """源码/文档树里不得出现形似真实密钥的串（`config.json` 除外，它被 gitignore）。"""
    offenders = []
    for rel in _scanned_files():
        text = _read(rel)
        if text is None:
            continue
        posix = rel.as_posix()
        for i, line in enumerate(text.splitlines(), 1):
            for token in find_secrets(line):
                # 只报位置与前 8 字符 —— 报告本身不该成为新的泄露源
                offenders.append(f"{posix}:{i}  {token[:8]}…（len={len(token)}）")
    assert not offenders, (
        "以下位置疑似写入了真实密钥。删除并改为从环境变量 / config.json 读取；"
        "若该密钥曾入库，**必须到服务商处轮换**（删文件不能抹掉历史）：\n  "
        + "\n  ".join(offenders)
    )


# ── 防空转：阳性对照 ────────────────────────────────────────────────


def test_secret_scan_positive_control():
    """阳性对照：护栏必须真的会报 —— 否则"全绿"只是空转。

    本仓库对"护栏空转"有过教训（豁免/白名单把检查变成摆设）。这里用**拼接**构造
    样本，故本文件自身不含命中串，也就不需要任何豁免。
    """
    # ① 与真实事故同形态、同量级（48 位）：拼接构造
    synthetic = "DEEPSEEK_API_KEY = " + '"sk-' + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8" + '"'
    assert find_secrets(synthetic), "护栏未能识别形如真实密钥的串（会给出虚假的干净结论）"
    # ② 真事故密钥已从仓库移除（只留 SHA-256 指纹）⇒ 用**同形态**合成串验证
    #    "指纹比对的输入仍然存在"：若通用规则认不出该形态，指纹那条就永远没有候选
    assert find_secrets("k=" + "sk-" + "Zq7" * 16), "护栏未能识别 51 字符形态的密钥"
    # ③ 反向：夹具 / 占位符（`sk-` 后很快遇 `-` 或不足 32 位）不得命中
    assert not find_secrets("sk-test-fake-key-" + "x" * 32)
    assert not find_secrets("sk-test-key-for-unit-test-only")
    assert not find_secrets("sk-realkey1234567890abcdef")  # 24 位 < 32
    # ④ 反向：词中 / URL 里的 `sk-` 不得命中（真实仓库里踩过）
    assert not find_secrets(
        "https://www.themoonlight.io/es/review/conformal-prediction-for-"
        "risk-controlled-medical-entity-extraction-across-clinical-domains"
    )
    # ⑤ 反向：短串不是密钥
    assert not find_secrets('api_key = "sk-short"')


def test_scan_scope_covers_repo_root_scripts():
    """范围自检：根目录脚本必须在扫描范围内（本事故正是发生在根目录脚本上）。

    防的是"范围被无意收窄" —— 例如有人把 `_scanned_files()` 改回白名单，
    或给 `_SKIP_DIR_PREFIX` 加上过宽的项。
    """
    scanned = {rel.as_posix() for rel in _scanned_files()}
    for expected in ("main.py", "config.py", "build.ps1", "e2e_run.py"):
        if (_ROOT / expected).is_file():
            assert expected in scanned, f"{expected} 未进入密钥扫描范围（根目录脚本是事故高发处）"
    # 产物目录必须被排除 —— 否则会扫到冻结产物里的第三方文件
    assert not any(s.startswith("dist") or "/dist" in s for s in scanned)
    assert "config.json" not in scanned, "config.json 是运行时配置，不应被扫描（前提见下）"


# ── 防漂移：与文档同源 ──────────────────────────────────────────────


def test_documented_scan_command_matches_this_guard():
    """`DEPLOYMENT.md` 记录的轮换自查命令必须与本护栏的 `_KEY_RE` **同源**。

    背景：文档曾声称"有测试固化此规则"，护栏也确实存在，但两者各自演化过 ——
    照文档自查会得到与 CI 不同的结论。绑定之后，改一处必须改另一处。
    """
    doc = _ROOT / "DEPLOYMENT.md"
    assert doc.is_file(), "DEPLOYMENT.md 缺失 —— Secret 轮换流程的载体不在"
    text = doc.read_text(encoding="utf-8", errors="replace")
    assert _KEY_RE.pattern in text, (
        f"DEPLOYMENT.md 未记录本护栏的模式 {_KEY_RE.pattern!r} —— "
        "文档命令与护栏口径已漂移，请同步"
    )


def test_config_json_is_gitignored():
    """`config.json` 合法持有真实密钥，因此**必须**被 gitignore。

    这条是上面扫描"排除 config.json"的**前提**：一旦它不再被忽略，本护栏的口径
    就出现一个真实存在的盲区 —— 所以前提本身也要被检查。
    """
    ignore = _ROOT / ".gitignore"
    if not ignore.is_file():
        pytest.skip(".gitignore 不存在（非常规检出）")
    lines = {
        ln.strip() for ln in ignore.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }
    assert "config.json" in lines, (
        ".gitignore 不再忽略 config.json —— 真实密钥会被提交，"
        "而本护栏刻意不扫该文件（见 test_scan_scope_covers_repo_root_scripts）"
    )


# ── 内部标识（私有模型名 / 内网网关 / 内部密钥）不得入库 ─────────────
#
# 由来（2026-11-04 实测）：内部主用模型名以明文出现在 **4 个被跟踪文件**里，
# 而既有 `_KEY_RE`（`sk-` + ≥32 位连续字母数字）认不出它 —— 不是 `sk-` 形态；
# 本轮提供的内部密钥形态是 `sk-` + 下划线/连字符混合，**同样**不被该口径覆盖
# （`sk-` 后第 20 位即遇 `_`）。⇒ 既有护栏对"内部标识"整体是盲区。
#
# **本段只存 SHA-256 指纹，绝不存明文**：本文件自身被跟踪，写明文等于把要防的
# 东西再写进仓库一次（与 `_LEAKED_KEY_SHA256` 同一教训：R131 实测发现"两段拼接"
# 仍把真串放进了公开树）。
#
# 口径与边界如实声明：只做**整 token 精确**比对（归一化仅"小写 + 去首尾标点"，
# 并按 `:` `/` 拆出前缀别名）。因此：
#   - 能抓"原样写进注释 / 文档 / 配置 / 前端常量"
#   - **抓不到**逐字符拼接、Base64、转义等变形；也抓不到未登记的新内部标识
# 与 `sk-` 扫描一样，本段全绿**不**等于"仓库里没有任何内部标识"。
_INTERNAL_IDENT_SHA256 = {
    # 内部主用模型名（小写归一后比对）
    "66fc7c05143b6b14bc5f3b1320f659fb199bab4f62966a477a2271f96e129be9": "内部主用模型名",
    # 内部网关地址
    "c6102bd882ef2f19188bf4f7f974f94b1180e788e5d8e2734878c4157ca8615b": "内部网关地址",
}

# 内部密钥（本轮使用过、已轮换）—— 形态带 `_` / `-`，`_KEY_RE` 认不出，单独按指纹守。
_INTERNAL_KEY_SHA256 = {
    "d9f643d15d210d07acc2cf88a48784d41b6c73900ffcc6308ec95ed1673f0021": "内部密钥（已轮换）",
    "dd9a17e4b16ec1701a74d50c8ebc08337f7b8a67ac7dc7a2c31100e3f5f12cf3": "内部密钥（已轮换）",
}

# 候选 token：覆盖模型名（含 `.` `-` `:` 前缀）与 IPv4 点分形态
_IDENT_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{3,}")
# 候选密钥：比 `_KEY_RE` 宽（接受 `_` / `-`），但只与**指纹表**比对，不判真假
_KEY_TOKEN_RE = re.compile(r"sk-[A-Za-z0-9_-]{16,}")


def _ident_variants(token: str):
    """一个 token 的比对变体：原样 + 按 `:` `/` 拆出的片段，统一小写去首尾标点。"""
    for part in {token, *re.split(r"[:/]", token)}:
        cleaned = part.strip(" .-:").lower()
        if cleaned:
            yield cleaned


def find_internal_identifiers(text: str, known: dict[str, str] | None = None) -> list[str]:
    """返回文本中命中的内部标识**标签**（只返回标签，不返回明文）。"""
    table = _INTERNAL_IDENT_SHA256 if known is None else known
    hits = []
    for m in _IDENT_TOKEN_RE.finditer(text):
        for v in _ident_variants(m.group(0)):
            label = table.get(hashlib.sha256(v.encode()).hexdigest())
            if label:
                hits.append(label)
    return hits


def find_internal_keys(text: str, known: dict[str, str] | None = None) -> list[str]:
    """返回文本中命中**已登记**内部密钥的标签（只返回标签，不返回明文）。"""
    table = _INTERNAL_KEY_SHA256 if known is None else known
    hits = []
    for m in _KEY_TOKEN_RE.finditer(text):
        label = table.get(hashlib.sha256(m.group(0).encode()).hexdigest())
        if label:
            hits.append(label)
    return hits


def test_no_internal_identifier_in_source_tree():
    """源码/文档树不得出现**已登记**的内部标识与内部密钥（只报标签与位置）。"""
    offenders = []
    for rel in _scanned_files():
        text = _read(rel)
        if text is None:
            continue
        labels = find_internal_identifiers(text) + find_internal_keys(text)
        if labels:
            offenders.append(f"{rel.as_posix()}  →  {sorted(set(labels))}")
    assert not offenders, (
        "以下被跟踪文件里出现了内部标识（模型名 / 内网地址 / 内部密钥）。"
        "请改为占位表述（如「内部模型」）或从环境变量读取：\n  "
        + "\n  ".join(offenders)
    )


# ── 防空转：阳性 / 阴性对照 ────────────────────────────────────────────


def test_internal_identifier_scan_positive_control():
    """阳性对照：护栏必须真的会报。

    合成串**不是**真实标识（且本文件不含真实明文，只含指纹）：
    临时把它注册进 `known` ⇒ 必须命中；不注册 ⇒ 必须不命中。
    """
    synthetic = "internal-" + "synthetic-" + "placeholder-42"
    digest = hashlib.sha256(synthetic.lower().encode()).hexdigest()
    assert find_internal_identifiers(synthetic, known={digest: "合成标识"}) == ["合成标识"]
    assert not find_internal_identifiers(synthetic), "未登记的串不应命中（防假阳性）"
    # 阴性对照：公开模型名 / 普通 IP 段不得命中
    assert not find_internal_identifiers("Qwen3-VL-32B-Instruct")
    assert not find_internal_identifiers("192.168.1.20")


def test_internal_key_scan_positive_control():
    """阳性对照：`sk-` 形态（含 `_`/`-`）的**已登记**密钥必须被认出。

    用合成串 + 临时指纹表，同样不在本文件写真实明文。
    """
    synthetic = "sk-" + "synthetic" + "_" + "placeholder" + "-" + "0123456789"
    digest = hashlib.sha256(synthetic.encode()).hexdigest()
    assert find_internal_keys(synthetic, known={digest: "合成密钥"}) == ["合成密钥"]
    assert not find_internal_keys(synthetic), "未登记的串不应命中（防假阳性）"
    # 阴性对照：测试夹具形态（未登记）不得命中
    assert not find_internal_keys("sk-test-key-for-unit-test-only")


def test_internal_identifier_guard_is_not_vacuous():
    """反空转：指纹表不得为空，且扫描范围必须覆盖**真实发生过泄漏的文件**。"""
    assert _INTERNAL_IDENT_SHA256, "内部标识指纹表为空 ⇒ 检查恒为绿"
    assert _INTERNAL_KEY_SHA256, "内部密钥指纹表为空 ⇒ 检查恒为绿"
    scanned = {rel.as_posix() for rel in _scanned_files()}
    for expected in ("docs/TODO.md", "tests/e2e_proc.py", "tests/unit/test_no_committed_secrets.py"):
        assert expected in scanned, f"{expected} 未进入扫描范围（真实泄漏正是发生在这类文件里）"
