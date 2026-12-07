"""数值 / 规格 / 单位解析与形态合理性（TODO 0-86 从 ``parsing.py`` 拆出）。

行为与拆分前**逐字一致**；调用方仍从稳定门面 ``core.rules.parsing`` 导入。
⚠️ logger 名刻意沿用 ``core.rules.parsing``：拆分不改变日志通道（否则按 logger
名配置的过滤/落盘会静默失效）。
"""
from __future__ import annotations

import html
import logging
import math
import re
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("core.rules.parsing")

@dataclass
class SpecBounds:
    op: str  # between | lt | le | gt | ge
    low: Optional[float] = None
    high: Optional[float] = None

def _parse_number(s: Optional[str]) -> Optional[float]:
    """Extract the first number from a string, handle percentages and units.

    Examples: "0.974" -> 0.974 ; "53.6%" -> 53.6 ; "<0.3" -> 0.3 ; "17次" -> 17
    Supports power notation: "10^3" -> 1000, "10⁵" -> 100000
    """
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return float(s)
    text = str(s).strip()
    # Strip $ and {{ }} delimiters but keep content (e.g. "$0.974$" -> "0.974")
    text = re.sub(r"\$+", "", text)
    text = text.replace("{{", "").replace("}}", "")
    text = html.unescape(text)
    # Power notation: "10^3" / "10³" / "10⁵" (unicode super) -> 10**exp
    text = _expand_power_notation(text)
    m = re.search(r"-?\d+\.?\d*", text)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


# Unicode superscript digits -> normal digits (for 10⁵ etc.)
_SUPERSCRIPT_MAP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")


def _expand_power_notation(text: str) -> str:
    """Expand scientific notation to literal numeric values.

    Supports:
    - "10^3" / "10³" → "1000"
    - "1.5×10^3" / "1.5*10^3" → "1500"
    - "1.5e3" / "1.5E3" → "1500"
    - "10**3" → "1000"

    Only expands when the base is 10 (common in pharma specs like ≤10^3 cfu/g).
    Other bases (e.g. 2^5) are left untouched to avoid surprising semantics.
    """
    # Step 1: Expand "10**3" / "10^3" / "10³" to literal (base must be 10)
    def repl_caret(m):
        base = float(m.group(1))
        exp = int(m.group(2))
        if base == 10:
            return str(int(base ** exp))
        return m.group(0)
    text = re.sub(r"\b(10)\s*(?:\*\*|\^)+\s*(\d+)", repl_caret, text)
    # 10⁵ (unicode superscript, no caret) — must run before generic digit
    # translate to avoid "10³" collapsing to "103" instead of "1000".
    text = re.sub(r"\b(10)([⁰¹²³⁴⁵⁶⁷⁸⁹]+)",
                  lambda m: str(10 ** int(m.group(2).translate(_SUPERSCRIPT_MAP))), text)

    # Step 2: Expand "系数×10^指数" or "系数*10^指数" patterns.
    # Matches "1.5×1000" or "1.5*1000" (after step 1 expanded 10^3 to 1000).
    def repl_sci(m):
        coeff = float(m.group(1))
        base = float(m.group(2))
        # Only handle if base is a power of 10 (10, 100, 1000, 10000, ...)
        if base != int(base) or base <= 0:
            return m.group(0)
        exp = math.log10(base)
        if exp != int(exp):
            return m.group(0)
        result = coeff * base
        # Return as int if whole number, else float
        return str(int(result)) if result == int(result) else str(result)
    text = re.sub(r"(\d+\.?\d*)\s*[×*]\s*(\d+\.?\d*)", repl_sci, text)

    # Step 3: Expand "1.5e3" / "1.5E3" notation
    def repl_e(m):
        mantissa = float(m.group(1))
        exp = int(m.group(2))
        result = mantissa * (10 ** exp)
        return str(int(result)) if result == int(result) else str(result)
    text = re.sub(r"(\d+\.?\d*)[eE]([-+]?\d+)", repl_e, text)

    return text


