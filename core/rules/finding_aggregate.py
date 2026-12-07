"""B1-1 同根因 finding 聚合（降噪）。

## 要解决的问题

单个 OCR 误读会在**每个时间点各产 1 条** finding。真实语料实测
（job `6f80145a-47f`，`devlogs/_verify/probe_b11.py`）：第 8 页「进料压力」列
在 7 个时间点上被测得同一个误读值 `46bar` ⇒ R3 产出 **7 条**同根因 finding
（`core/rules/rule_spec.py` 逐值判定，全链路无聚合层）。复核页被同一条问题的
7 份副本占据，真实问题被淹没。

## 为什么不用描述文本反推聚合键

实测反例：对 `缺少 QA 签名` / `缺少复核人签名` 这类成对条目，若按
"page + type + 描述前 N 字" 分组，会被**误并成一条**（二者根因不同、不可合并）
—— 同一探针报告"10 组可合并"里有 9 组是这类**过度合并**。
⇒ **聚合键必须由判定代码派生**（判定与分组同一来源），不得由描述反推。

## 机制

1. 判定点（`rule_spec._judge_param` / `_judge_cell`）通过 `make_oos_finding`
   **唯一构造点**产出 finding，同时挂上两个**不落库**的派生字段：
   - `AGG_PARTS`：重建文案所需的**结构化部件**（page/主语/取值/规格/后缀/根因）；
   - `AGG_KEY`：由部件派生的分组键（含根因与取值 ⇒ 取值不同者**不会**被并）。
2. `aggregate_by_root_cause()` 按 `AGG_KEY` 分组：**组内 ≥2 才合并**，
   单条**逐字节原样通过**（不得因聚合而改变既有产出）。
3. 合并后：severity 取组内**最高**；描述由**同一** `render_description()`
   用"多时间点"措辞重建（**不做文本裁剪**）；`ocr_text` 拼接各成员明细
   （留痕：每条原始 spec/actual 都还在，可抽检）。

## 留痕

`aggregate_by_root_cause()` 返回 `(out, merged_rows)`，`merged_rows` 是
**明细而非计数**（沿用 `spec_guard.suppression_rows` 的范式）：含组键、成员数、
各成员 severity 与原始 ocr_text，供审计日志与"为什么少了几条"的复核。
"""

from __future__ import annotations

from typing import Any, Iterable

# severity 排序（合并时取最高）。与 `llm_finding_guard._SEV_RANK` 同一约定 ——
# 两处消费者各自持有常量，故在单测里**钉住二者相等**，任一侧漂移即红。
SEVERITY_RANK: dict[str, int] = {"critical": 3, "warning": 2, "info": 1}

#: 分组键（机判派生；下划线前缀 ⇒ 不会被落库路径取用）
AGG_KEY = "_agg_key"
#: 重建文案的结构化部件（同上，不落库）
AGG_PARTS = "_agg_parts"
#: 根因回带字段（不落库）。降噪层（`core/finding_noise.py`）据此识别
#: **必须逐条可见**的条目 —— 实测 2026-10-30（0-85）：33 条「单位不一致」
#: 触发文档级聚合，把同类型的关键参数提示整组吞成 1 条，p6 的 pH 提示消失。
AGG_CAUSE = "_agg_cause"
#: 「标记丢失」按页汇总卡的根因值（由 `rule_spec._marker_lost_finding` 携带）。
AGG_CAUSE_KEY_MARKER_LOST = "key_marker_lost"

