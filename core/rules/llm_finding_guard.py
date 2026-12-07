"""LLM finding 收权复核（B1-6）—— LLM 只"取值"，判定由确定性代码裁决。

背景（Round 43 视觉直读原页实测）
--------------------------------
LLM 同时做了两件它不该单独做的事：**自己从 OCR 文本里挑值** + **自己下判定**。
由此产生五类假阳性，根因是同一个：

| 形态 | 实例（真实 51 页 e2e） | 该形态的确定性反证 |
|---|---|---|
| ① 日期方向反 | p2「审核 2025.01.30 **晚于** 当前 2026.09.18」 | 2025 < 2026 ⇒ 声明的方向与事实相反 |
| ② 列串位 | p17「P3 实际值为 `'A'`」／「F3 为 `'2025.01.21'`」 | 声明的值在结构化抽取里查无此值 |
| ③ 跨字段串位 | p6「接收结束 `13:6` 早于开始 `09:00`」 | 结构化里 `09:00 → 09:52`，根本不存在倒序 |
| ④ 类型错配（勾选读反） | p39「参数值为**否**，不符合规格范围」 | 布尔值不是数值，不构成"超差" |
| ⑤ 凭空数字 | p6「操作者签名日期 `18222`」 | 该数字不在 OCR 原文中 |

对策：把"判定"从 LLM 手里收回到规则层 —— LLM findings 落库前过四层复核。
**再调提示词是治标**（LLM 的输出形态不可穷举，而判据是确定的）。

四层复核
--------
- **L1 值形态合法性**：`param_out_of_spec` 声明的"实测值"必须是数值形态，
  且必须能在该页结构化抽取的 `(名称, spec, actual)` 三元组里定位到。
  非法形态 / 查无此值 ⇒ **抑制**（判定在逻辑上不成立）。
- **L2 溯源可判性**：finding 文案里的长数字必须能在 OCR 原文中定位（复用
  `page_analyzer._value_grounded` 同源实现）。不可定位 ⇒ **降级**
  （疑似幻觉，保留给人工看，但不给 critical）。
- **L3 判据重算**：对有确定性判据的类型，用规则层**同一套代码**重算。
  ⚠️ **Round 46 修正**：两条 L3 路径的结论都**不能把"判不了"当成"判据确凿"**
  （旧版正是这样做的，实测冤枉抑制了 p43/p46 五条文案**明写**「开始时间晚于
  结束时间」的条目）：
  - `time_reversal` 用 `parsing._parse_time_interval`/`_interval_after` 重算，
    结果为**三态** —— 可解析工序均无倒序 ⇒ 抑制；确有倒序 ⇒ 保留；
    **一个可解析工序都没有 ⇒ 降级**（判不了）；
  - 文案声明的**先后方向**（`suspicious_date`/`signature_time_anomaly` 等）：
    两侧**都是记录内的日期** ⇒ **降级**（错的只是表述，日期对本身仍需人工核对）。
- **L3 日期语义**（B1-4，Round 48 新增）：把"日期比较"从 LLM 自由裁量收回来。
  ⚠️ 两条判据都**只否定可证伪的前提、绝不猜真值**（fail-open）：
  - ① `_check_current_date_reference`：比较的**参照物是「当前日期/当前年份」**
    ⇒ 该比较不构成异常（过去日期早于现在本是记录常态）⇒ **抑制**。
    与 Round 46 版的关键差别是**方向无关** —— 旧实现只在"方向反"时抑制，
    于是方向**恰好对**的条目（实测 23 条里 22 条）全部漏网。
    **例外**：记录内日期**晚于**自述当前日期 ⇒ 真未来日期 ⇒ 保留。
  - ② `_check_production_date_premise`：finding 引用「生产日期 X」而 X 恰是
    **文档级单源**解析出的当前日期 ⇒ 把当前日期当成了生产日期 ⇒ **抑制**。
    单源由 `_document_current_dates` **一次解析、全页复用**（实测同一次运行里
    7 页把当前日期当生产日期 ⇒ p28 说"生产日期 2026-09-18"、p38 说"2025年01月20日"
    自相矛盾）。**只做否定、不做选择**：候选里 `2025-01-25`(7 页) 比
    `2025-01-20`(6 页) 还多、该记录本是多子批复合体 ⇒ 无唯一真值，猜真值正是
    本缺陷要根除的失败模式。引用值与**本页**抽取不一致 ⇒ 降级（弱证据）。
- **L4 severity 封顶**：LLM 独断的 `critical`，若无 L3 确定性背书 ⇒ 降为
  `warning` 并注明"未经规则层复核，待人工核对"。规则层的 `critical`
  （source='rule'）不经过本模块，不受影响。
  ⚠️ 本封顶是**无条件**的 ⇒ "LLM 源不残留 critical" 这条断言**无判别力**
  （任何 LLM 输入都不可能有 critical）。验收必须落在"逐条处置是否正确"上，
  不得只看"0 critical"（见 `devlogs/_replay/verify_b14.py`）。

设计原则（工程约束）
--------------------
- **绝不删除**：抑制一律走调用方的 `finding_suppressions` 台账（留 reason +
  evidence，可回退、可抽检）。本模块只**产出明细**，不碰 DB。
- **fail-open**：判不了的一律保留。本模块只做"有反证才降级/抑制"，
  绝不因"没证据支持"而丢条目 —— 漏检比误报在 GMP 场景代价更高。
- **纯函数 / 零 LLM 调用 / 零 IO**：可用真实数据离线回放验收（见
  `devlogs/_replay/`），也可被变异验证直接打断言。

调用方
------
- `core/pipeline/stage2.py`（`source='llm_page'`，单页）
- `core/pipeline/stage3.py`（`source='llm_cross'/'llm_fallback'`，跨页）

模块结构（TODO 0-86 拆分）
------------------------
判据按层物理拆分，避免单文件越过维护阈值：
- ``llm_guard_values``：L1 值形态 / L2 溯源；
- ``llm_guard_dates``：L3 日期与先后判据；
- ``llm_guard_checks``：跨零点 / 姓名 / 推测 / 手写等内容判据与文案收口。
本模块保留编排（``review_llm_findings``）、写路径（``apply_review``）与层级标注。
"""

