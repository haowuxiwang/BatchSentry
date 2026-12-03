"""P1a 视觉互证门禁（core/pipeline/vision_gate）的行为护栏。

锁的是**接线语义**，不是模型读得准不准（那是 vision_crosscheck 层的事）：

1. 未配置 ⇒ 整体 no-op（连 PDF 都不查，零成本零副作用）；
2. 不一致 / 未读出 ⇒ 降 info + guard_reason（待人工核对，不采信任何一方）；
   一致 ⇒ 不改（互证不是加分项）；
3. 聚合摘要（无 _agg_parts）跳过 —— 不从描述文本反推单元格位置；
4. 只送 number 格，姓名永不进视觉 prompt；
5. 页数/格数预算 + critical 页优先；
6. 任何失败（渲染/网络/DB）不上抛、不阻断主流程，页级失败不影响其余页；
7. 临时 provider 键构造后即摘除，不污染 registry。
"""
import json

import pytest

import config as config_mod
from core.pipeline import vision_gate
from core.rules.finding_aggregate import AGG_PARTS
from core.vision_crosscheck import (
    AGREE, DISAGREE, UNREADABLE, CellVerdict, CrossCheckResult,
)


def _vcfg(max_pages=3, max_cells=8):
    return config_mod.VisionConfig(
        provider=config_mod.ProviderConfig(
            name="_vision_gate", api_key="test-key", model="fake-vlm"),
        max_pages=max_pages, max_cells=max_cells,
    )


def _finding(page=1, severity="critical", raw="32", *, parts=True,
             source="rule", rule_id="R3", type_="param_out_of_spec"):
    f = {
        "page": page, "type": type_, "severity": severity,
        "source": source, "rule_id": rule_id,
        "description": f"参数'温度'取值{raw}超出规格",
        "ocr_text": str(raw), "operator": "眭东鹏",
    }
    if parts:
        f[AGG_PARTS] = {
            "page": page, "type": type_, "kind": "param",
            "subject": "温度", "cause": "out_of_spec",
            "desc_value": raw, "raw_value": raw, "unit": "℃",
            "spec": "40±3", "suffix": "", "where": "",
        }
    return f


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    async def fetchone(self):
        return self._row


class _FakeDB:
    def __init__(self, pdf_path):
        self._row = {"pdf_path": pdf_path}
        self.queries: list[str] = []

    async def execute(self, sql, params=()):
        self.queries.append(sql)
        return _FakeCursor(self._row)


class _FakeClient:
    def __init__(self, provider=None):
        assert provider == "_vision_gate"
        assert "_vision_gate" in config_mod.config["providers"], (
            "构造 LLMClient 时临时键必须已注册"
        )
        self.model = config_mod.config["providers"][provider].model


def _setup(monkeypatch, tmp_path, *, vcfg=None, statuses=None,
           fail_pages=(), render_error=False):
    pdf = tmp_path / "job.pdf"
    pdf.write_bytes(b"%PDF-fake")
    db = _FakeDB(str(pdf))
    audits: list[tuple[str, str]] = []
    rendered: list[int] = []
    sent_cells: list[list] = []

    monkeypatch.setattr(config_mod, "load_vision_config", lambda: vcfg)

    def _fake_render(path, page):
        rendered.append(page)
        if render_error:
            raise RuntimeError("render boom")
        return b"\xff\xd8fake"

    monkeypatch.setattr(vision_gate, "_render_page_jpeg", _fake_render)
    monkeypatch.setattr("llm.client.LLMClient", _FakeClient)

    async def _fake_crosscheck(client, image, cells, **kwargs):
        sent_cells.append(list(cells))
        pg = (kwargs.get("audit_ctx") or {}).get("page")
        if pg in fail_pages:
            raise RuntimeError(f"page {pg} boom")
        verdicts = []
        for c in cells:
            st, vis = (statuses or {}).get(c.key, (AGREE, c.ocr_value))
            verdicts.append(CellVerdict(
                key=c.key, kind=c.kind, ocr_value=c.ocr_value,
                visual_value=vis, status=st,
            ))
        return CrossCheckResult(verdicts=verdicts)

    monkeypatch.setattr(
        "core.vision_crosscheck.crosscheck_cells", _fake_crosscheck)

    async def _fake_audit(db_, job_id, action, detail=""):
        audits.append((action, detail))

    monkeypatch.setattr(vision_gate, "_audit_log", _fake_audit)
    return {"db": db, "pdf": pdf, "audits": audits,
            "rendered": rendered, "sent_cells": sent_cells}