# 根因标签（**唯一**定义处；聚合键与文案分支都引用它，禁止散落字符串）
CAUSE_UNIT_MISMATCH = "unit_mismatch"
CAUSE_SIGN_UNCERTAIN = "sign_uncertain"
CAUSE_PRINTED = "printed"
CAUSE_EDGE_MARGIN = "edge_margin"
CAUSE_DECIMAL_LOSS = "decimal_loss"
CAUSE_HARD = "hard"
# R100（CR-12）：四类「这个比较本身不成立」的根因。它们的共同点是
# **系统知道这个断言站不住**（规格被截断 / 值槽串位 / 数值串多识别 / 检测限
# 高于限值），因此一律不得发 `param_out_of_spec` —— 见 expected_type()。
CAUSE_TIME_LITERAL = "time_literal"
CAUSE_SPEC_ZERO_BOUND = "spec_zero_bound"
CAUSE_LIMIT_LITERAL = "limit_literal_beyond"
CAUSE_RATIO_IMPLAUSIBLE = "ratio_implausible"
CAUSE_SPEC_NOT_A_LIMIT = "spec_not_a_limit"
#: TODO 0-72（2026-10-29 实测）：**关键参数**的手写读数即便落在规格内也不可自动放行。
#: 为什么挂在这里而不是新开类型：它与上面几类的语义同族 —— 系统**知道这个
#: "合格"结论没有被证据支撑**（值来自手写，OCR 单读；实测同一格 Paddle 整页、
#: Paddle 400dpi 裁切、MinerU 三读全为 6.88，而原页是 1.88 ⇒ 越界被判合格）。
#: 两引擎**同错**意味着"双读一致"不构成证据，所以唯一诚实的处置是交人工。
CAUSE_KEY_PARAM_UNVERIFIED = "key_param_unverified"
#: p19 佐证逻辑（2026-11-23）：**同页同名同规格的多数读数在规格内**，唯独
#: 被判定越界的这一点是少数派。实测 p26「温度（0~5°C）」12:10 读成 45.6，
#: 其余 6 个时刻为 3.9~4.8 ⇒ 单点越界不足以支撑"超差"结论。
#: 注意这不是"多数投票决定真值"，而是"单点读数本身不可信" ⇒ 只能交人工。
CAUSE_CORROBORATION_CONFLICT = "corroboration_conflict"
#: 手写值中**一个**数字按常见形近误读替换后即落回规格（实测 p19 手写
#: 99.0% 被 OCR 读成 49.0%，4/9 混淆）。同样只能交人工：替换后合规不等于
#: 原值就是替换值，只说明"这个读数的越界结论不可信"。
CAUSE_OCR_DIGIT_CONFUSION = "ocr_digit_confusion"
#: 多区间规格（F-10，9930 实证）：「0.1~0.2(收集前), 1.0~1.5(收集后)」这类
#: 分阶段规格被解析层静默截断成第一个区间硬判 ⇒ 落在其他区间的值被误报超差。
#: 阶段对应关系记录未写清时，比较本身不成立 ⇒ 交人工（fail-closed）。
CAUSE_MULTI_RANGE_SPEC = "multi_range_spec"

#: 「规格无法核定」的根因全集 —— `expected_type()` 的唯一判据来源。
#: 不在集合内的 cause（printed/edge_margin/hard）才是真正的「超差」断言。
UNVERIFIABLE_CAUSES = frozenset({
    CAUSE_UNIT_MISMATCH,
    CAUSE_SIGN_UNCERTAIN,
    CAUSE_DECIMAL_LOSS,
    CAUSE_TIME_LITERAL,
    CAUSE_SPEC_ZERO_BOUND,
    CAUSE_LIMIT_LITERAL,
    CAUSE_RATIO_IMPLAUSIBLE,
    CAUSE_SPEC_NOT_A_LIMIT,
    CAUSE_KEY_PARAM_UNVERIFIED,
    CAUSE_CORROBORATION_CONFLICT,
    CAUSE_OCR_DIGIT_CONFUSION,
    CAUSE_MULTI_RANGE_SPEC,
})

KIND_PARAM = "param"
KIND_CELL = "cell"


def expected_type(cause: str) -> str:
    """由根因**派生** finding 类型（CR-12④ 的结构化落地）。

    为什么不让调用方各传各的：CR-12④ 的要求是「文案里出现'疑似 OCR'字样时
    禁止 ``type=param_out_of_spec``」。靠人记约定必然漂移 —— 实测就是
    p8 的 46bar 既写着"疑似 OCR 丢失小数点"又标着 `param_out_of_spec`，
    自相矛盾地进了待处理列表。把类型变成根因的函数，这条约束就不再依赖记忆。
    """
    return "spec_unverifiable" if cause in UNVERIFIABLE_CAUSES else "param_out_of_spec"


