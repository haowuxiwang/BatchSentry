"""覆盖率门槛单一真值机检（P0 文档一致性）。

背景：曾出现四套口径 —— `pytest.ini` 97%、`release_gate.py` / README 95%、
CONTRIBUTING / ARCHITECTURE 90%，而 README 还写着"两者一致"。文字约束不会
自我执行，本测试把"所有可执行副本必须等于 pytest.ini"变成机器门禁。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _pytest_fail_under() -> int:
    """唯一真值：pytest.ini 的 `--cov-fail-under`。"""
    text = (ROOT / "pytest.ini").read_text(encoding="utf-8")
    match = re.search(r"--cov-fail-under=(\d+)", text)
    assert match, "pytest.ini 丢失 --cov-fail-under 门槛"
    return int(match.group(1))


class TestCoverageGateSingleSource:
    def test_gate_defaults_and_ci_match_pytest_ini(self):
        expected = _pytest_fail_under()

        gate = (ROOT / "scripts" / "release_gate.py").read_text(encoding="utf-8")
        defaults = re.findall(r"fail_under: int = (\d+)", gate)
        assert defaults, "release_gate 的 fail_under 默认值锚点丢失"
        assert {int(v) for v in defaults} == {expected}, (
            f"门禁默认值与 pytest.ini 不一致: {defaults}")
        arg_default = re.search(r'"--fail-under", type=int, default=(\d+)', gate)
        assert arg_default, "release_gate CLI 的 --fail-under 默认值锚点丢失"
        assert int(arg_default.group(1)) == expected

        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        ci_values = re.findall(r"--fail-under (\d+)", ci)
        assert ci_values, "CI 未显式传 --fail-under ⇒ 与本地门禁可能漂移"
        assert set(ci_values) == {str(expected)}

    @pytest.mark.parametrize("doc", ["README.md", "CONTRIBUTING.md", "ARCHITECTURE.md"])
    def test_docs_quote_the_same_threshold(self, doc):
        expected = _pytest_fail_under()
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert (f"{expected}%" in text
                or f"--cov-fail-under={expected}" in text), (
            f"{doc} 未声明与 pytest.ini 一致的覆盖率门槛")
