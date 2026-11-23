"""同页佐证（p19 类「单点越界」误报的降噪判据）—— 纯函数，无 IO / 无 DB。

## 要解决的问题

真实 51 页语料 p19「洗脱液★纯度应≥98%」：手写 **99.0%** 被 OCR 读成 **49.0%**，
规则层据此发 `param_out_of_spec` 进主清单 —— 一条纯识别错误被当成质量结论。

「值读错」无法自证（同一 OCR 引擎再读一次仍是 49.0），但**同页证据**可以
证伪这个单点断言。两条判据都只改**结论通道**（主清单 → 核对集），
不改任何读数、不删除任何条目：

1. **同页同名同规格的多数矛盾**：同一参数在本页还有 ≥2 个读数落在规格内，
   唯独这一点越界 ⇒ 单点是少数派，无法据此断言超差。
   实测 p26「温度（0~5°C）」：12:10 读成 45.6，其余 6 个时刻为 3.9~4.8。
2. **单字符形近误读**：手写值里**一个**数字按常见笔迹混淆（4↔9、5↔6、1↔7）
   替换后即落回规格 ⇒ 49.0 → 99.0。只在越界、且原文是单个数值时生效。

两条判据都**只作用于手写来源**：印刷体读数比手写可靠，不能用"少数派"去
推翻它（那会把真实偏差降级）。

## 为什么放在 core 而不是 api

规则层（`rule_spec._judge_value`）与 LLM 复核层（`spec_guard._triple_state`）
必须用**同一份**判据，否则会出现"规则层说不可判、复核层说超差"的漂移
（M8 的成因）。本模块无依赖方向问题，可被两侧共同引用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from core.rules.finding_aggregate import (
    CAUSE_CORROBORATION_CONFLICT,
    CAUSE_OCR_DIGIT_CONFUSION,
)
from core.rules.parsing import _judge, _parse_number, _parse_spec

#: 手写数字的常见形近混淆（只收证据明确的三对）。
#: 刻意**不**收 0/8、3/8 等更宽松的组合：越宽松，"把真超差改判为不可判"
#: 的面越大；本判据的目的是拦 OCR 误读，不是给所有越界找台阶。
DIGIT_CONFUSION: dict[str, str] = {
    "4": "9",
    "9": "4",
    "5": "6",
    "6": "5",
    "1": "7",
    "7": "1",
}

_COMPARATOR_CHARS = "<>≤≥"
_NUM_TOKEN = re.compile(r"-?\d+(?:\.\d+)?")
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class SpecReading:
    """一条**可判定**的读数（同页佐证的输入单元）。

    `finding` 只在越界结论上挂载：判据成立时，调用方用它把那条
    `param_out_of_spec` 原地换成 `spec_unverifiable`。`in_spec=None`
    表示"不可判"（单位不可换算、符号存疑等），不参与多数统计。
    """

    page: int
    name: str
    spec: str
    raw: str
    value_source: str = ""
    in_spec: Optional[bool] = None
    finding: Optional[dict] = field(default=None)


@dataclass(frozen=True)
class Corroboration:
    """判据命中结果：哪条读数、用哪条根因、给文案的补充说明。"""

    reading: SpecReading
    cause: str
    detail: str


def norm_name(name: object) -> str:
    """参数名归一（抹空白 / 全角空格 / 大小写）——只影响分组，不改展示。"""
    return _WS.sub("", str(name or "")).replace("\u3000", "").lower()


def base_name(name: object) -> str:
    """去掉列名里的规格括号：``温度（0~5°C）`` → ``温度``。

    与 `spec_guard._base_name` 同一口径（LLM 文案通常只写基名）。
    """
    s = str(name or "")
    return s.split("(")[0].split("（")[0].strip()


def norm_spec(spec: object) -> str:
    """规格字面量归一（抹空白）：``0~5 °C`` 与 ``0~5°C`` 属同一规格。"""
    return _WS.sub("", str(spec or ""))


def reading_key(name: object, spec: object, raw: object) -> tuple[str, str, str]:
    """用于跨模块查表的稳定键（名称 / 规格 / 原文值）。"""
    return (norm_name(name), norm_spec(spec), str(raw or "").strip())


def _group_keys(r: SpecReading) -> set[tuple[int, str, str]]:
    """同一读数可归属的组键：全名与基名各一份（基名用于匹配 LLM 文案）。"""
    keys = {(r.page, norm_name(r.name), norm_spec(r.spec))}
    b = base_name(r.name)
    if b and norm_name(b) != norm_name(r.name):
        keys.add((r.page, norm_name(b), norm_spec(r.spec)))
    return keys


def _first_number_span(text: str) -> Optional[tuple[int, int]]:
    m = _NUM_TOKEN.search(text)
    return m.span() if m else None


def confusable_in_spec(raw: object, spec: object) -> Optional[str]:
    """单字符形近替换后能否落回规格；能则返回替换后的原文串。

    只替换**第一个数值 token 内**的一位数字（避免误改同一串里的第二个数字），
    且原文不得是 ``<99`` / ``≥98`` 这类限值写法 —— 那是"检测限 vs 限值"的
    语义问题，由 `parsing_spec.bound_plausibility_reason` 负责，不能混在这里。
    """
    text = str(raw or "").strip()
    if not text or any(ch in text for ch in _COMPARATOR_CHARS):
        return None
    bounds = _parse_spec(None if spec is None else str(spec))
    if bounds is None:
        return None
    span = _first_number_span(text)
    if span is None:
        return None
    start, end = span
    for i in range(start, end):
        for rep in DIGIT_CONFUSION.get(text[i], ""):
            cand = text[:i] + rep + text[i + 1:]
            num = _parse_number(cand)
            if num is not None and _judge(bounds, num):
                return cand
    return None


def uncorroborated(readings: list[SpecReading]) -> list[Corroboration]:
    """返回「越界结论缺乏同页佐证」的读数（顺序稳定，每个读数至多一条）。

    判据顺序：多数矛盾优先（证据更强），其次单字符形近误读。
    不满足任何一条的读数**不返回** —— 调用方必须原样保留其越界结论。
    """
    groups: dict[tuple[int, str, str], list[SpecReading]] = {}
    for r in readings:
        if r.in_spec is None or not r.name or not r.spec:
            continue
        for key in _group_keys(r):
            groups.setdefault(key, []).append(r)

    out: list[Corroboration] = []
    for r in readings:
        if r.in_spec is not False or r.value_source != "handwritten":
            continue
        peers: dict[int, SpecReading] = {}
        for key in _group_keys(r):
            for p in groups.get(key, ()):
                peers[id(p)] = p
        in_peers = [p for p in peers.values() if p is not r and p.in_spec is True]
        out_peers = [p for p in peers.values() if p is not r and p.in_spec is False]
        # 多数判据：至少 2 个合规读数，且合规数严格多于**该组全部**越界数
        # （越界数 = 其他越界点 + 本条自身）。
        if len(in_peers) >= 2 and len(in_peers) > len(out_peers) + 1:
            shown = "、".join(dict.fromkeys(str(p.raw) for p in in_peers[:4]))
            out.append(Corroboration(
                reading=r,
                cause=CAUSE_CORROBORATION_CONFLICT,
                detail=f"{len(in_peers)} 个（{shown}{' 等' if len(in_peers) > 4 else ''}）",
            ))
            continue
        cand = confusable_in_spec(r.raw, r.spec)
        if cand is not None:
            out.append(Corroboration(
                reading=r, cause=CAUSE_OCR_DIGIT_CONFUSION, detail=cand,
            ))
    return out


def corroboration_keys(flagged: list[Corroboration]) -> set[tuple[str, str, str]]:
    """把命中结果展开成查表键（全名 + 基名）供 `spec_guard` 匹配 LLM 文案。"""
    keys: set[tuple[str, str, str]] = set()
    for c in flagged:
        r = c.reading
        keys.add(reading_key(r.name, r.spec, r.raw))
        keys.add(reading_key(base_name(r.name), r.spec, r.raw))
    return keys
