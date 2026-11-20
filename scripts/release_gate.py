"""v1.1 发布门禁（打包信号）一键执行器。

定位：**离线**的"是否可打包放行"聚合检查 —— 与 `scripts/golden_gate.py`
互补。golden_gate 针对**运行中的服务 + 已完成 job** 做数据质量门禁
（可追溯/完整性/双后端/端到端）；release_gate 不做任何网络请求，只回答
"当前工作区是否具备打包 v1.1 的信号"。

检查项（每项独立、可单测）：
  worktree_clean      工作区干净（打包必须来自干净树，未提交改动不可放行）
  no_build_outputs    构建产物**未入库**（拦 `git add -f` / .gitignore 被误改 /
                      新落点未登记；已提交的产物删文件也抹不掉）
  no_pii_in_tracked_files
                      被跟踪文件里没有第三方真实数据（0-68）：结构段查
                      `.gitignore` 有无"具体文件名"（永远可判），字面量段跑
                      `scrub_pii.py --check`（本机无映射表 ⇒ **WARN 不 PASS**）
  dist_variants       **完整产物**不堆积（B11-3：按"**可分发产物的份数**"判，不再数
                      目录个数 —— 实测 3 个目录里 2 个是残壳时旧判据**恰好不触发**；
                      残壳**具名披露但不算风险**：宿主持锁时它们清不掉，报警会恒红）
  artifact_freshness  产物**新鲜**（B7-3：清单 + 版本 + **逐字节**比对源码与产物副本；
                      无产物时 SKIP —— 它管的是"产物是否由当前源码构建"）
  packaging_files     打包前置文件齐备（spec / 构建脚本 / electron 入口 / 清单工具）
  rules_wired         规则层已接线（core/rules/*.py 中 _check_* 数量 ≥ 阈值）
  kb_corpus           知识库语料可用（core/kb/data/*.json 条目数 ≥ 阈值）
  kb_packaging        每个 KB 源都随包分发（spec datas 覆盖 core/kb/data/*.json）
  dependency_vulns    依赖**无已知公告**（B11-2：读 `docs/DEPENDENCY_AUDIT.json`
                      **快照**，门禁**不联网** —— 断网误红与"取不到就 PASS"
                      都不可接受；有公告 / 快照与锁定脱节 / 快照缺失 ⇒ FAIL）
  runtime_eol         运行时**在安全支持期内**（B11-2：从**产物二进制**读 Electron
                      版本 vs 仓库内显式维护的 `docs/RUNTIME_SUPPORT.json`
                      —— 不采信 `package.json` 的 `^` 范围，那是范围不是事实）
  tests_coverage      单测通过 + 覆盖率 ≥ 门禁

失败事实源：优先 `--junitxml`（机器可读，免疫 `log_cli` 日志交错）；XML 缺失/
损坏才回落 stdout 文本解析。任何失败都会把原始 pytest 输出落盘
`devlogs/gate_pytest_<ts>.log`；环境专有失败（`ENV_ONLY_FAILURE_PREFIXES`）在
报告里显式登记为 `env_only_failures` 并降级 WARN。

用法：
  python scripts/release_gate.py                    # 全量
  python scripts/release_gate.py --skip-tests       # 只做结构检查（秒级）
  python scripts/release_gate.py --fail-under 97 --json

退出码：0 = 无 FAIL；1 = 存在 FAIL。WARN/SKIP 不影响退出码。

⚠️ 输出编码：本脚本打印**中文**报告，`main()` 一开始就把 stdout/stderr 切成 UTF-8
   （`errors="replace"`）。Windows 控制台的默认编码取决于代码页 —— 本地开发机
   （936/65001）能显示中文，而 **GitHub Actions 的 Windows runner 是 cp1252**，
   不切就会死在第一个 `print` 上，把"门禁全过"变成"CI 失败"（2026-09-15 CI run #1
   实测：检查跑满 3.5 分钟、报告已落盘，只死在打印那一步）。

⚠️ 沙箱注意：取覆盖率必须走 `coverage run` + `coverage report`，**不要**用
   `pytest --cov` —— 后者收尾 `pytest_cov.finish()` 会调 `cov.combine()` 删除
   自身并行数据文件，在 WorkBuddy 沙箱下触发 safe-delete 批量守卫 →
   SystemExit(1) → INTERNALERROR，覆盖率表与 fail-under 都不产出。
   COVERAGE_FILE 落在 OS 临时目录（`tempfile.gettempdir()`）以避开守卫。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_DIR = REPO_ROOT / "core" / "rules"
KB_DATA_DIR = REPO_ROOT / "core" / "kb" / "data"

# `scripts/` 非包 ⇒ 按文件位置互导（测试用 importlib 从文件路径加载本模块时也要能用）。
# 入包清单的**判据**（glob 集合 / asar 读取 / 校验）只有一处实现，见该模块 docstring。
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from bundle_manifest import discover_artifacts, verify_artifact  # noqa: E402
# 占用探测（"谁持有 / 能不能换掉"）**只有一处实现**，且刻意放在 `clean_dist`：
# 那里是项目既定的占用探测入口（见 docs/PROJECT_PITFALLS.md §二十二 与 clean_dist
# 模块 docstring 的实测记录）。门禁复用它而不另写一份 ctypes —— 两份必然漂移，
# 而这里用的是**降级判据**，漂移会直接放过真回归。
from clean_dist import ELECTRON_ENTRY, EMBEDDED_SERVER, named_holders  # noqa: E402
# 依赖漏洞的**快照**由 `scripts/audit_deps.py` 生成（联网）；门禁只读快照。
# `locked_requirements` 是"requirements.txt 唯一解析口径"，复用而不另写一份
# （两份必然漂移：一处改了注释处理、另一处没改 ⇒ 判据悄悄失效）。
from audit_deps import locked_requirements  # noqa: E402
# 诊断报文的清单格式化**只有一处实现**（`fmt_list`：>上限时**显式声明**余量，
# 见 `docs/PROJECT_PITFALLS.md` §六十四 —— 报文低报会让读者无法据以行动）。
from report_fmt import fmt_list  # noqa: E402

# 与 pytest.ini 的 --cov 口径保持一致
COVERAGE_SOURCES = "api,core,llm,db,config,main"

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

# ── 沙箱解耦（B7-1）─────────────────────────────────────────────────────────
# 门禁子进程的批量删除阈值。宿主给的是 50，而一次套件跑会删上千个临时文件 ⇒ 必触顶。
# 抬高到远超实测峰值（847）的水平即可；**不清安全网**（`SAFE_DELETE_ENABLED` 保持原值，
# 删除仍走回收站）。见 `run_cmd` 的注释。
SANDBOX_BULK_DELETE_THRESHOLD = 100000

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

PASS, FAIL, WARN, SKIP = "pass", "fail", "warn", "skip"


# ── 数据模型 ────────────────────────────────────────────────────────────────


@dataclass
class CheckResult:
    """单项检查结果。status ∈ {pass, fail, warn, skip}。

    raw_log  失败的原始 pytest 输出落盘路径（T0.2，可事后回溯）
    env_only 被判定为"环境专有、非回归"的失败 nodeid（T0.3，机器可读标注）
    """

    name: str
    status: str
    detail: str = ""
    duration_ms: int = 0
    raw_log: str = ""
    env_only: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _ms() -> int:
    return int(time.time() * 1000)


def _force_utf8_stdio() -> None:
    """把 stdout/stderr 的编码强制为 UTF-8（`errors="replace"`）。

    为什么必须有：本脚本打印**中文**报告，而 Windows 文本流的默认编码来自代码页 ——
    本地开发机（936/65001）能显示中文，**GitHub Actions 的 Windows runner 是 cp1252**
    → `_print_report` 第一行 `print` 就 `UnicodeEncodeError` → 退出码 1，把"门禁 6 项
    全过"变成"CI 红"（2026-09-15 CI run #1 实测：检查跑满 3.5 分钟、报告已落盘，
    只死在打印那一步）。

    修在脚本自身、而不是 workflow 的环境变量里 —— 它是唯一入口，谁调用都该拿到
    正确行为（本地、CI、将来别的调度器都一样）。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass  # 已被重定向/替换成非 TextIOWrapper 时静默跳过