# ---------------------------------------------------------------------------
# spec_range 书写变体归一化（M8-spike：真实落库 spec_range 实测定位）
#
# 三类写法与既有语义完全等价，只是"同一规格的不同书写"，此前无法解析 →
# 整条规格被降级为 spec_unverifiable（送人工复核 = 噪音）。归一化只改形状、
# 不改判定语义，因此不会软化真实的超差判定。
#
#   1. LaTeX ± 变体：PaddleOCR-VL 把印版「±」读成 `\pm`（51 页真实输出出现
#      16 次 / 分布 12 页），外层还可能裹 `$`：`温度(15 \pm 5°C)`。
#      LLM 目前多数会归一成 ±，但规则层是判定权威，必须自己读得懂 ——
#      否则一旦 LLM 原样回填 `15 \pm 5` 就静默丢判定能力。
#   2. 全角 / Unicode 变体：`～`(U+FF5E 全角波浪)、`－`(全角连字符)、
#      `−`(U+2212 数学减号)、`—`(em dash)。真实库有 `99%～101%`（1 处）
#      因全角波浪线解析失败，而同语义的 `99%~101%` 有 15 处成功。
#   3. 单位夹在数字与分隔符之间：`972 μg/mg ~1020 μg/mg`（含量/效价规格，
#      真实库 20 处，全部解析失败）。两侧单位一致时折叠掉中间那个单位，
#      **串尾单位必须保留** —— `_try_unit_normalize` 依赖 spec 串里的单位
#      做实测值单位换算，丢了单位会让比较本身出错。
# ---------------------------------------------------------------------------
# 外层包裹括号："(1300~3200)" -> "1300~3200"（真实库 1 处）
_PAREN_WRAP_RE = re.compile(r"^[（(\[【]\s*(.+?)\s*[）)\]】]$")
# `\pm` / `\mp` / `+/-` / `+-` / `+−` -> ±
_PM_RE = re.compile(r"\\pm|\\mp|\+/-|\+-|\+\s*−")
_FULLWIDTH_SPEC_TRANS = str.maketrans({
    "～": "~", "％": "%", "－": "-", "−": "-", "—": "-", "﹣": "-", "＋": "+",
})
# 两侧同单位夹分隔符：组1=左数，组2=单位，组3=右数（组2 须与串尾单位逐字一致）
_UNIT_BETWEEN_RE = re.compile(
    r"^(-?\d+\.?\d*)\s*([^\d\s\-~–—−～]+)\s*[-~–—−～]\s*(-?\d+\.?\d*)\s*\2\s*$"
)


def _normalize_spec_notation(s: str) -> str:
    """归一化 spec_range 的书写变体（见上方说明；不改变判定语义）。"""
    m = _PAREN_WRAP_RE.match(s.strip())
    if m:
        s = m.group(1).strip()
    s = s.translate(_FULLWIDTH_SPEC_TRANS)
    s = _PM_RE.sub("±", s)
    m = _UNIT_BETWEEN_RE.match(s)
    if m:
        s = f"{m.group(1)}~{m.group(3)}{m.group(2)}"
    return s