# ── 1. no-op 边界 ────────────────────────────────────────────────────


class TestNoOp:
    @pytest.mark.asyncio
    async def test_unconfigured_is_full_noop(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=None)
        f = _finding()
        await vision_gate.run_vision_gate(env["db"], "j1", [f])
        assert env["db"].queries == [], "未配置时连 PDF 路径都不应查"
        assert env["rendered"] == [] and env["audits"] == []
        assert f["severity"] == "critical"

    @pytest.mark.asyncio
    async def test_aggregate_summary_without_parts_is_skipped(
            self, monkeypatch, tmp_path):
        """聚合摘要不携带 _agg_parts ⇒ 跳过（不从文本反推位置）。"""
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg())
        f = _finding(parts=False)
        await vision_gate.run_vision_gate(env["db"], "j1", [f])
        assert env["db"].queries == [] and env["rendered"] == []
        assert f["severity"] == "critical"

    @pytest.mark.asyncio
    async def test_non_rule_or_non_r3_findings_are_skipped(
            self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg())
        fs = [
            _finding(source="llm_cross"),
            _finding(rule_id="R9b"),
            _finding(type_="missing_signature"),
            _finding(severity="info"),
            _finding(raw=""),
        ]
        await vision_gate.run_vision_gate(env["db"], "j1", fs)
        assert env["db"].queries == []
        assert all("guard_reason" not in f for f in fs)

    @pytest.mark.asyncio
    async def test_missing_pdf_is_noop(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg())
        env["db"]._row = {"pdf_path": str(tmp_path / "gone.pdf")}
        f = _finding()
        await vision_gate.run_vision_gate(env["db"], "j1", [f])
        assert env["rendered"] == [] and env["audits"] == []
        assert f["severity"] == "critical"


# ── 2. 判定处置 ──────────────────────────────────────────────────────


class TestVerdictHandling:
    @pytest.mark.asyncio
    async def test_disagree_downgrades_to_info_not_either_side(
            self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg(),
                     statuses={"p1_0": (DISAGREE, "54")})
        f = _finding(raw="32")
        await vision_gate.run_vision_gate(env["db"], "j1", [f])
        assert f["severity"] == "info"
        assert "不采信任何一方" in f["guard_reason"]
        assert "32" in f["guard_reason"] and "54" in f["guard_reason"]
        action, detail = env["audits"][0]
        assert action == "vision_crosscheck"
        assert json.loads(detail)["disagree"] == 1

    @pytest.mark.asyncio
    async def test_unreadable_downgrades_not_confirms(
            self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg(),
                     statuses={"p1_0": (UNREADABLE, "")})
        f = _finding()
        await vision_gate.run_vision_gate(env["db"], "j1", [f])
        assert f["severity"] == "info"
        assert "视觉未读出" in f["guard_reason"]
        assert json.loads(env["audits"][0][1])["unreadable"] == 1

    @pytest.mark.asyncio
    async def test_agree_keeps_severity(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg())
        f = _finding()
        await vision_gate.run_vision_gate(env["db"], "j1", [f])
        assert f["severity"] == "critical"
        assert "guard_reason" not in f
        assert json.loads(env["audits"][0][1])["agree"] == 1


# ── 3. 预算与隐私 ────────────────────────────────────────────────────


class TestBudgetAndPrivacy:
    @pytest.mark.asyncio
    async def test_page_budget_prefers_critical(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg(max_pages=1))
        f_warn = _finding(page=1, severity="warning")
        f_crit = _finding(page=2, severity="critical")
        await vision_gate.run_vision_gate(env["db"], "j1", [f_warn, f_crit])
        assert env["rendered"] == [2], "预算截断时先互证 critical 页"
        assert f_warn["severity"] == "warning"

    @pytest.mark.asyncio
    async def test_cell_budget_per_page(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg(max_cells=2))
        fs = [_finding(raw=str(30 + i)) for i in range(3)]
        await vision_gate.run_vision_gate(env["db"], "j1", fs)
        assert len(env["sent_cells"][0]) == 2
        assert fs[2]["severity"] == "critical", "超预算的格不互证也不改判"

    @pytest.mark.asyncio
    async def test_only_numbers_sent_names_never(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg())
        await vision_gate.run_vision_gate(env["db"], "j1", [_finding()])
        cells = env["sent_cells"][0]
        assert all(c.kind == "number" for c in cells)
        assert all("眭东鹏" not in c.context for c in cells), (
            "姓名永不进视觉 prompt（Round 35 硬约束）"
        )

    @pytest.mark.asyncio
    async def test_temp_provider_key_removed(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg())
        await vision_gate.run_vision_gate(env["db"], "j1", [_finding()])
        assert "_vision_gate" not in config_mod.config["providers"]


