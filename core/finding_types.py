"""Finding 类型判据单源（拆分自 finding_quality.py，2026-12-02）。

单一职责：**类型白名单与归一** —— 只 import re 的纯函数/常量：
  · CANONICAL_TYPES / TYPE_SYNONYMS / _TYPE_KEYWORDS：白名单 + 别名 + 关键词兜底
  · normalize_finding_type / is_canonical：归一与"是否规范"的唯一判定点（B3-4）
  · 文案驱动纠正（R95/R102）：_DESC_TYPE_SIGNALS / _TRASH_RECLASS_SIGNALS /
    type_from_description / normalize_finding（写入期归一入口）
  · is_signature_order_claim（CR-28）：签名先后断言判定 —— R102 从
    llm_finding_guard 上移至此族，两边共用一份（别名依赖对象同一性）

为什么置信度/有效性/复核分级不在此处：它们依赖 json/date/Path 与校准缓存
（被测试经 finding_quality.<attr> monkeypatch），且与来源分级口径耦合 ——
留在 finding_quality.py。入口对全部迁出名逐一 re-export，既有
`from core.finding_quality import ...` 调用面与对象同一性不变。
"""
from __future__ import annotations

import re


# ── 类型白名单（T2.6）────────────────────────────────────────────────────────
# 取值与实际产出对齐（经全库 DISTINCT type 实测 + 规则/分析器字面量扫描确认）。
CANONICAL_TYPES: tuple[str, ...] = (
    "completeness",
    "handwritten",
    "param_out_of_spec",
    "signature_time_anomaly",
    "signature_mismatch",
    "suspicious_date",
    "time_reversal",
    "year_contradiction",
    "batch_inconsistency",
    "step_gap",
    "ocr_noise",
    "spec_unverifiable",  # M2：实测值与规格单位不一致且无换算规则 → 需人工核定
    # ── M4：R11–R17 运营合规检查（GMP 高频空洞）──
    "mass_balance",     # R11 物料平衡/收率：已声明但未记录实测值 / 无可核定范围
    "self_review",      # R12 操作人=复核人（ALCOA+ Attributable 独立复核失效）
    # R98/CR-4：签名辨认不可靠（低置信）—— 只提示"无法排除同一人复核"，
    # **不得**断言同一人（info，非缺陷结论）。
    "signature_unreadable",
    "equipment_state",  # R13 设备/清洁状态：确认项未通过或声明未填写
    # P1：清洁/清洗状态**独立于设备状态**。真实批记录的清洗段（R27–R34）
    # 是独立文书，把"清洁状态"并入 equipment_state 会让清洗段问题与
    # 设备状态问题共用同一统计桶、失去按文书类型分解的能力。
    "cleaning_state",
    # P2：清洗指令声明的工序在清洗记录段找不到对应记录（R18）。
    "cleaning_record_gap",
    "env_monitor",      # R14 环境监测：压差/洁净/温湿度项缺失或未通过
    "doc_version",      # R15 文件版本：同一文件编号出现多个版本
    "deviation_link",   # R16 超限偏差关联：有异常/超限但未记录偏差编号
    "alteration",       # R17 涂改规范：疑似划改但缺签名/日期
    "user_rule",
    "uncategorized",
)

