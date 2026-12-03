"""force 语义披露的一致性护栏（T1-6 / TODO 0-89）。

前科（R139 取证）：force 仅绕过 md5 去重创建独立新 job，旧 job 不取消、
新旧并行各占并发额度 —— 行为是设计如此，但**零文档披露**，用户会以为
「重传 = 替换旧任务」。T1-6 把语义写进三处（端点 docstring / DEPLOYMENT /
README），本文件锁住：
  1. 三处披露必须存在且含关键事实（防披露被静默删掉）；
  2. 文档里的并发默认值必须等于实现真值（防数字漂移）；
  3. 文档引导的「停旧跑新」cancel 端点必须真实存在（防指路失效）。
"""
import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

_DEPLOY = _ROOT / "DEPLOYMENT.md"
_README = _ROOT / "README.md"
_UPLOAD = _ROOT / "api" / "jobs" / "upload.py"
_ACTIONS = _ROOT / "api" / "jobs" / "actions.py"
_JOBS_INIT = _ROOT / "api" / "jobs" / "__init__.py"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_deployment_discloses_parallel_semantics():
    text = _read(_DEPLOY)
    assert "重传（force）的并行语义" in text, "DEPLOYMENT 披露小节丢失"
    section = text.split("重传（force）的并行语义", 1)[1][:1200]
    for fact in ("不会被取消", "并行", "各占一个并发额度", "MAX_CONCURRENT_JOBS",
                 "/cancel"):
        assert fact in section, f"DEPLOYMENT 披露缺关键事实: {fact}"


def test_readme_discloses_parallel_semantics():
    text = _read(_README)
    line = next((l for l in text.splitlines() if "上传内容去重" in l), "")
    assert line, "README 去重条目丢失"
    for fact in ("独立新 job", "并行", "并发额度", "DEPLOYMENT"):
        assert fact in line, f"README 披露缺关键事实: {fact}"


def test_upload_docstring_discloses_no_cascade_cancel():
    text = _read(_UPLOAD)
    doc = text.split('"""Upload a PDF', 1)[1].split('"""', 1)[0]
    for fact in ("独立新 job", "不取消", "各占一个并发额度", "不做级联取消"):
        assert fact in doc, f"端点 docstring 披露缺关键事实: {fact}"


def test_documented_default_quota_matches_implementation():
    """文档写「默认 5」；实现真值在 api/jobs/__init__.py 的 env 兜底。"""
    src = _read(_JOBS_INIT)
    m = re.search(r'os\.getenv\("MAX_CONCURRENT_JOBS",\s*"(\d+)"\)', src)
    assert m, "并发额度 env 解析式漂移 —— 先核实现再更新本护栏"
    default = m.group(1)
    assert f"默认 {default}" in _read(_DEPLOY), "DEPLOYMENT 并发默认值与实现漂移"
    assert f"默认 {default}" in _read(_README), "README 并发默认值与实现漂移"


def test_cancel_endpoint_referenced_by_docs_exists():
    """文档引导用户 POST /api/jobs/{id}/cancel —— 该端点必须真实存在。"""
    assert '@router.post("/{job_id}/cancel")' in _read(_ACTIONS), (
        "cancel 端点消失/改路径 —— DEPLOYMENT 的「停旧跑新」指路失效"
    )