from __future__ import annotations

import logging
import re

from core.finding_quality import (
    is_compliant_claim,
    is_review_check_date_claim,
    is_signature_order_claim,
)
from core.rules.llm_guard_checks import (
    _CROSS_MIDNIGHT_TYPES,
    _check_handwritten_numeric_conclusion,
    _check_name_variant_claim,
    _check_speculative,
    _is_cross_midnight_clock_claim,
    check_anomaly_checkbox_claim,
    check_batch_subbatch_claim,
    check_label_row_filled_claim,
    check_na_value_claim,
    check_sig_covered_blank_rows,
    check_tail_date_claim,
    check_trailing_blank_rows,
    handwritten_caveat_clause,
    hedge_signature_name_claim,
    sanitize_accusatory_wording,
)
from core.rules.llm_guard_dates import (
    _REVERSAL_TEXT_RE,
    _check_current_date_reference,
    _check_declared_order,
    _check_production_date_mismatch,
    _check_production_date_premise,
    _check_same_day_contradiction,
    _document_current_dates,
    _recompute_time_reversal,
)
from core.rules.llm_guard_values import (
    LLM_SOURCES,
    _SEV_RANK,
    _check_grounding,
    _check_spec_value_shape,
    _finding_text,
    _spec_value_unlocatable,
)

logger = logging.getLogger(__name__)

#: 可能承载"签名日期先后"断言的类型。**按内容判定，类型只是防越界的白名单**：
#:   - `signature_time_anomaly`：本裁定最常出现的类型；
#:   - `user_rule`：命中用户规则时的**原始 type**（`source` 由 type 反推，
#:     见 `llm_checks._llm_based_check`）。实测 1619/1620 就是
#:     `user_rule critical` 的签名先后断言 —— 旧实现只认前者，整类漏网；
#:   - `signature_mismatch`：LLM 会把同一条"先后"断言错标成姓名不符。
#:     实测 51 页 `#1562`（p18）与 `#1413` **文案逐字相同**，只有 type 不同
#:     （`signature_mismatch` vs `signature_time_anomaly`）—— 不纳入就会
#:     同一条结论漏一条、留一条。真正的"姓名不符"文案没有先后关系词，
#:     `_is_signature_order_claim` 不会命中（见反向控制用例）。
_ORDER_CLAIM_TYPES = frozenset({
    "signature_time_anomaly", "signature_mismatch", "user_rule",
})


# R102/CR-29：实现已上移到 `core.finding_quality`（叶子模块），此处只留别名，
# 调用点与既有测试不变；**不要再在本地复制一份判据**。
_is_signature_order_claim = is_signature_order_claim


# ⚠️ R111（2026-10-26）：CR-28 的**抑制分支已撤销**，上面这组常量与别名
# 在本模块里已无调用点。**保留**而不是删除，原因有二：
#   ① `tests/unit/test_r102_trash_type.py` 用它守着"判据只有一份实现"这条
#      不变式（`_is_signature_order_claim is is_signature_order_claim`）；
#   ② `devlogs/_verify/r96_mutate.py`、`r97_c1_user_rule_audit.py` 这些
#      历史回放脚本仍按名字引用它们，删了会让旧证据无法复跑。
# 它们不再参与任何判定 —— 别看到"没被调用"就把它们接回判定链。

# ── 主入口 ─────────────────────────────────────────────────────────────