# 未知类型 → 规范类型的显式别名（含 LLM 常见变体与中文名）。
TYPE_SYNONYMS: dict[str, str] = {
    "time_anomaly": "signature_time_anomaly",
    "signature_anomaly": "signature_time_anomaly",
    "signature_time": "signature_time_anomaly",
    "date_anomaly": "suspicious_date",
    "suspicious_time": "suspicious_date",
    "time_order": "time_reversal",
    "reverse_time": "time_reversal",
    "year_conflict": "year_contradiction",
    "year_inconsistency": "year_contradiction",
    "param_out_of_range": "param_out_of_spec",
    "out_of_spec": "param_out_of_spec",
    "parameter_violation": "param_out_of_spec",
    "batch_number_inconsistency": "batch_inconsistency",
    "batch_mismatch": "batch_inconsistency",
    "handwriting": "handwritten",
    "manual_entry": "handwritten",
    "missing_step": "step_gap",
    "step_missing": "step_gap",
    "missing_content": "completeness",
    "incomplete": "completeness",
    "ocr_sparse": "ocr_noise",
    "sparse_text": "ocr_noise",
    "user_defined": "user_rule",
    # ── M4/R11–R17 变体 ──
    "yield": "mass_balance",
    "material_balance": "mass_balance",
    "balance_rate": "mass_balance",
    "operator_reviewer_same": "self_review",
    "self_check": "self_review",
    "equipment_cleanliness": "equipment_state",
    # P1：清洁/清洗状态独立成类（不再并入设备状态）
    "cleaning_state": "cleaning_state",
    "cleanliness": "cleaning_state",
    "env_monitoring": "env_monitor",
    "environment": "env_monitor",
    "version_mismatch": "doc_version",
    "document_version": "doc_version",
    "deviation": "deviation_link",
    "oos_link": "deviation_link",
    "tamper": "alteration",
    "correction": "alteration",
    # 中文名（LLM 偶尔直接回中文 type）
    "时间倒序": "time_reversal",
    "时间异常": "signature_time_anomaly",
    "年份矛盾": "year_contradiction",
    "可疑日期": "suspicious_date",
    "参数越界": "param_out_of_spec",
    "内容不完整": "completeness",
    "批号不一致": "batch_inconsistency",
    "手写": "handwritten",
    "步骤缺失": "step_gap",
    "收率": "mass_balance",
    "物料平衡": "mass_balance",
    "自检自核": "self_review",
    "设备状态": "equipment_state",
    "清洁状态": "cleaning_state",
    "清洗状态": "cleaning_state",
    "环境监测": "env_monitor",
    "文件版本": "doc_version",
    "偏差关联": "deviation_link",
    "涂改": "alteration",
    "划改": "alteration",
}

# 关键词兜底（按序匹配，先到先得）—— 覆盖未登记的变体。
# 顺序敏感：M4 新类型（R11–R17）关键词更具体，置于通用词之前，避免被
# "spec"/"missing" 等宽泛词提前截获（如 equipment_spec_mismatch 应归
# equipment_state 而非 param_out_of_spec）。
_TYPE_KEYWORDS: tuple[tuple[str, str], ...] = (
    # ── M4：R11–R17 ──
    ("mass_balance", "mass_balance"),
    ("material_balance", "mass_balance"),
    ("yield", "mass_balance"),
    ("收率", "mass_balance"),
    ("物料平衡", "mass_balance"),
    ("self_review", "self_review"),
    ("自检", "self_review"),
    # P1/P2：更具体的清洗类型必须排在通用 "clean"/"清洁"/"清洗" 之前，否则
    # cleaning_state / cleaning_record_gap 变体会被 equipment_state 截获。
    # （本块原先误置于通用词之后 —— 关键词按序先到先得，"clean" 会先命中。）
    ("cleaning_record", "cleaning_record_gap"),
    ("清洗记录", "cleaning_record_gap"),
    ("cleaning_state", "cleaning_state"),
    ("清洁状态", "cleaning_state"),
    ("清洗状态", "cleaning_state"),
    ("equipment", "equipment_state"),
    ("clean", "equipment_state"),
    ("设备", "equipment_state"),
    ("清洁", "equipment_state"),
    ("清洗", "equipment_state"),
    ("env_monitor", "env_monitor"),
    ("environment", "env_monitor"),
    ("环境", "env_monitor"),
    ("压差", "env_monitor"),
    ("doc_version", "doc_version"),
    ("version", "doc_version"),
    ("文件版本", "doc_version"),
    ("deviation", "deviation_link"),
    ("偏差", "deviation_link"),
    ("alter", "alteration"),
    ("tamper", "alteration"),
    ("涂改", "alteration"),
    ("划改", "alteration"),
    # ── 既有 ──
    ("batch", "batch_inconsistency"),
    ("year", "year_contradiction"),
    ("sign", "signature_time_anomaly"),
    ("revers", "time_reversal"),
    ("date", "suspicious_date"),
    ("param", "param_out_of_spec"),
    ("spec", "param_out_of_spec"),
    ("hand", "handwritten"),
    ("step", "step_gap"),
    ("gap", "step_gap"),
    ("ocr", "ocr_noise"),
    ("noise", "ocr_noise"),
    ("user", "user_rule"),
    ("complet", "completeness"),
    ("missing", "completeness"),
)