def _parse_spec(spec: Optional[str]) -> Optional[SpecBounds]:
    """Parse a spec_range string into SpecBounds.

    Returns None when the spec is non-numeric / free-text (e.g. "应澄清",
    "符合要求"), which means the rule layer cannot judge and the param goes
    to LLM fallback.

    Preprocessing:
      - html.unescape: &lt; -> <, &le; -> ≤, &gt; -> >, &ge; -> ≥
      - strip $...$ LaTeX残片
      - strip {{...}} template residue
      - 药典简写 NMT/NLT -> </>=
      - _normalize_spec_notation: LaTeX ± / 全角符号 / 单位夹分隔符（见上）
    """
    if not spec or not isinstance(spec, str):
        return None
    s = spec.strip()
    if not s:
        return None
    s = html.unescape(s)
    # Strip $...$ LaTeX delimiters but keep content (e.g. "$0.5-1.0$" -> "0.5-1.0")
    s = re.sub(r"\$+", "", s)
    # Strip {{...}} markers but keep content (e.g. "{{0.5-1.0}}" -> "0.5-1.0")
    s = s.replace("{{", "").replace("}}", "")
    # 书写变体归一化（LaTeX ± / 全角符号 / 单位夹分隔符）——须在 ≤/≥ 归一
    # 之前执行：± 分支依赖字符串里保留的「±」字形来区分「±」与「≤」。
    s = _normalize_spec_notation(s)
    s = s.replace("NMT", "<=").replace("NLT", ">=")
    s = s.replace("≤", "<=").replace("≥", ">=")
    # Expand power notation BEFORE numeric matching: "≤10^3cfu/g" -> "<=1000cfu/g"
    s = _expand_power_notation(s)
    s = s.strip(" .,;")

    # Numeric patterns are matched at start of string; trailing unit suffix
    # (e.g. " m^{3}/h", "MPa", "%") is allowed and ignored. Without this,
    # "0.5-1.0 $m^{3}/h$" would fail to match the between pattern.

    # between: "0.5-1.0" / "1300~3200" / "0.5–1.0" (en-dash)
    # 也支持带单位/百分号的写法："99%~101%"（首个界限后可选 %/％）——
    # 真实批记录中物料平衡率/收率常写成 "99%~101%"，此前因 "%" 夹在 99 与 ~
    # 之间而解析失败，整条规格被降级为 LLM 兜底（M4 实测发现）。
    m = re.match(r"^(-?\d+\.?\d*)\s*[%％]?\s*[-~–]\s*(-?\d+\.?\d*)", s)
    if m:
        low, high = float(m.group(1)), float(m.group(2))
        # OCR 常把「±」认成「-」：印版 "15±5℃" 被读成 "15-5"。左界大于右界的
        # 区间在数学上无意义，唯一合理解释是 A±B 形式，按 [A-B, A+B] 重建
        # （否则 between(15,5) 恒为假 → 该列每个值都被误报超差；M8 真实 51 页
        # 实测 p08 因此产生约 30 条误报）。公差取绝对值，避免 OCR 连负号一起读错。
        if low > high:
            tol = abs(high)
            low, high = low - tol, low + tol
        return SpecBounds(op="between", low=low, high=high)

    # ± 形式（印刷体）："40±3" / "15±5℃" / "7.5±0.2" -> [center-tol, center+tol]
    # 真实批记录大量使用「标称值±公差」写法，此前完全不支持，整条规格被降级
    # 为 LLM 兜底（而 LLM 不做可判性校验，见 M8 审计）。
    m = re.match(r"^(-?\d+\.?\d*)\s*[%％]?\s*±\s*(-?\d+\.?\d*)", s)
    if m:
        c, t = float(m.group(1)), abs(float(m.group(2)))
        return SpecBounds(op="between", low=c - t, high=c + t)

    # 空格分隔的 A B 形式：OCR/版式把「±」整体丢成空格（M8 真实 p14 原文
    # "浓缩液在 40 3°C 保温"、"用盐酸调缓冲液 pH 至 7.5 0.2"，印版应为 40±3 /
    # 7.5±0.2）。仅当第二数明显小于第一数（公差 < 中心值）才按 A±B 解释，
    # 避免把真正的 "10 20" 区间误读为 10±20；不满足则返回 None → 交人工复核。
    m = re.match(r"^(-?\d+\.?\d*)\s+(-?\d+\.?\d*)", s)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        if abs(b) < abs(a):
            return SpecBounds(op="between", low=a - abs(b), high=a + abs(b))

    # <0.3 / <=0.3 / < 0.3 / <=0.3MPa / <=1000cfu/g (after power expand)
    m = re.match(r"^<(=)?\s*(-?\d+\.?\d*)", s)
    if m:
        high = float(m.group(2))
        op = "le" if m.group(1) == "=" else "lt"
        return SpecBounds(op=op, low=None, high=high)

    # >5 / >=30 / ≥30% / >=30%
    m = re.match(r"^>(=)?\s*(-?\d+\.?\d*)", s)
    if m:
        low = float(m.group(2))
        op = "ge" if m.group(1) == "=" else "gt"
        return SpecBounds(op=op, low=low, high=None)

    # Chinese: 不超过100 / 不少于30 / 不超过10^3 (already expanded)
    m = re.match(r"^不超过\s*(-?\d+\.?\d*)", s)
    if m:
        return SpecBounds(op="le", low=None, high=float(m.group(1)))
    m = re.match(r"^不少于\s*(-?\d+\.?\d*)", s)
    if m:
        return SpecBounds(op="ge", low=float(m.group(1)), high=None)

    # 中文比较词（Round 144 模板 KB 实证：「蒸汽总压应大于0.2Mpa」）。
    # 只在本会返回 None 的位置新增能力，既有可解析写法行为逐字不变。
    # 「约/左右」类近似值**刻意不解析**：无明确界限，硬判会误报。
    m = re.match(r"^大于等于\s*(-?\d+\.?\d*)", s)
    if m:
        return SpecBounds(op="ge", low=float(m.group(1)), high=None)
    m = re.match(r"^大于\s*(-?\d+\.?\d*)", s)
    if m:
        return SpecBounds(op="gt", low=float(m.group(1)), high=None)
    m = re.match(r"^小于等于\s*(-?\d+\.?\d*)", s)
    if m:
        return SpecBounds(op="le", low=None, high=float(m.group(1)))
    m = re.match(r"^小于\s*(-?\d+\.?\d*)", s)
    if m:
        return SpecBounds(op="lt", low=None, high=float(m.group(1)))

    # ── CR-35（R100）：括号写法（真实 10 页语料 8 处）────────────────────
    # 两种形态此前**整条解析失败** ⇒ 这些监控值从未被判过（不是误报，是
    # 静默不判）：
    #   ① "(18-26)°C"        —— 括号只包住区间本体，单位在括号外；
    #   ② "(洁净走廊→过筛室) ≥5Pa" —— 括号内是方位说明（无数值），规格在后。
    # 只在本函数**本会返回 None** 的位置尝试，因此任何原本可解析的写法行为
    # 逐字不变（新增能力，不改既有语义）。
    m = re.match(r"^[（(\[【]\s*(-?\d+\.?\d*(?:\s*[-~–—−]\s*-?\d+\.?\d*)?)\s*[）)\]】]", s)
    if m:
        inner = _parse_spec(m.group(1))
        if inner is not None:
            return inner
    m = re.match(r"^[（(\[【][^）)\]】]*[）)\]】]\s*(\S.*)$", s)
    if m:
        rest = _parse_spec(m.group(1).strip())
        if rest is not None:
            return rest

    return None