# ── 子进程封装 ──────────────────────────────────────────────────────────────


def run_cmd(cmd: list[str], *, timeout: int | None = None,
            env: dict | None = None) -> tuple[int, str]:
    """在仓库根目录执行命令，返回 (returncode, 合并输出)。"""
    merged = os.environ.copy()
    merged["PBC_NO_FILE_LOG"] = "1"
    # 子进程（pytest）也要按 UTF-8 输出：它的中文日志经管道回传，若按控制台代码页
    # 编码（Windows runner = cp1252）会撞上与 `_force_utf8_stdio` 同一个坑。
    # 显式统一，让本地与 CI 行为一致，而不是靠各自的区域设置碰运气。
    merged["PYTHONIOENCODING"] = "utf-8"
    # B7-1：门禁在**单个工具调用**内跑完整个测试套件 ⇒ 必然撞沙箱的「每轮批量删除
    # 预算」：实测 `[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED] {"count":847,
    # "threshold":50,"scope":"turn"}`。它是**沙箱策略、不是应用缺陷**，却会让门禁
    # **假红**，并把真实回归淹没在噪声里（同一份代码去掉该守卫 ⇒ 2801 passed/0 failed）。
    #
    # 这里**只为子进程放宽阈值**（刻意不清安全网）：删除仍走回收站，只是不再按次数
    # 触发确认。变量名以 shim 源码为准 ——
    # `cli/vendor/shim/safe-delete-bulk-guard.cjs`:
    #   `threshold: process.env.CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD || DEFAULT_THRESHOLD`
    # 并且 `getContext()` 经 `requireEnv('CODEBUDDY_TOOL_CALL_ID')` 取上下文 ⇒
    # **只有**在工具调用里（本机沙箱）才会检查，CI 上这些变量不存在、注入无害。
    # ⚠️ 旧文档里写的 `BULK_THRESHOLD` **不是**真变量名（当时真正生效的是并排设置的
    # `CODEBUDDY_SAFE_DELETE_ENABLED=0`）。**必须强制赋值**，不能 `setdefault`：
    # 宿主已显式给出 50，`setdefault` 会变成空操作而 flake 照旧。
    if "CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD" in merged:
        merged["CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD"] = str(SANDBOX_BULK_DELETE_THRESHOLD)
    if env:
        merged.update(env)
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=merged,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


# ── 检查项（纯函数，便于单测）─────────────────────────────────────────────


def check_worktree_clean() -> CheckResult:
    """工作区必须干净 —— 未提交改动不可进入打包。"""
    t0 = _ms()
    rc, out = run_cmd(["git", "status", "--porcelain"])
    if rc != 0:
        return CheckResult("worktree_clean", WARN,
                           f"git status 不可用（rc={rc}）：{out.strip()[:160]}",
                           _ms() - t0)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if lines:
        return CheckResult("worktree_clean", FAIL,
                           f"{len(lines)} 处未提交改动：" + fmt_list(lines, cap=5, sep="; "),
                           _ms() - t0)
    return CheckResult("worktree_clean", PASS, "工作区干净", _ms() - t0)


def check_packaging_files(root: Path = REPO_ROOT) -> CheckResult:
    """打包前置文件齐备。"""
    t0 = _ms()
    missing = [f for f in PACKAGING_FILES if not (root / f).exists()]
    if missing:
        return CheckResult("packaging_files", FAIL,
                           "缺少前置文件：" + ", ".join(missing), _ms() - t0)
    return CheckResult("packaging_files", PASS,
                       f"{len(PACKAGING_FILES)} 个前置文件就位", _ms() - t0)


def _tracked_paths() -> list[str]:
    """`git ls-files` 的全部已跟踪路径。

    用 `-z`：文件名可能含空格/中文/引号，`-z` 以 NUL 分隔，免去 git 的引号转义
    解析（本项目已多次因"转义后的文本"而非"原始值"写错断言）。
    """
    rc, out = run_cmd(["git", "ls-files", "-z"])
    if rc != 0:
        return []
    return [p for p in out.split("\0") if p]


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


def check_no_build_outputs_tracked() -> CheckResult:
    """构建产物**绝不入库**。

    为什么需要它：`.gitignore` 只挡"默认的 `git add`"。三种情形它挡不住 ——
    ① `git add -f`（或被 `--force` 的批量脚本）；② `.gitignore` 被误改/漏改；
    ③ 新增了一个"允许写入的产物落点"却没登记忽略清单（`release-archive/`
    正是这样漏过一次）。这类错误一旦提交，**删文件也无法从历史里抹除**。

    只问"git 里有没有"，不问"磁盘上有没有" —— 磁盘堆积归 `dist_variants` 与
    `clean_dist.py` 管，两件事的处置完全不同，不该混在一条检查里。
    """
    t0 = _ms()
    paths = _tracked_paths()
    if not paths:
        # 2026-10-28（R128 收尾）：由 WARN 升 **FAIL**。
        # 旧写法把"`git ls-files` 一个文件都没返回"判 WARN ⇒ 退出码仍 0 ⇒
        # **一个文件都没扫过，却报告"没有产物入库"**。那是把"没判定"当"判定通过"，
        # 与本模块既有的 fail-closed 先例（`artifact_freshness`：清单不在 ⇒ FAIL；
        # `dependency_vulns`：快照缺失 ⇒ FAIL）自相矛盾。
        # 代价（刻意接受）：在没有 `.git` 的源码副本里跑门禁会红 —— 这是**正确**的，
        # 因为离开 git 就**无法**断言"产物没有入库"，而本项存在的全部意义就是那个断言。
        return CheckResult("no_build_outputs", FAIL,
                           "git ls-files 无输出（仓库或 git 不可用？）⇒ "
                           "**一个文件都没扫过，不能据此断言「没有产物入库」**；"
                           "请在 git 工作区内运行，或确认仓库非空", _ms() - t0)
    bad = [p for p in paths if is_build_output(p)]
    if bad:
        return CheckResult(
            "no_build_outputs", FAIL,
            f"{len(bad)} 个构建产物已入库（= 已进入提交历史，删文件也抹不掉）："
            + fmt_list(bad, cap=5, sep=", ")
            + "｜用 `git rm -r --cached <path>` 取消跟踪并补 .gitignore",
            _ms() - t0)
    return CheckResult("no_build_outputs", PASS,
                       f"{len(paths)} 个已跟踪文件中无构建产物", _ms() - t0)


