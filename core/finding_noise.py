"""finding 降噪（M2 + R1）—— 可度量、可审计、不丢信息。

本模块治理**两类**不同的噪声，各有独立的聚合粒度：

R1 自指元噪声（`reduce_self_referential_noise`）
------------------------------------------------
讲的是"工具看不清"，不是"记录有问题"：`handwritten`（"本页含 N 条手写内容"）
与 `整体识别置信度较低`。真实 51 页轮次实测 72/442 = **16%**。它们是**文档属性**，
故整份文档聚合为 1 条（携带条数与完整页清单）。

completeness 结构性缺失（`reduce_completeness_noise`）
------------------------------------------------------
真实 51 页 job 的 784 条 findings 中 **completeness 占 678 条（86.5%）**，其中
525 条为 warning。最小复现：一个"干净页"（编号连续/时间有序/操作复核齐全）
仍产出 `completeness[info] 缺少 QA 签名`。复核界面被同质条目淹没，真正的异常
（批号不一致、时间倒序、参数越界等 ~100 条）被埋没。

两条治理策略（保守、可解释、可度量）
------------------------------------
1. **抽取不确定降级**：结构性缺失中依赖 OCR 抽取的项（`time=空`）若发生在
   **带 OCR 完整性告警的页**上，多半是"没抽出来"而非"记录没写" —— 由
   warning 降为 info 并打 `extraction_uncertain`。这是把"机器没读到"与
   "真的缺失"分开，避免把抽取缺陷当 GMP 违规报。
2. **文档级聚合**：同一类结构性缺失若**既多又广**（条数 ≥ min_group 且涉及
   页数 ≥ total_pages × min_page_ratio），它反映的是**整份记录的模板属性**，
   而非逐页异常 → 折叠为 1 条摘要（携带完整页清单），其余逐条删除。

不做的事
--------
- 不改非目标类型的 finding（高价值信号原样保留）。
- 不删除信息：摘要条携带 `page_list` 与条数，逐页可追溯。
- 阈值是**显式参数**（可测、可调），不写死在逻辑里。

与 `docs/FINDING_GROUND_TRUTH.json` 的 `noise_types=[completeness]` 对齐：
聚合后噪声 KPI 应显著下降，而 `scripts/eval_findings.py` 的 P/R/F1 不应下降。
"""
from __future__ import annotations

import math
import re
from datetime import datetime

from core.rules.finding_aggregate import (
    AGG_CAUSE,
    AGG_CAUSE_KEY_MARKER_LOST,
    CAUSE_KEY_PARAM_UNVERIFIED,
)

# 结构性缺失的机器可读标记（来自 core/rules/rule_doc.py 的 ocr_text）。
# tests/unit/test_finding_noise.py 锁定该契约：rule_doc 一旦改标记，测试立即失败。
MARKER_TIME = "time=空"
MARKER_OPERATOR = "operator=空"
MARKER_REVIEWER = "reviewer=空"
MARKER_QA = "qa=空"
STRUCTURAL_MARKERS: tuple[str, ...] = (
    MARKER_TIME, MARKER_OPERATOR, MARKER_REVIEWER, MARKER_QA,
)

# 依赖 OCR 抽取的 kind：抽取失败 ≠ 记录缺失，故可降级。
EXTRACTION_KINDS: frozenset[str] = frozenset({"time"})

# 可按"整份文档聚合"的其他类型（非结构性缺失，但同样会海量重复）。
# spec_unverifiable：实测值与规格单位/量纲不一致且无换算规则 —— 逐页报会
# 淹没真正的越界项，聚合为一条更利于复核。
AGGREGATABLE_TYPES: frozenset[str] = frozenset({"spec_unverifiable"})

#: 见 `noise_group_key`：关键参数证据点必须逐条可见（0-85）。
_NO_NOISE_CAUSES: frozenset[str] = frozenset({
    CAUSE_KEY_PARAM_UNVERIFIED, AGG_CAUSE_KEY_MARKER_LOST,
})

# 摘要条目展示的页清单上限（描述文案里的样例）。
_PAGE_SAMPLE = 12


# ---------------------------------------------------------------------------
# R1 自指元噪声：讲的是"工具看不清"，不是"记录有问题"
# ---------------------------------------------------------------------------
# 定位依据（真实 51 页轮次实测）：`handwritten` 65 条 + `整体识别置信度较低`
# 7 条 = 72 条（占 442 条的 16%），文案分别是"本页含 N 条手写内容…请人工核对"
# 与"整体识别置信度较低…建议人工核对 OCR 结果"。对 QA 复核员这是纯噪声
# （"这里有手写"人眼一秒可见），却**计入 finding 计数**，把真正的异常淹没。
#
# 治理：整份文档聚合成 1 条（携带完整页清单与条数），信息不丢失。
# 这些类型是**工具能力陈述**，不是记录缺陷 —— 与结构缺失（time/operator/…）
# 分开治理，因为聚合粒度不同（前者是文档属性，后者有 kind 细分）。
SELF_REFERENTIAL_TYPES: frozenset[str] = frozenset({"handwritten"})
# `completeness` 里的自指子类：由 R8 产出，文案固定（`rule_doc.py:370`）。
# 一旦该文案改动，`test_finding_noise.py` 的自指契约用例立即失败。
_SELF_REF_MARKERS: tuple[str, ...] = ("整体识别置信度较低",)
# 少于此条数不聚合（1 条不构成噪声，原样保留）。
_SELF_REF_MIN = 2

_SELF_REF_LABEL = {
    "handwritten": "含手写内容（手写体 OCR 易误读）",
    "ocr_confidence": "整体识别置信度较低",
}


def self_referential_kind(finding: dict) -> str | None:
    """识别"自指元噪声"条目的分组键；None = 不是自指噪声。"""
    ftype = finding.get("type") or ""
    if ftype in SELF_REFERENTIAL_TYPES:
        return ftype
    if ftype == "completeness":
        desc = finding.get("description") or ""
        if any(m in desc for m in _SELF_REF_MARKERS):
            return "ocr_confidence"
    return None