#: 多区间规格的分段符（F-10，job 3a1b6095-b4c 的 9930 实证）。
_MULTI_RANGE_SPLIT_RE = re.compile(r"[,，、;；]")


def is_multi_range_spec(spec: Optional[str]) -> bool:
    """规格是否含**多个各自独立可解析**的数值区间。

    实证形态：``0.1~0.2 m^3/h (收集前), 1.0~1.5 m^3/h (收集后)``。
    `_parse_spec` 只取行首第一个匹配，其余区间被静默丢弃 ⇒ 落在第二区间
    的值会被误判超差（9930：1.401 ∈ 1.0~1.5 仍被报 OOS）。本函数把这种
    结构识别出来，调用方据此 fail-closed 降级人工核对，而不是硬判。

    判据刻意保守：**每一段都要能独立解析成数值限值**才算数 ——
    ``10,000``（千分位）、``40±3℃, 保温2h``（后半非限值）都不触发，
    避免把单区间规格误降级、丢掉真偏差检出力。
    """
    if not spec or not isinstance(spec, str):
        return False
    segments = [s.strip() for s in _MULTI_RANGE_SPLIT_RE.split(spec) if s.strip()]
    if len(segments) < 2:
        return False
    return sum(1 for s in segments if _parse_spec(s) is not None) >= 2