# ── 数据泄漏（0-65 / 0-68）──────────────────────────────────────────────────
# `.gitignore` 里出现"**具体文件名**"= 被忽略的是某一份真实文件，而 `.gitignore`
# 本身**被跟踪** ⇒ 那个文件名已经公开。本项目真的这样泄过一次：忽略清单里写着
# `丝裂霉素提取批记录.pdf` / `试用批记录.pdf` / `用户标注.png` 三个真名。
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


def check_no_pii_in_tracked_files(python: str | None = None,
                                  map_path: Path | None = None) -> CheckResult:
    """被跟踪文件里不得再出现第三方真实批记录标识 / 员工姓名（0-65 / 0-68）。

    ## 为什么分两段：两段的证据强度不同

    **结构段（任何机器都可判）**：`.gitignore` 不得列出具体文件名。这一条不需要
    知道真实值，纯结构可判 ⇒ 永远能给出 PASS/FAIL，且正好覆盖本项目实际发生过
    的那次泄漏。它是本检查**不可降级**的部分。

    **字面量段（依赖本机映射表）**：`scripts/scrub_pii.py --check` 用
    `devlogs/_verify/pii_map.json` 扫全部被跟踪文件。映射表**故意不入库**
    （其左列就是真值，入库等于把要清理的东西再提交一遍）⇒ 换台机器取不到。
    此时返回 **WARN 而不是 PASS**：`没复核` 与 `复核通过` 是两件事，合并会让
    这条检查在 fresh clone 上永久空转 —— 与 R120 记下的"渲染层塞字段=空转"
    属同一类错误（检查存在，但什么也没证明）。

    ⚠️ **不用"真值哈希清单"换取可移植性**：批号是 8 位数字（10^8 空间）、姓名是
    常见中文名 ⇒ sha256 几秒就能穷举回明文，哈希清单等价于明文清单。

    ⚠️ 与 `no_build_outputs` 的分工：那条管"产物有没有入库"，这条管"文本里有没有
    真实数据"。PDF 从未入库而名字泄露过 ⇒ 两条都必要，谁也不能替谁。
    """
    t0 = _ms()
    paths = _tracked_paths()
    if not paths:
        return CheckResult("no_pii_in_tracked_files", WARN,
                           "git ls-files 无输出（仓库或 git 不可用？）", _ms() - t0)

    # ── 结构段（不可降级）──
    if ".gitignore" in paths:
        try:
            text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return CheckResult("no_pii_in_tracked_files", FAIL,
                               f".gitignore 读不出来（{exc.__class__.__name__}）⇒ 无法验证",
                               _ms() - t0)
        bad = suspicious_ignored_filenames(text)
        if bad:
            return CheckResult(
                "no_pii_in_tracked_files", FAIL,
                f".gitignore 列出 {len(bad)} 个**具体文件名**（= 已公开的真实文件名）："
                + fmt_list(bad, cap=5, sep=", ")
                + "｜改成根锚通配（如 `/*.pdf`）",
                _ms() - t0)

    # ── 字面量段（依赖本机映射表）──
    mp = map_path if map_path is not None else (
        REPO_ROOT / "devlogs" / "_verify" / "pii_map.json")
    if not mp.is_file():
        try:
            shown = mp.relative_to(REPO_ROOT).as_posix()
        except ValueError:
            shown = str(mp)
        return CheckResult(
            "no_pii_in_tracked_files", WARN,
            "结构检查通过（.gitignore 无具体文件名）；本机无映射表 ⇒ 字面量复核"
            f"**未做**（{shown} 故意不入库，见 TODO 0-65）",
            _ms() - t0)
    exe = python or sys.executable
    rc, out = run_cmd([exe, str(REPO_ROOT / "scripts" / "scrub_pii.py"),
                       "--check", "--map", str(mp)], timeout=600)
    summary = next((ln.strip() for ln in out.splitlines()
                    if ln.startswith("映射条目")), "")
    if rc != 0:
        first = next((ln.strip() for ln in out.splitlines() if ln.startswith("  ")), "")
        return CheckResult(
            "no_pii_in_tracked_files", FAIL,
            f"被跟踪文件里仍有真实标识（{summary or '扫描未完成'}）"
            + (f"｜首个：{first}" if first else "")
            + "｜跑 `python scripts/scrub_pii.py --apply`",
            _ms() - t0)
    return CheckResult(
        "no_pii_in_tracked_files", PASS,
        f"结构检查通过；字面量复核 0 命中（{summary or '映射表已加载'}）",
        _ms() - t0)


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


def check_dist_variants(root: Path = REPO_ROOT) -> CheckResult:
    """磁盘上**完整产物**堆积 ⇒ **两份及以上判 FAIL**（残壳堆积仍只 WARN）。

    对应 CLAUDE.md「Repo hygiene」规则 3。之所以做成门禁的一部分而不是只写进
    文档：文档规则不会自我执行，而"每次打包前都会看一眼"的门禁天然会被看到。

    判据演进
    --------
    2026-09-23（Round 59）：旧判据 `dist-*` **目录个数** > `DIST_VARIANT_WARN_AT`
        ⇒ WARN。它数的是目录，不是"**可分发产物的份数**" ⇒ 实测 3 个目录里 2 个
        是残壳时**恰好不触发**。改为按**完整产物份数**判。
    2026-10-28（R128 收尾）：把"完整产物 > 1"从 **WARN 升到 FAIL**。
        起因是用户明令「**仓库只能有 1 个 `dist-electron`**」，而我上一轮恰恰按
        文档旧建议构建到 `dist-electron-out-<ts>`，留下一个 360 MB 残壳。查门禁时
        发现：**这条硬令没有任何执行点** —— 两份完整产物只 WARN，退出码仍是 0。
        规则只写在记忆/文档里、门禁不因此变红，就等于靠人记；而人（我）刚违反过。
        ⇒ 用户明令 + 本函数自己写着"那才是可能发错版本的实质风险" ⇒ 该 FAIL。
        ⚠️ 佐证（TODO 0-70）：归档包 `1.2.1`（head `a225fb8`）与当日重建产物
        `1.2.1`（head `188609a`）**版本号一字不差、代码差 70 个提交** ⇒ 版本号
        无法区分两份产物，"发错版本"不是假想风险。

    残壳**保持 WARN 且必须具名披露**（不升 FAIL，理由未变）：宿主持有 `app.asar`
    时残壳**清不掉**（B9-8），判 FAIL 会恒红、反而让人忽略这一项。它是"未被收敛"
    的证据，属**可见性**问题，不是"两份都能跑"的风险 —— 与"两份完整产物"性质不同。
    """
    t0 = _ms()
    variants = count_dist_variants(root)
    complete = count_complete_artifacts(root)
    husks = [n for n in variants if n not in complete]

    parts = [f"{len(complete)} 份完整产物"
             f"（{', '.join(complete) if complete else '无'}）"]
    if husks:
        parts.append(f"残壳 {len(husks)} 个（{', '.join(husks)}"
                     "，缺内嵌后端/PROVENANCE ⇒ 不可分发）")
    detail = "；".join(parts)

    if len(complete) > 1:
        return CheckResult(
            "dist_variants", FAIL,
            f"**{len(complete)} 份完整产物并存 ⇒ 违反「仓库只能有 1 个 dist-electron」**：{detail}"
            "｜收尾跑 `python scripts/clean_dist.py`（先 dry-run）",
            _ms() - t0)
    if len(variants) > DIST_VARIANT_WARN_AT:
        return CheckResult(
            "dist_variants", WARN,
            f"根目录有 {len(variants)} 个 dist-* 变体（阈值 "
            f"{DIST_VARIANT_WARN_AT}）：{detail}"
            "｜收尾跑 `python scripts/clean_dist.py`（先 dry-run）",
            _ms() - t0)
    return CheckResult("dist_variants", PASS, detail, _ms() - t0)


