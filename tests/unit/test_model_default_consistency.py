"""OCR 模型默认值四处一致性机检（R141）。

背景：PaddleOCR-VL 底座迁移必须同时改四个落点 —— config.py 的 getenv
默认值、e2e_run.py 的 settings 注入、tests/e2e_frozen.py 的 E2E 默认参、
.env.example 的示例行。漏改任何一处，就会出现「服务用新模型、E2E/文档
仍指旧模型」的静默漂移，而四处分散在代码/脚本/示例里，没有任何既有护栏
把它们连起来。

锁住的不变式（fail-closed，风格参照 test_todo_freshness 的跨文件机检）：
A. 四处**都必须能提取到**且各恰一处 —— 任一模式失配/多命中 ⇒ 红
   （解析形态漂移 = 机检失效，不得静默跳过）；
B. 四值相等、非空、以 "PaddleOCR-VL-" 开头且带版本后缀。

**刻意不钉具体版本号** —— 本文件钉的是「一致性」，将来升版只改四处
落点，这里一行不用动。
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

_PREFIX = "PaddleOCR-VL-"

# (标签, 相对路径, 提取正则) —— 捕获组 1 即模型串。
# \s* 兼容跨行实参（e2e_frozen 的 os.environ.get 换行写法）。
_SOURCES = [
    (
        "config.py getenv 默认",
        "config.py",
        re.compile(r'os\.getenv\(\s*"PADDLE_OCR_MODEL"\s*,\s*"([^"]+)"\s*\)'),
    ),
    (
        "e2e_run.py settings 注入",
        "e2e_run.py",
        re.compile(r'"paddle_ocr_model"\s*:\s*"([^"]+)"'),
    ),
    (
        "tests/e2e_frozen.py E2E 默认参",
        "tests/e2e_frozen.py",
        re.compile(r'"PBC_E2E_PADDLE_MODEL"\s*,\s*"([^"]+)"'),
    ),
    (
        ".env.example 示例行",
        ".env.example",
        re.compile(r"^PADDLE_OCR_MODEL=(\S+)\s*$", re.MULTILINE),
    ),
]


def _extract() -> dict[str, str]:
    """四处各提取恰一个模型串；任何一处失配/多命中立刻红（不变式 A）。"""
    out: dict[str, str] = {}
    for label, rel, pat in _SOURCES:
        path = REPO / rel
        assert path.is_file(), f"找不到 {rel} —— 落点被挪走，机检 fail-closed 判红"
        hits = pat.findall(path.read_text(encoding="utf-8"))
        assert len(hits) == 1, (
            f"{rel} 里提取到 {len(hits)} 处 OCR 模型默认值（须恰 1）—— "
            "锚点形态漂移或出现第二落点。机检 fail-closed：宁可红，不静默跳过"
        )
        out[label] = hits[0]
    return out


class TestExtraction:
    def test_all_four_sources_extract(self):
        values = _extract()
        assert len(values) == 4, f"只提取到 {len(values)} 处 —— 落点缺失"

    def test_detectors_are_not_vacuous(self):
        """防空转/防过宽：标准形态必须命中，坏形态必须失配（失配 ⇒ 红）。"""
        cfg_pat = _SOURCES[0][2]
        assert cfg_pat.search('model=os.getenv("PADDLE_OCR_MODEL", "PaddleOCR-VL-9.9"),')
        # 空默认值不得被当成有效落点（[^"]+ 拒绝空串 ⇒ 提取失败 ⇒ 红）
        assert not cfg_pat.search('model=os.getenv("PADDLE_OCR_MODEL", ""),')
        frozen_pat = _SOURCES[2][2]
        assert frozen_pat.search(
            'os.environ.get(\n                "PBC_E2E_PADDLE_MODEL", "PaddleOCR-VL-9.9")'
        ), "跨行实参形态必须能提取"
        env_pat = _SOURCES[3][2]
        assert env_pat.search("PADDLE_OCR_MODEL=PaddleOCR-VL-9.9\n")
        # 注释掉的示例行不算落点
        assert not env_pat.search("# PADDLE_OCR_MODEL=PaddleOCR-VL-9.9\n")


class TestConsistency:
    def test_four_values_are_identical(self):
        values = _extract()
        uniq = set(values.values())
        assert len(uniq) == 1, (
            f"OCR 模型默认值四处不一致：{values}\n"
            "  → 底座升版必须同时改 config.py / e2e_run.py / "
            "tests/e2e_frozen.py / .env.example 四个落点"
        )

    def test_value_is_nonempty_prefixed_and_versioned(self):
        for label, v in _extract().items():
            assert v and v.startswith(_PREFIX), (
                f"{label} 的值 {v!r} 不以 {_PREFIX} 开头 —— 换底座须显式决策，不得静默漂移"
            )
            assert len(v) > len(_PREFIX), f"{label} 的值 {v!r} 缺版本后缀"