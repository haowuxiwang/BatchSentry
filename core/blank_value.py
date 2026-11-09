"""「无内容」的**单一判据**：空值 / N/A / 划线作废（B12-4）。

为什么必须统一
--------------
`n/a`、`N/A`、`无`、`不适用`、`—` 在原页表达的是**"本栏不适用"**，不是
"记录方漏填"。旧实现里同一个语义散落在多处：`signature_pairing._NOT_A_NAME`
只覆盖签名格里的几种写法；普通字段（批号/名称/负责人）没有任何归一 ⇒
LLM/规则把 `n/a` 读成"内容为空"（实测 `0c5cfb00` p3「上批产品名称/批号：
字段内容为空」、`试用批记录` p8「多行空白数据行」—— 原页都被划线 + N/A）。

三态而不是二态
--------------
- :func:`is_empty_value` —— **真空**（None / 空串 / 纯空白）。
- :func:`is_na_value`    —— **明确的不适用**（n/a / 无 / 不适用 / — / `/`）。
- :func:`is_blank_or_na` —— 两者并集 = "没有可判定的内容"。

区分它们很关键：判"未填写"缺陷只能用 `is_empty_value`（写了 N/A 的格**已经
填了答案**，不该报"未填写"）；判"有没有可比较的值"才用 `is_blank_or_na`。

⚠️ 本模块**只做归一，不做判定**。谁该抑制、谁该进核对集，仍由调用方决定
（否则又是一处"关键词二次猜测"，B12-2 已明令禁止）。
"""
from __future__ import annotations

#: 「不适用」的字面量（大小写/全半角不敏感、去空白后比较）。
_NA_VALUES: frozenset[str] = frozenset({
    "n/a", "na", "n.a.", "n／a", "n.a",
    "无", "没有", "不适用", "不适用（n/a）", "不适用(n/a)",
    "—", "－", "-", "/", "／", "空", "未填", "不填", "略",
})


def _norm(value) -> str:
    if value is None:
        return ""
    return str(value).strip().strip("：:").strip()


def is_empty_value(value) -> bool:
    """真空："没写东西"（不含 N/A —— 那是一个**明确的答案**）。"""
    return not _norm(value)


def is_na_value(value) -> bool:
    """明确的"本栏不适用"。"""
    text = _norm(value).lower().replace(" ", "")
    return text in _NA_VALUES


def is_blank_or_na(value) -> bool:
    """没有可判定的内容：真空 **或** 明确不适用。"""
    return is_empty_value(value) or is_na_value(value)


def is_struck(obj) -> bool:
    """该结构化元素是否被原页**划线/划改作废**。

    结构化字段 `struck` 由抽取层（prompt v7）输出；缺失/非布尔 ⇒ ``False``
    （fail-open：判不了就照常检查，宁可多报不可漏报）。
    """
    return isinstance(obj, dict) and bool(obj.get("struck"))
