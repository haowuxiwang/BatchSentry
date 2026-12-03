"""发布门禁的纯判据与事实源解析（拆分自 release_gate.py，2026-12-02）。

单一职责：**无子进程、无网络、无 monkeypatch 面**的纯函数 ——
  · 仓库结构判据：生成物路径 / 忽略清单具体文件名 / dist 变体与完整产物计数
  · 规则与 KB 语料计数（AST / JSON，口径单源）
  · 产物运行时版本提取（PE 资源 / asar）
  · pytest / junitxml / coverage 输出解析与 env-only 签名判定

为什么 check_* 不在此处：它们发 CheckResult、跑子进程，且测试经
`release_gate.<attr>` monkeypatch（run_cmd / REPO_ROOT / verify_artifact /
named_holders …）—— 移动会让打桩失效；test_gate_inventory_doc 还对入口做
AST 扫描（CheckResult 发射点必须在 release_gate.py）。故编排与检查留在
release_gate.py，本模块只承载被它们调用的纯判据；入口对公开名逐一
re-export，兼容面（tests / compare_test_matrix 经 rg.<name> 访问）不变。
"""
from __future__ import annotations

import ast
import json
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_DIR = REPO_ROOT / "core" / "rules"
KB_DATA_DIR = REPO_ROOT / "core" / "kb" / "data"

# `scripts/` 非包 ⇒ 按文件位置互导（与 release_gate.py 同一约定）。
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from clean_dist import ELECTRON_ENTRY, EMBEDDED_SERVER  # noqa: E402


# 打包前置文件（缺一不可）
PACKAGING_FILES = ("pbc-server.spec", "build.ps1", "package.json", "electron/main.js",
                   "electron/splash.js", "electron/windows.js",
                   "scripts/bundle_manifest.py")


# ── 生成物根：这些路径**永远**不该出现在版本控制里 ──────────────────────────
# 覆盖 构建产物 / 归档 / 日志 / 依赖 / 临时实验（不只是"build 输出"，而是"任何
# 不属于应用的、由工具或 agent 生成的东西"）。与 .gitignore 一一对应，两侧由
# tests/unit/test_repo_hygiene.py **双向**锁死：忽略清单新增一个"允许 agent 写入的
# 落点"，本清单必须同一次提交同步。
# 判定只看**第一段路径**（`dist-electron-out-2026…/x` → `dist-electron-out-2026…`），
# 因为 electron-builder 的输出目录名会漂移（见 clean_dist.py 的模块 docstring）。
BUILD_OUTPUT_DIRS = ("dist", "build", "release-archive", "devlogs", "node_modules",
                     "spike")
BUILD_OUTPUT_PREFIXES = ("dist-electron",)

# 磁盘上 `dist*` 变体数超过该值即提示收敛（WARN，不 FAIL）。
# 不 FAIL 是刻意的：多轮构建/发布会话期间并存两三个变体是正常状态
# （锁竞争会导致输出目录改名），只有"忘了收敛"才需要提醒 —— 门禁只负责让
# 它**可见**，清理动作仍由 `scripts/clean_dist.py` 这一唯一入口承担。
DIST_VARIANT_WARN_AT = 3


# 环境专有失败：TestServePdf 清理项目内 output/ 探针被沙箱 safe-delete 拦截
# （隔离单跑通过 → 非代码回归）。**降级为 WARN**，其余照常 FAIL。
# 该失败有 flaky 性（与沙箱 safe-delete 状态相关），且此前因文本解析脆弱而
# 导致 failed>0 但 nodeid 解析为空 → 误判 FAIL（见 T0）。现改以 junitxml 为准。
#
# ⚠️ 但"只按前缀降级"本身是**另一个坑**（2026-09-20 复核）：前缀匹配不区分失败原因，
#    于是 `TestServePdf` 里一个**真实回归**（例如 403 变成 200）也会被降级成 WARN、
#    令门禁退出码为 0 —— "护栏把真缺陷放了"。故降级必须**同时**满足签名：
#    `SystemExit` + 沙箱 safe-delete 的固定标记串。判据取自 shim 源码的 marker 常量
#    （`SAFE_DELETE_BULK_CONFIRM_REQUIRED` / `SAFE_DELETE_BULK_REJECTED` /
#    `SAFE_DELETE_FAIL_CLOSED`），不是"看起来像环境问题"。
ENV_ONLY_FAILURE_PREFIXES = (
    "tests/integration/test_main_routes.py::TestServePdf",
)
SANDBOX_DELETE_MARKERS = (
    "SAFE_DELETE_BULK_CONFIRM_REQUIRED",
    "SAFE_DELETE_BULK_REJECTED",
    "SAFE_DELETE_FAIL_CLOSED",
)