def review_llm_findings(
    findings: list,
    *,
    structured_by_page: dict | None = None,
    raw_by_page: dict | None = None,
) -> tuple[list, list[dict], list[dict]]:
    """对 LLM 产出的 findings 做四层复核（收权）。

    Args:
        findings: LLM 生成的 finding dict 列表（source ∈ ``LLM_SOURCES``）。
            非 LLM source 的条目原样保留（规则层是判据来源，不被复核）。
        structured_by_page: ``{page: structured_dict}`` —— 页级抽取结果，
            供 L1 定位实测值、L3 重算判据。
        raw_by_page: ``{page: raw_html}`` —— OCR 原文，供 L2 溯源。

    Returns:
        ``(kept, downgraded, suppressed)``

        - ``kept``: 原样保留的 finding（含被 L3 证实者与未经本模块判定者）。
          ⚠️ 旧 docstring 提到的 ``_guard_corroborated`` 标记**从未实现** ——
          Round 46 删除该描述，以免文档承诺一个不存在的字段。
        - ``downgraded``: ``[{"finding", "from_severity", "to_severity",
          "reason", "rule"}]`` —— 保留但 severity 降低。
        - ``suppressed``: ``[{"finding", "reason", "evidence"}]`` ——
          与 ``spec_guard.suppression_rows`` 同形，可直接写抑制台账。
    """
    structured_by_page = structured_by_page or {}
    raw_by_page = raw_by_page or {}
    kept: list = []
    downgraded: list[dict] = []
    suppressed: list[dict] = []

    # B1-4 ②：**文档级单源**解析一次，全页复用（禁止各页各解 —— 那正是缺陷本身）。
    current_dates = _document_current_dates(findings)

    # R111：确定性规则 R9b 已经逐人逐日核对过「检查人 ⇄ 复核人」这一对的页。
    # 那些页上 LLM 常再写一句「复核人签名日期早于检查人签名日期。」—— 无姓名、
    # 无日期，信息量严格小于规则那条，并列展示就是用户 A9 抱怨的重复噪声。
    # 只在**同一页**抑制，且只抑制同一对角色（`is_review_check_date_claim`），
    # 不按类型一刀切 —— 同页其它签名问题（姓名不符、缺日期）照常保留。
    _r9b_pages = {
        f.get("page") for f in findings
        if isinstance(f, dict) and f.get("rule_id") == "R9b"
    }

    for f in findings:
        if not isinstance(f, dict):
            kept.append(f)
            continue
        # R95：**逻辑自证其伪**的文案与来源无关 —— `user_rule` 命中同样是
        # LLM 判定（见 core/rules/llm_checks._user_rules_section），却因为
        # 被当作"确定性判据"而整体绕过了本模块。实测该绕过让 7 条
        # 「日期相同却断言早于」的 critical 直达复核页（A1/A3）。
        # 故本项检查放在来源过滤**之前**，只此一项对所有来源生效。
        _contradiction = _check_same_day_contradiction(f)
        if _contradiction:
            suppressed.append({
                "finding": f,
                "reason": _contradiction,
                "evidence": {
                    "rule": "core.rules.llm_finding_guard",
                    "page": f.get("page"),
                    "type": f.get("type"),
                    "guard_layer": "L3",
                },
            })
            continue
        # ── R111（2026-10-26）：CR-28 的整体抑制**已撤销** ──────────────
        #
        # 历史：R96 曾按用户 2026-10-22 的裁定，把「两处签名日期的先后」
        # **一律抑制**（10 页 1594/1619/1598/1615、51 页 1413/1562）。
        # 该裁定的依据是"同一张表单不同栏目本来就不同步填写"。
        #
        # R111 撤销它，理由是用户 2026-10-26 自己改判：**复核人与检查人的
        # 日期必须一致** —— 这两个角色在同一轮放行里前后脚签，日期不同
        # （早于、晚于都算）就是异常。原裁定把 p7 那条「复核人 2025.06.04
        # 早于检查人 2025.06.21」当成正确行为，恰恰判反了。
        #
        # 撤销后有两件事**必须**同时成立，缺一条就是新的静默：
        # ① 复核⇄检查 这一对不但不抑制，还要**抬到 warning**（见本函数末尾
        #    的 post-pass）—— 确认过的异常不该停在 info 里被忽略；
        # ② 其余签名先后（操作人⇄复核人、复核人⇄批准人…）**恢复原判**，
        #    不再抑制。它们不是"已确认正常"，只是"未裁定"，抑制等于替
        #    用户下结论（R96 之前 `_l3_down` 的降级/年份线索本来就该留着）。
        #
        # ⚠️ 别再退回"按 type 一刀切"：实测 28 条 `signature_time_anomaly` 里
        # 混着「姓名不一致」「签名缺失」「发放日早于起草日」「年份写错」，
        # 按类型处理会一起吞掉。这里的判据始终是**文案内容**。
        # R99/CR-6：**两个不带日期的时刻比大小**不构成可证伪的断言。
        # 实测 p24 `#1426`/`#995`「浓缩开始时间（14:12）晚于结束时间（08:18）」
        # —— 原页是 01-22 14:12 开始、01-23 08:18 结束，跨了一次零点，属正常
        # 跨日生产；规则层（R1-a）已按 CR-6 不再发，LLM 这条必须同样处理，
        # 否则"规则修好了、LLM 那条还在"，复核员看到的仍然是误报。
        # 位置与 CR-28 相同（来源过滤之前），`user_rule` 一并覆盖。
        if str(f.get("type") or "") in _CROSS_MIDNIGHT_TYPES \
                and _is_cross_midnight_clock_claim(str(f.get("description") or "")):
            suppressed.append({
                "finding": f,
                "reason": (
                    "两个不带日期的时刻无法区分「同一天倒序」与「跨零点」"
                    "（跨日生产是正常写法）⇒ 不作为缺陷"
                ),
                "evidence": {
                    "rule": "core.rules.llm_finding_guard",
                    "page": f.get("page"),
                    "type": f.get("type"),
                    "guard_layer": "L3",
                },
            })
            continue
        # R104/P1-6：**自证合规的条目不是缺陷**。
        # 实测 `8df2f568` p9 一条 `self_review`：「……操作人与复核人不同，
        # 符合要求。但需注意……」—— 前半句自己在说没问题，却作为缺陷入库。
        # 危害不是"多一条"，而是复核员会认为**系统把合规项也当缺陷**，
        # 整条流水线的可信度一起下降。
        #
        # 与 A1/CR-28/CR-6 同位置（来源过滤**之前**）：文案自证合规与来源无关，
        # `user_rule` 同样适用（用户规则的产出说"符合要求"= 规则没命中）。
        # 判据在 `core.finding_quality.is_compliant_claim`（纯文案，单点实现）。
        if is_compliant_claim(str(f.get("description") or "")):
            suppressed.append({
                "finding": f,
                "reason": (
                    "该条文案自身结论为合规（如「符合要求」），不构成缺陷 —— "
                    "入库只会让复核员以为系统把合规项也当问题"
                ),
                "evidence": {
                    "rule": "core.finding_quality.is_compliant_claim",
                    "page": f.get("page"),
                    "type": f.get("type"),
                    "guard_layer": "L0",
                },
            })
            continue
        if str(f.get("source") or "") not in LLM_SOURCES:
            kept.append(f)  # 规则层产出：判据来源，不复核
            continue
        page = f.get("page")
        structured = structured_by_page.get(page)
        raw_html = raw_by_page.get(page, "")

        # R111：同一页已由 R9b 给出更具体的结论（含两个姓名与两个日期）⇒
        # 本条是同一事实的重复表述。放在来源闸门**之后**：`user_rule` 是用户
        # 自己写的判据，不替它做去重。
        if page in _r9b_pages and is_review_check_date_claim(
            str(f.get("description") or "")
        ):
            suppressed.append({
                "finding": f,
                "reason": (
                    "同一页的「检查人 ⇄ 复核人」日期不一致已由确定性规则 R9b "
                    "逐人逐日核出（含姓名与两个日期），本条为同一事实的重复表述"
                ),
                "evidence": {
                    "rule": "core.rules.llm_finding_guard",
                    "page": page,
                    "type": f.get("type"),
                    "guard_layer": "R111-dedup",
                    "covered_by": "R9b",
                },
            })
            continue

        # ── 抑制类（强证据 —— 判定在逻辑上不成立）────────────────────
        reason = _check_spec_value_shape(f, structured)              # L1 形态非法
        if reason is None:
            # ① B1-4：异常依据是"记录内日期 vs 当前日期" ⇒ 不构成异常（方向无关）
            reason = _check_current_date_reference(f)
        if reason is None:
            # ② B1-4：前提引用的"生产日期"恰是本文档自述的当前日期 ⇒ 前提不成立
            reason = _check_production_date_premise(f, structured, current_dates)
        if reason is None:
            # ③ R108/P1-5：**"签名必须有日期"是表头说了算的，不是常识说了算**。
            # 实测真实表头只有两种写法：「…|签名」104 张、「执行人签名和日期」8 张。
            # 前者签名栏里就是「操作者郑旭 复核者吴伟胜」，没有日期格可填 ——
            # 系统却报「所有签名均无日期，无法进行时间逻辑检查」（29 条）。
            # 判据在 `core.signature_date_need`（与 blank_column 同一条理由：
            # 表头文案在结构化时就丢了，只有守卫链同时握着 raw_by_page）。
            from core.signature_date_need import unfounded_reason as _sig_date_unfounded

            reason = _sig_date_unfounded(f.get("description"), raw_html)
        if reason is None:
            # ④ R115（用户 2026-10-27）：**有效期是时间段，不是时间点**。
            # 原文自己给出了完整区间（「2025.03.05 至 2026.03.04」），检查日期
            # 落在区间**内** ⇒ "已过期/超期/失效"这类断言被它自己引用的数字证伪。
            # 这不是启发式猜测：区间与落点都在同一句里，是算出来的结论。
            # 只在"整段文案都在说有效期"时抑制 —— 复合文案里的真缺陷不能连坐。
            reason = _validity_interval_contradiction(f)
        if reason is None:
            # ⑤ B12-4 / E3：**N/A 与划线行不是"缺失"**。
            #    - 字段值在原页写的是 n/a/无/不适用 ⇒ "内容为空"被同页结构化值反证；
            #    - "多行空白数据行"若空白行只在表格末尾 ⇒ 印刷表单的未用行；
            #    - E3 四判据（原页无 N/A 字符串时的形态证据）：勾「无异常」、
            #      签名 rowspan 覆盖的末尾空白行、收尾行日期=页头生产日期、
            #      标签行签名日期齐全。全部 fail-open：无机器证据不抑制。
            #    判据在 `core.rules.llm_guard_checks`（结构化/原文是唯一事实源，
            #    不按描述关键词猜）。划线行的结构化标记 `struck`（prompt v7）
            #    在有数据后同样走这里。
            reason = check_na_value_claim(f, structured) \
                or check_trailing_blank_rows(f, raw_html, structured) \
                or check_anomaly_checkbox_claim(f, raw_html) \
                or check_sig_covered_blank_rows(f, raw_html) \
                or check_tail_date_claim(f, raw_html) \
                or check_label_row_filled_claim(f, raw_html) \
                or check_batch_subbatch_claim(f, structured_by_page)
        _l3_down = None
        if (
            reason is None
            and str(f.get("type") or "") == "time_reversal"
            and _REVERSAL_TEXT_RE.search(_finding_text(f))           # 仅当确实在断言倒序
        ):
            _rec = _recompute_time_reversal(structured)              # L3 同源重算（三态）
            if _rec is False:
                reason = (
                    "规则层用同源判据复核该页结构化数据（可解析工序均无倒序），"
                    "未发现时间倒序（LLM 结论无据，疑似跨行/跨字段串位）"
                )
            elif _rec is None:
                # Round 46：**判不了 ≠ 判据确凿**。旧版把"一个工序都解析不出"
                # 当成"确无倒序"而抑制，实测 p43×4 / p46 的文案**明写**
                # 「开始时间晚于结束时间」却被冤枉抑制。
                _l3_down = (
                    "该页结构化数据中没有可解析的工序时间，规则层无法复核该结论"
                    "（判不了 ⇒ 保留待人工核对，不作抑制）"
                )
        if reason is None:
            # L3 方向重算 —— Round 48 起只管"两侧都是记录内日期"的情形
            # （参照物是墙钟的已由 ① 独占处理）。
            _sup2, _down2 = _check_declared_order(f)
            reason = _sup2
            _l3_down = _l3_down or _down2
        if reason is not None:
            suppressed.append({
                "finding": f,
                "reason": reason,
                "evidence": {
                    "rule": "core.rules.llm_finding_guard",
                    "page": page,
                    "type": f.get("type"),
                    "guard_layer": _layer_of(reason),
                },
            })
            continue

        # ── 降级类（弱证据 —— 保留给人工，但不给高严重度）────────────
        sev = str(f.get("severity") or "info")
        weak = (
            _check_grounding(                      # L2 溯源（完全凭空）
                f, raw_html, exclude_dates=current_dates
            )
            or _spec_value_unlocatable(f, structured)   # L1 查无此值（弱证据）
            # 顺序即"理由的具体程度"：名字变体比"推测性表述"更具体，
            # 先说清是哪两个字差在哪，别让通用理由盖住它
            or _check_name_variant_claim(f)        # L3 名字 OCR 变体当"不同人"
            or _check_handwritten_numeric_conclusion(f, structured)  # 0-74 手写读数比较
            or _check_speculative(f)               # L1' 推测性表述
            or _check_production_date_mismatch(f, structured)  # ② 页内基准不一致
            or _l3_down                            # L3 判不了 / 方向反但日期对属记录内
        )
        to_sev = None
        downgrade_reason = weak
        if sev == "critical":
            # L4 封顶：LLM 的 critical 没有规则层确定性背书 ⇒ 不给 critical
            to_sev = "warning"
            if not downgrade_reason:
                downgrade_reason = (
                    "LLM 独断 critical，未经规则层确定性判据复核 ⇒ 降为 warning 待人工核对"
                )
        elif sev == "warning" and weak:
            to_sev = "info"   # 弱证据命中的 warning 再降一档（保留可见，去误导）
        if to_sev is not None and _SEV_RANK.get(to_sev, 2) < _SEV_RANK.get(sev, 1):
            downgraded.append({
                "finding": f,
                "from_severity": sev,
                "to_severity": to_sev,
                "reason": downgrade_reason,
                "rule": "core.rules.llm_finding_guard",
            })
            continue

        kept.append(f)

    kept = _raise_review_check_date(kept, downgraded)

    if suppressed or downgraded:
        logger.info(
            "LLM finding 收权复核：抑制 %d 条、改判 %d 条（L1 形态 / L2 溯源 / "
            "L3 判据重算 / L4 severity 封顶 / R111 复核⇄检查抬级）",
            len(suppressed), len(downgraded),
        )
    return kept, downgraded, suppressed