def make_oos_finding(
    *,
    page: int,
    type_: str,
    severity: str,
    kind: str,
    subject: str,
    cause: str,
    desc_value: Any,
    raw_value: Any,
    unit: str,
    spec: Any,
    suffix: str = "",
    where: str = "",
    extra: str = "",
) -> dict:
    """R3（规格判定族）finding 的**唯一构造点**。

    ``where`` 仅对矩阵单元格有意义（时间点）；单值参数传空串。
    ``desc_value`` 进描述（历史实现用解析/换算后的数值），``raw_value`` 进
    ``ocr_text``（历史实现用原文，便于人工对照 PDF）。二者**都**进聚合键，
    以杜绝"把不同取值并成一条"。

    ``extra`` 只供 ``ratio_implausible`` 的倍数说明使用（不参与聚合键 ——
    同 cause + 同取值 + 同规格必然同倍数）。

    ``type_`` 必须与 ``cause`` 自洽（``expected_type``），否则**立即抛错**：
    宁可让构造点显式失败，也不允许再出现"文案说疑似 OCR、类型却断言超差"
    这种自证矛盾的条目进待处理列表（CR-12④）。
    """
    want = expected_type(cause)
    if type_ != want:
        raise ValueError(
            f"finding 类型与根因自相矛盾：cause={cause!r} 只能是 {want!r}，"
            f"收到 {type_!r}（CR-12④：系统已知该断言不成立的条目不得标为"
            f"param_out_of_spec）"
        )
    parts: dict = {
        "page": page,
        "type": type_,
        "kind": kind,
        "subject": subject,
        "cause": cause,
        "desc_value": desc_value,
        "raw_value": raw_value,
        "unit": unit,
        "spec": spec,
        "suffix": suffix,
        "extra": extra,
        # 位置（时间点）是**变化维度**，故意不进 make_key；但必须随部件携带，
        # 以便聚合时重建清单 —— 避免任何"从描述文本反推"的做法。
        "where": where,
    }
    f = {
        "page": page,
        "type": type_,
        "severity": severity,
        "description": render_description(parts, _where_phrase(kind, [where])),
        "ocr_text": render_ocr_text(parts, where),
        "operator": "",
        "source": "rule",
    }
    f[AGG_PARTS] = parts
    f[AGG_KEY] = make_key(parts)
    f[AGG_CAUSE] = cause
    return f


def make_key(parts: dict) -> tuple:
    """由**结构化部件**派生分组键（判定与分组同一来源）。

    含 cause / desc_value / raw_value / unit / spec / suffix ⇒
    「同一主语、同一根因、同一取值、同一规格、同一判级尾注」才可能同组。
    组内 severity 允许不同（取最高），因为同根因但手写/印刷来源不同时
    判级会分化，这属于**同一问题的不同严厉度**，应当合并展示。
    """
    return (
        parts.get("page"),
        parts.get("type"),
        parts.get("kind"),
        parts.get("subject"),
        parts.get("cause"),
        str(parts.get("desc_value")),
        str(parts.get("raw_value")),
        str(parts.get("unit")),
        str(parts.get("spec")),
        str(parts.get("suffix")),
    )


def _where_phrase(kind: str | None, wheres: Iterable[str], *, member_count: int = 1) -> str:
    """位置短语：单元格用"在 X 时"；多成员改写为时间点清单（唯一改写处）。

    ⚠️ 单值参数（``kind=param``）**没有**"时间点"这个维度，所以"共 N 处"的 N
    必须来自 ``member_count``（成员数），**不能**从 ``wheres`` 推 —— 后者的
    空串已被过滤，会恒得 0 ⇒ 该措辞永远发不出来（实测踩过）。
    """
    ws = [w for w in wheres if w not in (None, "")]
    if kind == KIND_CELL:
        if not ws:
            return ""
        if len(ws) == 1:
            return f"在 {ws[0]} 时"
        return f"在 {len(ws)} 个时间点（{'、'.join(ws)}）"
    if member_count <= 1:
        return ""
    return f"（本页共 {member_count} 处同名参数）"