def _self_ref_summary(kind: str, items: list[dict]) -> dict:
    """构造文档级自指噪声摘要（保留条数与页清单 —— 信息不丢失）。"""
    pages = sorted({p for f in items if (p := f.get("page")) is not None})
    label = _SELF_REF_LABEL.get(kind, kind)
    sample = "、".join(str(p) for p in pages[:_PAGE_SAMPLE])
    more = f" 等 {len(pages)} 页" if len(pages) > _PAGE_SAMPLE else ""
    return {
        "page": pages[0] if pages else 1,
        "type": kind if kind in SELF_REFERENTIAL_TYPES else "completeness",
        "severity": "info",
        "description": (
            f"全份记录共 {len(items)} 处「{label}」提示（涉及 {len(pages)} 页："
            f"第 {sample} 页{more}）。这是**工具可读性**提示（手写体/低置信度），"
            f"不计为记录缺陷；如需确认请对照 PDF 原页。"
            f"已聚合为一条供整体参考，逐页明细见附加信息。"
        ),
        "ocr_text": f"aggregated kind={kind} count={len(items)} pages={pages}",
        "operator": "",
        "source": "rule",
        "aggregated": True,
        "page_list": pages,
        # scope=document + readability：复核页据此把它放进"全份记录"区、
        # 显示"可读性提示"徽标，而不是挂在第 5 页的"本页问题"里。
        "aggregate_meta": _aggregate_meta(
            kind, items, pages, len(items), scope="document", readability=True),
    }


def reduce_self_referential_noise(
    findings: list[dict],
    *,
    min_group: int = _SELF_REF_MIN,
) -> tuple[list[dict], dict]:
    """把自指元噪声聚合为文档级摘要（R1）。

    Args:
        findings: 规则/LLM 产出的 finding 列表（原地不修改）。
        min_group: 触发聚合的最小条数（低于此值原样保留 —— 1 条不是噪声）。

    Returns:
        (kept, report)。report 的 `aggregated` 给出每类的条数与页清单，
        供审计回答"为什么这几百条变成了几条"。
    """
    kept: list[dict] = []
    groups: dict[str, list[dict]] = {}
    for f in findings:
        kind = self_referential_kind(f)
        if kind is None:
            kept.append(f)
        else:
            groups.setdefault(kind, []).append(f)

    aggregated: dict[str, dict] = {}
    for kind in sorted(groups):
        items = groups[kind]
        if len(items) < max(2, min_group):
            kept.extend(items)
            continue
        summary = _self_ref_summary(kind, items)
        kept.append(summary)
        aggregated[kind] = {
            "count": len(items),
            "pages": summary["page_list"],
        }

    report = {
        "aggregated": aggregated,
        "aggregated_total": sum(v["count"] for v in aggregated.values()),
        "kept": len(kept),
    }
    return kept, report


def structural_kind(finding: dict) -> str | None:
    """识别"结构性缺失"completeness 条目的 kind（time/operator/reviewer/qa）。"""
    if (finding.get("type") or "") != "completeness":
        return None
    txt = finding.get("ocr_text") or ""
    for marker in STRUCTURAL_MARKERS:
        if marker in txt:
            return marker.split("=", 1)[0]
    return None


# ---------------------------------------------------------------------------
# W1：模板级完整性家族（LLM 通道与规则通道共用的唯一分组轴）
# ---------------------------------------------------------------------------
# 背景（r15 同 run 实测）：主清单 83 条 completeness 中，规则 time=空 29 条，
# LLM 通道 44 条（签名/签名日期 24、空白字段 9、缺年份 5、版本号 1 等）。
# 旧 `noise_group_key` 只认 `time=空` 等结构标记 ⇒ LLM 那 44 条**永不聚合**。
#
# 设计原则：
# - **白名单**：只有明确属于模板/页眉/签名栏这类"每页同构"的家族才聚合；
#   参数读数空白、勾选不可判读等高价值条目一律不归类（family=None）。
# - **不改判定**：家族只决定"怎么展示"，不改变 severity/结论/是否核对。
# - 家族键复用既有 time/operator/reviewer/qa，保证历史报告与测试口径不变。
FAMILY_SIGNATURE = "signature"
FAMILY_SIGNATURE_DATE = "signature_date"
FAMILY_VERSION = "missing_version"
FAMILY_PRODUCTION_DATE = "missing_production_date"
FAMILY_YEAR = "missing_year"
FAMILY_BLANK_ROW = "blank_row"
#: 2026-11-24：**展示族**（不是新判定）。签名角色与日期子类各自只有 3-7 条，
#: 单族永远到不了 8 条/8 页的整单门槛，于是 33 条 completeness 逐页铺卡。
#: 按复核员真正关心的四类收敛：签名缺失、日期缺失、行政字段空白、空白行。
FAMILY_DATE = "date"
FAMILY_FIELD_BLANK = "field_blank"

#: 参与 completeness 聚合的全部家族（time/operator/reviewer/qa + 上述）。
COMPLETENESS_FAMILIES: frozenset[str] = frozenset({
    "time", "operator", "reviewer", "qa",
    FAMILY_SIGNATURE, FAMILY_SIGNATURE_DATE, FAMILY_VERSION,
    FAMILY_PRODUCTION_DATE, FAMILY_YEAR, FAMILY_BLANK_ROW,
    FAMILY_DATE, FAMILY_FIELD_BLANK,
})

#: 细粒度家族 → 展示族。**只改展示粒度，不改判定与严重度**；成员原文、
#: 页码、原家族描述全部保留在 `aggregate_meta.members` 里。
_AGGREGATION_FAMILY: dict[str, str] = {
    "operator": FAMILY_SIGNATURE,
    "reviewer": FAMILY_SIGNATURE,
    "qa": FAMILY_SIGNATURE,
    FAMILY_SIGNATURE: FAMILY_SIGNATURE,
    FAMILY_SIGNATURE_DATE: FAMILY_DATE,
    FAMILY_YEAR: FAMILY_DATE,
    FAMILY_PRODUCTION_DATE: FAMILY_DATE,
    FAMILY_BLANK_ROW: FAMILY_BLANK_ROW,
    # 版本号是**页眉行政字段**，与批号/批准人同属"每页同构、缺了不影响参数
    # 判定"。此前单独成族（missing_version）要走 8 条/8 页门槛，51 页真实
    # 语料里只有 2 条（且另两轮 OCR 措辞不同就完全落空）⇒ 同语义条目因措辞
    # 漂移而分裂。并入行政字段族后，判据仍由 `completeness_family` 产出
    # （细粒度 kind 保留在成员原文与审计里），只改展示与门槛。
    FAMILY_VERSION: FAMILY_FIELD_BLANK,
    FAMILY_FIELD_BLANK: FAMILY_FIELD_BLANK,
    "time": "time",
}