#: 复核⇄检查日期不一致时抬到的目标等级。定在 warning 而不是 critical：
#: 这两个日期不一致**确实是缺陷**（用户 2026-10-26 裁定），但它不像批号不一致
#: 那样能让整批记录失去放行依据 —— 多半是同一天里补签时写错了日期。
_REVIEW_CHECK_TARGET_SEV = "warning"


def _raise_review_check_date(kept: list, downgraded: list) -> list:
    """R111 后置：**复核人 ⇄ 检查人 的签署日期不一致 ⇒ 至少 warning**。

    为什么需要这一步（CR-28 撤销只做了一半）：
    旧实现把这类断言**整条抑制**，撤销抑制后它们会以 LLM 自己给的等级出现 ——
    实测多数是 ``info``。但用户 2026-10-26 的裁定是"这就是问题"：这两个角色
    在同一轮放行里前后脚签，日期**应当相同**（p7 那条「复核人 2025.06.04 早于
    检查人 2025.06.21」正是他点名要报的）。停在 info 里会被复核页折叠，
    等于换一种方式继续静默。

    为什么走 ``downgraded`` 通道而不是就地改 ``kept``：
    ``apply_review`` 是唯一写路径，它 ``out = list(kept)`` 之后再把
    ``downgraded`` 逐条物化（写 ``severity`` 与 ``guard_reason``）。若两边都放，
    同一条 finding 会入库两次。走通道还能把"为什么抬级"落进 ``guard_reason``。

    Args:
        kept: 已通过前面各层的 finding（含规则层产出）。
        downgraded: 就地追加改判记录（本函数会往里面写）。

    Returns:
        过滤后的 ``kept`` —— 命中项已移出，改由 ``downgraded`` 承载。

    ⚠️ **不动 ``source == "rule"``**：确定性层已经自己定了等级，守卫层不替它改判。
    """
    if not kept:
        return kept
    out = []
    for f in kept:
        if (
            isinstance(f, dict)
            and str(f.get("source") or "") != "rule"
            and _SEV_RANK.get(str(f.get("severity") or "info"), 1)
            < _SEV_RANK[_REVIEW_CHECK_TARGET_SEV]
            and is_review_check_date_claim(str(f.get("description") or ""))
        ):
            downgraded.append({
                "finding": f,
                "from_severity": str(f.get("severity") or "info"),
                "to_severity": _REVIEW_CHECK_TARGET_SEV,
                "reason": (
                    "复核人与检查人的签署日期不一致：这两个角色在同一轮放行里"
                    "前后脚签，日期应当相同（用户 2026-10-26 裁定，早于/晚于均为异常）"
                ),
                "rule": "core.rules.llm_finding_guard",
            })
            continue
        out.append(f)
    return out