# ── 4. 失败兜底 ──────────────────────────────────────────────────────


class TestFailureContainment:
    @pytest.mark.asyncio
    async def test_page_failure_does_not_block_other_pages(
            self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg(), fail_pages={1},
                     statuses={"p2_0": (DISAGREE, "99")})
        f1, f2 = _finding(page=1), _finding(page=2)
        await vision_gate.run_vision_gate(env["db"], "j1", [f1, f2])
        assert env["rendered"] == [1, 2]
        assert f1["severity"] == "critical", "失败页的结论不得被改判"
        assert f2["severity"] == "info"
        assert json.loads(env["audits"][0][1])["pages"] == [2]

    @pytest.mark.asyncio
    async def test_all_pages_failed_audits_skipped(
            self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg(), fail_pages={1})
        await vision_gate.run_vision_gate(env["db"], "j1", [_finding()])
        assert env["audits"][0][0] == "vision_crosscheck_skipped"

    @pytest.mark.asyncio
    async def test_render_error_swallowed(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg(), render_error=True)
        f = _finding()
        await vision_gate.run_vision_gate(env["db"], "j1", [f])
        assert f["severity"] == "critical"
        assert env["audits"][0][0] == "vision_crosscheck_skipped"

    @pytest.mark.asyncio
    async def test_db_error_swallowed_and_audited(self, monkeypatch, tmp_path):
        env = _setup(monkeypatch, tmp_path, vcfg=_vcfg())

        async def _boom(sql, params=()):
            raise RuntimeError("db boom")

        env["db"].execute = _boom
        f = _finding()
        await vision_gate.run_vision_gate(env["db"], "j1", [f])  # 不上抛
        assert f["severity"] == "critical"
        assert env["audits"][0][0] == "vision_crosscheck_skipped"


# ── 5. 配置载入 ──────────────────────────────────────────────────────


class TestLoadVisionConfig:
    def test_disabled_without_env(self, monkeypatch):
        monkeypatch.delenv("VISION_PROVIDER", raising=False)
        monkeypatch.delenv("VISION_MODEL", raising=False)
        assert config_mod.load_vision_config() is None

    def test_requires_model(self, monkeypatch):
        monkeypatch.setenv("VISION_PROVIDER", "siliconflow")
        monkeypatch.delenv("VISION_MODEL", raising=False)
        assert config_mod.load_vision_config() is None

    def test_unknown_provider_disabled(self, monkeypatch):
        monkeypatch.setenv("VISION_PROVIDER", "no_such_provider")
        monkeypatch.setenv("VISION_MODEL", "fake-vlm")
        assert config_mod.load_vision_config() is None

    def test_provider_without_key_disabled(self, monkeypatch):
        monkeypatch.setenv("VISION_PROVIDER", "internal")
        monkeypatch.setenv("INTERNAL_API_KEY", "")
        monkeypatch.setenv("VISION_MODEL", "fake-vlm")
        assert config_mod.load_vision_config() is None

    def test_enabled_reuses_endpoint_with_own_model(self, monkeypatch):
        monkeypatch.setenv("VISION_PROVIDER", "siliconflow")
        monkeypatch.setenv("VISION_MODEL", "fake-vlm")
        monkeypatch.setenv("SILICONFLOW_API_KEY", "test-key")
        monkeypatch.delenv("VISION_MAX_PAGES", raising=False)
        monkeypatch.delenv("VISION_MAX_CELLS", raising=False)
        v = config_mod.load_vision_config()
        assert v is not None
        assert v.provider.model == "fake-vlm"
        assert v.provider.api_key == "test-key"
        assert v.provider.name == "_vision_gate"
        assert (v.max_pages, v.max_cells) == (3, 8)

    def test_budget_floor_is_one(self, monkeypatch):
        monkeypatch.setenv("VISION_PROVIDER", "siliconflow")
        monkeypatch.setenv("VISION_MODEL", "fake-vlm")
        monkeypatch.setenv("SILICONFLOW_API_KEY", "test-key")
        monkeypatch.setenv("VISION_MAX_PAGES", "0")
        monkeypatch.setenv("VISION_MAX_CELLS", "-2")
        v = config_mod.load_vision_config()
        assert (v.max_pages, v.max_cells) == (1, 1)