"""仓库卫生机检 —— 防「生成物进版本控制」与「规则 / 忽略清单互相不一致」。

## 为什么需要这个文件

`.gitignore` 只挡**默认**的 `git add`。它挡不住三种情形：

1. `git add -f`（或被 `--force` 的批量脚本）；
2. `.gitignore` 被误改 / 漏改；
3. **新增了一个"允许 agent 写入的产物落点"，却没登记进忽略清单** ——
   `release-archive/` 正是这样漏过一次：`CLAUDE.md`「Repo hygiene」规则 2
   明确指示"人为留存历史版本 → 打包 zip 到 `release-archive/`"，而忽略清单里
   没有它。规则让 agent 往那儿写、忽略清单却不拦，agent 会**照规则做**，
   于是几百 MB 的 zip 出现在 `git status` 里，下一次 `git add -A` 就进去了。

前两种是操作失误，第三种是**规则自身不闭合** —— 后者才是这个文件主要盯的：
凡是"文档里让 agent 写入的落点"，必须同时被忽略清单覆盖，并被门禁盯住。

## 锁住的四条不变式

A. **忽略清单实测覆盖**每个登记在案的落点（问 `git check-ignore` 的**行为**，
   不读 `.gitignore` 的**文本** —— 本项目反复踩过"断言序列化后的字符"的坑）；
B. **门禁与忽略清单双向同步**：登记表里的每个落点都要落进
   `release_gate.BUILD_OUTPUT_DIRS/PREFIXES`，否则门禁盯不住它；
C. **门禁确实注册了该检查**（防重构时被摘掉，而"检查消失"不会让任何用例变红）；
D. **判定谓词不过度匹配**（`dist-electron` 前缀不得命中 `dist-electronica/`，
   只看第一段路径 —— `docs/dist/x` 不是产物）。

## 加一个新落点时要改哪三处

1. 本文件的 `DOCUMENTED_ARTIFACT_ROOTS`（登记 + 写明它出自哪条规则）；
2. `.gitignore`；
3. `scripts/release_gate.py` 的 `BUILD_OUTPUT_DIRS` / `BUILD_OUTPUT_PREFIXES`。

三者缺一，A 或 B 会红 —— 这就是"三处联动"的强制点。
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_RG_PATH = REPO / "scripts" / "release_gate.py"


def _load_release_gate():
    """从文件路径加载 `scripts/release_gate.py`。

    模块名刻意与 `test_release_gate.py` 区分（`release_gate_hygiene`）：
    `dataclass` 装饰器会查 `sys.modules[cls.__module__]`，两个测试模块若用同一个
    模块名注册会互相覆盖。
    """
    spec = importlib.util.spec_from_file_location("release_gate_hygiene", _RG_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["release_gate_hygiene"] = mod
    spec.loader.exec_module(mod)
    return mod


rg = _load_release_gate()


# ── 登记表：文档里明确允许 agent 写入的产物落点 ──────────────────────────────
# 每项都要在 .gitignore 里有一行、在 release_gate 的清单里有一项。
DOCUMENTED_ARTIFACT_ROOTS: dict[str, str] = {
    "dist": "PyInstaller 后端产物；electron-builder 的 extraResources 输入",
    "dist-electron": "Electron 打包标准输出（含 -locked/-m8/-v112/-out-* 变体）",
    "release-archive": "规则 2：人为留存的历史版本 zip 落点",
    "devlogs": "规则 6：门禁报告与 e2e 日志（结论必须引用它们，但日志本身不入库）",
    "build": "构建中间产物",
    "spike": "CLAUDE.md『Subdirectories』：一次性实验输入与报告（明确不属于应用）",
}


def _top_level_dirs() -> list[str]:
    """仓库根目录下的所有目录名（含隐藏目录，`.git` 由调用方排除）。"""
    return sorted(p.name for p in REPO.iterdir() if p.is_dir())


# 探测用的文件名由**本模块**统一决定。调用方只给"根"，不给完整路径 ——
# 这样"探针名写错 → 查表落空 → 静默判 False"这一类错误在类型上不可能发生
# （该缺陷真实发生过：一个调用方用 `__probe__.tmp`、预计算用的是
# `__hygiene_probe__.tmp`，于是忽略判定悄悄变成恒假）。
_PROBE_NAME = "__hygiene_probe__.tmp"
# 变体目录名的样例（`dist-electron` 前缀会漂移成 `dist-electron-out-<ts>` 等）
_VARIANT_SAMPLE_SUFFIX = "-out-20260101-000000"


def _roots_to_probe() -> list[str]:
    """所有值得探测的"根"：登记表落点 + 现实中的每个顶层目录 + 每个前缀的变体样例。"""
    roots = set(DOCUMENTED_ARTIFACT_ROOTS) | set(_top_level_dirs())
    for prefix in rg.BUILD_OUTPUT_PREFIXES:
        roots.add(prefix + _VARIANT_SAMPLE_SUFFIX)
    return sorted(roots)


def _ignored_paths(paths: list[str]) -> set[str] | None:
    """**批量**判定一组路径是否被忽略：一次 `git check-ignore --stdin -z`。

    为什么必须批量：逐个调用在 Windows 上每次约 0.3s，几十个目录会把一条纯结构
    检查拖到一分钟（实测 22s → 70s）。返回 `None` 表示 git 不可用（调用方 skip）。

    判定依据是**返回值**（哪些路径被忽略），**不是** `.gitignore` 的文本 ——
    读文本会把注释里提到该路径的说明也当成规则（本项目反复踩过）。
    """
    proc = subprocess.run(
        ["git", "check-ignore", "--stdin", "-z"],
        cwd=str(REPO),
        input="\0".join(paths).encode("utf-8"),
        capture_output=True,
    )
    if proc.returncode not in (0, 1):     # 0 = 有命中，1 = 全部未命中
        return None
    out = proc.stdout.decode("utf-8", "replace")
    return {p for p in out.split("\0") if p}


_ROOTS = _roots_to_probe()
_PROBE_PATHS = [f"{r}/{_PROBE_NAME}" for r in _ROOTS]
_IGNORED: set[str] | None = _ignored_paths(_PROBE_PATHS)


def _root_is_ignored(root: str) -> bool:
    """该**根**是否被整体忽略（含探测名一致性自检）。"""
    if _IGNORED is None:
        pytest.skip("git check-ignore 不可用")
    probe = f"{root}/{_PROBE_NAME}"
    assert root in _ROOTS, (
        f"`{root}` 未在 import 期预计算（`_roots_to_probe()` 需包含它）—— "
        f"否则查表恒落空、忽略判定会静默变成恒假"
    )
    return probe in _IGNORED


class TestIgnoreCoversDocumentedRoots:
    """不变式 A：登记表里每个落点都被忽略清单**实测**覆盖。"""

    @pytest.mark.parametrize("root", sorted(DOCUMENTED_ARTIFACT_ROOTS))
    def test_root_is_ignored(self, root: str):
        assert _root_is_ignored(root), (
            f"`{root}/` 未被 .gitignore 覆盖（{DOCUMENTED_ARTIFACT_ROOTS[root]}）。"
            f"文档让 agent 往这里写东西，忽略清单却不拦 —— "
            f"这正是 release-archive/ 曾经漏过的形态。"
        )


class TestGateStaysInSyncWithIgnoreList:
    """不变式 B：登记表 ⊆ 门禁清单（否则门禁盯不住该落点）。"""

    @pytest.mark.parametrize("root", sorted(DOCUMENTED_ARTIFACT_ROOTS))
    def test_root_is_watched_by_gate(self, root: str):
        assert rg.is_build_output(f"{root}/x/y.json"), (
            f"`{root}/` 不在 release_gate 的 BUILD_OUTPUT_DIRS/PREFIXES 里 —— "
            f"门禁不会拦它的 `git add -f`（{DOCUMENTED_ARTIFACT_ROOTS[root]}）"
        )

    def test_gate_list_is_not_wider_than_reality(self):
        """反向：门禁清单里的每一项都必须真的被忽略。

        否则门禁会在"本该放行"的路径上误报 FAIL —— 一条永远弄不绿的检查
        等于没有检查。
        """
        for d in rg.BUILD_OUTPUT_DIRS:
            assert _root_is_ignored(d), (
                f"release_gate 盯着 `{d}/`，但它并未被忽略 —— 门禁会误报"
            )
        for p in rg.BUILD_OUTPUT_PREFIXES:
            assert _root_is_ignored(p + _VARIANT_SAMPLE_SUFFIX), (
                f"release_gate 盯着 `{p}*`，但它并未被忽略 —— 门禁会误报"
            )


class TestGateWiresTheCheck:
    """不变式 C：检查被注册进编排（"检查消失"不会让别的用例变红）。"""

    def test_check_is_registered_in_run_all(self):
        names = {r.name for r in rg.run_all(skip_tests=True)}
        assert "no_build_outputs" in names, (
            "release_gate 不再执行 no_build_outputs —— 产物入库从此无人拦"
        )
        assert "dist_variants" in names, (
            "release_gate 不再执行 dist_variants —— 变体堆积从此不可见"
        )

    def test_check_fails_when_a_build_output_is_tracked(self, monkeypatch):
        """接线证明：喂给它一份"含产物的已跟踪清单"，必须 FAIL（而非默默 PASS）。"""
        monkeypatch.setattr(
            rg, "_tracked_paths",
            lambda: ["main.py", "dist-electron/win-unpacked/app.asar", "README.md"],
        )
        res = rg.check_no_build_outputs_tracked()
        assert res.status == rg.FAIL
        assert "app.asar" in res.detail

    def test_check_passes_on_a_clean_tracked_list(self, monkeypatch):
        monkeypatch.setattr(rg, "_tracked_paths", lambda: ["main.py", "core/x.py"])
        res = rg.check_no_build_outputs_tracked()
        assert res.status == rg.PASS

    def test_empty_tracked_list_fails_instead_of_warn(self, monkeypatch):
        """`git ls-files` 空 ⇒ **FAIL**（2026-10-28 R128 收尾由 WARN 升）。

        旧写法判 WARN ⇒ 退出码 0 ⇒ **一个文件都没扫过，却报告"没有产物入库"**。
        那是把"没判定"当成"判定通过"，与本模块既有的 fail-closed 先例
        （`artifact_freshness`：清单不在 ⇒ FAIL；`dependency_vulns`：快照缺失 ⇒ FAIL）
        自相矛盾。代价（刻意接受）：没有 `.git` 的源码副本里跑门禁会红 —— 离开 git
        就**无法**断言"产物没有入库"，而那正是本项存在的全部意义。
        """
        monkeypatch.setattr(rg, "_tracked_paths", lambda: [])
        res = rg.check_no_build_outputs_tracked()
        assert res.status == rg.FAIL, "空清单 = 一个文件都没扫过，不得当成通过"
        assert "没有产物入库" in res.detail


class TestSensitiveDataDrops:
    """真实批记录投放目录必须**整目录**被忽略（行为化，不读 .gitignore 文本）。

    2026-11 实测：`docs/batch/` 下的 `.doc`（只有 `docs/*.doc` 挡第一层）、
    `.xlsx`、扫描件都未命中忽略清单；目录里是第三方企业的产品名/批号/
    表单编号。一次 `git add -A` 就会推上 GitHub，而远端是公开仓库。
    """

    @pytest.mark.parametrize("name", [
        "__hygiene_probe__.doc",     # 只有 docs/*.doc 覆盖第一层，此处漏
        "__hygiene_probe__.xlsx",
        "__hygiene_probe__.tif",     # 证明是"整目录"忽略而非按扩展名
    ])
    def test_docs_batch_is_ignored(self, name: str):
        path = f"docs/batch/{name}"
        ignored = _ignored_paths([path])
        if ignored is None:
            pytest.skip("git check-ignore 不可用")
        assert path in ignored, (
            f"`{path}` 未被忽略 —— docs/batch/ 是真实批记录投放目录，"
            f"必须整目录排除（禁止入库；远端为公开 repo）"
        )

    @pytest.mark.parametrize("name", [
        "__hygiene_probe__.pdf",     # 空白模板主形态
        "__hygiene_probe__.docx",    # 证明是"整目录"忽略而非按扩展名
        "__hygiene_probe__.txt",
    ])
    def test_docs_blank_templates_is_ignored(self, name: str):
        """空白批记录模板投放目录同样整目录忽略（Round 144）。

        空白模板虽无批号/签名等执行数据，但含第三方企业产品名/文件编号/
        工艺参数范围，同属受控文件。此前仅靠"untracked 勿提交"的人工纪律
        保护，`git add -A` 即泄露。
        """
        path = f"docs/空白/{name}"
        ignored = _ignored_paths([path])
        if ignored is None:
            pytest.skip("git check-ignore 不可用")
        assert path in ignored, (
            f"`{path}` 未被忽略 —— docs/空白/ 是空白模板投放目录，"
            f"必须整目录排除（禁止入库；远端为公开 repo）"
        )


class TestPredicateDoesNotOverMatch:
    """不变式 D：判定只看第一段路径，前缀不得过度匹配。"""

    @pytest.mark.parametrize("path", [
        "dist/pbc-server/pbc-server.exe",
        "dist-electron/win-unpacked/BatchSentry.exe",
        "dist-electron-out-20260917-103254/win-unpacked/x",
        "dist-electron-locked/win-unpacked/x",
        "release-archive/batchsentry-1.1.6.zip",
        "devlogs/gate_report_20260917_105749.json",
        "node_modules/electron/index.js",
        "build/tmp.log",
    ])
    def test_positive(self, path: str):
        assert rg.is_build_output(path) is True

    @pytest.mark.parametrize("path", [
        "docs/dist/notes.md",          # 只判第一段 → 正文目录里的 dist 不算
        "distributions/report.md",     # 不得被 `dist` 前缀误伤
        "dist-electronica/x.js",       # 不得被 `dist-electron` 前缀误伤
        "core/dist_helper.py",
        "main.py",
    ])
    def test_negative(self, path: str):
        assert rg.is_build_output(path) is False


class TestDistVariantsCheck:
    """`dist_variants` 分两档：**残壳堆积只 WARN**（清不掉，判红会恒红）；
    **两份及以上完整产物 ⇒ FAIL**（用户 2026-10-28 明令：仓库只能有 1 个 `dist-electron`）。"""

    def test_few_variants_is_pass(self, tmp_path: Path):
        (tmp_path / "dist").mkdir()
        (tmp_path / "dist-electron").mkdir()
        (tmp_path / "core").mkdir()
        res = rg.check_dist_variants(tmp_path)
        assert res.status == rg.PASS
        assert rg.count_dist_variants(tmp_path) == ["dist-electron"]

    def test_many_variants_warn_and_name_the_tool(self, tmp_path: Path):
        (tmp_path / "dist").mkdir()
        for i in range(rg.DIST_VARIANT_WARN_AT + 1):
            (tmp_path / f"dist-electron-out-2026{i:04d}").mkdir()
        res = rg.check_dist_variants(tmp_path)
        assert res.status == rg.WARN, (
            "变体堆积只提醒、不 FAIL —— 多轮构建会话并存几个变体是正常状态"
        )
        assert "clean_dist.py" in res.detail, "WARN 必须指出唯一清理入口"

    def test_dist_itself_is_not_counted(self, tmp_path: Path):
        """`dist/` 是 electron-builder 的输入、clean_dist 明确保留它，不计入变体。"""
        (tmp_path / "dist").mkdir()
        assert rg.count_dist_variants(tmp_path) == []


class TestRepoItselfIsClean:
    """现状机检：仓库当前确实没有生成物入库（与门禁同口径，但更快返回）。"""

    def test_no_generated_paths_are_tracked(self):
        tracked = rg._tracked_paths()
        if not tracked:
            pytest.skip("git 不可用")
        bad = [p for p in tracked if rg.is_build_output(p)]
        assert not bad, (
            f"以下生成物已入库（删文件也抹不掉历史）：{bad[:5]}；"
            f"用 `git rm -r --cached <path>` 取消跟踪并补 .gitignore"
        )


class TestNoShadowDirectories:
    """**派生式**护栏：顶层目录必须"非黑即白"。

    上面 `DOCUMENTED_ARTIFACT_ROOTS` 是**人工登记**表 —— 它只能覆盖"我已经想到的"
    落点。本类补上另一半：不列举，而是**遍历现实**，要求每个顶层目录满足
    **要么装着被跟踪的文件**（= 属于仓库），**要么整体被忽略**（= 生成物）。

    两者都不满足的叫**影子目录**：它已经存在、agent 会往里写，却既不受版本控制
    也不被忽略 —— 随便一个"没被逐个列举到"的扩展名就会立刻出现在 `git status` 里。
    `spike/` 正是这样被抓出来的：`.gitignore` 只列了 `spike/*.py` / `*.log` /
    `*.json` / `*.md` 与两个子目录，实测 `touch spike/__probe__.png` 使
    `git status` 报 `?? spike/`（**实测，非推断**）。

    派生式的价值：登记表要靠人想到才能加，而这一条**下次自己会红**。

    ⚠️ 必须用 `rg._tracked_paths()`（内部走 `git ls-files -z`）而不是裸
    `git ls-files`：后者会把非 ASCII 路径**加引号转义**（`samples/康泰霉素…` 输出成
    `"samples/\350\235…"`），首段于是变成 `"samples` —— 判定的目录名全部对不上，
    本检查会**静默变成恒真**（实测：`samples` 因此被误报为影子目录）。
    这与 `release_gate._tracked_paths` 的 docstring 是同一条教训。
    """

    # `.git` 是仓库自身，不参与判定
    _SKIP = {".git"}

    def test_every_top_level_dir_is_tracked_or_ignored(self):
        tracked = rg._tracked_paths()
        if not tracked:
            pytest.skip("git 不可用")
        # 一次取回全部已跟踪路径（`-z` 分隔，无转义），避免"每个目录一次 git 调用"
        tracked_roots = {p.replace("\\", "/").split("/", 1)[0] for p in tracked}

        problems: list[str] = []
        for name in _top_level_dirs():
            if name in self._SKIP:
                continue
            if name in tracked_roots:
                continue                      # 属于仓库
            if _root_is_ignored(name):
                continue                      # 生成物，整体被忽略
            problems.append(name)
        assert not problems, (
            f"影子目录（既无被跟踪文件、又未被忽略）：{problems}。"
            f"它们已存在于工作区，agent 会往里写，而任何**未被逐个列举**的文件名"
            f"都会立刻显示在 git status 里 → 补一条整目录忽略（如 `spike/`），"
            f"或确属源码则纳入版本控制。"
        )

# ── 测试里不得用「模块名 + 冒号 + 行号」指路 ────────────────────────────────
# 由来（2026-09-30，R65）：`settings.js` 拆为 6 个模块后，`tests/` 里留下 5 处
# 「`xxx.js` 后跟 `:990`」形式的**行号锚点** —— 它们指向的行早已换了内容，而
# **没有任何东西会发现**：注释不参与执行，`grep` 也不会报错。这不是第一次：
# R63 拆 `review.js` 时同样腐坏过一批。
#
# 为什么**只扫 `tests/`**：`docs/` 里的行号是**历史审查证据**（如
# `docs/ADVERSARIAL_AUDIT.md` 记的是 2026-09-16 的事实），回改反而篡改证据。
# 而测试是**可执行契约**，应当引用**符号**（函数名 / 常量名），不该引用行号 ——
# 符号会被重构工具和 `grep` 一起更新，行号不会。
#
# ⚠️ 本文件**自己**也受这条约束：下面的说明文字与测试夹具都**不得**写出字面量
# 形态（否则护栏会打到自身 —— 首次运行实测 3 条红，其中一条就是它）。
# 夹具用拼接构造，说明文字用「`xxx.js` 后跟 `:990`」这种不含冒号+数字的措辞。
_JS_LINE_REF_RE = re.compile(r"[a-zA-Z0-9_-]+\.js:\d+")

#: 测试夹具：拼接构造，避免本文件出现字面量形态而**自我命中**。
_SAMPLE_REF = "upload-jobs.js" + ":" + "518"


class TestNoLineNumberRefsIntoFrontend:
    """`tests/**/*.py` 里不得出现「模块名 + 冒号 + 行号」。

    要指路就写**符号**：`static/upload-jobs.js` 的 `buildMetaLine`。
    """

    @staticmethod
    def _find_refs(root: Path) -> dict[str, list[str]]:
        """返回 ``{相对路径: [命中的引用, …]}``。``root`` 可注入 ⇒ 可直接单测。"""
        out: dict[str, list[str]] = {}
        for p in sorted(root.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            hits: list[str] = []
            for m in _JS_LINE_REF_RE.finditer(text):
                # ⚠️ 排除 URL：`http://127.0.0.1:58765/app.js:8080` 里的 `:8080`
                # 是**端口**不是行号。判定看**本行**匹配点之前有没有 `://`
                # —— 不能用"匹配点前 12 字符"，因为 `://` 可能远在 12 字符之外
                # （首次实现就是那么写的，实测两条 URL 用例全红）。
                # 不排除的话，将来有人把 e2e 的 base_url 写进注释就会**假红**，
                # 而假红的下场是这个护栏被整个删掉。
                line_start = text.rfind("\n", 0, m.start()) + 1
                if "://" in text[line_start:m.start()]:
                    continue
                hits.append(m.group(0))
            if hits:
                out[str(p.relative_to(root))] = hits
        return out

    def test_no_line_number_refs_into_frontend(self):
        found = self._find_refs(REPO / "tests")
        assert not found, (
            "测试里出现了「模块名 + 冒号 + 行号」形式的指路（行号会随拆分/重构腐坏）：\n"
            + "\n".join(f"  {f}: {refs}" for f, refs in sorted(found.items()))
            + "\n⇒ 改成引用**符号**（函数名/常量名）。"
        )

    def test_detector_scanned_the_test_tree(self):
        """防空转：提取器必须**真的扫到文件**。

        没有这条，`rglob` 写错（或路径写错）会让上面的断言**恒真** ——
        "一条都没扫到"与"一条都没有"在空集上完全一样。
        """
        n = len(list((REPO / "tests").rglob("*.py")))
        assert n > 50, f"只扫到 {n} 个测试文件 —— 路径或 glob 写错了，上面的断言是空的"

    def test_detector_is_not_vacuous(self, tmp_path):
        """阳性对照：植入一处引用后必须**报出来**，并给出文件与引用本身。"""
        (tmp_path / "test_planted.py").write_text(
            f"# 见 static/{_SAMPLE_REF} 的 buildMetaLine\n", encoding="utf-8")
        found = self._find_refs(tmp_path)
        assert found == {"test_planted.py": [_SAMPLE_REF]}, found

    def test_detector_ignores_urls_with_ports(self, tmp_path):
        """URL 里的端口不得被误判成行号引用（假红会让人删掉这个护栏）。"""
        (tmp_path / "test_url.py").write_text(
            "base = http://127.0.0.1:58765/app.js:8080\n", encoding="utf-8")
        assert self._find_refs(tmp_path) == {}

    def test_detector_still_flags_a_plain_comment(self, tmp_path):
        """对照：**不带 URL** 的同样形态仍须命中（证明上一条不是把整类都放过了）。"""
        (tmp_path / "test_plain.py").write_text(
            f"# 见 static/{_SAMPLE_REF}\n", encoding="utf-8")
        assert self._find_refs(tmp_path) == {"test_plain.py": [_SAMPLE_REF]}


# ── 忽略规则必须锚定到根（2026-10-13 补）───────────────────────────────────


class TestIgnoreRulesAreRootAnchored:
    """未锚定的目录规则会**连带**吃掉同名子目录 —— 且是**静默**的。

    由来（2026-10-13 实测）：`.gitignore` 里的 `build/`（**未锚定**）把
    `electron/build/` 一并吃掉，而后者是**打包图标**的落点 ⇒ 图标资产
    **从未进过版本控制**（`git log -- electron/build/` 为空），且无人察觉
    （见 `docs/TODO.md` 0-39）。同一形态在本项目已有先例：`/data/` 之所以带
    前导斜杠，正是为了不吞掉**被跟踪**的 `core/kb/data/`（见该行上方注释）。

    判据刻意**行为化**（问 `git check-ignore` 的返回值），不读 `.gitignore` 文本 ——
    本项目反复踩过「断言序列化后的字符」的坑。
    """

    #: 见证路径。**刻意取一个没有显式规则的层级**：`core/build/` 不在任何显式
    #: 规则里，故**只有未锚定**的 `build/` 才会命中它。
    #: ⚠️ 若将来真给 `core/build/` 加了显式忽略规则，请**换一个见证路径**
    #: （`test_detector_sees_a_genuinely_ignored_path` 会因此变红来提醒你）。
    _WITNESS = "core/build/__hygiene_probe__.tmp"

    def test_a_nested_build_dir_is_not_swallowed(self):
        ignored = _ignored_paths([self._WITNESS])
        if ignored is None:
            pytest.skip("git check-ignore 不可用")
        assert self._WITNESS not in ignored, (
            f"`{self._WITNESS}` 被忽略了 ⇒ `.gitignore` 里的 `build` 规则**未锚定**"
            f"（应为 `/build/`）。未锚定的规则会吃掉**任意层级**的同名目录 —— "
            f"`electron/build/`（打包图标落点）就是这样丢掉版本控制的。"
        )

    def test_detector_sees_a_genuinely_ignored_path(self):
        """防空转：同一个检测器对**确实被忽略**的路径必须返回命中。

        没有这条，"未被忽略"与"检测器根本没工作"在返回空集时长得一样。
        """
        probe = "build/__hygiene_probe__.tmp"
        ignored = _ignored_paths([probe])
        if ignored is None:
            pytest.skip("git check-ignore 不可用")
        assert probe in ignored, (
            "根 `build/`（PyInstaller workpath）居然没被忽略 —— 检测器没工作，"
            "上一条断言是空的。"
        )


# ── 上帝文件上限（2026-12-02 立）─────────────────────────────────────────────
# 约定见 CLAUDE.md「Conventions · God-file ceiling」：生产代码单文件 >1200
# 物理行必须拆分。本守护对**新增与存量**超限文件都立即红，防"拆完再长回去"。
# 三个等价拆分先例（release_gate→gate_facts、finding_quality→finding_types、
# mineru_client→mineru_markdown）均遵循「纯判据下沉 + 入口逐名 re-export +
# 新模块叶子化」；搬移前先 grep 测试面（monkeypatch / 源码断言）定留守清单。
#
# 范围刻意排除 tests/：测试文件镜像被测模块，拆分需夹具迁移，属另行任务
# （本项目历轮上帝模块治理均只针对生产代码）。构建产物 / node_modules /
# devlogs 等经 rg.is_build_output 排除 —— 与门禁 no_build_outputs 同口径。

GOD_FILE_LINE_LIMIT = 1200

#: 存量豁免登记 {仓库相对路径: 理由}。加豁免必须写明"为什么不可拆"；
#: `test_exemptions_still_exceed_limit` 强制在文件缩回阈值下时移除登记。
GOD_FILE_EXEMPTIONS: dict[str, str] = {
    "static/review-findings.js": (
        "多份契约测试锁定其源码文本位置：test_review_annotations_js.py 要求 "
        "init:/setMode:/handleKey:/selectedId: 出现在本文件；"
        "integration/test_api_review.py 锁 emptyFindingsNote；"
        "test_r100_param_verdict.py 锁证据 esc 行；"
        "test_innerhtml_escaping.py 锁 4 条精确子串各恰 1 处。"
        "标注块与渲染/裁决双向耦合（applyAnnotationFilter 被调 5 处、"
        "actionInFlight 为三裁决函数共用），且本身已是 review.js 的拆分产物"
        "（R63 P1-A）。再拆会同时破坏源码锁定面与状态耦合，收益不抵风险。"
    ),
}


def _iter_source_files(root: Path):
    """产出生产代码 ``*.py``/``*.js`` 的 ``(仓库相对路径, 物理行数)``。

    遍历时**剪枝**构建产物目录（不进 node_modules/dist* 等 GB 级产物树），
    否则一条纯结构检查会扫到磁盘尽头。物理行按**二进制**计数（免疫 BOM/
    编码差异，与 `wc -l` 同口径）。`root` 可注入 ⇒ 可直接单测检测器本身。
    """
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        dirnames[:] = [
            d for d in dirnames
            if d not in {".git", "__pycache__"}
            and not (rel_dir == "." and d == "tests")
            and not rg.is_build_output(
                f"{d}/probe" if rel_dir == "." else f"{rel_dir}/{d}/probe")
        ]
        for fn in filenames:
            if Path(fn).suffix not in (".py", ".js"):
                continue
            rel = fn if rel_dir == "." else f"{rel_dir}/{fn}"
            with open(Path(dirpath) / fn, "rb") as fh:
                yield rel, sum(1 for _ in fh)


class TestNoGodFiles:
    """不变式 E：生产代码单文件 ≤ 1200 物理行（约定见 CLAUDE.md）。"""

    def test_no_production_file_exceeds_limit(self):
        found = {
            rel: n for rel, n in _iter_source_files(REPO)
            if n > GOD_FILE_LINE_LIMIT and rel not in GOD_FILE_EXEMPTIONS
        }
        assert not found, (
            f"上帝文件（>{GOD_FILE_LINE_LIMIT} 物理行）：{found}。\n"
            f"⇒ 按 CLAUDE.md「God-file ceiling」拆分：先 grep 测试面定留守清单，"
            f"纯判据下沉、入口逐名 re-export、新模块叶子化、字节级搬移。"
            f"确不可拆则在 GOD_FILE_EXEMPTIONS 登记并写明理由。"
        )

    def test_detector_scanned_the_tree(self):
        """防空转：必须真的扫到足量生产文件，且包含已知入口。"""
        seen = dict(_iter_source_files(REPO))
        assert len(seen) > 150, (
            f"只扫到 {len(seen)} 个文件 —— 剪枝或后缀过滤写错了，上面的断言是空的"
        )
        assert "main.py" in seen and "core/mineru_client.py" in seen

    def test_exemptions_still_exceed_limit(self):
        """豁免登记反腐坏：路径必须存在、仍超限、且写了理由。"""
        seen = dict(_iter_source_files(REPO))
        for rel, reason in GOD_FILE_EXEMPTIONS.items():
            assert rel in seen, (
                f"豁免路径 {rel} 不存在（或已被剪枝排除）—— 从 GOD_FILE_EXEMPTIONS 移除"
            )
            assert seen[rel] > GOD_FILE_LINE_LIMIT, (
                f"{rel} 已缩回 {seen[rel]} 行（≤{GOD_FILE_LINE_LIMIT}）—— "
                f"豁免不再必要，移除登记"
            )
            assert len(reason) > 20, f"{rel} 的豁免必须写明理由"

    def test_detector_flags_a_planted_god_file(self, tmp_path):
        """阳性对照：1201 行必须报出；1200 行（边界值）不得报。"""
        (tmp_path / "god.py").write_text(
            "x = 1\n" * (GOD_FILE_LINE_LIMIT + 1), encoding="utf-8")
        (tmp_path / "ok.py").write_text(
            "x = 1\n" * GOD_FILE_LINE_LIMIT, encoding="utf-8")
        found = {
            rel: n for rel, n in _iter_source_files(tmp_path)
            if n > GOD_FILE_LINE_LIMIT
        }
        assert found == {"god.py": GOD_FILE_LINE_LIMIT + 1}

    def test_detector_skips_tests_and_build_outputs(self, tmp_path):
        """范围对照：tests/ 镜像与构建产物不计入生产上限（剪枝真的生效）。"""
        big = "x = 1\n" * (GOD_FILE_LINE_LIMIT + 1)
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_big.py").write_text(big, encoding="utf-8")
        (tmp_path / "dist").mkdir()
        (tmp_path / "dist" / "big.py").write_text(big, encoding="utf-8")
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / "big.js").write_text(big, encoding="utf-8")
        assert dict(_iter_source_files(tmp_path)) == {}