def _validity_interval_contradiction(f: dict) -> str | None:
    """L3（强证据 · 抑制）：有效期断言被它自己引用的区间**证伪**。

    用户 2026-10-27：「我们 BatchSentry 一定声称有效期是**时间段**
    （比如 2025.11.02-2026.11.01），而不是时间点；检查人所填写的日期会在仪器的
    有效期的时间段里填写 —— 我在 2026.02.06 检查，有效期是
    2025.03.05-2026.03.04，仪器处于有效期。」

    所以「有效期 2025.03.05-2026.03.04，检查日期 2026.02.06，已过期」是
    **可证伪**的：区间与落点都在同一句里，算一下就知道落点在区间内。

    只认 ``inside`` 一种结论。``not_expired``（只给了到期日）**不抑制** ——
    起点未知，检查日期可能早于起点，此时"在有效期内"并未被证明。

    纯度门槛见 :func:`core.finding_quality.is_pure_validity_claim`：
    复合文案（前半句说有效期、后半句说签名缺失）一律不动。
    """
    from core.finding_quality import is_pure_validity_claim, validity_verdict

    desc = str(f.get("description") or "")
    if not is_pure_validity_claim(desc):
        return None
    v = validity_verdict(desc)
    if v is None or v.status != "inside":
        return None
    assert v.start is not None
    return (
        f"原文自己给出的有效期区间是 {v.start.isoformat()} 至 {v.end.isoformat()}，"
        f"检查日期 {v.checked.isoformat()} 落在区间**内** ⇒ "
        f"「已过期/超期」不成立（有效期是时间段，检查日期落在其中即处于有效期）"
    )