#: 展示族的门槛**上限**（只能放宽，不能收紧）。签名族沿用全局门槛；日期族
#: 在 51 页实测 6-8 条/6-8 页，沿用 8/8 会继续散落；行政字段空白本身比签名
#: 少，门槛 5 条/3 页（白名单保证不会吞参数读数）。文档很小时全局门槛已经
#: 很低，取 `min` 保证不会反过来抬高。
_FAMILY_MIN_GROUP_CAP: dict[str, int] = {
    FAMILY_DATE: 6,
    FAMILY_FIELD_BLANK: 5,
    FAMILY_BLANK_ROW: 3,
}
_FAMILY_MIN_PAGES_CAP: dict[str, int] = {
    FAMILY_DATE: 5,
    FAMILY_FIELD_BLANK: 3,
    FAMILY_BLANK_ROW: 3,
}

_SIGNATURE_WORDS = ("签名", "签字", "签署", "签章")
_ROLE_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("reviewer", ("复核者", "复核人", "复查人")),
    ("operator", ("操作者", "操作人", "执行人")),
    ("qa", ("QA", "QC", "批准人", "放行人")),
    # 负责人/工艺员不是固定角色，但确实是签名栏；归泛签名族，避免
    # 「负责人姓名缺失」这类没有「签名」二字的描述落到 family=None。
    (FAMILY_SIGNATURE, ("负责人", "工艺员", "检查人")),
)
# ⚠️ 不要复用文件后段文档级事实的 `_MISSING_WORDS`（那是更窄的词表，
# 模块加载时同名赋值会覆盖本表 —— 首次实现就踩过：签名缺失全被判 None）。
_SIGNATURE_DEFECT_WORDS = (
    "为空", "空白", "缺失", "未填写", "未签名", "无签名", "未签",
    "缺少", "未能识别", "不完整", "未识别到", "未提供", "留空",
    # 2026-11-24：真实 LLM 文案大量用「没有签名姓名」「只识别到日期，
    # 没有签名」。缺这个词会让 5 条签名缺失落到 family=None（p12/p29-p32）。
    "没有",
)
#: 「有签名栏/有日期，但没有姓名」—— 这是**签名缺失**，不是签名缺日期。
#: 必须先于 `_SIGNATURE_DATE_RE` 判定：p30「QC批准人签名栏仅有日期，缺少
#: 批准人姓名」按日期族聚合会掩盖真正缺的是人。
_SIGNATURE_NAME_MISSING_RE = re.compile(
    r"(?:姓名|签名人|签字人)[^。；;]{0,12}(?:缺失|缺少|为空|空白|未填|未签|无)"
    r"|(?:缺少|缺失|没有|无|未见|未识别到)[^。；;]{0,12}(?:姓名|签名人|签字人)"
    r"|(?:只识别到|仅有|只有)[^。；;]{0,16}(?:日期|时间)[^。；;]{0,16}"
    r"(?:没有|无|缺少|未识别到)[^。；;]{0,8}(?:姓名|签名)"
)

#: 高价值、不得折叠的证据形态。勾选矛盾/数据错位/参数读数空白必须逐条
#: 对照原页；把它们卷进签名或字段摘要等于隐藏最需要人看的证据。
_NON_AGGREGATABLE_WORDS: tuple[str, ...] = (
    "勾选", "复选框", "打勾", "错位", "错乱", "粘连", "串行", "重叠",
    "偏移", "格式异常", "顺序颠倒",
    # 同一人自签自核是实质冲突，不是模板缺口；折叠会把它藏进签名摘要。
    "同一人", "自检自核", "职责分离", "异常值",
)

#: 参数/测量类词。出现即不参与字段空白聚合（pH、压力、鉴别结果等）。
_HIGH_VALUE_FIELD_WORDS: tuple[str, ...] = (
    "pH", "PH", "压力", "温度", "鉴别", "读数", "测量", "参数",
    "用量", "重量", "体积", "浓度", "转速", "树脂使用次数", "效价",
    "水分", "含量", "收率", "纯度",
)

#: 行政/模板字段白名单（只收「每页同构、缺了不影响参数判定」的字段）。
#: 批号只在「空白/缺失」时归类；「批号不一致」是实质冲突，不含空白词，不会进来。
_FIELD_BLANK_FIELDS: tuple[str, ...] = (
    "批号", "上批产品", "批准人", "发现问题", "报告人",
    "处理措施", "处理人", "产品质量评价", "异常处理", "偏差处理",
)
_FIELD_BLANK_DEFECT_WORDS: tuple[str, ...] = (
    "为空", "空白", "缺失", "未填写", "未填", "未见", "未识别到",
    "缺少", "无内容", "留空",
)
# 签名缺日期：必须出现"签名…日期/时间…缺失"或"缺少签名日期"这类**同句**
# 短语。不能用"描述里同时有签名和日期"来判定 —— 真实 p4 的日期已填，
# 缺的是姓名，宽判会把"姓名缺失"误归为"签名缺日期"。
_SIGNATURE_DATE_RE = re.compile(
    r"(?:签名|签字|签署)[^。；;]{0,24}(?:日期|时间)[^。；;]{0,16}"
    r"(?:未填|未写|为空|空白|缺失|缺少|无|留空|未提供|未注明)"
    r"|(?:未填写|未提供|缺少|无|未注明|留空)[^。；;]{0,10}(?:签名)?(?:日期|时间)"
)
_YEAR_MISSING_RE = re.compile(
    r"缺少年份|无年份|未注明年份|年份信息(?:缺失|缺少)|缺少日期信息"
)
_BLANK_ROW_WORDS = ("空白行", "空行", "未用行")