def is_build_output(path: str) -> bool:
    """仓库相对路径是否落在生成物根内（纯函数，便于单测）。

    只看**第一段路径**（`docs/dist/x` 不算产物），且前缀要求**后接 `-` 或到此为止**：
    变体目录名一律形如 `dist-electron-<suffix>`（`-out-<ts>` / `-locked` / `-m8` /
    `-v112`），而 `dist-electronica/` 这种恰好同前缀的**正文目录不得被误伤** ——
    误报会让一条本该放行的检查变红，等于没检查。
    """
    head = path.replace("\\", "/").split("/", 1)[0]
    if head in BUILD_OUTPUT_DIRS:
        return True
    return any(head == p or head.startswith(p + "-") for p in BUILD_OUTPUT_PREFIXES)


# ── 数据泄漏（0-65 / 0-68）──────────────────────────────────────────────────
# `.gitignore` 里出现"**具体文件名**"= 被忽略的是某一份真实文件，而 `.gitignore`
# 本身**被跟踪** ⇒ 那个文件名已经公开。本项目真的这样泄过一次：忽略清单里写着
# `康泰霉素提取批记录.pdf` / `试用批记录.pdf` / `用户标注.png` 三个真名。
# 注意 PDF 本体从未入库（`git log --all --diff-filter=A` 对 pdf/png = 0），
# 泄漏的**只有名字** —— 这恰恰说明"没提交文件"不等于"没泄露"。
_CONCRETE_IGNORE_SUFFIXES = (
    ".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp",
    ".doc", ".docx", ".xls", ".xlsx", ".csv", ".db", ".sqlite", ".zip",
)
_GLOB_CHARS = frozenset("*?[")


def concrete_ignored_filenames(text: str) -> list[str]:
    """从 `.gitignore` 文本里挑出"具体文件名"行（纯函数，便于单测）。

    四个条件同时满足才算：非注释、非空、非 `!` 反选、**不含任何通配符**、
    后缀属于文档/数据类。

    为什么要限定后缀：`config.json` 这类"应用通用名"必须允许忽略（它忽略的是
    本机凭据，名字本身不含任何第三方信息）；而 `xxx批记录.pdf` 这种形态必然是
    **某一份真实文件** —— 没有人会为一份虚构的文件写忽略规则。
    """
    out: list[str] = []
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#") or ln.startswith("!"):
            continue
        if _GLOB_CHARS & set(ln):
            continue
        if ln.lower().endswith(_CONCRETE_IGNORE_SUFFIXES):
            out.append(ln)
    return out


def suspicious_ignored_filenames(text: str) -> list[str]:
    """具体文件名里**含非 ASCII 字符**的那些 —— 这才是"外部真实文档"的形态。

    ## 为什么要再收窄一层（以及这个收窄的代价）

    仓库自己的 e2e 夹具是**具体文件名**：`e2e_test.pdf` / `e2e_rot.pdf`
    （由 `gen_e2e_pdf.py` 生成）。若不收窄，这条检查在干净仓库上就恒红 ——
    一条恒红的检查等于没有。

    区分依据是命名习惯：**本仓库自己生成的东西一律 ASCII 命名**，而外部真实文档
    是中文名（实测泄漏的三个真名全是中文）。所以"具体 + 非 ASCII"这一交集
    精度高、误报低。

    ⚠️ **代价是明确漏报**：ASCII 命名的真实文件（如 `batch_2025.pdf`）本函数
    **看不见**。这一半由 `check_no_pii_in_tracked_files` 的字面量段（映射表扫
    全部被跟踪文件）覆盖 —— 两段互补，不要以为结构段能单独兜住。
    """
    return [ln for ln in concrete_ignored_filenames(text) if not ln.isascii()]


def count_dist_variants(root: Path = REPO_ROOT) -> list[str]:
    """枚举根目录下的 `dist*` 目录（`dist` 自身除外），按名排序。"""
    try:
        return sorted(
            p.name for p in root.iterdir()
            if p.is_dir() and p.name.startswith("dist-")
        )
    except OSError:
        return []


#: 完整产物需要的 `win-unpacked` 内文件（相对产物目录）。
#: `PROVENANCE.txt` 单独列出：它是"能自证由哪次提交构建"的凭据。
PROVENANCE_FILE = Path("win-unpacked") / "PROVENANCE.txt"