def _judge(bounds: SpecBounds, actual: float) -> bool:
    if bounds.op == "between":
        # 解析层只在 low/high 都取到值时才构造 between（见 _parse_spec）；
        # 显式断言阻止 Optional 漏进比较运算 —— 否则会变成运行期 TypeError。
        # fail-closed：宁可显式失败，也不静默放过一条判不了合的规格。
        assert bounds.low is not None and bounds.high is not None
        return bounds.low <= actual <= bounds.high
    if bounds.op == "lt":
        assert bounds.high is not None
        return actual < bounds.high
    if bounds.op == "le":
        assert bounds.high is not None
        return actual <= bounds.high
    if bounds.op == "gt":
        assert bounds.low is not None
        return actual > bounds.low
    if bounds.op == "ge":
        assert bounds.low is not None
        return actual >= bounds.low
    # Fail-closed: unknown ops are treated as non-compliant to trigger
    # human review (GMP safety principle — never silently pass unknown rules).
    return False


def _sign_convention_uncertain(bounds: SpecBounds, actual: float) -> bool:
    """单侧规格 + 实测为负、限值为正 → 符号约定存疑（真空度/负压）。

    真实批记录中真空度/负压常以**负表压**记录（如 ``-0.090 MPa``），而印版规格
    写成 ``≤0.08MPa``——按绝对值理解才是"工作真空度 ≤0.08"。此时数值比较
    （``-0.09 ≤ 0.08``）恒真，会把真实偏差**静默放过**（``≥`` 方向则相反，会把
    合规值判成超差）。工具无法确知印版意图，故 fail-closed 降级为
    ``spec_unverifiable`` 交人工，不静默下结论。

    M8 真实 51 页实测：``≤0.08MPa`` × 负实测值共 6 处（p14/p24，-0.068~-0.096），
    两层此前一致静默放过。仅覆盖"负实测值 + 正限值"这一实际歧义形态；反向
    （负限值 + 正实测值）在制药场景罕见且通常无歧义，不参与判定，避免噪声。
    """
    if actual is None or actual >= 0:
        return False
    if bounds.low is None and bounds.high is not None and bounds.high > 0:
        return True
    if bounds.high is None and bounds.low is not None and bounds.low > 0:
        return True
    return False


# OCR 丢小数点会使数值整体放大 10/100 倍（4.6 -> 46 / 0.46 -> 46）。
_DECIMAL_LOSS_FACTORS = (0.1, 0.01)
# 超差倍数须与"单次/双次小数点位移"一致（比值 ≈ 10 或 100），容差 ±60%。
_DECIMAL_LOSS_RATIO_LOW = 0.6
_DECIMAL_LOSS_RATIO_HIGH = 1.7


def _violated_bound(bounds: SpecBounds, actual: float) -> Optional[float]:
    """返回被越过的那个界（用于评估超差倍数）；无法判断返回 None。"""
    if bounds.op == "between":
        if bounds.low is not None and actual < bounds.low:
            return bounds.low
        if bounds.high is not None and actual > bounds.high:
            return bounds.high
        return None
    if bounds.op in ("le", "lt"):
        return bounds.high
    if bounds.op in ("ge", "gt"):
        return bounds.low
    return None


def _decimal_loss_factor(bounds: SpecBounds, actual: float, raw: str = ""):
    """若实测值疑似 OCR 丢失小数点、缩放后能落入规格，返回该因子，否则 None。

    两条判据同时成立才算：
    1. **"丢点后数字串不变"**：仅当实测值本身没有小数点时才可能丢点
       （``4.6`` 丢点即 ``46``）。自带小数点的 ``45.6`` vs ``0~5°C``（冷库失控）
       属真实偏差，不软化。
    2. **超差倍数与单次/双次位移一致**（≈10×/100×）：``46 vs ≤5.0`` 比值 9.2 ✓；
       而 ``25 vs ≤5.0`` 比值仅 5 —— 更可能是真实超差而非丢点，仍维持 warning。

    作为软信号供调用方降级 severity 或去重，**不**据此静默丢弃偏差。
    """
    if actual == 0:
        return None
    if raw:
        if any(ch in raw for ch in ".。．"):
            return None           # 已带小数点 → 不存在"丢点"
    elif actual != int(actual):
        return None               # 数值本身有小数部分 → 不存在"丢点"
    bound = _violated_bound(bounds, actual)
    if bound is None or bound == 0:
        return None
    ratio = abs(actual) / abs(bound)
    for f in _DECIMAL_LOSS_FACTORS:
        shifted = ratio * f
        if not (_DECIMAL_LOSS_RATIO_LOW <= shifted <= _DECIMAL_LOSS_RATIO_HIGH):
            continue              # 超差倍数与位移不符 → 大概率真实偏差
        if _judge(bounds, actual * f):
            return f
    return None