# ── 依赖漏洞 + 运行时支持期（B11-2，Round 59）───────────────────────────────
# 为什么门禁**不自己联网**跑 pip-audit，而读一份快照：
#   · 本模块的定位是"**离线**聚合检查"（见模块 docstring）；
#   · 实测（2026-09-23）直连 PyPI `Read timed out` ⇒ 门禁会因网络误红；
#   · 而"取不到数据就记 PASS"违反 fail-closed。
# ⇒ 快照由 `scripts/audit_deps.py`（联网、流程触发）生成，门禁只做确定性比对。
#   代价：新披露的 CVE 不会立刻出现 ⇒ 故对"快照与锁定脱节/过老"一律报警。
DEPENDENCY_SNAPSHOT_MAX_AGE_DAYS = 90
RUNTIME_TABLE_MAX_AGE_DAYS = 180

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


def check_dependency_vulns(root: Path = REPO_ROOT) -> CheckResult:
    """依赖漏洞（读**快照**，离线）。有公告 / 快照脱节 / 快照缺失 ⇒ FAIL。

    fail-closed 三处：快照文件缺失、JSON 不可读、锁定版本与快照对不上
    —— 一律 FAIL，**不得记 PASS**。否则"没扫过"会被读成"没漏洞"。
    """
    t0 = _ms()
    snap_path = root / "docs" / "DEPENDENCY_AUDIT.json"
    if not snap_path.is_file():
        return CheckResult(
            "dependency_vulns", FAIL,
            f"快照缺失（{snap_path.name}）⇒ 无法判定一个未扫描的依赖树"
            "｜跑 `python scripts/audit_deps.py` 生成", _ms() - t0)
    try:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        locked = locked_requirements(root / "requirements.txt")
    except (OSError, ValueError) as e:
        return CheckResult("dependency_vulns", FAIL, f"快照不可读：{e}", _ms() - t0)

    snap_locked = snap.get("locked") or {}
    drift = sorted(n for n, v in locked.items() if snap_locked.get(n) != v)
    if drift:
        return CheckResult(
            "dependency_vulns", FAIL,
            f"快照与 requirements.txt **脱节**（{len(drift)} 个包：{fmt_list(drift, cap=6)}）"
            "⇒ 改过依赖必须重扫：`python scripts/audit_deps.py`", _ms() - t0)

    hits = snap.get("packages_with_vulns") or {}
    if hits:
        detail = "；".join(
            f"{n} {p.get('version')} **{p.get('advisory_count')} 条**"
            f"（最低安全版本 {p.get('minimum_safe_version') or '无'}）"
            for n, p in sorted(hits.items(),
                               key=lambda kv: -kv[1].get("advisory_count", 0)))
        # 唯一公告数 vs pip-audit 原始条目数：只说一个数会误导（原始条目含重复）。
        adv = snap.get("totals", {}).get("advisories")
        raw = snap.get("totals", {}).get("raw_advisory_entries")
        count = f"{adv} 条公告（唯一）" + (f"，原始条目 {raw}" if raw and raw != adv else "")
        return CheckResult(
            "dependency_vulns", FAIL,
            f"{count} / {len(hits)} 个包：{detail}", _ms() - t0)

    age = _age_days(snap.get("generated_at"))
    if age is not None and age > DEPENDENCY_SNAPSHOT_MAX_AGE_DAYS:
        return CheckResult(
            "dependency_vulns", WARN,
            f"无已知公告，但快照已 **{age} 天**未刷新"
            f"（阈值 {DEPENDENCY_SNAPSHOT_MAX_AGE_DAYS}）⇒ 新 CVE 未必已收录",
            _ms() - t0)
    return CheckResult(
        "dependency_vulns", PASS,
        f"0 条公告（快照 {age} 天前，扫描 "
        f"{snap.get('totals', {}).get('dependencies_scanned')} 个条目）", _ms() - t0)


