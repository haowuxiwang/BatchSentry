"""LLM 数值幻觉防护（grounding 判据，纯字符串，零 LLM 调用）。

从 `core.page_analyzer` 拆出（TODO 0-86）：`core.rules.llm_finding_guard`
也复用同一份判据（历史原因经 page_analyzer 转发），单一来源在此。
"""
from __future__ import annotations

import re

# 幻觉防护：最多报告的可疑数值数（横幅长度控制，防刷屏）
_GROUNDING_MAX_ITEMS = 8
# 数值子串检查的最小长度 — 短数字（如 "25"、"6"）在文本中极易命中
# （页码/年份/其他表格的巧合），长度 ≥4 的数值（0.974、12.50、250.0）
# 具有区分度，误报率低；不足者跳过检查以保住低误报优先原则。
_GROUNDING_MIN_DIGITS = 4


def _grounding_check(html: str, data: dict) -> list:
    """LLM 数值幻觉防护：measurements[].values[*].actual 与
    steps[].parameters[].value 中的数字应能在 OCR 原文找到。

    纯文本子串匹配（零 LLM 调用成本）。OCR 与 LLM 输出的格式差异容忍：
    - 去标签、去空白、转小写后匹配
    - 值可能带单位/比较符/范围（如 "25.5℃"、"<0.3"、"1.5-2.5"）—
      拆分出每个数字分量逐个匹配，任一命中即认为 grounded
    - 截断只影响发给 LLM 的文本，grounding 用完整原始 html 核对

    返回可疑描述列表（最多 _GROUNDING_MAX_ITEMS 条），为空表示全部通过。
    """
    plain = re.sub(r"<[^>]+>", " ", html)
    text = _normalize_grounding_text(plain)
    if len(text) < _GROUNDING_MIN_DIGITS:
        return []  # 原文太短（空页/纯空白）不做核对
    tokens = _normalize_preserving_tokens(plain)

    suspects = []
    stepped = data.get("steps") or []
    if not isinstance(stepped, list):
        return []
    for step in stepped:
        if not isinstance(step, dict):
            continue
        for m in step.get("measurements") or []:
            if not isinstance(m, dict):
                continue
            cells = m.get("values")
            if not isinstance(cells, dict):
                continue
            for col, cell in cells.items():
                if not isinstance(cell, dict):
                    continue
                v = cell.get("actual")
                if v is None or str(v) == "":
                    continue
                if not _value_grounded(text, str(v), tokens):
                    suspects.append(f"{m.get('time') or ''} {col}: {v}")
        for p in step.get("parameters") or []:
            if not isinstance(p, dict):
                continue
            v = p.get("value")
            if v is None or str(v) == "":
                continue
            if not _value_grounded(text, str(v), tokens):
                suspects.append(f"{p.get('name') or '参数'}={v}")
    return suspects[:_GROUNDING_MAX_ITEMS]


# 全角数字 → 半角映射（OCR 原文/LLM 输出均可能出现全角形态）
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９．，", "0123456789.,")


def _normalize_grounding_text(s: str) -> str:
    """grounding 归一化：全角→半角、去千分位逗号、去空白、转小写。

    千分位剥离仅针对数字间的逗号（"1,250" → "1250"），避免影响
    正常文本。尾零等价（"25.0" vs "25"）由分量匹配 + 边界规则处理。
    """
    s = (s or "").translate(_FULLWIDTH_DIGITS)
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    return re.sub(r"\s+", "", s).lower()


def _normalize_preserving_tokens(s: str) -> list[str]:
    """token 保留版归一化：同样变换但不跨空白合并 —— 相邻 OCR 单元格
    （"12"+"50"）不得拼出幻觉数字 "1250"（对抗审查 P2 通道一）。"""
    s = (s or "").translate(_FULLWIDTH_DIGITS)
    s = re.sub(r"(?<=\d),(?=\d)", "", s).lower()
    return [t for t in re.split(r"\s+", s) if t]


def _value_grounded(text: str, value: str,
                    tokens: list[str] | None = None) -> bool:
    """value 的数字分量是否能在 text 中找到（任一分量命中即通过）。

    双方都经 _normalize_grounding_text 归一化：全角数字、千分位逗号
    不再造成假阴性；尾部归一化（0.974 命中 "0.9740"）靠子串包含；
    短数字要求边界防误命中。

    tokens（可选）：token 保留版归一化的词元列表 —— 不论数字长短都优先
    走 token 精确/尾零匹配。这既根除"相邻单元格拼接幻观数字"与"前向嵌入
    量级错误"两条假阴性通道，也是短数字（"0.15"）唯一可用的判据：去空白
    的 text 把相邻单元格粘成 "0.150.15"，边界判据必然失效。未提供时保持
    旧子串语义。
    """
    v = _normalize_grounding_text(value)
    if not v or not re.search(r"\d", v):
        return True  # 无数字的值不核对
    parts = re.findall(r"\d+\.?\d*", v)
    if not parts:
        return True
    for part in parts:
        digits = re.sub(r"[^0-9]", "", part)
        # token 保留版命中（长度分支之前统一判定）。与 `text` 不同，token 按
        # 单元格切分，保住了边界 —— 这是短数字唯一可用的判据（`text` 去空白
        # 后把相邻单元格粘成 "0.150.15"，边界判据必然失效；实证：真实第 9 页
        # 21 处 "0.15" 全被误判，31/51 页挂"疑似幻觉"横幅，被标记的清一色是
        # 3 位数字，4 位数字因走 token 分支从不被标记 —— 症状与根因一致）。
        #
        # 比对 token 内的**数字核心**而非原始 token：OCR 常把符号/单位/前后缀
        # 粘进同一单元格（"-0.094 MPa"、"100.4%"、"见附表14"），原始 token 与
        # 分量不同形 → 真实存在的值被判幻觉。取数字核心消除这层不对称。
        #
        # 两条不变式（防"修过头"把幻觉放过）：
        # ① 匹配只在**单个 token 内部**发生 —— "12"+"50" 不得合成 "1250"；
        # ② 只允许**相等**或**小数尾零延展** —— "0.974" ↔ "0.9740" 是格式差异，
        #    而整数补零（"125" ↔ "1250"）是 10× 量级错误，必须拒绝。
        tok_ok = False
        if tokens is not None:
            decimal = "." in part
            for t in tokens:
                for cand in re.findall(r"\d+\.?\d*", t):
                    if cand == part or (
                        decimal
                        and len(cand) > len(part)
                        and cand.startswith(part)
                        and set(cand[len(part):]) <= {"0"}
                    ):
                        tok_ok = True
                        break
                if tok_ok:
                    break
        if tok_ok:
            return True
        if len(digits) >= _GROUNDING_MIN_DIGITS:
            if tokens is not None:
                continue  # token 语义下未命中 → 本分量不通过
            # 旧语义（tokens 未提供）：纯子串包含，保持既有调用方行为
            if part in text:
                return True
        else:
            # 短数字兜底：要求以句点/比较符/范围符为边界，避免误命中
            # 长数字的头部（如 "25" 命中 "250" 的部分）。此支仅在 token
            # 未命中时走到，处理 "25℃"、"25," 这类 token 与值不同形的值。
            for m in re.finditer(re.escape(part), text):
                start, end = m.start(), m.end()
                prev_ok = start == 0 or text[start - 1] not in "0123456789."
                next_ok = end >= len(text) or text[end] not in "0123456789."
                if prev_ok and next_ok:
                    return True
    return False