UNCATEGORIZED = "uncategorized"


def normalize_finding_type(raw: str | None) -> str:
    """把任意 type 归一到 `CANONICAL_TYPES` 之一（T2.6）。

    归一顺序：已是规范类型 → 显式别名 → 关键词兜底 → `uncategorized`。
    绝不抛异常：LLM 输出不可信，此处必须 fail-safe。
    """
    if not raw:
        return UNCATEGORIZED
    t = str(raw).strip().lower()
    # ⚠️ "是否已在白名单内"只在这里判一次（B3-4）：此前内联 `t in CANONICAL_TYPES`，
    # 与 is_canonical() 是同一判定的两份实现。
    if is_canonical(raw):
        return t
    if t in TYPE_SYNONYMS:
        return TYPE_SYNONYMS[t]
    for needle, canonical in _TYPE_KEYWORDS:
        if needle in t:
            return canonical
    return UNCATEGORIZED


# ── 文案驱动的类型纠正（R95）──────────────────────────────────────────────
#: `param_out_of_spec` 在 LLM 输出里长期充当**万能兜底类型**：实测（试用批
#: 记录 job 4cffb358-3b3）「第1页批号与第2页批号不一致」与「湿度 35%RH%RH
#: 单位重复」都被标成「参数超标」⇒ 复核页标题与内容不符（R95/A2、A6）。
#: 这里按**文案**把这两类"过宽类型"纠正到具体类型；只动过宽类型，不动
#: LLM 已经明确选择的类型（用启发式覆盖一个答对的分类只会引入新错误）。
_OVERBROAD_TYPES = frozenset({"param_out_of_spec", "user_rule"})

#: 真正的"超差"必须带数值判定语义。命中即认为类型没错，不做纠正。
_SPEC_VERDICT_WORDS = (
    "超出规格", "超出范围", "超限", "超标", "超差", "不符合规格", "不符合范围",
    "低于规格", "高于规格", "低于下限", "高于上限", "未在规格",
)

#: 文案 → 类型的强信号（顺序敏感：先具体后笼统）。
_DESC_TYPE_SIGNALS: tuple[tuple[tuple[str, ...], str], ...] = (
    # R107/P1-2：**有效期的日期比较不是数值超差**。实测 `8df2f568` p2：
    # 「校验有效期(2025.05.30)早于检查日期(2025.06.03)」被标成
    # `param_out_of_spec`（UI 标题「参数超标」）—— 比的是两个日期，
    # 不存在任何规格区间。放在最前面：这几条必须优先于后面更笼统的信号。
    (("有效期", "早于"), "suspicious_date"),
    (("有效期", "晚于"), "suspicious_date"),
    (("复验期", "早于"), "suspicious_date"),
    (("复验期", "晚于"), "suspicious_date"),
    (("失效期", "早于"), "suspicious_date"),
    (("校验期", "早于"), "suspicious_date"),
    (("批号", "不一致"), "batch_inconsistency"),
    (("批号", "不同"), "batch_inconsistency"),
    (("批号", "不符"), "batch_inconsistency"),
    (("批号", "漂移"), "batch_inconsistency"),
    (("批号", "混批"), "batch_inconsistency"),
    (("版本", "不一致"), "doc_version"),
    (("版本", "冲突"), "doc_version"),
    (("工序号", "缺"), "step_gap"),
    (("工序编号", "缺"), "step_gap"),
    (("签名", "日期", "早于"), "signature_time_anomaly"),
    (("签名", "日期", "晚于"), "signature_time_anomaly"),
    (("签名", "日期", "倒置"), "signature_time_anomaly"),
    (("签字", "日期", "早于"), "signature_time_anomaly"),
    (("签字", "日期", "晚于"), "signature_time_anomaly"),
    (("签名", "不一致"), "signature_mismatch"),
    (("签名", "不同"), "signature_mismatch"),
    (("签名", "缺失"), "completeness"),
    (("签名", "未签"), "completeness"),
    (("签名", "空白"), "completeness"),
    (("签字", "缺失"), "completeness"),
    (("单位", "重复"), "completeness"),
    (("单位", "不一致"), "completeness"),
    (("单位", "不统一"), "completeness"),
)