def completeness_family(finding: dict) -> str | None:
    """模板级 completeness 家族；None = 不参与整单/同页聚合。

    只处理 ``type=completeness``。关键参数/参数越界/批号矛盾等由调用方或
    本函数的早退分支排除；证据不足（unreadable）**仍可归类**，由摘要继承
    强度后继续走核对集。返回键与旧 ``structural_kind`` 兼容（time/…），
    新增家族见 ``COMPLETENESS_FAMILIES``。
    """
    if (finding.get("type") or "") != "completeness":
        return None
    # 已聚合的摘要不得再次聚合（双重折叠会把"全份记录共 N 处"再算一轮）。
    if finding.get("aggregated"):
        return None
    # 高价值信号永不折叠：关键参数证据点、critical。
    if finding.get(AGG_CAUSE) in _NO_NOISE_CAUSES:
        return None
    if str(finding.get("severity") or "") == "critical":
        return None
    # ⚠️ 不在此排除 evidence_strength=unreadable：B12-2 的契约是"证据不足
    # 条目也可聚合，摘要继承一致强度后仍进核对集"。若在这里早退，8 条
    # unreadable 签名缺失会散落成 8 条噪声，反而破坏既有分流。

    structural = structural_kind(finding)
    if structural is not None:
        return structural

    desc = str(finding.get("description") or "")
    if not desc:
        return None
    # 勾选矛盾/数据错位/参数读数：高价值证据，逐条对照原页，绝不折叠。
    if any(w in desc for w in _NON_AGGREGATABLE_WORDS):
        return None
    if any(w in desc for w in _HIGH_VALUE_FIELD_WORDS):
        return None
    if any(w in desc for w in _BLANK_ROW_WORDS):
        return FAMILY_BLANK_ROW
    # 设备/设施的「确认栏」「确认标记」不是人员签名。51 页实测 p3：「关键设备
    # 清单中所有设备的'确认'栏均为空白，缺少确认人签名或确认标记」被归入签名
    # 族，与 25 条人员签名缺失同卡 ⇒ 复核员会以为缺的是签名人。不归类 ⇒ 保留
    # 逐条卡片对照原页（不折叠高价值证据，符合本函数既有取向）。
    if "设备" in desc and ("确认栏" in desc or "确认标记" in desc):
        return None
    if _YEAR_MISSING_RE.search(desc):
        return FAMILY_YEAR
    if "版本号" in desc and any(w in desc for w in _SIGNATURE_DEFECT_WORDS):
        return FAMILY_VERSION
    # 只认"生产日期/批次信息"字段本身缺失；"疑似为批号而非用量值"是读数
    # 语义问题，不是页眉字段缺失，不能归入本家族。
    if "生产日期" in desc and any(w in desc for w in ("缺失", "缺少", "未见", "未填写")):
        return FAMILY_PRODUCTION_DATE
    if "批次信息" in desc and any(w in desc for w in ("缺失", "缺少", "未见", "未填写")):
        return FAMILY_PRODUCTION_DATE

    # 「有签名栏/有日期，但没有姓名」是签名缺失，不是签名缺日期。
    # 必须先于 `_SIGNATURE_DATE_RE`：否则 p30「签名栏仅有日期，缺少批准人
    # 姓名」会被归入日期族，真正缺的人被摘要掩盖。
    name_missing = bool(_SIGNATURE_NAME_MISSING_RE.search(desc))

    # 签名缺日期（必须先于角色签名判定：p8/p18/p46 都是"签名栏存在但无日期"）。
    if not name_missing and _SIGNATURE_DATE_RE.search(desc):
        return FAMILY_SIGNATURE_DATE

    has_signature_context = (
        any(w in desc for w in _SIGNATURE_WORDS)
        or ("姓名" in desc and any(r in desc for _, words in _ROLE_WORDS for r in words))
    )
    if has_signature_context:
        # `name_missing` 本身就是缺陷证据（真实 p39：签名栏均无操作者或
        # 负责人姓名 —— 只有裸「无」，不在 `_SIGNATURE_DEFECT_WORDS` 里）。
        if (not name_missing
                and not any(w in desc for w in _SIGNATURE_DEFECT_WORDS)
                and "不完整" not in desc):
            return None
        roles = [
            key for key, words in _ROLE_WORDS
            if any(w in desc for w in words)
        ]
        if len(roles) == 1:
            return roles[0]
        # 同一条描述同时涉及多个角色（如"操作者和复核者签名栏均为空白"）⇒ 泛签名
        # 家族，避免把两个人混进"未识别到复核人签名"的摘要里。
        return FAMILY_SIGNATURE

    # 行政/模板字段空白（批号、批准人、发现问题/处理措施等）。
    # 白名单 + 空白词双命中才归类；参数读数已在上方 `_HIGH_VALUE_FIELD_WORDS`
    # 早退，不会被这张摘要吞掉。
    if (any(f in desc for f in _FIELD_BLANK_FIELDS)
            and any(w in desc for w in _FIELD_BLANK_DEFECT_WORDS)):
        return FAMILY_FIELD_BLANK
    return None


def _aggregation_family_name(family: str) -> str:
    """细粒度家族 → 展示族（纯查表，不做二次判定）。"""
    return _AGGREGATION_FAMILY.get(family, family)


def aggregation_family(finding: dict) -> str | None:
    """该 finding 在摘要卡里归属的**展示族**；None = 不参与聚合。

    与 `completeness_family` 的分工：后者保留角色/日期子类的细粒度判定
    （供测试、审计与成员原文使用），本函数只决定"合并到哪张卡"。
    """
    family = completeness_family(finding)
    if family is None:
        return None
    return _aggregation_family_name(family)


def _family_thresholds(
    family: str, *, min_group: int, min_pages: int,
) -> tuple[int, int]:
    """展示族的条数/页数门槛（族上限只放宽，不收紧调用方参数）。"""
    return (
        min(min_group, _FAMILY_MIN_GROUP_CAP.get(family, min_group)),
        min(min_pages, _FAMILY_MIN_PAGES_CAP.get(family, min_pages)),
    )


def noise_group_key(finding: dict) -> str | None:
    """该 finding 归属的降噪分组键；None = 不参与降噪（高价值信号原样保留）。

    结构性缺失按 kind 细分（time/qa/...）；其余可聚合类型按 type 归组。

    ⚠️ 关键参数类（`key_param_unverified` / `key_marker_lost`）**永不聚合**：
    它们是"逐条都要人工对照原页"的证据点，不是模板级共性噪声。实测 0-85：
    p6 的「中和后 pH」提示与 33 条「单位不一致」同属 spec_unverifiable，
    被文档级摘要整组吞掉 ⇒ 复核员看不到最致命的那一条。
    """
    if finding.get(AGG_CAUSE) in _NO_NOISE_CAUSES:
        return None
    family = completeness_family(finding)
    if family is not None:
        return family
    ftype = finding.get("type") or ""
    return ftype if ftype in AGGREGATABLE_TYPES else None


def is_extraction_uncertain(finding: dict, page_flagged: bool) -> bool:
    """N2：该条目的"缺失"可能只是 OCR 没抽到（抽取存疑）。

    与 ``reduce_completeness_noise`` 的写入期降级共用同一判据：
    依赖抽取的 completeness 家族（EXTRACTION_KINDS）落在 OCR 不完整页上。
    写入期把 ``extraction_uncertain`` 放进内存 dict，但 findings 表没有该列
    （读时推导，同 region_ref 先例）—— 读路径靠本函数重建，判据演进时
    旧 job 自动跟进，无需迁移。
    """
    if finding.get("extraction_uncertain"):
        return True
    return page_flagged and completeness_family(finding) in EXTRACTION_KINDS