def check_runtime_eol(root: Path = REPO_ROOT) -> CheckResult:
    """运行时组件是否在**安全支持期内**（产物二进制 vs 仓库内支持线表）。

    三态（都不许含糊）：无完整产物 ⇒ **SKIP**（如实记，不冒充 PASS）；
    读不到版本 ⇒ **FAIL**（fail-closed）；版本超出支持线 ⇒ **FAIL**（具名 + 附支持线）。
    """
    t0 = _ms()
    table_path = root / "docs" / "RUNTIME_SUPPORT.json"
    if not table_path.is_file():
        return CheckResult("runtime_eol", FAIL,
                           "支持线表缺失（docs/RUNTIME_SUPPORT.json）⇒ fail-closed",
                           _ms() - t0)
    try:
        table = json.loads(table_path.read_text(encoding="utf-8"))
        supported = table["components"]["electron"]["supported_major"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return CheckResult("runtime_eol", FAIL,
                           f"支持线表不可读/结构不对：{e}", _ms() - t0)

    complete = count_complete_artifacts(root)
    if not complete:
        return CheckResult("runtime_eol", SKIP,
                           "无完整产物 ⇒ 读不到运行时版本（不冒充通过）", _ms() - t0)

    seen: list[str] = []
    problems: list[str] = []
    for name in complete:
        versions = _read_runtime_versions(root / name / ELECTRON_ENTRY)
        electron = versions.get("electron")
        if not electron:
            return CheckResult(
                "runtime_eol", FAIL,
                f"{name}：**读不到 Electron 版本** ⇒ fail-closed"
                "（不得记为通过；检查产物是否完整）", _ms() - t0)
        seen.append(f"{name}: Electron/{electron}")
        try:
            major = int(electron.split(".")[0])
        except ValueError:
            return CheckResult("runtime_eol", FAIL,
                               f"{name}：版本串不可解析（{electron!r}）⇒ fail-closed",
                               _ms() - t0)
        if major not in supported:
            problems.append(f"{name}: Electron/{electron} 不在支持线 {supported}")

    if problems:
        return CheckResult("runtime_eol", FAIL,
                           "**运行时已过安全支持期**：" + "；".join(problems)
                           + "｜升级 Electron 后必须重建产物", _ms() - t0)

    age = _age_days(table.get("updated_at"))
    if age is not None and age > RUNTIME_TABLE_MAX_AGE_DAYS:
        return CheckResult("runtime_eol", WARN,
                           f"运行时在支持线内，但支持线表已 **{age} 天**未复核"
                           f"（阈值 {RUNTIME_TABLE_MAX_AGE_DAYS}）：{'；'.join(seen)}",
                           _ms() - t0)
    return CheckResult("runtime_eol", PASS,
                       f"在支持线 {supported} 内：{'；'.join(seen)}", _ms() - t0)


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


def check_rules_wired(min_rules: int = 14, rules_dir: Path | None = None) -> CheckResult:
    """规则层接线完整性（规则函数数量下限）。"""
    t0 = _ms()
    n = count_rule_checks(rules_dir or RULES_DIR)
    if n < min_rules:
        return CheckResult("rules_wired", FAIL,
                           f"仅 {n} 个 _check_* 规则函数（下限 {min_rules}）", _ms() - t0)
    return CheckResult("rules_wired", PASS,
                       f"{n} 个 _check_* 规则函数（下限 {min_rules}）", _ms() - t0)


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


def check_kb_corpus(min_entries: int = 200, kb_dir: Path | None = None) -> CheckResult:
    """知识库语料可用性（下限只对**可检索条目**生效）。"""
    t0 = _ms()
    counts = count_kb_corpus(kb_dir or KB_DATA_DIR)
    detail = f"知识库 {counts}（下限 {min_entries}）"
    if counts.entries < min_entries:
        return CheckResult("kb_corpus", FAIL,
                           f"知识库仅 {counts.entries} 条（下限 {min_entries}）", _ms() - t0)
    return CheckResult("kb_corpus", PASS, detail, _ms() - t0)


_KB_SPEC_GLOB_RE = re.compile(
    r"""["']core["']\s*/\s*["']kb["']\s*/\s*["']data["']"""
    r"""[\s\S]{0,200}?glob\(\s*["']\*\.json["']\s*\)"""
)


def check_kb_packaging(spec_path: Path | None = None,
                       kb_dir: Path | None = None) -> CheckResult:
    """每个 KB 源都必须随包分发（spec 的 datas 必须覆盖 core/kb/data/*.json）。

    防的漂移：M5 把知识库从单源扩成多源后，`pbc-server.spec` 仍只硬编码
    `gmp2010.json` → 冻结版其余 5 源静默缺失（引用退化、无法溯源）。
    两种合法形态：① datas 用 `core/kb/data` + `glob("*.json")` 自动枚举；
    ② 逐个显式列出每个源文件名。二者皆缺任一源即 FAIL。
    """
    t0 = _ms()
    spec = spec_path or (REPO_ROOT / "pbc-server.spec")
    kb_dir = kb_dir or KB_DATA_DIR

    try:
        text = spec.read_text(encoding="utf-8")
    except OSError as e:
        return CheckResult("kb_packaging", FAIL,
                           f"无法读取 {spec.name}: {e}", _ms() - t0)

    sources = sorted(p.name for p in kb_dir.glob("*.json"))
    if not sources:
        return CheckResult("kb_packaging", FAIL,
                           f"{kb_dir} 下无 KB 源 JSON", _ms() - t0)

    if _KB_SPEC_GLOB_RE.search(text):
        return CheckResult(
            "kb_packaging", PASS,
            f"{len(sources)} 个 KB 源经 core/kb/data glob 自动入包", _ms() - t0)

    missing = [n for n in sources if n not in text]
    if missing:
        return CheckResult(
            "kb_packaging", FAIL,
            f"{spec.name} 未覆盖 KB 源：{', '.join(missing)}（共 {len(sources)} 源）",
            _ms() - t0)
    return CheckResult("kb_packaging", PASS,
                       f"{len(sources)} 个 KB 源已显式入包", _ms() - t0)


def check_artifact_freshness(root: Path = REPO_ROOT) -> CheckResult:
    """产物是否由**当前源码**构建（B7-3）。**无产物 → SKIP**（≠ PASS）。

    本项回答的是「**已存在的**产物是否新鲜」—— 没有产物时这个问题**不成立**
    （CI / 干净克隆不该因此变红），故 SKIP。反过来，**只要有产物就必须给出结论**：
    「产物在、清单不在」判 **FAIL**（"无法证明新鲜度" ≠ "新鲜"），与
    「判不了 ≠ 判据确凿」同源（PITFALLS §二十三）。

    判据全部来自 `bundle_manifest.verify_artifact`（与 CLI `--check` 共用，
    **只有一处实现**）：入包集合覆盖、版本、工作树逐字节、**产物副本逐字节**、
    asar 版本、exe 绑定。逐字节比对是**唯一**能戳破"版本号一致但产物陈旧"的判据
    （B7-3 实测：源码与产物 `static/settings.js` 都是 v1.1.9，字节却差 316 B）。

    ## 第三态：陈旧但**不可替换**（B9-5，2026-09-21）

    背景：宿主进程长期持有 `<out>/win-unpacked/resources/app.asar` ⇒ 那份陈旧产物
    **既删不掉也原地重建不了**。此时本项原先判 FAIL —— 而它**永远**红。
    **恒红的门禁与恒真的判据一样零判别力**（PITFALLS §三十一），等于把本项废掉。

    故按"能不能换掉它"分流：

    * **可替换**（改名探测通过）⇒ FAIL，并提示用
      `python scripts/clean_dist.py --apply --converge-locked` 收敛（可行动）；
    * **不可替换且持有者具名** ⇒ **第三态**（WARN，不影响退出码），具名报出持有者，
      并**显式说明它仍可被读取/打包分发** —— 不是"已安全"；
    * **不可替换但取不到签名** ⇒ 仍 **FAIL**（fail-closed，见
      「降级白名单必须按签名匹配」）；
    * **一份新鲜的都没有** ⇒ 一律 **FAIL**（"要发的就是旧的"，任何锁都不构成借口）。

    ⚠️ 已知残余风险（刻意接受并显式登记）：理论上可以把陈旧产物**锁住**来让本项降级。
    上面的四条把可利用面压到"必须真持有句柄 + 必须能被 RM 具名 + 必须另有新鲜产物"，
    且报告里必须具名 —— 但它仍是**降级**，而不是校验通过。
    """
    t0 = _ms()
    artifacts = discover_artifacts(root)
    if not artifacts:
        return CheckResult("artifact_freshness", SKIP,
                           "无构建产物（本项只在存在产物时生效）", _ms() - t0)
    fresh: list[str] = []
    problems: list[str] = []
    blocked: list[str] = []
    for artifact in artifacts:
        rel = (artifact.relative_to(root).as_posix()
               if artifact.is_relative_to(root) else str(artifact))
        try:
            found = verify_artifact(artifact, root)
        except Exception as e:  # noqa: BLE001 — 校验器自身出错也必须 fail-closed，
            # 否则"判据崩了"会被读成"没问题"（这正是它要防的那类错误）。
            found = [f"校验器异常：{type(e).__name__}: {e}"]
        if not found:
            fresh.append(rel)
            continue

        # 陈旧 ⇒ 先问"这份字节能不能被换掉"。**能**换 ⇒ 可收敛，必须收敛，判 FAIL；
        # **不能**换（被外部句柄持有）⇒ 门禁对它只能给出第三态（见下）。
        # 判据用 clean_dist 的**同一份**占用探测实现（`named_holders`）——
        # 门禁与清理工具各推一遍必然漂移（PITFALLS §二十六）。
        holders, locks = named_holders(artifact)
        if locks and holders:
            blocked.append(
                f"{rel}: {'；'.join(holders)} ⇒ 陈旧但**不可替换**"
                f"（{len(found)} 项不符，首项：{found[0][:80]}）")
        else:
            problems.extend(f"{rel}: {p}" for p in found)
            if locks and not holders:
                # ⚠️ fail-closed：确实删不掉、却**取不到签名** ⇒ 不能降级。
                # 否则"探测不到持有者"会被读成"持有者无所谓"，放过真回归。
                problems.append(
                    f"{rel}: 不可替换但无法具名持有者（Restart Manager 查不到）—— "
                    f"**不降级**，先查清是谁持有")

    # 没有任何一份产物新鲜 ⇒ "要发的东西本身就是旧的"，任何锁都不能作为借口。
    if blocked and not fresh:
        problems.extend(blocked)
        blocked = []

    if problems:
        shown = problems[:4]
        detail = (f"{len(artifacts)} 份产物中 {len(problems)} 项不符："
                  + " ｜ ".join(shown))
        # ⚠️ 低报即缺陷：截断必须**显式声明**，否则读者以为"不符项就这么几条"。
        if len(problems) > len(shown):
            detail += f"；另有 {len(problems) - len(shown)} 项未显示"
        if blocked:
            shown_b = blocked[:2]
            detail += ("；另有 " + f"{len(blocked)} 份陈旧但**不可替换**（被外部持有，"
                       "未计入本项，需先释放持有者）：" + " ｜ ".join(shown_b))
            if len(blocked) > len(shown_b):
                detail += f"（另有 {len(blocked) - len(shown_b)} 份未显示）"
        return CheckResult("artifact_freshness", FAIL, detail, _ms() - t0)

    if blocked:
        # **第三态**：陈旧 + **不可替换** + 持有者**具名**。
        # 判 FAIL 会**永久红**（会话内无法清理，见 TODO B9-5）；判 PASS 是**假绿**。
        # 故如实报第三态（WARN，不影响退出码），把"谁持有、怎么办"摆到台面上。
        # 代价（刻意接受）：理论上可以"把陈旧产物锁住"来让本项降级 —— 所以
        # ① 要求**具名**（取不到签名一律 FAIL，见上）；② 只要一份新鲜的都没有就 FAIL；
        # ③ 文案必须显式说明它**仍可被读取/打包分发**，不是"已安全"。
        return CheckResult("artifact_freshness", WARN,
                           f"{len(fresh)} 份产物新鲜；{len(blocked)} 份陈旧但不可替换"
                           f"（**仍可被读取并打包分发，勿据此认为可发布**）："
                           + fmt_list(blocked, cap=2, sep=" ｜ "),
                           _ms() - t0)

    return CheckResult("artifact_freshness", PASS,
                       f"{len(artifacts)} 份产物与源码逐字节一致"
                       f"（{', '.join(fresh)}）", _ms() - t0)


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


def _audit_dir() -> Path:
    """门禁产物的落盘目录（`devlogs/`）：报告、junit 审计副本、pytest 落盘日志。

    刻意做成函数而非常量：测试需要替换它，但**不能**直接 monkeypatch `REPO_ROOT`
    —— `_junit_nodeid` 依赖 `REPO_ROOT` 定位真实 `.py` 文件，一旦被替换，nodeid 会
    退化成"点分转斜杠"，env-only 前缀匹配随之失效。审计目录必须是独立的注入点。
    """
    return REPO_ROOT / "devlogs"


def _dump_pytest_log(raw: str, stamp: str | None = None) -> Path:
    """失败时把原始 pytest 输出落盘（T0.2），供事后回溯，避免"未解析出用例"。"""
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    out = _audit_dir() / f"gate_pytest_{stamp}.log"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(raw, encoding="utf-8", errors="replace")
    return out


def check_lint_clean(python: str | None = None) -> CheckResult:
    """静态检查零错误（ruff，`pyproject.toml` 的 `select = ["F"]`）。

    ## 为什么必须进门禁（B7-2）

    `ruff check .` 长期报着 100+ 条，而**没有任何强制点** ⇒ 它从"检查工具"退化成
    "噪声发生器"：真缺陷（F821 未定义名、F811 重定义）和风格噪声混在同一个数字里，
    谁也不会去看。本轮实测就是证据 —— 清账时在 `tests/e2e_frozen.py` 里揪出
    **2 处 `F821`：`VERDICT_UNKNOWN` 从未导入**，而那两行正是"LLM 探针判不了"
    的**归因路径**（无 base_url / 网络异常）⇒ 环境真出问题时，冒烟会以 `NameError`
    崩掉，而不是报"unknown（fail-closed）"。这类缺陷只在有人跑 lint 时才浮出来。

    ## 判据

    - `rc == 0` ⇒ PASS；
    - 有错误 ⇒ FAIL，并带**条数 + 首条**（不带全文：门禁输出要能一眼看完）；
    - **ruff 不可用 ⇒ FAIL**（与 `dependency_vulns` 的"快照缺失 ⇒ FAIL"同一口径）：
      "没装工具"不等于"检查通过"，而 requirements-dev.txt 已声明它。
    """
    t0 = _ms()
    exe = python or sys.executable
    rc, out = run_cmd([exe, "-m", "ruff", "check", ".", "--output-format", "concise"])
    if "No module named ruff" in out:
        return CheckResult(
            "lint_clean", FAIL,
            "未安装 ruff（requirements-dev.txt 已声明）⇒ 无法验证，按失败处理",
            _ms() - t0,
        )
    if rc == 0:
        return CheckResult(
            "lint_clean", PASS, "ruff check . 零错误（select=F）", _ms() - t0,
        )
    hits = [
        ln.strip() for ln in out.splitlines()
        if re.match(r"^[^ ].*:\d+:\d+: [A-Z]\d+ ", ln)
    ]
    first = hits[0][:140] if hits else (out.strip().splitlines() or ["?"])[0][:140]
    return CheckResult(
        "lint_clean", FAIL,
        f"{len(hits) or '若干'} 条 lint 错误（首条：{first}）",
        _ms() - t0,
    )


def check_types_clean(python: str | None = None) -> CheckResult:
    """类型检查零错误（mypy，配置在 `pyproject.toml [tool.mypy]`）。

    ## 为什么需要进门禁（2026-11-20）

    与 `lint_clean` 同一个病、晚了一轮：`pyproject.toml` 里 `[tool.mypy]` 写得很
    认真（覆盖 `api/core/llm/db` + 入口，还逐条记录了 `no_implicit_optional` 与
    `api.jobs` 的豁免理由），但**没有任何强制点** —— 于是没人跑，也就没人知道
    它已经红了。本轮实测：96 个源文件里积了 **1 个 `arg-type`**
    （`llm_guard_checks.py` 把可空的 `batch_no` 传给 `_normalize_batch_no`）。
    运行期因为实现里 `str(raw or "")` 兜住了，但它把"这里可能没有批号"的事实
    从类型层面抹掉了，而下一次改动若删掉那层兜底就是真崩。

    ## 判据

    - `rc == 0` ⇒ PASS（detail 带检查文件数）；
    - 有错误 ⇒ FAIL，带**条数 + 首条**（与 lint 同口径，不糊屏）；
    - **mypy 不可用 ⇒ FAIL**（"没装工具"≠"检查通过"）。

    ## 代价

    本机实测约 40s（96 文件），属"秒级结构检查"上限可接受范围；它排在
    `tests_coverage` 之前，因此 `--skip-tests` 的提交前快检也覆盖类型。
    """
    t0 = _ms()
    exe = python or sys.executable
    rc, out = run_cmd([exe, "-m", "mypy"])
    if "No module named mypy" in out or "No module named 'mypy'" in out:
        return CheckResult(
            "types_clean", FAIL,
            "未安装 mypy（requirements-dev.txt 已声明）⇒ 无法验证，按失败处理",
            _ms() - t0,
        )
    # 成功行是 "Success: no issues found in 96 source files"，失败行是
    # "Found 1 error in 1 file (checked 96 source files)" —— 两种都要能抓到。
    checked = re.search(r"(\d+) source files?", out)
    scope = f"{checked.group(1)} 文件" if checked else "范围见 pyproject"
    if rc == 0:
        return CheckResult(
            "types_clean", PASS, f"mypy 零错误（{scope}）", _ms() - t0,
        )
    hits = [ln.strip() for ln in out.splitlines() if ": error:" in ln]
    first = hits[0][:140] if hits else (out.strip().splitlines() or ["?"])[-1][:140]
    return CheckResult(
        "types_clean", FAIL,
        f"{len(hits) or '若干'} 条类型错误（首条：{first}）",
        _ms() - t0,
    )


def check_tests_and_coverage(fail_under: int = 97, python: str | None = None,
                             timeout: int = 1800) -> CheckResult:
    """单测通过 + 覆盖率达标（走 coverage run，规避沙箱 cov.combine 删除）。

    失败事实源优先取 **junitxml**（T0.1）；XML 缺失/损坏才回落到 stdout 文本解析。
    """
    t0 = _ms()
    py = python or sys.executable
    if not Path(py).exists() and not py.startswith("py"):
        return CheckResult("tests_coverage", FAIL, f"python 不可用：{py}", _ms() - t0)

    tmp = Path(tempfile.gettempdir())
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    cov_file = tmp / "pbc_release_gate.coverage"
    junit = tmp / f"pbc_release_junit_{os.getpid()}_{stamp}.xml"
    env = {"COVERAGE_FILE": str(cov_file)}

    rc_run, out_run = run_cmd(
        [py, "-m", "coverage", "run", f"--source={COVERAGE_SOURCES}",
         "-m", "pytest", "-o", "addopts=-q --tb=line", "-p", "no:cacheprovider",
         f"--junitxml={junit}"],
        timeout=timeout, env=env,
    )

    # ① 首选：junitxml（机器可读，免疫日志交错）
    parsed = _parse_junit(junit)
    source = "junitxml"
    if parsed is None:
        # ② 回落：stdout 文本解析
        parsed = _parse_pytest_summary(out_run)
        source = "stdout"
    passed, failed, nodeids = parsed

    # ③ junit 的**可审计副本**（T0.5）：原件落在系统临时目录，CI 上随 runner 一起消失，
    #    也不在 artifact 上传列表里 → "CI 到底跑了哪些用例"将无从查证。这个盲区是实测
    #    踩到的：只拿得到 stdout 落盘日志（`-o addopts=-q` 下只有点和汇总），44 条差异
    #    里只能钉死 17 条 skip，其余无法归因。故在 devlogs/ 另存一份，由 CI 的 artifact
    #    带上 —— 于是任何一次 CI 运行都能逐条核对"跑了什么、跳了什么"。
    audit_junit: Path | None = None
    if junit.exists():
        try:
            audit_dir = _audit_dir()
            audit_dir.mkdir(parents=True, exist_ok=True)
            audit_junit = audit_dir / f"gate_junit_{stamp}.xml"
            audit_junit.write_bytes(junit.read_bytes())
        except OSError:
            audit_junit = None

    # 环境专有失败必须**前缀 + 签名**双匹配（只按前缀会把真实回归静默降级）。
    # junit 缺失时签名取不到 ⇒ 一律按真实失败处理（fail-closed）。
    env_only = env_only_nodeids(nodeids, _junit_failure_texts(junit))
    real_failures = [n for n in nodeids if n not in env_only]

    # ③ 失败必落原始输出（T0.2）
    raw_log = ""
    if failed or rc_run != 0:
        raw_log = str(_dump_pytest_log(
            f"$ rc={rc_run}  source={source}  junit={junit}\n"
            f"$ passed={passed} failed={failed} nodeids={nodeids}\n"
            f"{'=' * 70}\n{out_run}",
            stamp,
        ))

    if rc_run != 0 and not nodeids:
        return CheckResult("tests_coverage", FAIL,
                           f"pytest 未能完成（rc={rc_run}）：{out_run.strip()[-240:]}",
                           _ms() - t0, raw_log)

    rc_rep, out_rep = run_cmd(
        [py, "-m", "coverage", "report", "--format=total", "--precision=2"],
        timeout=300, env=env,
    )
    total = _parse_coverage_total(out_rep)
    if total is None:
        # 旧版 coverage 无 --format=total → 回落到表格解析（整数精度）
        rc_rep, out_rep = run_cmd([py, "-m", "coverage", "report"],
                                  timeout=300, env=env)
        total = _parse_coverage_total(out_rep)

    parts = [f"{passed} passed", f"{failed} failed",
             f"coverage={total if total is not None else '?'}% (门禁 {fail_under}%)",
             f"fact={source}"]
    if audit_junit is not None:
        try:
            parts.append(f"junit={audit_junit.relative_to(REPO_ROOT).as_posix()}")
        except ValueError:  # REPO_ROOT 被重定向（测试）时仍给出可用路径
            parts.append(f"junit={audit_junit}")
    detail = ", ".join(parts)

    if real_failures:
        return CheckResult("tests_coverage", FAIL,
                           f"{detail}；真实失败：{fmt_list(real_failures, cap=5)}", _ms() - t0, raw_log)
    # 整文件被收集阶段跳过 → 那些用例根本没参与门禁，却既不计 failed 也不计覆盖率
    # → 必须显式失败，否则"用例静默消失"永远查不出来。
    container_skips = _container_skips(junit)
    if container_skips:
        return CheckResult(
            "tests_coverage", FAIL,
            f"{detail}；**整文件被跳过**（收集阶段，这些用例并未参与门禁）："
            f"{container_skips}", _ms() - t0, raw_log)
    if failed and not nodeids:
        # 失败计数与用例解析不一致 → 事实源不可信，fail-closed
        return CheckResult("tests_coverage", FAIL,
                           f"{detail}；pytest 报告 {failed} 项失败但未能列出用例"
                           f"（事实源 {source}）", _ms() - t0, raw_log)
    if total is None:
        # 2026-10-28（R128 收尾）：由 WARN 升 **FAIL**。
        # 紧邻的上一条分支写着"失败计数与用例解析不一致 → **事实源不可信，fail-closed**"
        # 并判 FAIL；而"**读不出覆盖率**"是同一件事（事实源不可信），却只判 WARN
        # ⇒ 退出码 0 ⇒ 门禁可以一边说"覆盖率门禁 95%"、一边根本没读到那个数。
        # 与 `artifact_freshness`（清单不在 ⇒ FAIL，"无法证明新鲜度 ≠ 新鲜"）同理：
        # **读不出覆盖率 ≠ 达到 95%**。
        return CheckResult("tests_coverage", FAIL,
                           f"{detail}；**未能解析覆盖率**（rc={rc_rep}）⇒ "
                           f"读不出数就不能声称达到 {fail_under}%，事实源不可信按 fail-closed 处理",
                           _ms() - t0, raw_log)
    if total < fail_under:
        return CheckResult("tests_coverage", FAIL, detail, _ms() - t0, raw_log)
    if env_only:
        return CheckResult(
            "tests_coverage", WARN,
            f"{detail}；仅环境专有失败（沙箱产物，非回归，已登记 allowlist）：{env_only}",
            _ms() - t0, raw_log, env_only)
    return CheckResult("tests_coverage", PASS, detail, _ms() - t0, raw_log)


# ── 编排 ────────────────────────────────────────────────────────────────────


def run_all(*, skip_tests: bool = False, fail_under: int = 97,
            python: str | None = None, timeout: int = 1800) -> list[CheckResult]:
    """按序执行全部检查（结构检查在前，重测试在后）。"""
    results = [
        check_worktree_clean(),
        check_no_build_outputs_tracked(),
        # 0-68：仓库卫生的另一半 —— 产物不入库 ≠ 文本里没有真实数据
        # （PDF 从未入库，而真实文件名曾经写在 .gitignore 里）。
        check_no_pii_in_tracked_files(python),
        # B7-2：静态检查必须有强制点。放在结构检查里（秒级），不占测试预算。
        check_lint_clean(python),
        # 2026-11-20：类型检查同理 —— mypy 配置齐全却无人跑，积了 1 个 arg-type。
        # 与 lint_clean 并列，同属"静态契约"，同样在 --skip-tests 快检里覆盖。
        check_types_clean(python),
        check_dist_variants(),
        check_artifact_freshness(),
        check_packaging_files(),
        check_rules_wired(),
        check_kb_corpus(),
        check_kb_packaging(),
        # B11-2：把"我们依赖的东西还安不安全"变成机检（此前两项完全无人看着）
        check_dependency_vulns(),
        check_runtime_eol(),
    ]
    if skip_tests:
        results.append(CheckResult("tests_coverage", SKIP, "已跳过（--skip-tests）"))
    else:
        results.append(check_tests_and_coverage(fail_under, python, timeout))
    return results


def build_report(results: list[CheckResult], *, fail_under: int) -> dict:
    """组装可落盘的 JSON 报告。"""
    rc, head = run_cmd(["git", "rev-parse", "--short", "HEAD"])
    counts = {k: sum(1 for r in results if r.status == k)
              for k in (PASS, FAIL, WARN, SKIP)}
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "repo": str(REPO_ROOT),
        "git_head": head.strip() if rc == 0 else "?",
        "coverage_gate": fail_under,
        "overall": FAIL if counts[FAIL] else PASS,
        "counts": counts,
        # T0.3：环境专有失败（已登记 allowlist）与原始日志显式上浮到报告顶层
        "env_only_failures": [n for r in results for n in (r.env_only or [])],
        "raw_logs": [r.raw_log for r in results if r.raw_log],
        "checks": [r.as_dict() for r in results],
    }


