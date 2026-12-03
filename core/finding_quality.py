"""Finding 质量单源（M2）—— 置信度评分 + 类型白名单规范化。

设计原则
--------
1. **置信度来自客观信号**，而非 LLM 自报：来源确定性（规则层 > LLM 结构化
   提取 > LLM 自然语言生成）+ 所在页完整性标记（OCR 警告/稀疏/截断/
   grounding）。同一套评分在**写入期**（stage3 落库 findings.confidence）与
   **读取期**（旧 job 无该列时兜底现算）共用，避免两处口径漂移。
2. **类型白名单**：LLM 可能产出规范外的 type。规范外的类型会污染前端
   `type_zh` 映射、按类型统计口径与评测分解，故此处统一归一到最近的规范
   类型；无法归一的落到 `uncategorized`（而非混入 `completeness`，避免
   继续膨胀最大的噪声桶）。原文 type 由调用方保留在 `raw_type`。
3. **无 DB / 无网络 / 无副作用**：纯函数模块，可在 core 与 api 两侧自由引用，
   不会引入 api→core 的反向依赖。

本模块是 `api/review.py` 原有 `_confidence_for` 的迁出目标（T2.4）：逻辑下沉到
core 后，stage3 写库与 api 读库共享同一实现。

类型白名单/归一/文案纠正已拆分至 `core/finding_types.py`（2026-12-02，只
import re 的纯类型判据）；本模块保留置信度/有效性/复核分级，并对全部迁出
名逐一 re-export —— 既有 `from core.finding_quality import ...` 调用面不变。
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import NamedTuple

from core.finding_noise import is_extraction_uncertain
# 类型判据单源（拆分自本文件，2026-12-02）：白名单/别名/关键词归一、文案驱动
# 纠正（R95/R102）、签名先后判定（CR-28）住在 finding_types（只 import re）。
# 置信度/有效性/复核分级留在本文件。公开名逐一 re-export，兼容面不变
# （llm_finding_guard._is_signature_order_claim 别名依赖对象同一性）。
from core.finding_types import (
    CANONICAL_TYPES,  # noqa: F401
    TYPE_SYNONYMS,  # noqa: F401
    _TYPE_KEYWORDS,  # noqa: F401
    UNCATEGORIZED,  # noqa: F401
    normalize_finding_type,  # noqa: F401
    _OVERBROAD_TYPES,  # noqa: F401
    _SPEC_VERDICT_WORDS,  # noqa: F401
    _DESC_TYPE_SIGNALS,  # noqa: F401
    _RANGE_RE,  # noqa: F401
    is_spec_verdict,  # noqa: F401
    type_from_description,  # noqa: F401
    _TRASH_TYPES,  # noqa: F401
    _TRASH_RECLASS_SIGNALS,  # noqa: F401
    _SIGNATURE_WORD_RE,  # noqa: F401
    _ROLE_SIDE_RE,  # noqa: F401
    _SIG_ORDER_WINDOW,  # noqa: F401
    is_signature_order_claim,  # noqa: F401
    _reclassify_trash_type,  # noqa: F401
    _repair_overbroad_type,  # noqa: F401
    normalize_finding,  # noqa: F401
    is_canonical,  # noqa: F401
)

#: 日期字面（点/横线/斜杠/中文年月日四种写法都出现过）。
_DATE_LITERAL_RE = re.compile(
    r"(\d{4})\s*[.\-/年]\s*(\d{1,2})\s*[.\-/月]\s*(\d{1,2})"
)

#: 「有效期」类字段名 —— 它们本身是**区间**，不是单点。
_VALIDITY_FIELD_WORDS: tuple[str, ...] = ("有效期", "复验期", "失效期", "校验期")

#: 字段名的**完整写法**（含限定前缀），用于把原文措辞原样带回文案：
#: 「设备校验有效期」→ 回写「校验有效期」，不降格成泛泛的「有效期」。
_VALIDITY_FIELD_RE = re.compile(
    r"(?:校验|复验|失效|校准|标定)?(?:有效期|复验期|失效期|校验期)"
)

#: 区间连接词 —— 两个日期之间**只允许**这些字符，才算"同一个区间"。
#: 中间夹了「生产」之类的词就说明那是两个不相干的日期（R107 实测坑）。
_RANGE_JOINER_RE = re.compile(r"\s*(?:至|到|~|～|-|–|—|to)\s*")

#: 比较锚点：**仪器被使用/检查的那一天**（落点）。有效期是容器，锚点是落点。
#:
#: 实测教训（R115）：旧实现只认「检查日期」，而 `8df2f568` p3 写的是
#: 「称量操作日期」⇒ 真实库 5 条有效期断言**一条都补不上**（命中 0/5），
#: 功能等于没上线。锚点必须是"日期角色"的词族，不是某一个词。
#:
#: 刻意**不含**「签名日期」：`4cffb358` p8 的「复核人签名日期…及设备校验有效期」
#: 会把签名日期当落点，得出"签名早于有效期 ⇒ 时间倒置"这种没有意义的比较。
#:
#: 也**不单列**「称量操作日期」：它是「操作日期」的超串，`_ANCHOR_RE` 在
#: 子串位置同样命中，落点与取到的日期完全相同（变异 N9 实测：删掉它零用例变红）。
#: 少一个词就少一处会漂移的枚举。
_ANCHOR_WORDS: tuple[str, ...] = (
    "检查日期", "操作日期", "使用日期", "称量日期",
    "检验日期", "生产日期", "复核日期",
)
_ANCHOR_RE = re.compile("|".join(sorted(_ANCHOR_WORDS, key=len, reverse=True)))

#: 断言"有效期出问题"的措辞。只用于"可证伪"抑制（见 `is_pure_validity_claim`）。
_VALIDITY_DEFECT_RE = re.compile(r"过期|超期|失效|逾期|超出|早于|晚于|不在有效")

#: 分句切分。`.` 不进分隔符 —— 日期字面里全是点。
_SENT_SPLIT_RE = re.compile(r"[。；;\n]+")


class ValidityVerdict(NamedTuple):
    """有效期判定的**唯一结论载体**（区间语义，不是单点比大小）。

    四种 ``status`` 的区别在于**证据强度**，不是措辞偏好：

    - ``"expired"``      —— 检查日期晚于区间终点（到期日）。只给到期日也能证。
    - ``"before_start"`` —— 原文给了完整区间，检查日期**早于**区间起点。
    - ``"inside"``       —— 原文给了完整区间，检查日期**落在区间内**（可证伪）。
    - ``"not_expired"``  —— 只有到期日（单点），只能证明"没超期"，
      **不能**证明"在有效期内"（起点未知，检查日期可能早于起点）。

    ``days`` = 越过最近那条边界的自然日数（``expired`` 记越过终点的天数，
    ``before_start`` 记早于起点的天数，其余为 0）。
    """

    status: str
    field: str
    start: date | None
    end: date
    checked: date
    days: int


def _to_date(parts) -> date | None:
    try:
        return date(int(parts[0]), int(parts[1]), int(parts[2]))
    except (TypeError, ValueError):
        return None


def _verdict_at(text: str, anchor_pos: int) -> ValidityVerdict | None:
    """以某个锚点位置为中心，取"有效期终点"与"检查日期"两个日期并判定。"""
    before, after = text[:anchor_pos], text[anchor_pos:]
    pre = list(_DATE_LITERAL_RE.finditer(before))
    post = list(_DATE_LITERAL_RE.finditer(after))
    if not pre or not post:
        return None
    end = _to_date(pre[-1].groups())
    checked = _to_date(post[0].groups())
    if end is None or checked is None:
        return None
    field_m = _VALIDITY_FIELD_RE.search(before) or _VALIDITY_FIELD_RE.search(text)
    field = field_m.group(0) if field_m else "有效期"

    # 区间起点：只有两个日期之间**确实是连接词**时才认 —— 否则"有效期"前面
    # 那个日期可能是生产日期/清场日期，硬当起点就是编造。
    start: date | None = None
    if len(pre) >= 2:
        joiner = before[pre[-2].end():pre[-1].start()]
        if _RANGE_JOINER_RE.fullmatch(joiner):
            start = _to_date(pre[-2].groups())
            # 写反了（起点晚于终点）或退化成一个点 ⇒ 区间不可信，退回单点语义。
            if start is not None and start >= end:
                start = None

    if start is not None:
        if checked < start:
            return ValidityVerdict(
                "before_start", field, start, end, checked, (start - checked).days
            )
        if checked > end:
            return ValidityVerdict(
                "expired", field, start, end, checked, (checked - end).days
            )
        return ValidityVerdict("inside", field, start, end, checked, 0)
    if checked > end:
        return ValidityVerdict(
            "expired", field, None, end, checked, (checked - end).days
        )
    return ValidityVerdict("not_expired", field, None, end, checked, 0)


def validity_verdict(text: str | None) -> ValidityVerdict | None:
    """把"有效期 vs 检查日期"的文案解析成区间判定（判不了返回 ``None``）。

    用户 2026-10-27 的裁定：**有效期是时间段**（如 `2025.11.02-2026.11.01`），
    不是时间点；检查人所填日期要落在该时间段**内**，仪器才算处于有效期。
    判定必须按"落点是否在容器内"，不能把两个日期并排比大小就完事。

    逐个锚点尝试（而非只取第一个）：真实文案常把多个日期写在同一段里，
    第一个锚点前后可能取不到成对日期，后面的锚点可以。
    """
    t = str(text or "")
    if not any(w in t for w in _VALIDITY_FIELD_WORDS):
        return None
    for m in _ANCHOR_RE.finditer(t):
        v = _verdict_at(t, m.start())
        if v is not None:
            return v
    return None


def is_pure_validity_claim(text: str | None) -> bool:
    """整段文案**都在**说有效期与日期的比较（"可证伪"抑制的纯度门槛）。

    只要有一句在说别的事（签名缺失、批号不符…），就不算纯有效期断言 ——
    复合文案里的真缺陷不能因为前半句被证伪而连坐。
    """
    sents = [s for s in _SENT_SPLIT_RE.split(str(text or "")) if s.strip()]
    if not sents:
        return False
    return all(
        any(w in s for w in _VALIDITY_FIELD_WORDS) and _VALIDITY_DEFECT_RE.search(s)
        for s in sents
    )


def validity_overdue_clause(text: str | None) -> str | None:
    """给"有效期早于/晚于检查日期"类文案补一条**可算出来**的区间说明（R107/R115）。

    为什么只补、不改写
    ------------------
    原文案给的是**单点**日期（「校验有效期(2025.05.30)」），复核员容易读成
    "有效期就是这一天"。但区间**起点在原文里根本没有**（表里只有到期日）——
    硬写「区间 2024.05.31–2025.05.30」就是编造。所以这里只补确定的事：
    到期日、检查日期、相差多少天，以及"区间起点未识别"这个事实。

    返回 ``None`` 的条件（一律不补，宁可少说）：
    - 判不出结论（见 :func:`validity_verdict`）；
    - 检查日期落在有效期内 / 只给到期日且未到期 —— 没有"超出"可讲，
      补一句"超出 -3 天"只会更乱。
    """
    v = validity_verdict(text)
    if v is None:
        return None
    if v.status == "expired":
        if v.start is not None:
            return (
                f"（{v.field} {v.start.isoformat()} 至 {v.end.isoformat()}，"
                f"检查日期 {v.checked.isoformat()}，已超出 {v.days} 天。）"
            )
        return (
            f"（{v.field}至 {v.end.isoformat()}，检查日期 {v.checked.isoformat()}，"
            f"已超出 {v.days} 天；有效期区间起点未识别，请核对原页。）"
        )
    if v.status == "before_start":
        assert v.start is not None
        return (
            f"（{v.field} {v.start.isoformat()} 至 {v.end.isoformat()}，"
            f"检查日期 {v.checked.isoformat()}，早于有效期起点 {v.days} 天。）"
        )
    return None


#: 结论性"合规"表述 —— 出现即说明**这条 finding 自己在说没问题**。
#: 只认成词表述，避免把「符合规定温度区间」之类的中途修饰语当结论。
_COMPLIANT_CONCLUSIONS: tuple[str, ...] = (
    "符合要求", "符合规定", "符合标准", "符合规范",
    "无异常", "未见异常", "无问题", "均正常", "全部正常",
)

#: 缺陷/存疑词 —— 任一出现即**不是**自证合规的条目。
#:
#: 这张表的作用是**防止误抑制**（fail-open）：宁可放过一条噪声，也不能把
#: 一条真缺陷当"合规声明"吞掉。所以宁可多列 —— 多列只会让本判据失效，
#: 少列才会造成静默漏识别。
#: 特别注意 `不符合` 必须在列：`"不符合要求"` 里含 `符合要求`，
#: 少了它就等于把"不合规"读成"合规"（方向恰好反了）。
_DEFECT_MARKERS: tuple[str, ...] = (
    "不符合", "不符", "缺失", "缺少", "缺漏", "遗漏", "缺页",
    "未签", "未填", "未勾", "未注明", "未识别", "未执行", "未校验",
    "未记录", "未标注", "未及时", "无法识别", "不可辨", "漏识别",
    "超标", "超限", "超差", "超出", "超期", "过期", "失效", "逾期",
    "异常", "不一致", "矛盾", "倒置", "错误", "空白", "存疑",
    "不正常", "无日期", "无签名", "涂改", "划改", "错位", "缺失",
    "未签名", "未复核", "未审批", "笔误",
)


#: 引号内的内容是**被引用的原文 / 栏名 / 检查项名**，不是本条断言的结论。
#:
#: 反例（`0c5cfb00` p15，真实语料）：
#: 「第15页 检查项「S2103是否符合要求」勾选为"否"（◇），需确认是否已启动偏差处理」
#: —— 不剥引号就会因为**检查项名字里带"符合要求"**而把这条真缺陷当合规声明吞掉。
_QUOTED_RE = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"]*\"|'[^']*'|【[^】]*】")


def is_compliant_claim(text: str | None) -> bool:
    """文案是否**在结论上自称合规**（R104/P1-6）。

    为什么要有它
    ------------
    实测（`8df2f568` p9）LLM 产出过这样一条 `self_review`：

        步骤8和步骤9中，操作人'赵阿珍'与复核人'王小雨'不同，符合要求。
        但需注意，第4页中'王小雨'曾作为操作人自我复核……

    **前半句自己在说"没问题"**，后半句是跨页联想。这类条目的危害不是"多一条"，
    而是复核员会认为**系统把合规项也当缺陷** ⇒ 整条流水线的可信度下降。

    判据（两条同时成立）
    -------------------
    1. 通篇**没有任何缺陷/存疑词**（`_DEFECT_MARKERS`）——
       这一条同时把"不符合要求"排除在外（方向恰好反了的那类）；
    2. 出现结论性合规表述（`_COMPLIANT_CONCLUSIONS`）。

    两条都在**剥掉引号内容之后**判定：引号里是检查项名 / 原文摘录，不是本条的
    结论（反例见 `_QUOTED_RE`）。

    ⇒ `"步骤8符合要求，但步骤9未签名"` **不会被误伤**（含 `未签`）。

    只做文案判定：不需要 prompt 改动，也不需要结构化数据，因此对
    `rule` / `user_rule` / `llm_page` / `llm_cross` **一律适用**。
    """
    t = _QUOTED_RE.sub(" ", str(text or ""))
    if not t.strip():
        return False
    if any(m in t for m in _DEFECT_MARKERS):
        return False
    return any(c in t for c in _COMPLIANT_CONCLUSIONS)


def has_business_text(finding: dict | None) -> bool:
    """finding 是否有**可复核的业务正文**（CR-1 ③ / R97）。

    空文案的 finding 落库只会让复核员看到一张空卡片。R97 之前更糟：护栏把
    降级理由拼进 ``description``，于是"空正文"被填成一句后端日志
    （实测 p22 `1563`：整条只剩「LLM 独断 critical，未经规则层确定性判据复核」）。

    ⇒ 写入口径统一：**没有正文就不写行**（stage2/stage3 共用本函数，避免
    "一处过滤一处不过滤"的漂移；`tests/unit/test_r97_empty_description.py`
    有结构断言钉住两个写入口都调用它）。

    注意：只认"空白"（空串 / 纯空白），**不**做长度阈值 —— 短正文
    （如"缺少签名"）是合法的。
    """
    if not isinstance(finding, dict):
        return False
    return bool(str(finding.get("description") or "").strip())


#: 「复核」侧的签署主体词。**只收复核/审核这一族** —— 用户 2026-10-26 的裁定
#: 点名的是「复核人」与「检查人」，把 `操作人`/`批准人` 卷进来会越界：
#: 操作在前、复核在后本来就是正常时序，它们的日期**不必**相同。
#:
#: ⚠️ 裸 `复核`/`审核` 必须带**排除尾巴**：`复核完成日期`、`审核结果`、
#: `复核记录` 说的是"事情"，不是"人"。不排除的话
#: 「复核人签名早于检查完成日期」这种句子会被判成"这一对的日期比较"，
#: 把一条合法 finding 无理由抬到 warning。
#: 裸 `review` 已删：它会把 `reviewed`/`review record` 一起吃掉，`reviewer` 够用。
_ROLE_TAIL_NOT = r"(?!完成|日期|时间|结果|意见|记录|项目|报告|表|单|项|的|了|过)"
_REVIEW_ROLE_RE = re.compile(
    r"复核人|复核员|复核者|审核人|审核员|审核者|reviewer"
    r"|复核" + _ROLE_TAIL_NOT + r"|审核" + _ROLE_TAIL_NOT,
    re.IGNORECASE,
)

#: 「检查」侧的签署主体词。同样的排除尾巴：`检查完成日期` / `检查结果` /
#: `检查记录` 是**事情**。裸 `check` 已删（会把 `check record` 吃掉）。
_CHECK_ROLE_RE = re.compile(
    r"检查人|检查员|检查者|checker|inspector"
    r"|检查" + _ROLE_TAIL_NOT,
    re.IGNORECASE,
)

#: 关系词两侧的取景宽度（字符）。
#:
#: **为什么是 40 而不是复用 `_SIG_ORDER_WINDOW`(24)**：英文角色词更长 ——
#: `reviewer signed 2025.06.04` 已经 27 字，24 字窗口会把 `reviewer` 截成
#: `iewer`（实测匹配不到）⇒ 英文形态静默失效。而 `_SIG_ORDER_WINDOW` 还
#: 被 `is_signature_order_claim` 用于垃圾桶类型判定，改它会连带改变那边
#: 的分类结果 —— 两件事分开，各用各的常量。
_ROLE_PAIR_WINDOW = 40

#: 取景的**截断标点**：角色归属只在同一小句内成立。
#: 不截 `.` —— 日期字面 `2025.06.04` 里就有点。
_CLAUSE_BREAKS = "，。；、,;\n"


def _clause_left(text: str, pos: int, width: int) -> str:
    """取关系词左侧同一小句内的文本（最多 `width` 字）。"""
    seg = text[max(0, pos - width):pos]
    cut = 0
    for ch in _CLAUSE_BREAKS:
        i = seg.rfind(ch)
        if i + 1 > cut:
            cut = i + 1
    return seg[cut:]


def _clause_right(text: str, pos: int, width: int) -> str:
    """取关系词右侧同一小句内的文本（最多 `width` 字）。"""
    seg = text[pos:pos + width]
    cut = len(seg)
    for ch in _CLAUSE_BREAKS:
        i = seg.find(ch)
        if i != -1 and i < cut:
            cut = i
    return seg[:cut]


def is_review_check_date_claim(text: str) -> bool:
    """文案是否是「复核人 ⇄ 检查人」这一对的签署日期比较。

    用户 2026-10-26 改判（R111）：**复核人与检查人的日期必须一致** ——
    同一张记录上这两个角色是同一轮放行里前后脚签的，日期不同（无论早于
    还是晚于）都是异常。这与"操作人 06.21 / 复核人 06.04"那种跨角色比较
    是两回事：跨角色的先后属正常时序，同一轮的两个角色不一致才是异常。

    ⚠️ **只判"这一对"**，不判"是不是异常"。判据是**角色归属**：
    关系词（早于/晚于…）两侧，一侧是复核族、另一侧是检查族。
    两个角色写在**同一侧**（如「复核人签名早于检查完成日期」）不算 ——
    那说的是"日期"而不是"检查人签署的日期"，且 `检查完成` 已被
    `_ROLE_TAIL_NOT` 排除。

    为什么不用 type 判：实测 LLM 把 `signature_time_anomaly` 当成
    "和签名有关的一切"（见 `is_signature_order_claim` 的注释），
    按类型一刀切会同时吞掉姓名不符、签名缺失等真缺陷。

    ⚠️ 反向控制见 `test_r111_signature_pair.py`：`操作人 ⇄ 复核人`、
    `复核人 ⇄ 批准人`、`生产日期 ⇄ 复核人` 都必须返回 False。
    """
    if not text:
        return False
    m = re.search(
        r"晚于|迟于|早于|先于|after|later\s+than|before|earlier\s+than",
        text, re.IGNORECASE,
    )
    if not m:
        return False
    left = _clause_left(text, m.start(), _ROLE_PAIR_WINDOW)
    right = _clause_right(text, m.end(), _ROLE_PAIR_WINDOW)
    left_review = bool(_REVIEW_ROLE_RE.search(left))
    left_check = bool(_CHECK_ROLE_RE.search(left))
    right_review = bool(_REVIEW_ROLE_RE.search(right))
    right_check = bool(_CHECK_ROLE_RE.search(right))
    return (left_review and right_check) or (left_check and right_review)


# ── 复核分级（三色，M6/T6.4）────────────────────────────────────────────────
# 按**检出来源**分层，而非按严重度：严重度回答"多严重"（排序用），来源回答
# "谁判定的、可信度如何"（复核方式用）。复核者据此分配注意力 —— 规则层是
# 确定性判据（红：必须逐条看，机器已确认事实）、LLM 层是辅助提示（蓝：可
# 快速批量扫），未命中任何规则的类型计入"系统校验通过"（绿：覆盖面证明，
# 见 `core/rules/registry.py::rule_coverage`）。
#
# 取值来源经实测扫描（core/rules/*、core/pipeline/stage2|stage3 的写入点）：
#   rule / user_rule / llm_page / llm_fallback / llm_cross / vlm。
REVIEW_TIER_BY_SOURCE: dict[str, str] = {
    "rule": "rule",
    "user_rule": "rule",   # 用户自定义规则：同样是确定性判据（可复现）
    "llm_page": "llm",
    "llm_fallback": "llm",
    "llm_cross": "llm",
    "vlm": "llm",          # 视觉模型直读页图：辅助判读，非确定性判据
}
# 三色层级（顺序即面板展示顺序）。
REVIEW_TIERS: tuple[str, ...] = ("rule", "llm", "pass")
REVIEW_TIER_ZH: dict[str, str] = {
    "rule": "规则命中",
    "llm": "LLM 辅助",
    "pass": "系统校验通过",
}
# 由 finding 承载的分级（去重保序）—— `pass` 不在其中：它是覆盖面概念，
# 不来自单条 finding，见 rule_coverage()。
FINDING_TIERS: tuple[str, ...] = tuple(dict.fromkeys(REVIEW_TIER_BY_SOURCE.values()))


def review_tier(source: str | None) -> str:
    """finding.source → 复核分级（rule/llm/pass 三色中的前两色）。

    - 缺省（空）来源 → `rule`：与写入路径一致（stage3 落库时
      `f.get("source", "rule")`，置信度评分同样 `or "rule"`）。
    - 未知非空来源 → `llm`（保守）：视为需人工判读的辅助提示，绝不
      冒充确定性判据 —— 误标成"规则"会让复核者放松警惕。
    """
    src = str(source or "").strip().lower()
    if src in REVIEW_TIER_BY_SOURCE:
        return REVIEW_TIER_BY_SOURCE[src]
    return "llm" if src else "rule"


def attach_review_tier(findings: list[dict]) -> list[dict]:
    """就地给每条 finding 附 `tier` 字段，并返回同一列表。

    SSR（main.py 复核页）与 AJAX（api/review.py list_findings）共用此函数，
    前端只读 `f.tier`，不再各持一份 source→颜色映射 —— 双端映射漂移是
    `type_zh` 历史上踩过的坑（见 tests/unit/test_type_sync.py）。
    """
    for f in findings:
        if isinstance(f, dict):
            f["tier"] = review_tier(f.get("source"))
    return findings


# ── B12-2「未识别到 ≠ 缺失」证据强度分流 ────────────────────────────────────
#: 证据不足/未识别到（OCR 漏识别、手绘勾选无法判读）⇒ 只进「需人工核对」集合。
EVIDENCE_STRENGTH_UNREADABLE = "unreadable"
#: 确认空白（有同角色具名签署作证）⇒ 仍进主问题清单。
EVIDENCE_STRENGTH_ABSENT = "absent"

#: 类型本身即"无法断定"⇒ 一律只进核对集（与来源、写入期字段无关）。
#: `signature_unreadable` 不是"记录缺陷"，而是"笔迹辨认不可靠、无法排除
#: 同一人复核"；把它摆在主清单等于把"看不清"当成确定性结论。
MANUAL_ONLY_TYPES: frozenset[str] = frozenset({"signature_unreadable"})


def _aggregate_meta_obj(raw: object) -> dict | None:
    """`aggregate_meta` 列 → dict（已解析的 dict 直通；坏 JSON 安全退化为 None）。"""
    if isinstance(raw, str):
        if not raw:
            return None
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


def aggregate_scope(raw: object) -> str | None:
    """读取聚合摘要的归属面（``document`` / ``page``）；非摘要返回 None。

    入参可以是已解析的 dict，也可以是 `findings.aggregate_meta` 列的原始
    JSON 字符串（历史脏数据安全退化）。SSR、AJAX、报告三处共用这一个判据 ——
    否则"全份记录"摘要会在某个出口重新挂回某一页。
    """
    meta = _aggregate_meta_obj(raw)
    if not meta:
        return None
    scope = meta.get("scope")
    return str(scope) if scope else None


def is_document_scope(finding: dict) -> bool:
    """该条是否是**文档级**摘要（跨页汇总，不属于任何单页）。

    新行直接读 `aggregate_meta.scope`。**历史行**（W1 早期/自指摘要）没有
    `scope` 键或整列为空 —— 它们由 `aggregated` 标记 + `ocr_text` 里的
    机器前缀识别：同页合并显式写着 `scope=page`，其余 `aggregated …` 摘要
    都是文档级。判据仍是结构化字段（`ocr_text` 由本仓库生成），不是描述文案。
    """
    if not isinstance(finding, dict):
        return False
    scope = aggregate_scope(finding.get("aggregate_meta"))
    if scope is not None:
        return scope == "document"
    marker = str(finding.get("ocr_text") or "").strip()
    return marker.startswith("aggregated ") and "scope=page" not in marker


def is_readability_summary(finding: dict) -> bool:
    """该条是否是「工具可读性」摘要（手写/勾选未识别，不计为记录缺陷）。"""
    if not isinstance(finding, dict):
        return False
    meta = _aggregate_meta_obj(finding.get("aggregate_meta"))
    return bool(meta and meta.get("readability"))


def needs_manual_check(finding: dict) -> bool:
    """该条是否只应出现在「需人工核对」集合（B12-2 / 2026-11-23 扩展）。

    **结构化字段判定**：只看 `evidence_strength` 与 `type`，绝不匹配描述关键词 ——
    同一句话改个标点就不该换通道。

    两条判据：

    1. `evidence_strength == "unreadable"` —— 写入期就声明了"不可读"；
    2. **类型本身即不可判**（`MANUAL_ONLY_TYPES`）—— `signature_unreadable`
       的语义就是"签名辨认不可靠、无法排除同一人复核"，它不是一条可断定的
       记录缺陷。历史数据（r14 及更早、`evidence_strength` 列存在之前）里
       该类型字段为空，只按字段分流会把它留在主清单（实测 p26 两条）；
       类型级判定对新旧数据同时生效。

    缺字段/未知值一律 False（保守留在主清单）。
    """
    if not isinstance(finding, dict):
        return False
    if str(finding.get("evidence_strength") or "").strip().lower() == \
            EVIDENCE_STRENGTH_UNREADABLE:
        return True
    return normalize_finding_type(finding.get("type")) in MANUAL_ONLY_TYPES


def split_manual_check(findings: list[dict]) -> tuple[list[dict], list[dict]]:
    """把 findings 分成（主问题清单, 需人工核对集合）—— 顺序稳定。

    读侧唯一分流入口：报告、复核页 SSR、AJAX 列表都调这里，避免三处各写
    一套判据（否则某个出口会把"证据不足"重新摆回主清单）。
    """
    main: list[dict] = []
    manual: list[dict] = []
    for f in findings:
        (manual if needs_manual_check(f) else main).append(f)
    return main, manual


def tier_counts(findings: list[dict]) -> dict[str, int]:
    """按分级统计条数（面板三色计数条的前两色）。

    只统计"由 finding 承载"的分级（rule/llm）；`pass` 是覆盖面概念、不来自
    finding，由 `rule_coverage()` 提供，故不在此处硬编码。
    """
    counts = {t: 0 for t in FINDING_TIERS}
    for f in findings:
        if not isinstance(f, dict):
            continue  # 与 attach_review_tier 同款容错（上游可能混入非 dict）
        t = f.get("tier") or review_tier(f.get("source"))
        if t in counts:
            counts[t] += 1
    return counts


# ── P0-2 同页同类型聚合（呈现层降噪）────────────────────────────────────────
#: 严重度排序（数值小 = 更严）。未知值按 `info` 处理 —— 与前端
#: `severityZh.get(x, x)` 的"未知不升级"口径一致。
_SEVERITY_RANK: dict[str, int] = {"critical": 0, "warning": 1, "info": 2}
_SEVERITY_NAME: tuple[str, ...] = ("critical", "warning", "info")


def _severity_rank(sev: object) -> int:
    return _SEVERITY_RANK.get(str(sev or "").strip().lower(), 2)


def group_findings(items: list[dict]) -> list[dict]:
    """把「同一页 + 同一 type」的 findings 聚合为组，顺序稳定。

    返回 `[{"page", "type", "severity", "items"}]`：

    - 组按**首次出现**排序，组内保持输入顺序；
    - `severity` 取组内**最高**（critical > warning > info，未知按 info）。
      不能取组首条：`order=confidence` 分支的输入按置信度排序而非严重度，
      取首条会把 critical 藏进 info 组（GMP 假阴性）；
    - 单条条目单独成组 —— 呈现层据此退回普通卡片（不改变任何卡片的语义）。

    这是**呈现层聚合**：不合并、不删除、不改写任何 finding 的字段与状态；
    组级批量裁决仍逐条落库（每条各有自己的审计记录）。

    缺 `page` 或 `type` 的条目**各自成组**（不与其他缺键条目合并）：
    缺键合并会把无关条目并进同组，组级批量裁决会误伤。
    非 dict 条目被跳过（与 `tier_counts` 的容错口径一致；上游只喂 dict）。
    """
    groups: dict[tuple[object, object], dict] = {}
    for idx, f in enumerate(items):
        if not isinstance(f, dict):
            continue
        page, ftype = f.get("page"), f.get("type")
        key: tuple[object, object] = (
            (page, ftype) if page is not None and ftype else ("__singleton__", idx)
        )
        group = groups.get(key)
        if group is None:
            groups[key] = {
                "page": page,
                "type": ftype,
                # 归一成已知枚举：未知值在 summary 上会原样显示英文
                #（前端映射取不到就回落原文），归一为 info 才是"不升级"。
                "severity": _SEVERITY_NAME[_severity_rank(f.get("severity"))],
                "items": [f],
            }
            continue
        group["items"].append(f)
        if _severity_rank(f.get("severity")) < _severity_rank(group["severity"]):
            group["severity"] = _SEVERITY_NAME[_severity_rank(f.get("severity"))]
    return list(groups.values())


# ── 置信度评分（T2.4 迁出 api/review.py）─────────────────────────────────────
_CONF_BASE = 0.85
_CONF_LLM_GEN_PENALTY = 0.15   # llm_cross/llm_fallback/user_rule（自然语言生成）
_CONF_LLM_PAGE_PENALTY = 0.10  # llm_page（结构化提取，稍可靠）
_CONF_PAGE_FLAG_PENALTY = 0.20  # 所在页带 OCR 警告/稀疏/截断/grounding 横幅
_CONF_MIN, _CONF_MAX = 0.30, 0.95


# 页面级完整性告警键（OCR 侧链 + 结构化裁剪 + schema 修复）。任一中招即视为
# "该页证据不完整"，置信度下调并建议人工复核。
PAGE_FLAG_KEYS: tuple[str, ...] = (
    "_ocr_warning",
    "_ocr_sparse",
    "_ocr_truncated",
    "_grounding_warn",
    "_truncated_warn",
    "_schema_warn",
)


def page_is_flagged(page_data: dict | None) -> bool:
    """该页结构化结果是否带完整性告警（写/读两侧共用同一判据）。"""
    if not isinstance(page_data, dict):
        return False
    return any(page_data.get(k) for k in PAGE_FLAG_KEYS)


def confidence_for(finding: dict, page_flagged: bool = False) -> float:
    """单条 finding 的**风险优先级**评分 [0.30, 0.95]（排序用，不是概率）。

    信号：来源确定性（规则层 > LLM 结构化提取 > LLM 自然语言生成）+ 所在页
    完整性标记。评分范围有上下界，防止单信号把优先级推到极端。

    ⚠️ T-P2-2：这是确定性的**代理指标**，没有用人工标注校准过，因此
    **不能**读成"这条有 85% 概率是真缺陷"。要么按金标集做可靠性校准，
    要么在展示层明确标注为"来源优先级"（当前取后者，见 review.html 总览文案）。
    """
    score = _CONF_BASE
    src = finding.get("source") or "rule"
    if src in ("llm_cross", "llm_fallback", "user_rule"):
        score -= _CONF_LLM_GEN_PENALTY
    elif src in ("llm_page", "vlm"):
        score -= _CONF_LLM_PAGE_PENALTY
    if page_flagged:
        score -= _CONF_PAGE_FLAG_PENALTY
    return round(max(_CONF_MIN, min(_CONF_MAX, score)), 2)


# ---------------------------------------------------------------------------
# N2 复核保障分层：auto（免复核）/ suggest（建议采纳）/ manual（需复核）
# ---------------------------------------------------------------------------
# 回答用户"哪些结论我可以不再看"。判据刻意保守（校准不足 ⇒ 宁可错划
# "需复核"，不可错给"免复核"）：
#   auto    — 确定性规则命中 + rule_id + OCR 原文证据 + 证据非 unreadable
#             + 该 rule_id 金标校准 sufficient（P2，见 _rule_calibration）。
#             只有这一层能说"机器已核对"；徽章**不改 finding.status**
#             （人工始终是最终裁决者，分层是建议不是自动放行）。
#   manual  — 证据不足 / 页面 OCR 不完整 / 系统降级守卫 / 跨页或兜底 LLM /
#             机器无法核定的类型 / 聚合摘要（需展开逐条核对）。
#   suggest — 其余（单页 LLM/VLM、用户规则、缺证据字段的旧规则行）：
#             建议采纳，但请确认。
# 读时推导、不落库（同 region_ref 先例）：判据随金标校准演进，旧 job 自动跟进。

_ASSURANCE_MANUAL_SOURCES = frozenset({"llm_cross", "llm_fallback"})
_ASSURANCE_MANUAL_TYPES = frozenset({"spec_unverifiable", "signature_unreadable"})

# ── P2 金标校准快照（auto 层的准入判据）─────────────────────────────────────
# 双快照纪律（P0b）：
#   合成 `docs/FINDING_CALIBRATION.json`（build_calibration.py，构造性标签）
#   真实 `docs/FINDING_CALIBRATION_REAL.json`（build_real_calibration.py，
#   真实批记录 × 人工标注）。真实 veto 否决合成 sufficient；真实 sufficient
#   独立授权；缺真实快照 ⇒ 回落合成判据。
# 消费侧**只读快照**（与 dependency_vulns 同一模式）：运行期零评测开销、
# 离线可用。惰性加载 + 模块级缓存（测试可 monkeypatch `_calibration_cache` /
# `_CALIBRATION_PATH` / `_real_calibration_cache` / `_REAL_CALIBRATION_PATH`）。
# **fail-closed**：缺文件 / 坏 JSON / 缺条目 / sufficient 非显式 True ⇒
# 一律视为未校准（auto 降 suggest）；真实快照损坏 ⇒ 全部规则降级。
_CALIBRATION_PATH = Path(__file__).resolve().parents[1] / "docs" / "FINDING_CALIBRATION.json"
_calibration_cache: dict[str, bool] | None = None

_REAL_CALIBRATION_PATH = (
    Path(__file__).resolve().parents[1] / "docs" / "FINDING_CALIBRATION_REAL.json"
)
_real_calibration_cache: dict[str, dict] | None = None
_real_calibration_broken = False


def _rule_calibration() -> dict[str, bool]:
    """rule_id → sufficient。读不到/解析不出 ⇒ 空表（没有任何规则可免复核）。"""
    global _calibration_cache
    if _calibration_cache is None:
        try:
            data = json.loads(_CALIBRATION_PATH.read_text(encoding="utf-8"))
            per_rule = data.get("per_rule") or {}
            _calibration_cache = {
                str(rid): isinstance(b, dict) and b.get("sufficient") is True
                for rid, b in per_rule.items()
            }
        except (OSError, ValueError):
            _calibration_cache = {}
    return _calibration_cache


def _real_rule_calibration() -> tuple[dict[str, dict], bool]:
    """真实快照：rule_id → {sufficient, veto}，外加损坏标记。

    缺文件 ⇒ 空表 + 未损坏（真实信号尚未建立，回落合成判据）；
    坏 JSON / 结构不符 ⇒ 空表 + 损坏（fail-closed，连合成 sufficient 也降）。
    """
    global _real_calibration_cache, _real_calibration_broken
    if _real_calibration_cache is None:
        try:
            data = json.loads(_REAL_CALIBRATION_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("per_rule"), dict):
                raise ValueError("真实校准快照结构不符")
            _real_calibration_cache = {
                str(rid): {
                    "sufficient": isinstance(b, dict) and b.get("sufficient") is True,
                    "veto": isinstance(b, dict) and b.get("veto") is True,
                }
                for rid, b in data["per_rule"].items()
            }
        except FileNotFoundError:
            _real_calibration_cache = {}
        except (OSError, ValueError):
            _real_calibration_cache = {}
            _real_calibration_broken = True
    return _real_calibration_cache, _real_calibration_broken


def rule_is_calibrated(rule_id: str | None) -> bool:
    """该规则是否可免复核。真实 veto 优先否决；未知 rule_id ⇒ False。"""
    if not rule_id:
        return False
    real, broken = _real_rule_calibration()
    if broken:
        return False
    entry = real.get(str(rule_id))
    if entry:
        if entry["veto"]:
            return False
        if entry["sufficient"]:
            return True
    return _rule_calibration().get(str(rule_id), False)


def review_assurance(
    finding: dict,
    page_flagged: bool = False,
    extraction_uncertain: bool = False,
) -> tuple[str, str]:
    """返回 (保障层级, 中文理由)。理由进徽章 title —— 复核员要知道"为什么"。"""
    if extraction_uncertain:
        return "manual", "本页 OCR 不完整，缺失值可能只是抽取失败，请对照 PDF 原文"
    if needs_manual_check(finding):
        return "manual", "证据不足（空白/无法辨认），无法对照原文，请查 PDF 原图"
    if page_flagged:
        return "manual", "本页 OCR 不完整，分析结论需对照原文核对"
    if finding.get("guard_reason"):
        return "manual", "系统已对该结论降级/设限，请人工复核"
    src = (finding.get("source") or "").strip()
    if src in _ASSURANCE_MANUAL_SOURCES:
        return "manual", "跨页/兜底 LLM 结论，证据链不完整，请人工复核"
    ftype = (finding.get("type") or "").strip()
    if ftype in _ASSURANCE_MANUAL_TYPES:
        return "manual", "该类问题机器无法核定，请对照原文/规格文件"
    if is_document_scope(finding) or _aggregate_meta_obj(finding.get("aggregate_meta")):
        return "manual", "聚合摘要，请展开明细逐条核对"
    if (
        src == "rule"
        and finding.get("rule_id")
        and str(finding.get("ocr_text") or "").strip()
        and str(finding.get("evidence_strength") or "") != "unreadable"
    ):
        if rule_is_calibrated(finding.get("rule_id")):
            return "auto", "确定性规则命中、有 OCR 原文证据且已通过金标校准，可免复核"
        return "suggest", "规则命中但未经金标校准或校准样本不足，请对照原文确认后采纳"
    if src == "user_rule":
        return "suggest", "用户自定义规则命中，请对照原文确认后采纳"
    return "suggest", "LLM 辅助判读结论，建议快速确认后采纳"


def attach_assurance(
    findings: list[dict], flagged_pages: set[int] | None = None
) -> list[dict]:
    """就地写入 assurance / assurance_reason / extraction_uncertain。"""
    flagged = flagged_pages or set()
    for f in findings:
        page_flagged = f.get("page") in flagged
        uncertain = is_extraction_uncertain(f, page_flagged)
        level, reason = review_assurance(
            f, page_flagged=page_flagged, extraction_uncertain=uncertain
        )
        f["assurance"] = level
        f["assurance_reason"] = reason
        f["extraction_uncertain"] = uncertain
    return findings


def assurance_counts(findings: list[dict]) -> dict[str, int]:
    """三层计数（SSR 首屏与 AJAX 翻页共用同一口径）。"""
    counts = {"auto": 0, "suggest": 0, "manual": 0}
    for f in findings:
        lvl = f.get("assurance")
        if lvl in counts:
            counts[lvl] += 1
    return counts