# ---------------------------------------------------------------------------
# Unit-aware comparison — avoids false positives when spec and actual use
# different but convertible units (e.g. spec="≤50%" vs actual="99ppm").
# ---------------------------------------------------------------------------

# Regex to extract trailing unit from a spec/value string (after the number).
# First char must be a letter or % (not / or .) so we don't capture standalone
# separators; subsequent chars may include / for compound units (mg/L, mg/mL).
_UNIT_RE = re.compile(r"-?\d+\.?\d*\s*([a-zA-Z%²³μµ][a-zA-Z%²³μµ/^\.]*)")

# Known conversions: actual_unit -> {spec_unit: multiplier}
# actual_value_in_spec_unit = actual_value * multiplier
# All multipliers express "1 actual_unit = N spec_unit"
_UNIT_CONVERSIONS: dict[str, dict[str, float]] = {
    # === 浓度类 ===
    "ppm": {"%": 0.0001, "ppb": 1000},
    "ppb": {"%": 0.0000001, "ppm": 0.001},
    "%":  {"ppm": 10000, "ppb": 10000000},

    # === 质量类（制药常用）===
    # 1 g = 1000 mg = 1000000 µg = 0.001 kg
    "g":  {"mg": 1000, "µg": 1000000, "ug": 1000000, "kg": 0.001},
    "mg": {"g": 0.001, "µg": 1000, "ug": 1000, "kg": 0.000001},
    "µg": {"mg": 0.001, "g": 0.000001, "ug": 1},
    "ug": {"mg": 0.001, "g": 0.000001, "µg": 1},
    "kg": {"g": 1000, "mg": 1000000},

    # === 体积类（制药常用）===
    # 1 L = 1000 mL
    "l":  {"ml": 1000},
    "ml": {"l": 0.001},

    # === 浓度（质量/体积）===
    # mg/L = mg/L ；mg/mL = g/L （1 mg/mL = 1 g/L = 1000 mg/L）
    "mg/l":   {"mg/ml": 0.001, "g/l": 0.001},
    "mg/ml":  {"mg/l": 1000, "g/l": 1},
    "g/l":    {"mg/l": 1000, "mg/ml": 1},

    # === 压力类 ===
    # 1 MPa = 10 bar = 1000 kPa
    "mpa": {"bar": 10, "kpa": 1000},
    "bar": {"mpa": 0.1, "kpa": 100},
    "kpa": {"mpa": 0.001, "bar": 0.01},
}


def _extract_unit(text: Optional[str]) -> str:
    """Extract trailing unit from a value/spec string.

    "99.0ppm" -> "ppm" ; "≤50%" -> "%" ; "0.974" -> "" ; "46.0bar" -> "bar"
    "1.5mg/L" -> "mg/l" ; "100mg/mL" -> "mg/ml"
    """
    if not text:
        return ""
    m = _UNIT_RE.search(str(text))
    return (m.group(1) if m else "").lower().strip(" .,;")


#: OCR 把规格单位尾部裁掉一个字符的已知形变。**只在实测单位明确时修正**：
#: 真实 51 页语料 p31 印版 `≤900ppm/≤980ppm` 被读成 `≤900pp/≤980pp`，而实测
#: 是 `195ppm` —— 逐行报「单位不一致」会让 18 页的 25 条残留溶剂全部进主清单。
#:
#: 刻意**不**把 `pp` 泛化为 ppm/ppb/ppt：三者量纲差 10³/10⁶，实测是 ppb 时
#: 猜成 ppm 会制造假越界（虽然比漏报安全，但仍污染复核）。只有实测单位
#: 恰好是 `ppm` 时才认这个截断；其余保持 fail-closed。
#: 注：这是**解析层修正**，不是 finding；命中时写 INFO 日志留痕。
_OCR_TRUNCATED_SPEC_UNITS: dict[str, str] = {"pp": "ppm"}