def count_complete_artifacts(root: Path = REPO_ROOT) -> list[str]:
    """枚举**完整可分发**的 Electron 产物目录（= 真能双击跑起来的那一份）。

    为什么要按"完整"计数，而不是数目录个数（Round 59 实测得出的教训）：
      当时根目录有 3 个 `dist-*`，其中 **2 个是残壳**（`clean_dist
      --converge-locked` 回收了内嵌后端，只留下被宿主持锁的 `app.asar`），
      只有 1 个是完整产物。而当时的判据是"**目录个数** > 3 才 WARN"
      ⇒ **恰好不触发**。于是**最危险的状态（1 真 + 2 假，最怕发错哪一份）
      正好落在阈值内侧** —— 阈值卡在恰好不触发的位置 = 零判别力
      （PITFALLS §二十六）。

    完整性 = 三件齐备（缺一即"不是能发的那一份"）：
      · `win-unpacked/BatchSentry.exe`            —— Electron 入口
      · `win-unpacked/resources/pbc-server/…exe`  —— 内嵌后端（被 Electron 拉起）
      · `win-unpacked/PROVENANCE.txt`             —— 构建出处
    部件路径复用 `clean_dist` 的常量，**不另写一份**（两份必然漂移）。
    """
    complete: list[str] = []
    for name in count_dist_variants(root):
        d = root / name
        if ((d / ELECTRON_ENTRY).is_file()
                and (d / EMBEDDED_SERVER).is_file()
                and (d / PROVENANCE_FILE).is_file()):
            complete.append(name)
    return complete


def count_rule_checks(rules_dir: Path = RULES_DIR) -> int:
    """统计 core/rules/*.py 中 `_check_*` 函数数量（AST，无副作用）。"""
    total = 0
    for py in sorted(rules_dir.glob("*.py")):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8-sig"))
        except (SyntaxError, OSError):
            continue
        total += sum(
            1 for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("_check_")
        )
    return total


class KbCounts(NamedTuple):
    """知识库语料的**两个不可混算的口径**（B4-5）。

    此前 `count_kb_entries` 把 ``chapters`` 一并累加 ⇒ 门禁报 **477**，
    而检索器 `core.kb.store.entries()` 只有 **441**（差 36）。
    ``chapters`` 是**纯章节标题元数据**（无正文、无 ``entry_id``，检索器根本不索引），
    把它算进"语料条目数"会让指标**虚高 8%**，且文档据此夸大知识库规模。
    ⇒ 分开报，别相加。
    """
    entries: int    # 可检索条目 —— **权威口径**，须与 store.entries() 一致
    chapters: int   # 章节标题元数据 —— 仅供透明，**不计入**语料规模

    def __str__(self) -> str:
        if not self.chapters:
            return f"{self.entries} 条"
        return (f"{self.entries} 条（另有章节标题元数据 {self.chapters} 条，"
                f"无正文且检索器不索引，不计入）")


