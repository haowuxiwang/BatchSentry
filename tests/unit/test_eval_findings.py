"""M2 评测层单测：金标打分 / 汇总 / 校验 + 语料与金标一致性。

`scripts/` 非包 → importlib 按路径加载。
"""
from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_EVAL = _REPO / "scripts" / "eval_findings.py"
_CORPUS = _REPO / "scripts" / "synthetic_corpus.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


ef = _load("eval_findings", _EVAL)
sc = _load("synthetic_corpus", _CORPUS)


# ── 合成语料 ────────────────────────────────────────────────────────────────


class TestSyntheticCorpus:
    def test_build_cases_deterministic(self):
        assert sc.build_cases() == sc.build_cases()

    def test_each_case_is_page_structures(self):
        for cid, pages in sc.build_cases().items():
            assert pages, cid
            for p in pages:
                assert set(p) >= {"page", "data"}
                assert isinstance(p["data"].get("steps"), list)


# ── 金标打分（纯函数）──────────────────────────────────────────────────────


class TestScoreCase:
    NOISE = {"completeness"}

    def test_perfect(self):
        case = {"case_id": "c", "expect": [{"page": 1, "type": "time_reversal"}]}
        got = ef.score_case(case, [{"page": 1, "type": "time_reversal"}], self.NOISE)
        assert got["tp"] == [[1, "time_reversal"]] and not got["fp"] and not got["fn"]
        assert got["precision"] == 1.0 and got["recall"] == 1.0

    def test_miss_is_fn(self):
        case = {"case_id": "c", "expect": [{"page": 1, "type": "time_reversal"}]}
        got = ef.score_case(case, [], self.NOISE)
        assert got["fn"] == [[1, "time_reversal"]]
        assert got["recall"] == 0.0

    def test_unexpected_is_fp(self):
        case = {"case_id": "c", "expect": []}
        got = ef.score_case(case, [{"page": 2, "type": "param_out_of_spec"}], self.NOISE)
        assert got["fp"] == [[2, "param_out_of_spec"]]
        assert got["precision"] == 0.0

    def test_allowed_extra_type_not_fp(self):
        case = {"case_id": "c", "expect": [], "allowed_extra_types": ["completeness"]}
        got = ef.score_case(case, [{"page": 1, "type": "completeness"}], self.NOISE)
        assert got["fp"] == [] and got["noise"] == 1

    def test_noise_counted_singly(self):
        case = {"case_id": "c", "expect": [], "allowed_extra_types": ["completeness"]}
        got = ef.score_case(
            case,
            [{"page": 1, "type": "completeness"}, {"page": 2, "type": "completeness"}],
            self.NOISE,
        )
        assert got["noise"] == 2 and got["fp"] == []

    def test_no_expected_no_produced_gives_none_rates(self):
        got = ef.score_case({"case_id": "c", "expect": []}, [], self.NOISE)
        assert got["precision"] is None and got["recall"] is None


class TestAggregate:
    def test_excludes_known_gap(self):
        scored = [
            {"known_gap": True, "tp": [], "fp": [[1, "x"]], "fn": [[1, "y"]],
             "n_findings": 1, "noise": 1},
            {"known_gap": False, "tp": [[1, "a"]], "fp": [], "fn": [],
             "n_findings": 2, "noise": 0},
        ]
        agg = ef.aggregate(scored)
        assert agg["cases_scored"] == 1 and agg["cases_known_gap"] == 1
        assert agg["tp"] == 1 and agg["fp"] == 0 and agg["fn"] == 0
        assert agg["precision"] == 1.0 and agg["recall"] == 1.0 and agg["f1"] == 1.0

    def test_micro_pooling_and_f1(self):
        scored = [
            {"known_gap": False, "tp": [[1, "a"], [2, "b"]], "fp": [[3, "c"]],
             "fn": [[4, "d"]], "n_findings": 3, "noise": 1},
        ]
        agg = ef.aggregate(scored)
        assert agg["tp"] == 2 and agg["fp"] == 1 and agg["fn"] == 1
        assert agg["precision"] == round(2 / 3, 4)
        assert agg["recall"] == round(2 / 3, 4)

    def test_all_known_gap_yields_none_f1(self):
        agg = ef.aggregate([{"known_gap": True, "tp": [], "fp": [], "fn": [],
                             "n_findings": 0, "noise": 0}])
        assert agg["f1"] is None

    def test_noise_ratio(self):
        scored = [{"known_gap": False, "tp": [], "fp": [], "fn": [],
                   "n_findings": 4, "noise": 3}]
        assert ef.aggregate(scored)["noise_ratio"] == 0.75