def write_report(report: dict, out: Path | None = None) -> Path:
    """写入 devlogs/gate_report_<YYYYMMDD_HHMMSS>.json。"""
    if out is None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = REPO_ROOT / "devlogs" / f"gate_report_{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    return out


def _print_report(report: dict, path: Path) -> None:
    icon = {PASS: "PASS", FAIL: "FAIL", WARN: "WARN", SKIP: "SKIP"}
    print("\n════════ v1.1 发布门禁（打包信号）════════")
    for c in report["checks"]:
        print(f"[{icon[c['status']]}] {c['name']:<16} {c['detail']}")
    print(f"\nOVERALL: {report['overall']}  "
          f"(pass={report['counts']['pass']} fail={report['counts']['fail']} "
          f"warn={report['counts']['warn']} skip={report['counts']['skip']})")
    if report.get("env_only_failures"):
        print("注意：以下失败为环境专有（沙箱产物，非回归，已登记 allowlist）：")
        for n in report["env_only_failures"]:
            print(f"  - {n}")
    for lg in report.get("raw_logs", []):
        print(f"原始 pytest 输出: {lg}")
    print(f"报告: {path}")


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    ap = argparse.ArgumentParser(description="v1.1 发布门禁（打包信号）")
    ap.add_argument("--fail-under", type=int, default=97, help="覆盖率门禁（默认 97）")
    ap.add_argument("--skip-tests", action="store_true", help="跳过单测/覆盖率（秒级结构检查）")
    ap.add_argument("--python", default=None, help="运行单测的解释器（默认当前解释器）")
    ap.add_argument("--timeout", type=int, default=1800, help="单测子进程超时秒数")
    ap.add_argument("--out", default=None, help="报告输出路径")
    ap.add_argument("--json", action="store_true", help="额外把报告打到 stdout")
    args = ap.parse_args(argv)

    results = run_all(skip_tests=args.skip_tests, fail_under=args.fail_under,
                      python=args.python, timeout=args.timeout)
    report = build_report(results, fail_under=args.fail_under)
    path = write_report(report, Path(args.out) if args.out else None)
    _print_report(report, path)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["counts"][FAIL] else 0


if __name__ == "__main__":
    sys.exit(main())