def reduce_completeness_noise(
    findings: list[dict],
    *,
    flagged_pages: set[int] | None = None,
    total_pages: int | None = None,
    min_group: int = 8,
    min_page_ratio: float = 0.15,
    min_pages: int = 3,
    min_page_group: int = 2,
) -> tuple[list[dict], dict]:
    """对 completeness 模板级缺口做降级 + 同页合并 + 整单聚合。

    三级处理（保守程度从高到低）：

    1. **抽取不确定降级**：`time=空` 且页面带 OCR 告警 → warning 降 info。
    2. **整单聚合**：同一家族条数 ≥ ``min_group`` 且覆盖页数 ≥
       ``max(min_pages, ceil(total_pages × min_page_ratio))``。门槛同时要求
       条数与广度，且页数下限 3 —— 2 页各 1 条的签名缺失不是模板噪声。
    3. **同页合并**：未达整单门槛、但同一页同一家族 ≥ ``min_page_group`` 条
       （r15 实测 p45 缺年份 4 条、p39 勾选 4 条）→ 合并为一条页级摘要。

    只有 ``aggregation_family`` 白名单内的条目参与；细粒度 family 仍用于
    降级与成员原文，合并到哪张卡由展示族（签名/日期/字段空白/空白行）决定。
    关键参数、参数越界、critical、勾选/数据错位、证据不足（unreadable）中的
    高价值项一律原样保留。

    Returns:
        (kept, report)。report 含 downgraded / aggregated（整单）/
        page_merged（同页）/ per-kind 计数，供审计与测试断言。
    """
    flagged = set(flagged_pages or ())
    kept: list[dict] = []
    families: dict[str, list[dict]] = {}
    other_groups: dict[str, list[dict]] = {}
    downgraded = 0

    for f in findings:
        family = completeness_family(f)
        if family is not None:
            # 策略 1：抽取依赖项 + OCR 告警页 → 降级为 info（不删）。
            # 判据与读路径 is_extraction_uncertain 共享（N2：同一判定两处用）。
            if f.get("severity") == "warning" \
                    and is_extraction_uncertain(f, f.get("page") in flagged):
                f = {**f, "severity": "info", "extraction_uncertain": True}
                downgraded += 1
            # 细粒度家族只用于判定，摘要按展示族合并（签名/日期/字段/空白行）。
            families.setdefault(_aggregation_family_name(family), []).append(f)
            continue
        # 非 completeness 的旧聚合通道（spec_unverifiable）保持原口径。
        key = noise_group_key(f)
        if key is None:
            kept.append(f)
        else:
            other_groups.setdefault(key, []).append(f)

    pages_seen = {f.get("page") for f in findings if f.get("page") is not None}
    denom = total_pages if total_pages else max(1, len(pages_seen))

    aggregated: dict[str, dict] = {}
    page_merged: dict[str, dict[int, int]] = {}
    for family in sorted(families):
        items = families[family]
        pages = sorted({p for f in items if (p := f.get("page")) is not None})
        page_floor = max(min_pages, math.ceil(denom * min_page_ratio))
        group_min, group_pages = _family_thresholds(
            family, min_group=min_group, min_pages=page_floor,
        )
        if len(items) >= group_min and len(pages) >= group_pages:
            summary = _summary_for(
                family, len(items), pages,
                evidence_strength=_shared_evidence_strength(items),
                members=items,
            )
            kept.append(summary)
            aggregated[family] = {
                "count": len(items),
                "pages": pages,
                "summary": summary,
            }
            continue
        # 未达整单门槛 → 同页同家族重复合并（p45/p39 类）。
        by_page: dict[int, list[dict]] = {}
        for f in items:
            page = f.get("page")
            if page is None:
                kept.append(f)
            else:
                by_page.setdefault(int(page), []).append(f)
        for page in sorted(by_page):
            page_items = by_page[page]
            if len(page_items) >= min_page_group:
                page_merged.setdefault(family, {})[page] = len(page_items)
                kept.append(_page_summary_for(
                    family, page, page_items,
                    evidence_strength=_shared_evidence_strength(page_items),
                ))
            else:
                kept.extend(page_items)

    # spec_unverifiable：沿用既有"条数 + 页覆盖率"口径，不要求页数下限
    # （该类聚合是历史契约，改门槛会改变既有报告的条目数）。
    for kind in sorted(other_groups):
        items = other_groups[kind]
        pages = sorted({p for f in items if (p := f.get("page")) is not None})
        pervasive = len(items) >= min_group and len(pages) >= max(
            1, denom * min_page_ratio
        )
        if pervasive:
            summary = _summary_for(
                kind, len(items), pages,
                evidence_strength=_shared_evidence_strength(items),
                members=items,
            )
            kept.append(summary)
            aggregated[kind] = {
                "count": len(items),
                "pages": pages,
                "summary": summary,
            }
        else:
            kept.extend(items)

    report = {
        "downgraded_extraction_uncertain": downgraded,
        "aggregated": aggregated,
        "page_merged": page_merged,
        "aggregated_total": sum(v["count"] for v in aggregated.values()),
        "kept": len(kept),
    }
    return kept, report


#: 聚合摘要里的**类目名**。⚠️ 只用于显示 —— 匹配靠 `STRUCTURAL_MARKERS`
#: 命中的 `ocr_text`（`operator=空` 等），改这里的字串**不会**影响聚合。
#: R95/A7：措辞与明细行对齐（「未识别到…」而非「缺少…」）。明细行说"缺失"、
#: 摘要说"缺少"，等于把 OCR 漏识别写成记录缺陷 —— 用户会去改一份本来合规的记录。
_KIND_LABEL = {
    "time": "未识别到执行时间记录",
    "operator": "未识别到操作人签名",
    "reviewer": "未识别到复核人签名",
    "qa": "未识别到 QA/批准签名",
    FAMILY_SIGNATURE: "未识别到签名（含姓名）",
    FAMILY_SIGNATURE_DATE: "未识别到签名日期",
    FAMILY_VERSION: "缺少文件版本号/版本信息",
    FAMILY_PRODUCTION_DATE: "缺少生产日期/批次页眉信息",
    FAMILY_YEAR: "日期/时间读数缺少年份或日期",
    FAMILY_BLANK_ROW: "表格存在空白行/未用行",
    FAMILY_DATE: "日期信息缺失（签名日期/生产日期/年份）",
    FAMILY_FIELD_BLANK: "行政/模板字段空白（版本号、批号、批准人、异常处理等）",
    "spec_unverifiable": "实测值与规格单位不一致且无换算规则",
}

# 结构性缺失的 kind 属于 completeness 类型；其余分组键即其 type。
_STRUCTURAL_KINDS = frozenset({"time", "operator", "reviewer", "qa"})

#: 聚合摘要最多保留多少条成员明细（防止一条摘要撑爆单行）。
_MEMBER_LIMIT = 200