_RANGE_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:[-~–—至到])\s*\d+(?:\.\d+)?")


def is_spec_verdict(desc: str | None) -> bool:
    """文案是否**在断言「某个值超出给定区间」**（R95/A2、A6 同族判定）。

    ``_SPEC_VERDICT_WORDS`` 只认「超出规格 / 超标」这类**成词**表述；实测模型
    常写「30°C 超出用户规则 15-25°C」—— 有判定词「超出」+ 显式区间，语义等价
    却匹配不上，于是被当成"过宽类型"改写成别的类型（把真超差洗成 completeness）。

    故补一条：**判定词 + 数值区间同时出现**才算。只看「超出」会把"超出页数上限"
    也算成参数超差，必须带区间。
    """
    t = str(desc or "")
    if any(w in t for w in _SPEC_VERDICT_WORDS):
        return True
    return bool(
        re.search(r"超出|超过|高于|低于|大于|小于", t) and _RANGE_RE.search(t)
    )


def type_from_description(desc: str | None) -> str | None:
    """按文案内容推断类型；推断不出返回 ``None``（不猜）。

    只用于"过宽类型"的纠正与"无指称 user_rule"的类型回填 —— 不是通用的
    分类器，也不参与 LLM 已明确给出且未命中的情形。
    """
    t = str(desc or "")
    if not t.strip():
        return None
    for needles, ftype in _DESC_TYPE_SIGNALS:
        if all(n in t for n in needles):
            return ftype
    return None


# ── 垃圾桶类型按文案重分类（R102 / CR-29）─────────────────────────────────
#: 实测 `signature_time_anomaly` 被 LLM 当成"和签名有关的一切"（§3.1d）：同一类型
#: 下面混着姓名不一致、自我复核、缺日期、年份误读、记录先于 SOP 生效。
#: 按类型一刀切抑制会**静默漏识别**，所以要先按**文案**把它们送回各自的类型，
#: 剩下的才真是"签名时间的先后"（那一类由 CR-28 判）。
_TRASH_TYPES = frozenset({"signature_time_anomaly"})

#: 文案 → 具体类型（**顺序敏感**：先具体后笼统）。只在"垃圾桶类型"上生效。
_TRASH_RECLASS_SIGNALS: tuple[tuple[tuple[str, ...], str], ...] = (
    # 签名人身份不符
    (("姓名", "不一致"), "signature_mismatch"),
    (("姓名", "不同"), "signature_mismatch"),
    (("不同人",), "signature_mismatch"),
    (("非本人",), "signature_mismatch"),
    # 自我复核（同一人既操作又复核）
    (("自我复核",), "self_review"),
    (("自己复核",), "self_review"),
    (("同一人",), "self_review"),
    # 年份不可信（未来日期 / 相差 N 年）—— 结论落在 `suspicious_date`
    (("未来日期",), "suspicious_date"),
    (("相差", "年"), "suspicious_date"),
    (("超过", "年"), "suspicious_date"),
    # 记录先于文件生效 ⇒ 文件控制问题（§3.1d 表 p2 行）
    (("文件起草",), "doc_version"),
    (("文件批准",), "doc_version"),
    (("批准日期",), "doc_version"),
    # 缺日期
    (("缺失",), "completeness"),
    (("无日期",), "completeness"),
    (("未填",), "completeness"),
    (("空白",), "completeness"),
)


