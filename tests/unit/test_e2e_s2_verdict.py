"""S2 复验 internal-only 判据护栏（T1-5 / TODO 0-90 ②）。

前科（R139 取证，devlogs/_verify/e2e_s2_rerun.py 的 v1 判据）：
  * ``provs <= {"internaldead"}`` —— 探针 provider 名**写死**在判据里，
    换内部 provider 名时判据空转/误判；
  * 空集恒真 —— ``set() <= {"internaldead"}`` 为 True，一次 LLM 都没跑到
    的作业也能通过「internal-only」断言（空转通过）。

修法（tests/e2e_coverage.py::s2_internal_only_verdict）：
  判据由应用自报 internal 集合 + 探针身份派生；白名单收窄到「只允许探针
  provider 出现」；判不了 fail-closed。本文件把三道闸逐条锁住，并配
  「v1 写法过、新判据不过」的判别力对照（变异脚本的唯一判别力来源）。
"""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from tests.e2e_coverage import (  # noqa: E402
    parse_internal_providers,
    s2_internal_only_verdict,
)

_PROBE = "internaldead"
_RAW = "internal,internaldead"


# ── parse_internal_providers：归一化 + fail-closed ──────────────────

def test_parse_comma_string_strips_and_lowers():
    assert parse_internal_providers(" Internal , INTERNALDEAD ,") == frozenset(
        {"internal", "internaldead"}
    )


def test_parse_sequence_inputs():
    assert parse_internal_providers(["Internal", " internaldead "]) == frozenset(
        {"internal", "internaldead"}
    )
    assert parse_internal_providers(("a", "b")) == frozenset({"a", "b"})


def test_parse_garbage_is_empty_not_accepted():
    """非字符串/非序列 ⇒ 空集（上游判据据此 fail-closed），不得静默接受。"""
    for raw in (None, 123, {"a": 1}, object()):
        assert parse_internal_providers(raw) == frozenset()
    assert parse_internal_providers("") == frozenset()
    assert parse_internal_providers(" , ,") == frozenset()


def test_parse_normalization_matches_product_router(monkeypatch):
    """漂移护栏：归一化必须与产品侧 llm.router._internal_set 完全一致。"""
    import llm.router as router
    from config import config

    for raw in ("internal", "Internal, INTERNALDEAD ,", " , ,", "",
                "a,b,a", " 硅基流动 , x "):
        monkeypatch.setattr(config["app"], "llm_internal_providers", raw)
        assert parse_internal_providers(raw) == router._internal_set(), (
            f"raw={raw!r} 时验证脚本与产品路由的 internal 集合口径漂移"
        )


# ── s2_internal_only_verdict：三道闸 ────────────────────────────────

def test_verdict_happy_path():
    ok, reason = s2_internal_only_verdict({_PROBE}, _RAW, _PROBE)
    assert ok, reason
    assert reason


def test_verdict_probe_not_registered_is_fail_closed():
    """闸 1：探针未注册进应用自报 internal 集合 ⇒ 判据不可信，必须红。"""
    ok, reason = s2_internal_only_verdict({_PROBE}, "internal", _PROBE)
    assert not ok
    assert "未注册" in reason


def test_verdict_empty_or_garbage_internal_is_fail_closed():
    for raw in ("", None, 123):
        ok, _ = s2_internal_only_verdict({_PROBE}, raw, _PROBE)
        assert not ok


def test_verdict_empty_probe_is_fail_closed():
    ok, _ = s2_internal_only_verdict({_PROBE}, _RAW, "")
    assert not ok


def test_verdict_no_calls_is_fail_closed_not_vacuous_pass():
    """闸 2（判别力对照）：v1 写法对空集恒真；新判据必须红。

    这条是「空转通过」变异（删掉非空闸）的**唯一**判别力来源。
    """
    assert set() <= {_PROBE}, "v1 写法确实对空集恒真（前科成立）"
    ok, reason = s2_internal_only_verdict(set(), _RAW, _PROBE)
    assert not ok
    assert "判不了" in reason


def test_verdict_external_provider_is_caught_and_named():
    ok, reason = s2_internal_only_verdict(
        {_PROBE, "siliconflow"}, _RAW, _PROBE
    )
    assert not ok
    assert "siliconflow" in reason, "失败原因必须点名外溢 provider（可归因）"


def test_verdict_whitelist_is_narrower_than_configured_internal():
    """闸 3（判别力对照）：即便 internal 也是配置内的内部 provider，
    被调用即路由行为与本轮假设不符 ⇒ 必须红。

    这条是「白名单放宽回配置集合」变异的**唯一**判别力来源。
    """
    ok, reason = s2_internal_only_verdict({"internal"}, _RAW, _PROBE)
    assert not ok
    assert "internal" in reason


def test_verdict_normalizes_case_and_whitespace():
    ok, reason = s2_internal_only_verdict(
        {" INTERNALDEAD "}, "Internal, INTERNALDEAD ,", " InternalDead "
    )
    assert ok, reason


def test_verdict_reason_nonempty_on_both_outcomes():
    for provs in ({_PROBE}, set(), {"deepseek"}):
        ok, reason = s2_internal_only_verdict(provs, _RAW, _PROBE)
        assert isinstance(ok, bool)
        assert reason.strip(), "无论红绿都必须给出可归因的理由"