def _aggregate_meta(kind: str, items: list[dict], pages: list[int],
                    count: int, *, scope: str = "document",
                    readability: bool = False) -> dict:
    """构造可展开的成员明细（家族/条数/页清单/每页条数/成员原文）。

    折叠不等于删除：摘要卡片本身只给整体数字，复核员展开后仍能看到
    每一条来自哪一页、原文是什么。``count`` 与 ``len(members)`` 可能不等
    （超过 ``_MEMBER_LIMIT`` 时截断），用 ``members_truncated`` 显式标注。

    ``scope`` 决定这条摘要的归属面（``document`` = 全份记录，``page`` = 同页
    合并）。复核页据此把文档级摘要从"本页问题清单"里拆出去 —— 否则一条
    「全份记录共 68 处」会挂在某个具体页号下，读者会以为这 68 处都在这一页。
    ``readability`` 标记"工具可读性"提示（手写/勾选未识别），这类条目不计为
    记录缺陷，前端据此显示独立徽标。
    """
    page_counts: dict[str, int] = {}
    for f in items:
        page = f.get("page")
        if page is None:
            continue
        page_counts[str(page)] = page_counts.get(str(page), 0) + 1
    # 原文不截断：摘要卡会把逐条 finding 删除/合并，`members` 是唯一留存的
    # 证据文本。复核页默认折叠，展开后必须能读到每一条的完整原文。
    members = [
        {
            "page": int(f["page"]) if f.get("page") is not None else None,
            "description": str(f.get("description") or ""),
            "severity": str(f.get("severity") or "info"),
        }
        for f in items[:_MEMBER_LIMIT]
    ]
    return {
        "family": kind,
        "scope": scope,
        "readability": readability,
        "count": count,
        "pages": pages,
        "page_counts": page_counts,
        "members": members,
        "members_truncated": count > len(members),
    }


def _shared_evidence_strength(items: list[dict]) -> str | None:
    """成员**一致**的证据强度（B12-2）；不一致/缺失 ⇒ None（按主清单处理）。

    ⚠️ 聚合摘要必须继承成员的分流字段，否则「未识别到 QA 签名」这类逐条
    明细虽然进了核对集，聚合后的摘要却因**无字段**回到主清单（B12-2 的
    "假修复"）。只在**全体成员取值相同**时传播：混合组里可能既有真空白
    （absent）又有 OCR 漏识别（unreadable），把整组藏进核对集会掩盖真缺失，
    故保守地留在主清单。
    """
    vals = {
        str(f.get("evidence_strength") or "").strip().lower()
        for f in items if isinstance(f, dict)
    }
    if len(vals) == 1:
        only = vals.pop()
        return only or None
    return None


def _summary_for(kind: str, count: int, pages: list[int],
                 evidence_strength: str | None = None,
                 members: list[dict] | None = None) -> dict:
    """构造文档级摘要 finding（page 取最小页，便于在复核页可见）。"""
    label = _KIND_LABEL.get(kind, kind)
    ftype = "completeness" if kind in COMPLETENESS_FAMILIES else kind
    sample = "、".join(str(p) for p in pages[:_PAGE_SAMPLE])
    more = f" 等 {len(pages)} 页" if len(pages) > _PAGE_SAMPLE else ""
    return {
        "page": pages[0] if pages else 1,
        "type": ftype,
        "severity": "info",
        "description": (
            f"全份记录共 {count} 处同类问题：{label}"
            f"（涉及 {len(pages)} 页：第 {sample} 页{more}）。"
            f"该类问题在整份记录中广泛出现，已聚合为一条供整体核查；"
            f"不计入单页问题数，逐页明细见附加信息。"
        ),
        "ocr_text": f"aggregated scope=document kind={kind} count={count} pages={pages}",
        "operator": "",
        "source": "rule",
        # B12-2：摘要继承成员一致的证据强度（None ⇒ 留在主清单）
        "evidence_strength": evidence_strength,
        "aggregated": True,
        "page_list": pages,
        "aggregate_meta": _aggregate_meta(
            kind, members or [], pages, count, scope="document"),
    }


def _page_summary_for(kind: str, page: int, items: list[dict],
                      evidence_strength: str | None = None) -> dict:
    """构造**同页**摘要 finding（未达整单门槛，但本页重复 ≥2 条）。"""
    label = _KIND_LABEL.get(kind, kind)
    return {
        "page": page,
        "type": "completeness",
        "severity": "info",
        "description": (
            f"第{page}页 同页共 {len(items)} 处同类模板缺口：{label}。"
            f"已合并为一条，逐条原文见附加信息（折叠不等于删除）。"
        ),
        "ocr_text": (
            f"aggregated scope=page kind={kind} page={page} count={len(items)}"
        ),
        "operator": "",
        "source": "rule",
        "evidence_strength": evidence_strength,
        "aggregated": True,
        "page_list": [page],
        "aggregate_meta": _aggregate_meta(
            kind, items, [page], len(items), scope="page"),
    }


# ---------------------------------------------------------------------------
# 文档级事实（CR-10 / CR-11）—— 同一件事被逐页重复，且写法本身有错
# ---------------------------------------------------------------------------
# 与上面两类的区别：这里治理的不是"噪声多"，而是**同一件文档级事实被按页复述**，
# 且复述时把"系统时钟"写进了结论。
#
# CR-10（实测 10 页语料）：p5、p10 各一条「批生产记录缺少生产日期信息。」
#   —— 同一条文档级事实说了两遍；51 页 p10 还有「页面信息缺失：版本号、批号、
#   生产日期。」。缺的是**页眉字段本身**（模板级），不是"某几页漏填"。
#
# CR-11（实测 51 页语料 12 条）：`suspicious_date` 全部以「距今/当前年份」为基准
#   ——「生产日期（2015.01.20）距今（2026-09-24）已超过10年」。
#   2026-09-24 是**跑批那天的系统时间**，不是记录里的任何事实。把它写进结论，
#   等于让结论随运行日期漂移；而且同一份文档里 2015 是 **2025 的 OCR 误读**，
#   真正该说的是"年份读数不可信"，不是"距今十年"。
#
# 治理：按 kind 收敛为**一条文档级陈述**，逐页明细进 page_list（信息不丢失）。
_MISSING_DATE_MARKERS: tuple[str, ...] = ("缺少生产日期", "生产日期信息", "无生产日期")

#: 与「生产日期」同句出现的缺失语 —— 覆盖「页面信息缺失：版本号、批号、生产日期。」
#: 这种把三件事写在一句里的写法（51 页 p10 实测）。**必须**同时出现"生产日期"，
#: 否则会把"缺少 QA 签名"之类的条目也卷进来。
_MISSING_WORDS: tuple[str, ...] = ("缺少", "缺失", "未填", "为空")