#: 签名语：出现在日期/角色词附近时，说明这一侧说的是"某人的签署日期"。
_SIGNATURE_WORD_RE = re.compile(r"签名|签字|签署|签批|签认")

#: 角色语：`operator` / `复核人` 这类**签署主体**词。R9a（规则层）的文案是
#: 「reviewer 杨月萍 签名时间(2025.06.04) 早于 operator 韩思萍(2025.06.21),
#: 复核/审批顺序异常」—— **只有左侧带"签名"**，右侧是裸的角色+姓名+时间，
#: 且以「复核/审批顺序异常」收尾。要求"两侧都带签名语"在结构上不可能满足
#: ⇒ 见 `is_signature_order_claim` 的非对称判定。
_ROLE_SIDE_RE = re.compile(
    r"复核人|复核员|复核者|复核|审核人|审核|检查人|检查者|检查员|"
    r"操作人|操作员|操作者|执行人|批准人|放行人|记录人|填表人|"
    r"转移人|接受人|接收人|质量保证|"
    r"operator|reviewer|draft|review|approver|supervisor|qa",
    re.IGNORECASE,
)

#: 关系词两侧各看多少字。实测文案的形态是「复核人签名日期（2025.06.04）早于
#: 检查人签名日期（2025.06.21）」—— 签名语离关系词 4~14 字；取 24 留余量，
#: 又不至于跨到隔壁分句（中文分句普遍在 20 字内结束）。
_SIG_ORDER_WINDOW = 24


def is_signature_order_claim(text: str) -> bool:
    """文案是否只是「两处签名日期的先后」这一类断言（CR-28 唯一覆盖的形态）。

    ⚠️ **本函数在 R102 从 `core/rules/llm_finding_guard.py` 上移到这里**，
    原因只有一个：CR-29（入库归一）也要用它，而 `finding_quality` 是**叶子模块**
    （只 import `re`），`llm_finding_guard` 反过来依赖 `core.rules.*` —— 留在原处
    会形成循环。上移后两边**共用这一份**，`llm_finding_guard` 保留
    `_is_signature_order_claim` 别名，调用点与测试不受影响。

    判定：找到**第一个**先后关系词，左右各取 24 字窗口；**至少一侧明确带签名语**，
    且另一侧是签名语或角色语，才算"两处签署时间的先后"。

    ⚠️ 为什么不能只看 type：实测 28 条 `signature_time_anomaly` 里，同一类型被
    LLM 用来表达「签名姓名不一致」「签名时间缺失」「记录发放日早于文件起草日」
    「接受人签名晚于清洗日 10 年（年份写错）」—— 后四类都是真缺陷。
    按类型抑制 = 静默漏识别。

    ⚠️ 为什么不要求"两侧都有日期字面"：p7 原文是
    「复核人签名日期早于检查人签名日期。」——**一个日期都没有**，
    但它恰恰就是用户裁定的那一条。所以锚点只能是签名语，不是日期。

    ⚠️ **非对称判定（R98 补正）**：旧实现要求两侧**都**含签名语，于是 R9a 的
    规则文案（右侧只有 `operator` + 姓名 + 时间，收尾是「复核/审批顺序异常」）
    永远匹配不到 ⇒ 用户已裁定的"签名先后不算缺陷"在规则层**静默失效**。
    一侧有签名语、另一侧是角色语，语义上仍然是"两个人的签署时间"⇒ 计入。
    反向控制：另一侧是「生产日期」「清洗日」「设备校验有效期」时**不**计入。

    ⚠️ **跨年的一对也抑制**（曾有"跨年放行"的版本，已撤销）。理由不是"先后不判定"
    这么笼统，而是**原页复核**：p8 页面上根本没有 2015（复核人写的是 2025.06.30），
    p27 页面上也没有 2015 —— 跨年只可能是 OCR 年份误读，不是真缺陷。
    年份可信度由 `suspicious_date` 独立判定（CR-33 会进一步收紧）。
    """
    if not text:
        return False
    m = re.search(
        r"晚于|迟于|早于|先于|after|later\s+than|before|earlier\s+than",
        text, re.IGNORECASE,
    )
    if not m:
        return False
    left = text[max(0, m.start() - _SIG_ORDER_WINDOW): m.start()]
    right = text[m.end(): m.end() + _SIG_ORDER_WINDOW]
    left_sig = bool(_SIGNATURE_WORD_RE.search(left))
    right_sig = bool(_SIGNATURE_WORD_RE.search(right))
    left_role = bool(_ROLE_SIDE_RE.search(left))
    right_role = bool(_ROLE_SIDE_RE.search(right))
    if left_sig and right_sig:
        return True
    # 非对称：一侧说"签名"，另一侧是签署主体（角色词）
    if left_sig and right_role:
        return True
    if right_sig and left_role:
        return True
    return False