class TestSafeDiv:
    def test_zero_denominator(self):
        assert ef._safe_div(0, 0) is None

    def test_rounding(self):
        assert ef._safe_div(1, 3) == 0.3333


# ── 金标 / 语料一致性 ──────────────────────────────────────────────────────


class TestGroundTruthContract:
    def test_load_and_shape(self):
        gt = ef.load_ground_truth()
        assert gt["schema_version"] == 2
        assert isinstance(gt["noise_types"], list) and gt["noise_types"]
        assert gt["cases"]

    def test_case_ids_match_corpus(self):
        gt = ef.load_ground_truth()
        corpus = sc.build_cases() | sc.build_generated_cases()
        ef.validate_cases(gt, corpus)  # 不抛即通过

    def test_mismatch_raises(self):
        gt = {"cases": [{"case_id": "a"}]}
        with pytest.raises(RuntimeError, match="不一致"):
            ef.validate_cases(gt, {"b": []})

    def test_real_baseline_present_but_not_truth(self):
        gt = ef.load_ground_truth()
        rb = gt["real_baselines"]
        assert rb["truth"] is False and rb["jobs"]


class TestRealBaselineContract:
    """`real_baselines` 是**惰性数据**：不进判据，且数字自带可比性 / 非确定披露。

    为什么锁这条（R77 第十七批，报告 §6 R-B / 待办 **0-15**）：该块的
    `total_findings: 784` 是**历史版本 + `mineru`** 的实测，而当前版本 + `paddle`
    对**同一份**文件实测只有 **208** 条；且真实 job 计数**非确定**（同输入 / 同产物 /
    同后端两次跑 **41 vs 51**）。该块**没有任何代码消费者**（判据只走合成语料的 F1），
    但 JSON 的 `description` 自称"金标"、块的 `note` 自称"回归对照"
    ⇒ 一个照着 784 去"修回归"的人会白干几天。
    """

    def _rb(self) -> dict:
        return ef.load_ground_truth()["real_baselines"]

    def test_block_declares_it_is_not_a_criterion(self):
        rb = self._rb()
        assert rb.get("criterion") is False, (
            "real_baselines 必须**显式**声明 `criterion: false` —— 缺了它，这一块读起来就像阈值"
        )
        assert rb.get("criterion_note"), "必须写明'为什么不是判据'，否则下一个人还会去比"

    def test_criterion_path_never_reads_real_baselines(self):
        """**唯一判据是合成语料的 F1** —— 判据路径不得引用 `real_baselines`。

        用 **AST 查名字**（不是文本搜）：注释 / docstring 里提到它不算消费。
        为什么必须挡：真实 job 计数**非确定**（同输入两次跑差 >20%）⇒ 一旦接进
        pass/fail，门禁会**随机红 / 绿**，而"随机红"会被当成"产品回归"去修。
        """
        tree = ast.parse(_EVAL.read_text(encoding="utf-8"))
        judge_fns = {"evaluate", "aggregate", "score_case", "validate_cases",
                     "load_ground_truth", "main"}
        consumers = []
        for fn in (n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name in judge_fns):
            refs = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            refs |= {n.value for n in ast.walk(fn)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            if "real_baselines" in refs:
                consumers.append(fn.name)
        assert not consumers, (
            f"判据路径引用了 real_baselines：{consumers} —— 真实 job 计数**非确定**，"
            "把它接进 pass/fail 会让门禁随机红 / 绿"
        )

    def test_consumer_detector_is_not_vacuous(self):
        """防空转：给一段**确实**消费它的源码，检测器必须报出来。"""
        bad = "def evaluate():\n    gt = load()\n    return gt['real_baselines']\n"
        parsed = ast.parse(bad)
        refs = {n.id for n in ast.walk(parsed) if isinstance(n, ast.Name)}
        refs |= {n.value for n in ast.walk(parsed)
                 if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert "real_baselines" in refs, "检测器连构造样例都认不出 ⇒ 上一条是空断言"

    def test_every_job_declares_provenance_and_comparability(self):
        """每个条目必须自报**测量环境** + 是否与当前版本可比。"""
        for j in self._rb()["jobs"]:
            jid = j.get("job_id")
            p = j.get("provenance")
            assert isinstance(p, dict) and p, f"{jid} 缺 provenance"
            for k in ("measured_at", "ocr_backend", "llm_model", "app_version",
                      "reproducible", "reason"):
                assert k in p, f"{jid} 的 provenance 缺 {k!r}"
            assert isinstance(p["reproducible"], bool), f"{jid}: reproducible 必须是布尔"
            assert "comparable_to_current" in j, (
                f"{jid} 必须显式声明是否与当前版本可比（缺了就会有人默认'可比'）"
            )

    def test_counts_carry_runs_and_a_range(self):
        """计数必须带 `runs` + `observed_total_range` —— **单次计数不得当阈值**。"""
        for j in self._rb()["jobs"]:
            jid = j.get("job_id")
            runs = j.get("runs")
            assert isinstance(runs, int) and runs >= 1, f"{jid}: runs 缺失或非法"
            rng = j.get("observed_total_range")
            assert (isinstance(rng, list) and len(rng) == 2
                    and all(isinstance(x, int) for x in rng)
                    and rng[0] <= rng[1]), f"{jid}: observed_total_range 非法：{rng!r}"
            if "total_findings" in j:
                assert rng[0] <= j["total_findings"] <= rng[1], (
                    f"{jid}: total_findings={j['total_findings']} 不在 {rng} 内"
                )
            if "by_type" in j:
                assert isinstance(j["by_type"], dict) and all(
                    isinstance(v, int) for v in j["by_type"].values()
                ), f"{jid}: by_type 必须是 {type: int}"

    def test_a_multi_run_entry_exists(self):
        """至少要有一条 `runs >= 2` 的条目 —— 否则"区间"这个概念是空转的。"""
        multi = [j for j in self._rb()["jobs"] if j.get("runs", 1) >= 2]
        assert multi, (
            "没有任何多跑条目 ⇒ observed_total_range 永远退化成点，"
            "「真实 job 非确定」这件事就没有现场证据"
        )
        for j in multi:
            lo, hi = j["observed_total_range"]
            assert lo != hi, (
                f"{j['job_id']}: runs={j['runs']} 却给出退化的区间 [{lo}, {hi}] —— "
                "若真的一样，请改回 runs=1 并在 reason 里说明"
            )


# ── 端到端：规则层跑通且基线可复现 ─────────────────────────────────────────


def test_evaluate_end_to_end_baseline():
    """跑全语料（离线规则层），断言基线达标。

    P1a 机器标注扩量后：11 legacy + 24 规则 × 60 生成 = 1451 例，无 known_gap。
    判据 F1=1.0；per-rule 每规则 precision/recall=1.0 且期望样本量 n≥30
    （这是 P2 assurance auto 层"免复核"的实测背书）。
    """
    report = ef.evaluate()
    s = report["summary"]
    assert s["cases_known_gap"] == 0
    assert s["cases_scored"] == 1451
    assert s["fp"] == 0 and s["fn"] == 0
    assert s["precision"] == 1.0 and s["recall"] == 1.0 and s["f1"] == 1.0
    assert s["noise_findings"] > 0
    per_rule = s["per_rule"]
    assert len(per_rule) == 24, "24 规则都应有实测分桶"
    for rid, b in per_rule.items():
        assert b["n"] >= 30, f"{rid} 期望样本量不足 30：{b['n']}"
        assert b["precision"] == 1.0 and b["recall"] == 1.0, f"{rid} 未达全绿：{b}"
        assert b["fp"] == 0 and b["fn"] == 0, f"{rid} 有 FP/FN：{b}"


def test_generated_corpus_deterministic_and_seed_reproducible():
    """种子复现：同种子逐位一致；换种子结构变化（变体确实沿 rng 维度展开）。"""
    a = sc.build_generated_cases()
    b = sc.build_generated_cases()
    assert a == b, "同种子两次构造必须逐位一致"
    assert len(a) == 24 * 60
    other = sc.build_generated_cases(seed=1)
    assert set(other) == set(a), "case_id 集合与种子无关"
    assert other != a, "换种子应产生不同变体（否则 rng 未被消费）"


def test_generated_labels_match_corpus_ids():
    labels = sc.generated_labels()
    corpus = sc.build_generated_cases()
    assert [l["case_id"] for l in labels] == list(corpus)
    for l in labels:
        assert l["known_gap"] is False
        assert l["allowed_extra_types"] == []
        for e in l["expect"]:
            assert "rule_id" in e, "生成 case 的 expect 必须带 rule_id（三元组匹配）"


def test_negative_cases_produce_zero_findings():
    """精度护栏：每个 *_neg_* case 全页 0 finding（expect=[] 且 allowed=[]）。"""
    report = ef.evaluate()
    neg = [c for c in report["cases"] if c["case_id"].endswith(tuple(
        f"_neg_{i:02d}" for i in range(30)))]
    assert len(neg) == 24 * 30
    for c in neg:
        assert c["n_findings"] == 0, f"{c['case_id']} 负例报出了 finding：{c['fp']}"


class TestPerRuleBucket:
    """per-rule 分桶：只统计带 rule_id 的三元组项；legacy 二元组项不进桶。"""

    def test_triples_bucketed_pairs_ignored(self):
        scored = [
            {"known_gap": False, "n_findings": 3, "noise": 0,
             "tp": [[1, "time_reversal", "R1a"], [1, "completeness"]],
             "fp": [[2, "param_out_of_spec", "R3"]],
             "fn": [[1, "step_gap", "R10"]]},
        ]
        pr = ef.aggregate(scored)["per_rule"]
        assert pr["R1a"] == {"tp": 1, "fp": 0, "fn": 0, "n": 1,
                             "precision": 1.0, "recall": 1.0}
        assert pr["R3"]["fp"] == 1 and pr["R3"]["precision"] == 0.0
        assert pr["R10"]["fn"] == 1 and pr["R10"]["recall"] == 0.0
        assert "completeness" not in pr  # 二元组 legacy 项不进桶

    def test_multiset_count_sensitive(self):
        """R4 正例期望两条相同三元组：产出 1 条 → 1 TP + 1 FN（计数敏感）。"""
        case = {"case_id": "r4_pos_00",
                "expect": [{"page": 1, "type": "suspicious_date", "rule_id": "R4"},
                           {"page": 1, "type": "suspicious_date", "rule_id": "R4"}]}
        got = ef.score_case(case, [{"page": 1, "type": "suspicious_date", "rule_id": "R4"}],
                            {"completeness"})
        assert len(got["tp"]) == 1 and len(got["fn"]) == 1
        assert got["recall"] == 0.5

    def test_legacy_pair_absorbs_duplicates(self):
        """legacy 无 rule_id：集合语义吸收该 pair 全部产出，重复不记 FP。"""
        case = {"case_id": "suspicious_future_date",
                "expect": [{"page": 1, "type": "suspicious_date"}],
                "allowed_extra_types": ["completeness"]}
        got = ef.score_case(case, [
            {"page": 1, "type": "suspicious_date", "rule_id": "R4"},
            {"page": 1, "type": "suspicious_date", "rule_id": "R4"},
        ], {"completeness"})
        assert len(got["tp"]) == 1 and got["fp"] == [] and got["fn"] == []
        assert got["tp"][0] == [1, "suspicious_date", "R4"]  # 回填首条 rule_id


class TestRealSampleContract:
    """`real_samples` 是**真实标注**样本：有来源、**无标签**，且**不进判据**。

    为什么锁这条（R90 第三十三批 / TODO #161）：`用户标注.png` 圈出规格
    `▲pH 为 6.8~7.0。` 与实测 `中和后 pH 6.88`，但「该行应为 OOS 还是合规」
    **未与业务方确认**（6.88 落在区间内）⇒ 若有人把它当"真值"接进 P/R，
    就会得到一个**看似权威、实则无据**的精度数字。
    """

    def _rs(self) -> dict:
        return ef.load_ground_truth()["real_samples"]

    def test_block_is_present_and_declares_no_truth(self):
        rs = self._rs()
        assert rs.get("criterion") is False, "real_samples 必须**显式**声明 `criterion: false`"
        assert rs.get("truth_declared") is False, (
            "real_samples 必须**显式**声明 `truth_declared: false` —— 缺了它，"
            "这一块读起来就像真值"
        )
        assert rs.get("criterion_note"), "必须写明'为什么不是判据'"
        assert rs.get("samples"), "至少要有一条真实样本，否则本块是空壳"

    def test_every_sample_has_no_label_and_unconfirmed_intent(self):
        """**无标签 + 意图未确认**：`label` 必须为 `None`，`intent_confirmed` 必须为 `False`。"""
        for s in self._rs()["samples"]:
            sid = s.get("sample_id")
            ann = s.get("annotation") or {}
            assert ann.get("label") is None, f"{sid}: 未确认意图前 label 必须是 null"
            assert ann.get("intent_confirmed") is False, (
                f"{sid}: intent_confirmed 必须是 False（6.88 落在规格内 ⇒ 结论待业务方确认）"
            )
            assert ann.get("intent_question"), f"{sid}: 必须写明**待确认的问题**"
            assert s.get("usable_as_criterion") is False, (
                f"{sid}: usable_as_criterion 必须是 False"
            )

    def test_every_sample_has_a_locator(self):
        """每条样本必须可**回指**到具体 job / 页 / 方法，且显式声明是否做了像素级绑定。"""
        for s in self._rs()["samples"]:
            sid = s.get("sample_id")
            loc = s.get("locator") or {}
            for k in ("job_id", "filename", "page", "method"):
                assert loc.get(k), f"{sid} 的 locator 缺 {k!r}"
            assert isinstance(loc["page"], int) and loc["page"] >= 1, f"{sid}: page 非法"
            assert "pixel_binding" in loc, (
                f"{sid}: 必须显式声明是否做了像素级绑定（缺了会有人默认'已绑定'）"
            )

    def test_observed_output_is_labelled_as_old_version(self):
        """系统输出必须自报**测量环境**，且不得暗示"当前版本如此"。"""
        for s in self._rs()["samples"]:
            sid = s.get("sample_id")
            o = s.get("observed_system_output") or {}
            for k in ("measured_at", "app_version", "ocr_backend"):
                assert k in o, f"{sid} 的 observed_system_output 缺 {k!r}"

    def test_criterion_path_never_reads_real_data_blocks(self):
        """**判据路径**不得引用 `real_baselines` / `real_samples`。

        用 **AST 查名字**（不是文本搜）：注释 / docstring 里提到它不算消费。
        为什么必须挡：真实样本**无标签**、系统输出**非确定**（同输入两次跑差 >20%）
        ⇒ 一旦接进 pass/fail，门禁会**随机红 / 绿**，并产出无据的"精度数字"。
        """
        tree = ast.parse(_EVAL.read_text(encoding="utf-8"))
        judge_fns = {"evaluate", "aggregate", "score_case", "validate_cases",
                     "load_ground_truth", "main"}
        offenders = []
        for fn in (n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name in judge_fns):
            refs = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            refs |= {n.value for n in ast.walk(fn)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            for key in ("real_baselines", "real_samples"):
                if key in refs:
                    offenders.append(f"{fn.name}:{key}")
        assert not offenders, (
            f"判据路径引用了真实数据块：{offenders} —— 真实样本**无标签**、"
            "系统输出**非确定**，接进 pass/fail 会产出'看似权威、实则无据'的精度数字"
        )

    def test_detector_is_not_vacuous_for_real_samples(self):
        """防空转：给一段**确实**消费它的源码，检测器必须报出来。"""
        bad = "def evaluate():\n    return load()['real_samples']\n"
        parsed = ast.parse(bad)
        refs = {n.id for n in ast.walk(parsed) if isinstance(n, ast.Name)}
        refs |= {n.value for n in ast.walk(parsed)
                 if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert "real_samples" in refs, "检测器连构造样例都认不出 ⇒ 上一条是空断言"

    def test_evaluate_report_carries_no_real_sample_content(self):
        """**口径分离**机检：判据报告（`evaluate()`）不得夹带真实样本内容。

        真实样本口径只在 `main()` 的**文本**输出里以独立小节呈现；若有人把
        `real_samples` 塞进 `evaluate()` 的返回值，下游任何拿 report 算指标
        的地方都会被**静默**污染。
        """
        blob = json.dumps(ef.evaluate(), ensure_ascii=False)
        assert "real_samples" not in blob
        assert "真实样本" not in blob