#: 以系统时钟为基准的措辞 —— 出现即判为"拿今天当尺子"。
_TODAY_BASELINE_MARKERS: tuple[str, ...] = ("距今", "当前年份", "当前日期")

_YEAR_RE = re.compile(r"(?:19|20)\d{2}")

#: 每种文档级事实的聚合门槛。`missing_production_date` 单条即已是文档级口吻，
#: 不必强聚合；`year_baseline_today` 即使只有 1 条**也必须重写** —— 它含系统时钟。
_DOC_FACT_MIN = {"missing_production_date": 2, "year_baseline_today": 1}


def document_fact_kind(finding: dict) -> str | None:
    """识别"文档级事实"的分组键；None = 不是。

    ⚠️ `aggregated` 的条目一律跳过：聚合后的摘要**本身**就带着
    「无生产日期字段」「距今/当前年份」这些词，不设这道闸门会二次聚合
    （`year_baseline_today` 的门槛是 1，第二次会把年份清单洗掉）。
    """
    if finding.get("aggregated"):
        return None
    ftype = str(finding.get("type") or "")
    desc = str(finding.get("description") or "")
    if ftype == "completeness":
        if any(m in desc for m in _MISSING_DATE_MARKERS):
            return "missing_production_date"
        if "生产日期" in desc and any(m in desc for m in _MISSING_WORDS):
            return "missing_production_date"
    if ftype == "suspicious_date" and any(m in desc for m in _TODAY_BASELINE_MARKERS):
        return "year_baseline_today"
    return None


def _doc_fact_summary(kind: str, items: list[dict], *, current_year: int) -> dict:
    pages = sorted({p for f in items if (p := f.get("page")) is not None})
    sample = "、".join(str(p) for p in pages[:_PAGE_SAMPLE])
    more = f" 等 {len(pages)} 页" if len(pages) > _PAGE_SAMPLE else ""
    if kind == "missing_production_date":
        desc = (
            f"全份记录的记录页**页眉/页面信息栏无生产日期字段**"
            f"（{len(items)} 处提及，涉及 {len(pages)} 页：第 {sample} 页{more}）。"
            f"日期只出现在签名栏，属**模板级**事实而非某几页漏填；"
            f"已聚合为一条，逐页明细见附加信息。"
        )
        ocr = f"aggregated kind={kind} count={len(items)} pages={pages}"
    else:
        years: set[int] = set()
        for f in items:
            for y in _YEAR_RE.findall(str(f.get("description") or "")):
                years.add(int(y))
        # ⚠️ 系统时钟年份**不得**进结论（CR-11）：它来自运行环境，不是记录内容。
        years.discard(int(current_year))
        shown = "、".join(str(y) for y in sorted(years)) or "（未能提取）"
        # 例子只在**确实**出现 2015 时给 —— 否则会凭空举一个不存在的读法。
        example = "，如 2025 读成 2015" if 2015 in years else ""
        desc = (
            f"本文档的日期年份出现 {len(years)} 种读法（{shown}{example}），"
            f"其中包含明显的 OCR 年份误读 ⇒ **日期类判定不可信**。"
            f"原结论以「距今/当前年份」为基准（基准取自系统时钟，不是记录内容），"
            f"已聚合为一条，逐页明细见附加信息。"
        )
        ocr = f"aggregated kind={kind} count={len(items)} years={sorted(years)} pages={pages}"
    return {
        "page": pages[0] if pages else 1,
        "type": "completeness" if kind == "missing_production_date" else "suspicious_date",
        "severity": "info",
        "description": desc,
        "ocr_text": ocr,
        "operator": "",
        "source": "rule",
        "aggregated": True,
        "page_list": pages,
        # 同为文档级事实：复核页把它放进"全份记录"区，不挂到 pages[0] 的
        # "本页问题"里（否则读者会把跨页事实读成某一页的缺陷）。
        "aggregate_meta": _aggregate_meta(kind, items, pages, len(items)),
    }


def reduce_document_level_facts(
    findings: list[dict],
    *,
    current_year: int | None = None,
) -> tuple[list[dict], dict]:
    """把"文档级事实"收敛为一条陈述（CR-10 / CR-11）。

    Returns:
        (kept, report)。report 的 `aggregated` 给出每类的条数与页清单。
    """
    cy = int(current_year) if current_year is not None else datetime.now().year
    kept: list[dict] = []
    groups: dict[str, list[dict]] = {}
    for f in findings:
        kind = document_fact_kind(f)
        if kind is None:
            kept.append(f)
        else:
            groups.setdefault(kind, []).append(f)

    aggregated: dict[str, dict] = {}
    total = 0
    for kind, items in groups.items():
        if len(items) < _DOC_FACT_MIN.get(kind, 2):
            kept.extend(items)
            continue
        kept.append(_doc_fact_summary(kind, items, current_year=cy))
        pages = sorted({p for f in items if (p := f.get("page")) is not None})
        aggregated[kind] = {"count": len(items), "pages": pages}
        total += len(items) - 1
    return kept, {"aggregated": aggregated, "aggregated_total": total}