#: R100（CR-12）「规格无法核定」的文案模板（**唯一**定义处）。
#: 每一条都必须回答两件事：**为什么判不了**、**请人工核对什么**。
#: 措辞刻意区分"疑似"与"确定"：这些条目里没有一条能断言"记录值超差"。
_UNVERIFIABLE_BODY: dict[str, str] = {
    CAUSE_TIME_LITERAL: (
        "记录值「{raw}」是时刻而非数值（疑似列串位：数值列取到了时间），"
        "无法判定是否在规格 {spec} 内，请核对原页该列"
    ),
    CAUSE_SPEC_ZERO_BOUND: (
        "规格「{spec}」的限值为 0，实测「{raw}」；印版限值写 0 不合常理"
        "（疑似规格被截断，如 ≤0.5 读成 ≤0），无法据此断言超差，请核对原页规格栏"
    ),
    CAUSE_LIMIT_LITERAL: (
        "实测值「{raw}」是检测限写法，其数值已超出规格 {spec}；检测限高于限值时"
        "既无法证明合规、也不能断言超差，请核对检验方法与规格栏"
    ),
    CAUSE_RATIO_IMPLAUSIBLE: (
        "实测「{raw}」与规格 {spec} 相差 {extra} 倍，远超单次小数点位移；"
        "整数读数疑似多识别了数字位（如 800 读成 7800），请核对原页"
    ),
    CAUSE_SPEC_NOT_A_LIMIT: (
        "规格栏「{spec}」只写目标值、无允许范围，实测「{raw}」与目标不同，"
        "无法判定是否合规，请核对原页规格栏"
    ),
    CAUSE_DECIMAL_LOSS: (
        "实测 {value}{unit} 与规格 {spec} 相差约 10 倍"
        "（疑似 OCR 丢失小数点，如 4.6 读成 46），请对照 PDF 原页人工核对"
    ),
    CAUSE_KEY_PARAM_UNVERIFIED: (
        "记录值「{raw}」来自手写，且该行在原页标为关键参数（▲/★）；手写数字的"
        "OCR 读数未经复核，即使落在规格 {spec} 内也不能据此放行，请对照原页核对原值"
    ),
    CAUSE_CORROBORATION_CONFLICT: (
        "同页同名参数另有 {extra} 读数都落在同一规格 {spec} 内，而本条实测"
        "「{raw}」越界；单点读数与同页多数读数矛盾，难以排除 OCR 误读，"
        "无法据此断言超差，请核对原页该读数"
    ),
    CAUSE_OCR_DIGIT_CONFUSION: (
        "实测「{raw}」与规格 {spec} 相差较大，但把其中一个数字按常见 OCR 形近"
        "误读替换为「{extra}」即落在规格内；无法断定是记录超差还是识别错误，"
        "请核对原页数字（尤其 4/9、5/6、1/7 的笔迹）"
    ),
    CAUSE_MULTI_RANGE_SPEC: (
        "规格「{spec}」含多个独立数值区间（如收集前/后分阶段），记录未写明"
        "实测「{raw}」对应哪一阶段；只取其中一个区间断言超差不成立，"
        "请核对原页的阶段/时间对应关系"
    ),
}


def render_description(parts: dict, where_phrase: str) -> str:
    """文案**唯一**构造点（判定点与聚合点共用 ⇒ 不存在文本裁剪/拼接漂移）。"""
    p = parts.get("page")
    subject = parts.get("subject")
    value = parts.get("desc_value")
    unit = parts.get("unit") or ""
    spec = parts.get("spec")
    suffix = parts.get("suffix") or ""
    type_ = parts.get("type")
    cause = parts.get("cause")
    if type_ == "param_out_of_spec":
        if parts.get("kind") == KIND_CELL:
            return f"第{p}页 {subject} {where_phrase}实测 {value}{unit} 不在规格 {spec} 内{suffix}"
        # 单值参数没有"在 X 时"这种句中位置，故 where_phrase（"共 N 处"）**追加在句末**
        # —— 单条时为 ""，因此单条文案与历史实现逐字节一致。
        return f"第{p}页 参数 {subject}={value}{unit} 不在规格 {spec} 内{suffix}{where_phrase}"
    # spec_unverifiable —— R100 新增的五类（「这个比较本身不成立」）
    if cause in _UNVERIFIABLE_BODY:
        body = _UNVERIFIABLE_BODY[cause].format(
            p=p, subject=subject, value=value, unit=unit, spec=spec,
            raw=parts.get("raw_value"), extra=parts.get("extra") or "",
        )
        if parts.get("kind") == KIND_CELL:
            return f"第{p}页 {subject} {where_phrase}{body}"
        return f"第{p}页 参数 {subject} {body}{where_phrase}"
    # 两条历史文案逐字保留（下方机检钉住）
    if cause == CAUSE_UNIT_MISMATCH:
        if parts.get("kind") == KIND_CELL:
            return (
                f"第{p}页 {subject} {where_phrase}实测值单位不一致且无换算规则"
                f"（spec={spec}, actual={parts.get('raw_value')}），需人工确认"
            )
        return (
            f"第{p}页 参数 {subject} 单位不一致且无换算规则"
            f"（spec={spec}, actual={parts.get('raw_value')}），需人工确认{where_phrase}"
        )
    if cause == CAUSE_SIGN_UNCERTAIN:
        if parts.get("kind") == KIND_CELL:
            return (
                f"第{p}页 {subject} {where_phrase}实测 {value}{unit} 为负值，"
                f"而规格 {spec} 为上限型正限值，符号约定（真空度/负压）存疑，需人工确认"
            )
        return (
            f"第{p}页 参数 {subject} 实测 {value}{unit} 为负值，"
            f"而规格 {spec} 为上限型正限值，符号约定（真空度/负压）存疑，需人工确认"
            f"{where_phrase}"
        )
    # 未知分支：显式暴露，不静默产出半成品文案
    raise ValueError(f"unsupported finding template: type={type_} cause={cause}")