def count_kb_corpus(kb_dir: Path = KB_DATA_DIR) -> KbCounts:
    """统计知识库：**可检索条目**与**章节元数据**分别计数，绝不相加。

    兼容 ``list``（整份即条目）与 ``{entries|items: [...]}``（``chapters`` 另计）。
    """
    entries = chapters = 0
    for js in sorted(kb_dir.glob("*.json")):
        try:
            data = json.loads(js.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(data, list):
            entries += len(data)
        elif isinstance(data, dict):
            for key in ("entries", "items"):
                v = data.get(key)
                if isinstance(v, list):
                    entries += len(v)
            ch = data.get("chapters")
            if isinstance(ch, list):
                chapters += len(ch)
    return KbCounts(entries, chapters)


def count_kb_entries(kb_dir: Path = KB_DATA_DIR) -> int:
    """**仅可检索条目数**（== `core.kb.store.entries()` 的口径）。

    ⚠️ 刻意**不含** ``chapters`` —— 见 :class:`KbCounts`。
    返回 int 是为了让"下限比较"这类调用点保持简单；需要两个口径时用
    :func:`count_kb_corpus`。
    """
    return count_kb_corpus(kb_dir).entries


#: 运行时版本串在产物二进制里的形态（分块扫描用；实测出自 BatchSentry.exe）。
_RUNTIME_PATTERNS = {
    "electron": re.compile(rb"Electron/(\d+\.\d+\.\d+)"),
    "chrome": re.compile(rb"Chrome/(\d+\.\d+\.\d+\.\d+)"),
    "node": re.compile(rb"node\.js/v(\d+\.\d+\.\d+)"),
}


def _age_days(stamp: str | None) -> int | None:
    """把 ISO 时间戳换算成"距今天数"；解析不出来返回 None（判据随之降级）。"""
    if not stamp:
        return None
    try:
        return (datetime.now() - datetime.fromisoformat(stamp)).days
    except (TypeError, ValueError):
        return None


def _read_runtime_versions(exe: Path, *, chunk: int = 8 << 20) -> dict[str, str]:
    """从产物可执行文件里读 Electron/Chrome/Node 版本。

    ⚠️ 判据落在**真要发出去的那份字节**上，而不是 `package.json` 的 `^33.0.0`
    （那是**范围**，装进去的可能是范围内任何版本 —— 这正是漏掉 EOL 的原因）。
    分块扫描 + 跨块留 96 字节重叠，避免版本串正好被块边界切断而"读不到"。
    """
    found: dict[str, str] = {}
    if not exe.is_file():
        return found
    tail = b""
    try:
        with exe.open("rb") as fh:
            while True:
                block = fh.read(chunk)
                if not block:
                    break
                data = tail + block
                for key, pat in _RUNTIME_PATTERNS.items():
                    if key in found:
                        continue
                    m = pat.search(data)
                    if m:
                        found[key] = m.group(1).decode()
                if len(found) == len(_RUNTIME_PATTERNS):
                    break
                tail = data[-96:]
    except OSError:
        return found
    return found


def _parse_pytest_summary(output: str) -> tuple[int, int, list[str]]:
    """从 pytest 输出解析 (passed, failed, failed_nodeids)。

    注意：`-q` 的实时进度行也以 "FAILED" 开头（形如 `FAILED ... [ 23%]`），
    它不是 nodeid —— 只保留形如 `path::Case::test` 或 `path.py` 的条目。
    """
    import re

    passed = failed = 0
    m = re.search(r"(\d+) passed", output)
    if m:
        passed = int(m.group(1))
    m = re.search(r"(\d+) failed", output)
    if m:
        failed = int(m.group(1))
    nodeids: list[str] = []
    for line in output.splitlines():
        s = line.strip()
        if not (s.startswith("FAILED ") or s.startswith("ERROR ")):
            continue
        node = s.split(None, 1)[1].split(" - ")[0].strip()
        # 进度行残片（如 "[ 23%]"）无 :: 且非 .py → 丢弃
        if "::" not in node and not node.endswith(".py"):
            continue
        if node not in nodeids:
            nodeids.append(node)
    return passed, failed, nodeids


def _junit_nodeid(classname: str, name: str) -> str:
    """把 junit 的 (classname, name) 还原成 pytest nodeid。

    pytest junitxml：`classname` = 模块点分路径[.类名]（如
    `tests.integration.test_main_routes.TestServePdf`），`name` = 用例函数名。
    还原：先按"最长且真实存在的 .py 前缀"确定文件，余下段落作为类名链，
    再拼 `name`。这样得到的 nodeid 才能与 `ENV_ONLY_FAILURE_PREFIXES`
    之类的文件级前缀匹配（避免"点分路径无 .py"导致的匹配失败）。
    """
    segs = [s for s in classname.split(".") if s] if classname else []
    file_rel, rest_start = None, len(segs)
    for cut in range(len(segs), 0, -1):
        cand = "/".join(segs[:cut]) + ".py"
        if (REPO_ROOT / cand).exists():
            file_rel, rest_start = cand, cut
            break
    if file_rel is None:  # 兜底：无法定位真实文件 → 点分退斜杠
        file_rel, rest_start = ("/".join(segs) + ".py") if segs else "", len(segs)
    quals = segs[rest_start:] + ([name] if name else [])
    return f"{file_rel}::{'::'.join(quals)}" if quals else file_rel


def _parse_junit(xml_path: Path) -> tuple[int, int, list[str]] | None:
    """从 junitxml 解析 (passed, failed, failed_nodeids)。

    返回 None 表示 XML 缺失/损坏 → 调用方回落到文本解析（T0.1/T0.4）。
    这是**首选事实源**：不再依赖 stdout 文本，免疫 `log_cli` 日志交错。
    """
    try:
        root = ET.parse(str(xml_path)).getroot()
    except (ET.ParseError, OSError):
        return None
    suites = root.findall(".//testsuite")
    if not suites and root.tag == "testsuite":
        suites = [root]
    total = failures = errors = skipped = 0
    nodeids: list[str] = []
    for suite in suites:
        total += int(suite.get("tests") or 0)
        failures += int(suite.get("failures") or 0)
        errors += int(suite.get("errors") or 0)
        skipped += int(suite.get("skipped") or 0)
        for case in suite.findall("testcase"):
            if case.find("failure") is None and case.find("error") is None:
                continue
            node = _junit_nodeid(case.get("classname") or "", case.get("name") or "")
            if node and node not in nodeids:
                nodeids.append(node)
    failed = failures + errors
    passed = max(0, total - failed - skipped)
    return passed, failed, nodeids


def _junit_failure_texts(xml_path: Path) -> dict[str, str]:
    """取每个失败用例的 ``message + 正文``（给"环境专有"做**签名**判别用）。

    与 `_parse_junit` 分开：那是主事实源（计数 + nodeid，三元组契约被多处单测锁定），
    签名只在**需要降级**时才查，不扰动既有返回契约。
    """
    try:
        root = ET.parse(str(xml_path)).getroot()
    except (ET.ParseError, OSError):
        return {}
    out: dict[str, str] = {}
    for case in root.iter("testcase"):
        node = case.find("failure")
        if node is None:
            node = case.find("error")
        if node is None:
            continue
        nodeid = _junit_nodeid(case.get("classname") or "", case.get("name") or "")
        if nodeid:
            out[nodeid] = (node.get("message") or "") + "\n" + (node.text or "")
    return out


def _is_sandbox_delete_failure(text: str) -> bool:
    """失败是否**由沙箱 safe-delete 引起**（签名匹配）。

    必须**同时**命中两个条件：
    - ``SystemExit`` —— shim 在守卫触发时抛的就是它（``safe-delete-broker-delete.cjs``）；
    - 一个 safe-delete 标记串（见 :data:`SANDBOX_DELETE_MARKERS`）。

    只看其一会把**真缺陷**误降级：只看 `SystemExit` ⇒ 被测代码自己的 `sys.exit()`
    被当成环境问题；只看标记串 ⇒ 任何"日志里打印过这个字符串"的失败被放过。
    """
    if "SystemExit" not in text:
        return False
    return any(m in text for m in SANDBOX_DELETE_MARKERS)


def env_only_nodeids(nodeids: list[str], failure_texts: dict[str, str]) -> list[str]:
    """挑出「前缀在 allowlist **且** 签名匹配」的失败（环境专有 → 降 WARN）。

    ⚠️ **前缀是必要不充分条件**。没有签名这一半，`TestServePdf` 里任何真实回归
    （如 403 变 200）都会被静默降级成 WARN、令门禁退出码为 0 —— 这是 2026-09-20
    复核发现的护栏漏洞，本函数就是它的判据。
    """
    return [n for n in nodeids
            if n.startswith(ENV_ONLY_FAILURE_PREFIXES)
            and _is_sandbox_delete_failure(failure_texts.get(n, ""))]


def _container_skips(xml_path: Path) -> list[str]:
    """junit 里 `classname` 为空的 skip 条目 = **整个文件**在收集阶段被跳过。
    这是"用例静默消失"的签名，也是最危险的失败形态：门禁只看 passed / failed /
    覆盖率时**完全看不见它**。实测（2026-09-16）：CI 未声明 numpy →
    `test_anchor_orientation_tool.py` 被 `pytest.importorskip` 整段跳掉，
    **27 条用例消失而门禁六项全绿**，junit 里该文件只剩一条
    `classname=""` + `<skipped message="collection skipped">` 的条目。

    正常情况这里应为空：依赖声明齐了 CI 就会装上，不会 collection-skip。
    （收集阶段的 `<error>` 不走这里 —— 它已被 `_parse_junit` 计入 failed → FAIL。）
    """
    try:
        root = ET.parse(str(xml_path)).getroot()
    except (ET.ParseError, OSError):
        return []
    out: list[str] = []
    for case in root.iter("testcase"):
        if (case.get("classname") or "").strip():
            continue
        if case.find("failure") is not None or case.find("error") is not None:
            continue
        skip = case.find("skipped")
        if skip is None:
            continue
        msg = (skip.get("message") or "").strip()
        out.append(f"{case.get('name') or '?'}" + (f" — {msg}" if msg else ""))
    return out


def _parse_coverage_total(output: str) -> float | None:
    """从 coverage report 输出解析总覆盖率（百分比）。"""
    import re

    for line in output.splitlines():
        if re.match(r"^TOTAL\s", line):
            nums = re.findall(r"(\d+)%", line)
            if nums:
                return float(nums[-1])
        m = re.match(r"^(\d+(?:\.\d+)?)\s*$", line.strip())
        if m:  # --format=total 只输出一个数字
            return float(m.group(1))
    return None