def _reclassify_trash_type(f: dict) -> str | None:
    """就地重分类"垃圾桶类型"；返回被替换掉的原始 type（未改写返回 None）。

    **先后断言优先**：文案如果本身就是"两处签名日期的先后"，保持原类型不动 ——
    否则 p18 那种「签名日期（2025.04.21）晚于复核者签名日期（无日期）」会因为
    句子里顺带出现"无日期"被改成 `completeness`，**换了个说法说同一件事**，
    而"签名日期先后"这一族在复核页上有专门的解释文案（R111 起不再被抑制）。
    """
    raw = str(f.get("type") or "").strip().lower()
    if raw not in _TRASH_TYPES:
        return None
    desc = str(f.get("description") or "")
    if not desc.strip():
        return None
    if is_signature_order_claim(desc):
        return None  # 真·签名先后 —— 保持原类型，别改判成"信息缺失"
    for needles, ftype in _TRASH_RECLASS_SIGNALS:
        if all(n in desc for n in needles):
            if ftype == raw:
                return None
            f["type"] = ftype
            return raw
    return None


def _repair_overbroad_type(f: dict) -> str | None:
    """就地纠正过宽 type；返回被替换掉的原始 type（未改写返回 None）。"""
    raw = str(f.get("type") or "").strip().lower()
    if raw not in _OVERBROAD_TYPES:
        return None
    desc = str(f.get("description") or "")
    if raw == "param_out_of_spec" and is_spec_verdict(desc):
        return None  # 文案确实在断言超差 —— 类型没错
    fixed = type_from_description(desc)
    if not fixed or fixed == raw:
        return None
    f["type"] = fixed
    return raw


def normalize_finding(f: dict) -> tuple[str, str | None]:
    """写入期类型归一（R95 / R102）：按文案纠正，再走白名单归一。

    顺序：**垃圾桶类型重分类（CR-29）→ 过宽类型纠正（R95）→ 白名单归一**。
    前两步互斥（`signature_time_anomaly` 不在 `_OVERBROAD_TYPES`，过宽类型也不在
    `_TRASH_TYPES`），所以用 `if None` 串起来即可，不存在"改两次"的链。

    Returns:
        ``(canonical_type, raw_type)`` —— ``raw_type`` 是需要落库留痕的
        **原始** type（未改写时 ``None``，与 ``findings.raw_type`` 语义一致）。
    """
    if not isinstance(f, dict):
        return UNCATEGORIZED, None
    original = f.get("type")
    repaired_from = _reclassify_trash_type(f)
    if repaired_from is None:
        repaired_from = _repair_overbroad_type(f)
    canonical = normalize_finding_type(f.get("type"))
    raw = repaired_from if repaired_from is not None else (
        original if canonical != str(original or "").strip().lower() else None
    )
    return canonical, raw


def is_canonical(raw: str | None) -> bool:
    """原始 type 是否已在白名单内（无需归一）。

    ⚠️ 这是"是否规范类型"的**唯一判定点**（B3-4）：`normalize_finding_type`
    的第一步必须经由这里，不要在调用方内联 ``x in CANONICAL_TYPES``。
    """
    return bool(raw) and str(raw).strip().lower() in CANONICAL_TYPES
