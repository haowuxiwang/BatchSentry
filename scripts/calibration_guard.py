"""T3-5：校准快照 / 金标的哈希清单 + 判定复算（防手改 sufficient=true / 阈值）。

度量纪律 P-5 的机检实现。被跟踪的三份度量文件：
  - docs/FINDING_CALIBRATION.json       合成校准（scripts/build_calibration.py 产出）
  - docs/FINDING_CALIBRATION_REAL.json  真实校准（scripts/build_real_calibration.py 产出）
  - docs/FINDING_GROUND_TRUTH.json      人工金标（无生成器 ⇒ 只能显式 --record 登记）

三层判据（前两层缺一不可，deep 层随完整门禁 / --deep 启用）：
  1. **哈希一致**：文件内容 sha256（CRLF→LF 规范化，政策号 sha256-lf-normalized-v1，
     防 git autocrlf 换行差异造成跨平台假红）必须等于 docs/CALIBRATION_MANIFEST.json
     登记值；清单必须携带同一政策号，登记项 builder 必须等于 REGISTERED 声明，
     非对象登记项 ⇒ 红（fail-closed）。构建器落盘快照时自动登记
     （record_snapshot，单一实现点）；手改文件而未登记 ⇒ 红。
  2. **判定复算**：即便有人改完文件又顺手重登记哈希，per_rule 的 sufficient / veto
     仍必须能从 n / precision / 阈值常量**复算**出来，precision 必须与 tp/n 一致，
     n 必须等于 tp+fp，快照阈值必须等于构建器当前常量。手翻 sufficient=true 而
     不改计数 ⇒ 复算不一致 ⇒ 红。
  3. **deep 现算比对**：合成快照的 schema_version / seed / thresholds / per_rule
     必须等于当前构建器**现算**结果（generated_at 时间戳除外）—— 防"改计数 +
     重登记哈希"的协同伪造与快照-代码漂移。现算失败 ⇒ 红（fail-closed）。

**边界（不夸大）**：复算层不证明快照由**当前规则代码**生成 —— 规则漂移由
eval_f1（从当前规则现算 F1）与 deep 层（合成侧）覆盖；真实快照依赖真实语料、
金标是人工标注，均不可零成本现算，只有哈希+复算层。清单与文件同仓提交，防的是
**静默**手改；合成侧协同伪造由 deep 层兜住，真实快照/金标的协同伪造仍需签名，
超出范围（Round 141 审查登记）。

用法：
  python scripts/calibration_guard.py --check                 # 哈希+复算（秒级）
  python scripts/calibration_guard.py --check --deep          # 另加合成现算比对
  python scripts/calibration_guard.py --record docs/FINDING_GROUND_TRUTH.json
      # 仅限金标：人工改金标后显式登记。快照必须走构建器，不允许 CLI 重登记。
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MANIFEST_REL = "docs/CALIBRATION_MANIFEST.json"
SYNTH_REL = "docs/FINDING_CALIBRATION.json"
REAL_REL = "docs/FINDING_CALIBRATION_REAL.json"
GOLD_REL = "docs/FINDING_GROUND_TRUTH.json"

# 登记集合是判据的一部分：新增/移除度量文件必须显式改这里（防清单悄悄漏项）。
REGISTERED = {
    SYNTH_REL: "scripts/build_calibration.py",
    REAL_REL: "scripts/build_real_calibration.py",
    GOLD_REL: "manual (--record)",  # 人工金标，无生成器；仅显式 CLI 登记
}


HASH_POLICY = "sha256-lf-normalized-v1"


def _sha256(path: Path) -> str:
    # CRLF→LF 规范化后再哈希：autocrlf 会让同一内容在 Windows/Linux checkout
    # 字节不同，按原始字节哈希会在另一平台必红（Round 141 F2）。
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def record_snapshot(root: Path, rel: str, *, builder: str) -> None:
    """登记一份度量文件的当前哈希到清单（构建器落盘后调用 / 金标显式 CLI）。"""
    if rel not in REGISTERED:
        raise ValueError(f"未登记的度量文件: {rel}（REGISTERED 之外不允许登记）")
    if builder != REGISTERED[rel]:
        raise ValueError(f"builder 冒名: {builder!r} ≠ REGISTERED 声明 "
                         f"{REGISTERED[rel]!r}（快照只能由声明的构建器登记）")
    path = root / rel
    if not path.exists():
        raise ValueError(f"度量文件不存在: {rel}")
    mpath = root / MANIFEST_REL
    manifest = {"schema_version": 1, "hash_policy": HASH_POLICY, "files": {}}
    if mpath.exists():
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
    manifest["hash_policy"] = HASH_POLICY
    manifest.setdefault("files", {})[rel] = {
        "sha256": _sha256(path),
        "recorded_at": datetime.now().isoformat(timespec="seconds"),
        "builder": builder,
    }
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")


def _recompute_problems(root: Path) -> list[str]:
    """判定复算层：sufficient / veto / precision / n / 阈值必须自洽。"""
    # 函数级导入构建器常量：① 避免与构建器顶层 import 本模块形成循环；
    # ② 阈值单一真值仍在构建器（本模块不复制常量，防漂移）。
    from scripts.build_calibration import MIN_N, MIN_PRECISION
    from scripts.build_real_calibration import VETO_MIN_N, VETO_MAX_PRECISION

    problems: list[str] = []
    specs = [
        (SYNTH_REL, {"min_n": MIN_N, "min_precision": MIN_PRECISION}, False),
        (REAL_REL, {"min_n": MIN_N, "min_precision": MIN_PRECISION,
                    "veto_min_n": VETO_MIN_N,
                    "veto_max_precision": VETO_MAX_PRECISION}, True),
    ]
    for rel, want_th, has_veto in specs:
        path = root / rel
        if not path.exists():
            continue  # 缺文件由哈希层报，这里不重复
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            problems.append(f"{rel}: JSON 解析失败（{e}）—— fail-closed")
            continue
        th = data.get("thresholds")
        if th != want_th:
            problems.append(f"{rel}: thresholds {th} ≠ 构建器当前常量 {want_th}"
                            f"（判据漂移，须重建快照）")
        per_rule = data.get("per_rule")
        if not isinstance(per_rule, dict) or not per_rule:
            problems.append(f"{rel}: per_rule 为空/缺失（反空转：空快照不得通过）")
            continue
        for rule, b in per_rule.items():
            try:
                tp, fp, n = b["tp"], b["fp"], b["n"]
                p = b["precision"]
                if n != tp + fp:
                    problems.append(f"{rel}:{rule}: n={n} ≠ tp+fp={tp + fp}")
                want_p = round(tp / n, 4) if n else (0.0 if has_veto else None)
                if p != want_p:
                    problems.append(f"{rel}:{rule}: precision={p} ≠ round(tp/n,4)={want_p}")
                want_suf = bool(n >= MIN_N and p is not None and p >= MIN_PRECISION)
                if b["sufficient"] != want_suf:
                    problems.append(
                        f"{rel}:{rule}: sufficient={b['sufficient']} 与复算 {want_suf} 不一致"
                        f"（n={n}, precision={p}）—— 疑似手改")
                if has_veto:
                    want_veto = bool(n >= VETO_MIN_N and p < VETO_MAX_PRECISION)
                    if b["veto"] != want_veto:
                        problems.append(
                            f"{rel}:{rule}: veto={b['veto']} 与复算 {want_veto} 不一致"
                            f"（n={n}, precision={p}）—— 疑似手改")
            except (KeyError, TypeError, ValueError, ZeroDivisionError) as e:
                problems.append(f"{rel}:{rule}: 字段缺失/类型错误（{e}）—— fail-closed")
    return problems


def _synth_live_problems(root: Path) -> list[str]:
    """deep 层：合成快照 vs 当前构建器现算（防协同计数伪造/快照-代码漂移）。

    只比对 schema_version / seed / thresholds / per_rule；generated_at 是
    时间戳，天然不同。现算异常 ⇒ problem（fail-closed，绝不静默跳过）。
    """
    path = root / SYNTH_REL
    if not path.exists():
        return []  # 缺文件由哈希层报，这里不重复
    try:
        from scripts.build_calibration import build
        live = build()
        snap = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return [f"{SYNTH_REL}: deep 现算失败（{type(e).__name__}: {e}）—— fail-closed"]
    problems: list[str] = []
    for key in ("schema_version", "seed", "thresholds", "per_rule"):
        if snap.get(key) != live.get(key):
            problems.append(f"{SYNTH_REL}: {key} 与当前构建器现算不一致"
                            f"（协同伪造或快照-代码漂移，须重建快照）")
    return problems


def verify_calibration(root: Path, *, deep: bool = False) -> list[str]:
    """返回问题列表（空 = 通过）。fail-closed：清单缺失/损坏本身就是问题。"""
    mpath = root / MANIFEST_REL
    if not mpath.exists():
        return [f"{MANIFEST_REL} 缺失 —— 度量文件无哈希登记，fail-closed"]
    try:
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        files = manifest["files"]
        if not isinstance(files, dict):
            raise ValueError("files 不是对象")
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError,
            ValueError) as e:
        return [f"{MANIFEST_REL} 损坏（{e}）—— fail-closed"]

    problems: list[str] = []
    if manifest.get("hash_policy") != HASH_POLICY:
        problems.append(f"{MANIFEST_REL}: hash_policy 缺失/不符（须 {HASH_POLICY}）"
                        f"—— fail-closed")
    extra = set(files) - set(REGISTERED)
    missing = set(REGISTERED) - set(files)
    if extra:
        problems.append(f"清单含未登记文件: {sorted(extra)}（REGISTERED 须同步）")
    if missing:
        problems.append(f"清单缺登记项: {sorted(missing)}")
    for rel in REGISTERED:
        path = root / rel
        if not path.exists():
            problems.append(f"{rel} 缺失（被跟踪度量文件必须在仓）")
            continue
        if rel not in files:
            continue  # 缺登记项已报
        entry = files[rel]
        if not isinstance(entry, dict):
            problems.append(f"{rel}: 登记项不是对象（{type(entry).__name__}）"
                            f"—— fail-closed")
            continue
        if entry.get("builder") != REGISTERED[rel]:
            problems.append(f"{rel}: builder={entry.get('builder')!r} ≠ REGISTERED "
                            f"声明 {REGISTERED[rel]!r}（冒名登记）")
        actual = _sha256(path)
        if entry.get("sha256") != actual:
            problems.append(f"{rel}: 哈希不符（被篡改或未经构建器重登记）")
    problems.extend(_recompute_problems(root))
    if deep:
        problems.extend(_synth_live_problems(root))
    return problems


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args in (["--check"], ["--check", "--deep"]):
        deep = "--deep" in args
        problems = verify_calibration(ROOT, deep=deep)
        for p in problems:
            print(f"[FAIL] {p}")
        if problems:
            return 1
        print(f"[OK] {len(REGISTERED)} 份度量文件哈希一致且判定复算通过"
              + ("（含 deep 现算比对）" if deep else ""))
        return 0
    if len(args) == 2 and args[0] == "--record":
        rel = args[1].replace("\\", "/")
        if rel != GOLD_REL:
            print(f"[FAIL] --record 仅限 {GOLD_REL}（快照必须走构建器自动登记，"
                  f"不允许 CLI 重登记哈希）")
            return 2
        record_snapshot(ROOT, rel, builder="manual (--record)")
        print(f"[OK] 已登记 {rel}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())