def _layer_of(reason: str) -> str:
    """从理由文案反推复核层级（供审计 evidence 标记）。"""
    if "勾选/布尔形态" in reason or "日期形态" in reason or "非数值形态" in reason:
        return "L1-value-shape"
    if "时间倒序" in reason:
        return "L3-time-reversal"
    if "该值是本文档中 LLM 自述的" in reason:
        return "L3-date-baseline"
    if "该比较不构成异常" in reason:
        return "L3-current-date"
    if "表述方向有误" in reason:
        return "L3-declared-order"
    if "签名栏表头" in reason:
        return "L1-header-date-rule"
    if "有效期区间是" in reason:
        return "L3-validity-interval"
    if "N/A = 本栏不适用" in reason:
        return "L1-na-value"
    # E3 四判据（注意顺序：收尾日期理由里也含"签名栏跨行覆盖"，须先判）
    if "已勾选「无」" in reason:
        return "L1-anomaly-checkbox"
    if "收尾签署日期" in reason:
        return "L3-tail-date"
    if "签名栏跨行覆盖" in reason:
        return "L1-sig-covered-blank-rows"
    if "签名与日期均已填写" in reason:
        return "L1-label-row-filled"
    if "印刷表单固定行数" in reason or "抽取层标记 struck" in reason:
        return "L1-struck-or-blank-rows"
    if "同一主批号" in reason or "结构兼容" in reason:
        return "L1-batch-subbatch"
    if "不同文书类型" in reason:
        return "L1-batch-cross-record-type"
    return "L?"