def _normalize_ocr_spec_unit(
    actual_unit: str, spec_unit: str,
) -> tuple[str, str, str]:
    """把 OCR 截断的规格单位归一到实测单位；返回 (au, spec_unit, note)。"""
    canonical = _OCR_TRUNCATED_SPEC_UNITS.get(spec_unit)
    if canonical and actual_unit == canonical:
        return (
            actual_unit,
            canonical,
            f"spec unit '{spec_unit}' normalized to '{canonical}' "
            f"(OCR truncation, actual unit is {actual_unit})",
        )
    return actual_unit, spec_unit, ""


def _try_unit_normalize(actual_num: float, actual_unit: str, spec_str: str):
    """If actual and spec use convertible units, return (converted_actual, note).

    If units differ but no conversion exists, return (None, "unit_mismatch") to
    trigger fail-closed behavior (force human review — never silently compare
    incompatible units, which is a GMP safety risk).
    """
    au = (actual_unit or "").lower().strip(" .,;")
    if not au:
        return actual_num, ""  # no unit on actual — compare as-is
    spec_unit = _extract_unit(spec_str)
    au, spec_unit, ocr_note = _normalize_ocr_spec_unit(au, spec_unit)
    if ocr_note:
        # 解析层修正必须可追溯：谁被归一、依据是什么。规则层是纯函数，
        # 不写 DB；运维日志 + 单测是当前可审计边界（见报告说明）。
        logger.info(
            f"OCR unit normalization: actual={actual_num}{au} spec={spec_str} "
            f"— {ocr_note}"
        )
    if not spec_unit or spec_unit == au:
        return actual_num, ocr_note  # same unit or no spec unit
    conv: dict[str, float] = _UNIT_CONVERSIONS.get(au, {})
    if spec_unit in conv:
        converted = actual_num * conv[spec_unit]
        return converted, f"unit normalized: {actual_num}{au} → {converted}{spec_unit}"
    # Units differ but no conversion available — fail-closed
    logger.warning(
        f"Unit mismatch without conversion rule: "
        f"actual={actual_num}{au} vs spec={spec_str} "
        f"(flagging for human review — GMP safety)"
    )
    return None, "unit_mismatch"


# ---------------------------------------------------------------------------
# R100（CR-12）：能否据此断言「超差」的三段判据
#
# 背景：规则层此前只有「判得出来 / 判不出来」两态，判得出来就一律发
# `param_out_of_spec`。真实 51 页语料里 10 条该类型有 7 条属于**规格或数值串
# 本身读错**（p8 46bar、p28 ≤0、p31 <99ppm、p38 18时30分、p39 7800L/7400L），
# 于是复核员看到的是「实测值不在规格内」这种确定性断言，而系统其实**知道**
# 这个比较不成立（文案里自己写着"疑似 OCR 丢失小数点"）—— 自证矛盾。
#
# 三个谓词分别对应三段，**顺序不可换**：
#   1. value_shape_reason      值槽形状（与是否超差无关，必须最前）
#   2. spec_shape_reason       规格形状（`_parse_spec` 失败后才问）
#   3. bound_plausibility_reason  越界可信度（`_judge` 判超差后才问）
#
# 返回的是**原因码**（字符串），不是结论：结论（发不发、发什么类型）由
# `rule_spec` 决定，文案由 `finding_aggregate` 决定 —— 三层各自单一职责，
# 且 `spec_guard` 复用同一组谓词，保证「规则层拒判」与「抑制 LLM 断言」
# 两个判据不会漂移。
# ---------------------------------------------------------------------------

# 值槽里的时刻字面：18时30分 / 18:30 / 18 时 30 分
_CLOCK_VALUE_RE = re.compile(r"(?<!\d)\d{1,2}\s*[:时]\s*\d{1,2}(?:\s*分)?(?!\d)")
# 检测限/上限式实测字面："<0.02%" "<99ppm" "≤5"
_LIMIT_LITERAL_RE = re.compile(r"^\s*[<≤]")
# 规格里出现任一"允许范围"记号 ⇒ 它是区间/限值，而不是单一目标值
_SPEC_OPERATOR_RE = re.compile(r"[<≤>≥±~～]|不超过|不少于|不低于|不高于|以上|以下")
_NUM_ALL_RE = re.compile(r"-?\d+\.?\d*")
# 整数实测值与被越过界限的倍数达到此值 ⇒ 数值串本身可疑（不是小数点位移）
_RATIO_IMPLAUSIBLE = 5.0