def plan_document_level_collapse(
    rows: list[dict],
    *,
    current_year: int | None = None,
) -> dict:
    """把**已落库**的文档级事实收敛为一条的「计划」（纯函数，不碰 DB）。

    为什么需要这一层（TODO 0-64）
    ----------------------------
    `reduce_document_level_facts` 只跑在 Stage 3 的**内存** findings 上，而
    `llm_page` 在 Stage 2 每页完成时就已经落库、**不在那个列表里** ⇒ 页级 LLM
    在 p5 与 p10 各报一条「批生产记录缺少生产日期信息」，两条谁也收不到。
    实测（`4cffb358`，10 页）复核页上就是两条一模一样的卡片。

    判据**复用** `document_fact_kind`（CR-10/CR-11 已在用的那个分类器），
    不新造一套词表 —— 两套词表必然漂移。

    与内存路径的两处**刻意不同**
    ----------------------------
    1. 要求**跨页**（≥2 个不同页）。内存路径不要求，因为它手里只有待写入的行；
       而这里若同页两条相同文案也合并，会把「同一页重复插入」这个**另一个缺陷**
       （历史数据，A9 之前产生）静默掩盖掉 —— 那个应当被看见、被单独修。
    2. 只动 `pending` 的 LLM 来源行。已裁决（confirmed/rejected/corrected）的
       行是**复核结论**，不能因为后来做了聚合就消失；规则层的行是确定性生成，
       已有 `reduce_completeness_noise` 的阈值治理，不在这里动。

    Returns:
        {
          "update": {finding_id: {...要覆盖的列...}},
          "delete_ids": [...],
          "groups": {kind: {"count": n, "pages": [...], "kept_id": id}},
        }
        空计划 = `{"update": {}, "delete_ids": [], "groups": {}}`。
    """
    cy = int(current_year) if current_year is not None else datetime.now().year
    plan: dict = {"update": {}, "delete_ids": [], "groups": {}}

    eligible: list[dict] = []
    for r in rows:
        if str(r.get("status") or "pending") != "pending":
            continue
        if str(r.get("source") or "") not in ("llm_page", "llm_cross"):
            continue
        # 幂等：已经是摘要的行不能再被当成成员二次折叠 —— 否则重跑会重建
        # aggregate_meta，丢掉原成员页证据（T9 实测：第二遍丢第 15、44 页）。
        if r.get("aggregate_meta"):
            continue
        eligible.append(r)

    groups: dict[str, list[dict]] = {}
    for r in eligible:
        kind = document_fact_kind(r)
        if kind is None:
            continue
        groups.setdefault(kind, []).append(r)

    for kind, items in sorted(groups.items()):
        pages = sorted({p for f in items if (p := f.get("page")) is not None})
        if len(items) < _DOC_FACT_MIN.get(kind, 2) or len(pages) < 2:
            continue
        summary = _doc_fact_summary(kind, items, current_year=cy)
        keep = min(items, key=lambda f: (f.get("page") or 0, f.get("id") or 0))
        keep_id = keep.get("id")
        others = [f for f in items if f.get("id") != keep_id]
        merge_note = (
            f"与第 {'、'.join(str(p) for p in pages)} 页同属一条文档级事实，"
            f"原 {len(items)} 条已合并为 1 条（模板级事实，不是某几页漏填）"
        )
        # **追加**而不是覆盖：保留行可能已有一条 R97 的降级理由（如"文案为推测性
        # 表述 ⇒ 降级为待人工核对"）。覆盖会把那条解释抹掉 —— 复核员看到 info
        # 却不知道为什么，正是 R120 要消灭的形态。
        prior = str(keep.get("guard_reason") or "").strip()
        plan["update"][keep_id] = {
            "description": summary["description"],
            "severity": summary["severity"],
            "ocr_text": summary["ocr_text"],
            "aggregate_meta": summary["aggregate_meta"],
            "guard_reason": f"{prior}；{merge_note}" if prior else merge_note,
        }
        plan["delete_ids"].extend(f.get("id") for f in others)
        plan["groups"][kind] = {
            "count": len(items), "pages": pages, "kept_id": keep_id,
        }
    return plan


def plan_completeness_collapse(
    rows: list[dict],
    *,
    total_pages: int | None = None,
    min_group: int = 8,
    min_page_ratio: float = 0.15,
    min_pages: int = 3,
    min_page_group: int = 2,
) -> dict:
    """把**已落库**的 LLM completeness 模板缺口收敛为摘要的「计划」。

    为什么需要这一层（W1）：`reduce_completeness_noise` 只处理 Stage 3 内存
    里的 rule/llm_cross，而 `llm_page` 在 Stage 2 就已落库、不在那个列表里。
    r15 实测 44 条 LLM completeness（签名/日期/版本/空白行）因此一条都没被
    聚合，是主清单噪声的最大来源。

    判据与内存路径**共用** `completeness_family`（细粒度判定）与
    `aggregation_family`（展示族）及同一组阈值，不另造词表。

    Returns:
        ``{"update": {finding_id: {...}}, "delete_ids": [...],
        "groups": {family: {...}}}``。仅处理 pending 的 LLM 行；已裁决行不动。
    """
    plan: dict = {"update": {}, "delete_ids": [], "groups": {}}

    eligible: list[dict] = []
    for r in rows:
        if str(r.get("status") or "pending") != "pending":
            continue
        if str(r.get("source") or "") not in ("llm_page", "llm_cross"):
            continue
        # 幂等：已经是摘要的行不能再被当成成员二次折叠（否则重跑会丢明细）。
        if r.get("aggregate_meta"):
            continue
        if str(r.get("ocr_text") or "").startswith("aggregated "):
            continue
        if aggregation_family(r) is None:
            continue
        eligible.append(r)

    pages_seen = {r.get("page") for r in eligible if r.get("page") is not None}
    denom = total_pages if total_pages else max(1, len(pages_seen))
    page_floor = max(min_pages, math.ceil(denom * min_page_ratio))

    families: dict[str, list[dict]] = {}
    for r in eligible:
        family = aggregation_family(r)
        if family is not None:
            families.setdefault(family, []).append(r)

    def _merge(items: list[dict], summary: dict, key: str) -> None:
        keep = min(items, key=lambda f: (f.get("page") or 0, f.get("id") or 0))
        keep_id = keep.get("id")
        others = [f for f in items if f.get("id") != keep_id]
        pages = sorted({p for f in items if (p := f.get("page")) is not None})
        merge_note = (
            f"同属模板级缺口（{summary.get('aggregate_meta', {}).get('family')}），"
            f"原 {len(items)} 条已合并为 1 条；明细页清单保留"
        )
        prior = str(keep.get("guard_reason") or "").strip()
        plan["update"][keep_id] = {
            "page": summary["page"],
            "description": summary["description"],
            "severity": summary["severity"],
            "ocr_text": summary["ocr_text"],
            "evidence_strength": summary.get("evidence_strength"),
            "aggregate_meta": summary["aggregate_meta"],
            "guard_reason": f"{prior}；{merge_note}" if prior else merge_note,
        }
        plan["delete_ids"].extend(f.get("id") for f in others)
        plan["groups"][key] = {
            "count": len(items), "pages": pages, "kept_id": keep_id,
        }

    for family, items in sorted(families.items()):
        pages = sorted({p for f in items if (p := f.get("page")) is not None})
        group_min, group_pages = _family_thresholds(
            family, min_group=min_group, min_pages=page_floor,
        )
        if len(items) >= group_min and len(pages) >= group_pages:
            _merge(items, _summary_for(
                family, len(items), pages,
                evidence_strength=_shared_evidence_strength(items),
                members=items,
            ), family)
            continue
        by_page: dict[int, list[dict]] = {}
        for f in items:
            page = f.get("page")
            if page is not None:
                by_page.setdefault(int(page), []).append(f)
        for page in sorted(by_page):
            page_items = by_page[page]
            if len(page_items) >= min_page_group:
                _merge(page_items, _page_summary_for(
                    family, page, page_items,
                    evidence_strength=_shared_evidence_strength(page_items),
                ), f"{family}@p{page}")
    return plan