def apply_review(
    findings: list,
    *,
    structured_by_page: dict | None = None,
    raw_by_page: dict | None = None,
) -> tuple[list, list[dict]]:
    """**落库（写路径）唯一入口**：复核 + 物化降级，返回 ``(final, suppressed)``。

    ``final`` = 保留项 + 已把 ``to_severity`` 写回 ``severity`` 的降级项
    （**不改动入参 dict**，返回新副本）；降级理由写入 ``guard_reason`` 字段
    —— **不拼进 description**（CR-1：那是内部语，不进用户可见文案）。
    ``suppressed`` 与 ``spec_guard.suppression_rows`` 同形，可直接写
    ``finding_suppressions`` 台账。

    ⚠️ **不要在调用方重写这段"重建 + 降级物化"逻辑** —— stage2/stage3 曾各自
    手抄一份，且与这里**已经漂移**（本函数对 description 做了 ``.rstrip()``，
    两处调用方没有），属 B3-4 登记的可维护性缺陷；机检
    ``tests/unit/test_llm_guard_single_impl.py`` 会抓住再复制。
    """
    kept, downgraded, suppressed = review_llm_findings(
        findings, structured_by_page=structured_by_page, raw_by_page=raw_by_page,
    )
    out = list(kept)
    for d in downgraded:
        nf = dict(d["finding"])
        nf["severity"] = d["to_severity"]
        # CR-1（R97）：降级理由**另存一列**，绝不拼进 description。
        # 理由里全是内部语（"L2 溯源失败"、"LLM 独断 critical"、"v4 prompt 已禁止"），
        # 复核员看的是记录缺陷，不是后端实现。更坏的一种实测形态（p22 `1563`）：
        # 业务正文本身为空，追加后整条只剩理由 —— 用户看到的就是一句后端日志。
        # 结论变更仍可解释（GMP）：理由落 `guard_reason`，审计/复核页可查。
        nf["guard_reason"] = d["reason"]
        out.append(nf)
    # R106/P1-3：**整栏全空 = 抽取不可判**，不是"记录缺失"。
    # 实测 `e50e9a7e` p3：确认栏每一行都是空 `<td></td>`（13 个），LLM 发
    # 「所有设备的'确认'栏均为空白，缺少确认签名」。用户看原页：那一列打了钩 ——
    # 是 OCR 没取到手写勾选。一整列所有行都空是**抽取失败**的形态（人手填一列
    # 极少一行都不填），但纯文本分不出"没填"与"没识别" ⇒ 唯一诚实的结论是不可判。
    # 与 CR-4（`signature_unreadable`）同一条原则：证据不可靠时不下缺陷结论。
    from core.blank_column import retype_blank_column_claims

    out, _blank_changes = retype_blank_column_claims(out, raw_by_page)
    if _blank_changes:
        logger.info(
            "  blank-column retype: %d 条「整栏空白」断言改判为不可判（%s）",
            len(_blank_changes),
            ", ".join(f"p{c['page']}「{c['column']}」×{c['rows']}" for c in _blank_changes[:5]),
        )
    # R107/P1-2：有效期类断言**只给单点日期**（「校验有效期(2025.05.30)」），
    # 复核员容易读成"有效期就是这一天"。原文里没有区间起点就**不编**起点，
    # 只补两件能算出来的事：到期日与检查日期相差多少天、区间起点未识别。
    # 类型层面由 `finding_quality._DESC_TYPE_SIGNALS` 把 `param_out_of_spec`
    # 纠正成 `suspicious_date`（UI 标题「参数超标」→「日期可疑」）。
    from core.finding_quality import validity_overdue_clause

    _vc = 0
    for _i, _f in enumerate(out):
        if not isinstance(_f, dict):
            continue
        _desc = str(_f.get("description") or "")
        if re.search(r"已超出\s*\d+\s*天", _desc):  # 已经补过 / LLM 自己写了天数
            continue
        _clause = validity_overdue_clause(_desc)
        if not _clause:
            continue
        _nf = dict(_f)
        _nf["description"] = _desc.rstrip() + _clause
        out[_i] = _nf
        _vc += 1
    if _vc:
        logger.info("  validity overdue annotated: %d 条（补「已超出 N 天」）", _vc)
    # R132 / TODO 0-75：指控性措辞收口。放在**最后**（降级/改判都已完成）：
    # 无论条目被保留还是降级，用户看到的文案都不得自称"篡改"。
    _acc = 0
    for _i, _f in enumerate(out):
        _san = sanitize_accusatory_wording(_f)
        if _san is None:
            continue
        out[_i] = _san
        _acc += 1
    if _acc:
        logger.info("  accusatory wording neutralized: %d 条（篡改/伪造 → 需人工核对）", _acc)
    # R133 / 0-74 收尾：降级只改了严重度，结论句仍然写着"存在逻辑错误" ⇒
    # 补一句面向复核员的附注（内部理由仍只在 guard_reason，不搬进来）。
    _hw = 0
    for _i, _f in enumerate(out):
        if not isinstance(_f, dict):
            continue
        _clause = handwritten_caveat_clause(_f)
        if not _clause:
            continue
        _nf = dict(_f)
        _nf["description"] = str(_nf.get("description") or "").rstrip() + _clause
        out[_i] = _nf
        _hw += 1
    if _hw:
        logger.info("  handwritten caveat annotated: %d 条（附「不作为偏差结论」）", _hw)
    # R133 / S4：签名姓名"缺失"断言补 OCR 口径（规则层早已有，LLM 侧没有）。
    _sn = 0
    for _i, _f in enumerate(out):
        if not isinstance(_f, dict):
            continue
        _hedge = hedge_signature_name_claim(_f)
        if not _hedge:
            continue
        _nf = dict(_f)
        _nf["description"] = str(_nf.get("description") or "").rstrip() + _hedge
        out[_i] = _nf
        _sn += 1
    if _sn:
        logger.info("  signature-name claim hedged: %d 条（补 OCR 漏识别口径）", _sn)
    # R13x：**日期先后断言自证校验**。LLM 常把两个日期读进来后自由组织一句
    # 比较语（实测 p2「记录发放人签字日期（2020.01.17）早于生产日期（2015.01.20）」
    # —— 2020 不早于 2015）。既有 L3 只重算有结构化数据的类型，`doc_version`
    # 这类自由文案没有入口。判据在 `core.date_claim_guard`（纯函数，只认
    # 同句两个可解析日期 + 明确先后词），矛盾时删除该句、理由落 guard_reason。
    from core.date_claim_guard import strip_contradictory_date_claims

    _dc = 0
    _checked: list = []
    for _f in out:
        if not isinstance(_f, dict) or str(_f.get("source") or "") == "rule":
            _checked.append(_f)
            continue
        _cleaned, _reasons = strip_contradictory_date_claims(
            str(_f.get("description") or ""))
        if not _reasons:
            _checked.append(_f)
            continue
        _note = "日期先后断言与数值矛盾，已剔除该句：" + "；".join(_reasons)
        if not _cleaned:
            # 整条文案只剩矛盾句 ⇒ 转抑制台账（抑制 ≠ 静默删除，可回退）。
            suppressed.append({
                "finding": _f,
                "reason": _note,
                "evidence": {
                    "rule": "core.date_claim_guard",
                    "page": _f.get("page"),
                    "type": _f.get("type"),
                    "guard_layer": "L3-date-claim",
                },
            })
            continue
        _nf = dict(_f)
        _nf["description"] = _cleaned
        _prior = str(_nf.get("guard_reason") or "").strip()
        _nf["guard_reason"] = f"{_prior}；{_note}" if _prior else _note
        _checked.append(_nf)
        _dc += 1
    out = _checked
    if _dc:
        logger.info("  date-claim contradiction stripped: %d 条", _dc)
    return out, suppressed