def value_shape_reason(actual) -> Optional[str]:
    """值槽**形状**级判据：不是数值列 ⇒ 不可判。可判返回 ``None``。

    与是否超差无关 —— 记录值是「18 时 30 分」时，无论它是否恰好落在规格内，
    都是列串位（真实 p38：pH 列取到了搅拌结束时刻）。因此本判据必须在
    `_judge` **之前**执行：否则「07 时 30 分」会被读成 7.5 并「恰好合规」，
    静默放过一次真实的列串位。
    """
    if actual is None:
        return None
    if _CLOCK_VALUE_RE.search(str(actual)):
        return "time_literal"
    return None


def spec_shape_reason(spec, actual) -> Optional[str]:
    """规格栏**形状**级判据：规格不是可比较的限值 ⇒ 不可判。可判返回 ``None``。

    只在 `_parse_spec` 已失败时调用。判据要求「规格里**恰好一个**数字」：
    ``50L`` 是目标值（无允许范围），而 ``收集前 0.1~0.2，收集后 1.0~1.5`` 是
    分段规格 —— 后者若也被说成「目标值、无允许范围」，就是又一个错解释，
    所以它必须落到 LLM 兜底（fail-closed 保留）。
    """
    if not spec or not isinstance(spec, str):
        return None
    if _SPEC_OPERATOR_RE.search(spec):
        return None
    nums = _NUM_ALL_RE.findall(spec)
    if len(nums) != 1:
        return None
    target = _parse_number(nums[0])
    got = _parse_number(actual)
    if target is None or got is None:
        return None
    if abs(got - target) < 1e-12:
        return None          # 实测值等于目标值 ⇒ 无可报之事
    return "spec_not_a_limit"


def bound_plausibility_reason(bounds, actual: float, raw_actual) -> Optional[str]:
    """越界**可信度**判据：这个「越界」本身是否可信。可信返回 ``None``。

    仅在 `_judge` 判为超差之后调用。四种形态说明「不是记录值超差，而是规格
    或数值串读错了」：

    * ``spec_zero_bound`` —— 被越过的界恰为 0。印版限值写 0 不合常理
      （真实 p28「其他单个杂质≤0」，同页同类项均为 ``≤0.5%``，实为截断）。
      **只对单侧限值成立** —— ``0~5°C`` 的下界 0 是正常区间端，负温是真偏差。
    * ``limit_literal_beyond`` —— 实测值是检测限写法（``<99ppm``）且其数值
      已越界。检测限高于限值时**无法证明合规**，但同样不能断言超差
      （真实 p31「乙酸乙酯≤50 / <99ppm」）。
    * ``ratio_implausible`` —— 实测是**无小数点的整数**、与界限相差 ≥5 倍、
      又不是十进制位移。真实 p39：规格 ``800~1000L`` 记 7800L、
      ``400~500L`` 记 7400L —— **两处都多一个前导 7**，不是丢小数点。
    * ``decimal_loss`` —— 十进制位移后落回规格内（真实 p8：4.6 读成 46）。
    """
    raw = str(raw_actual or "")
    bound = _violated_bound(bounds, actual)
    if bound == 0 and bounds.op in ("le", "lt", "ge", "gt"):
        return "spec_zero_bound"
    if bound is not None and _LIMIT_LITERAL_RE.match(raw):
        return "limit_literal_beyond"
    if bound:
        ratio = abs(actual) / abs(bound)
        if (ratio >= _RATIO_IMPLAUSIBLE and "." not in raw
                and _decimal_loss_factor(bounds, actual, raw) is None):
            return "ratio_implausible"
    if _decimal_loss_factor(bounds, actual, raw) is not None:
        return "decimal_loss"
    return None