def _with_unit(raw, unit) -> str:
    """把单位并进原文串（CR-23：ocr_text 必须是"值 + 规格 + 单位"）。

    幂等：原文已自带单位（``-0.094 MPa`` 的 unit 也是 ``MPa``）时不重复追加
    —— 复核员要的是原页字面，不是 ``MPaMPa``。
    """
    s = "" if raw is None else str(raw)
    u = str(unit or "").strip()
    if not s or not u:
        return s
    if s.rstrip().lower().endswith(u.lower()):
        return s
    return f"{s}{u}"


def render_ocr_text(parts: dict, where: str) -> str:
    """ocr_text 的唯一构造点（保留原文取值，供人工对照 PDF）。

    CR-23：必须同时带**值、规格、单位** —— 只写 ``value=48`` 而规格栏是
    ``50L`` 时，复核员无法判断差异是量纲还是数值。
    """
    p_spec = parts.get("spec")
    raw = _with_unit(parts.get("raw_value"), parts.get("unit"))
    if parts.get("kind") == KIND_CELL:
        return f"{where} {parts.get('subject')}: spec={p_spec} actual={raw}"
    return f"{parts.get('subject')}: spec={p_spec} value={raw}"


def aggregate_by_root_cause(
    findings: list[dict],
) -> tuple[list[dict], list[dict]]:
    """按派生键聚合 R3 同根因条目。

    Returns:
        ``(out, merged_rows)``

        - ``out``: 聚合后的 finding 列表。**未携带 ``AGG_KEY`` 的条目、以及
          组内只有 1 条的条目，逐字节原样通过**（对象同一性不变 ⇒ 不引入
          任何意外改写）。
        - ``merged_rows``: 明细留痕行（组键、成员数、成员 severity 分布、
          成员原始 ocr_text）—— "返回明细而非计数"。
    """
    order: list[Any] = []
    groups: dict[Any, list[dict]] = {}
    passthrough: list[dict] = []          # 无键者：保持原序原对象
    for f in findings:
        key = f.get(AGG_KEY) if isinstance(f, dict) else None
        if not key:
            passthrough.append(f)
            continue
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(f)

    out: list[dict] = []
    merged_rows: list[dict] = []
    for f in passthrough:
        out.append(f)
    for key in order:
        members = groups[key]
        if len(members) == 1:
            out.append(members[0])        # 单条：原样（含派生字段，落库路径不取）
            continue
        merged, row = _merge_group(key, members)
        out.append(merged)
        merged_rows.append(row)
    return out, merged_rows


def _single_rule_id(members: list[dict]) -> str | None:
    """成员共享同一 rule_id 时返回它；混合来源返回 None（不臆断归属）。"""
    ids = {
        str(m.get("rule_id")) for m in members
        if isinstance(m, dict) and m.get("rule_id")
    }
    return ids.pop() if len(ids) == 1 else None


def _merge_group(key: tuple, members: list[dict]) -> tuple[dict, dict]:
    parts = members[0].get(AGG_PARTS) or {}
    # 时间点直接取成员携带的部件（不解析任何文本）。
    where_list = [
        str((m.get(AGG_PARTS) or {}).get("where") or "") for m in members
    ]
    severity = max(
        (str(m.get("severity") or "info") for m in members),
        key=lambda s: SEVERITY_RANK.get(s, 0),
    )
    merged = {
        "page": parts.get("page"),
        "type": parts.get("type"),
        "severity": severity,
        "description": render_description(
            parts, _where_phrase(parts.get("kind"), where_list,
                                 member_count=len(members))
        ),
        "ocr_text": "；".join(
            str(m.get("ocr_text") or "") for m in members
        ),
        "operator": "",
        "source": "rule",
        # v21：聚合摘要保留成员的规则溯源。同一聚合键正常只来自 R3；
        # 若混入多个规则 id 则不臆断单一来源（置 None，统计归 unattributed）。
        "rule_id": _single_rule_id(members),
    }
    row = {
        "agg_key": key,
        "page": parts.get("page"),
        "type": parts.get("type"),
        "kind": parts.get("kind"),
        "subject": parts.get("subject"),
        "cause": parts.get("cause"),
        "count": len(members),
        "severities": sorted({str(m.get("severity") or "") for m in members}),
        "members": [str(m.get("ocr_text") or "") for m in members],
        "description": merged["description"],
    }
    return merged, row
