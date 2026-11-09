"""日期 / 时刻解析、区间与跨零点判据（TODO 0-86 从 ``parsing.py`` 拆出）。

行为与拆分前**逐字一致**；调用方仍从稳定门面 ``core.rules.parsing`` 导入。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Optional

# Match 2015.01.27 / 2015-01-27 / 2015/01/27 / 2015.1.7 (with optional HH:MM or HH:MM:SS).
# Year prefix (19|20) lets us detect suspiciously old years (e.g. 1990) so R4
# can flag them — restricting to 20xx would hide them.
_DATE_RE = re.compile(
    r"(?<!\d)"                                       # no leading digit (avoid matching inside long digit run)
    r"((?:19|20)\d{2})[.\-/](\d{1,2})[.\-/](\d{1,2})"  # year-mon-day
    r"(?:[\sT]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"      # optional HH:MM or HH:MM:SS (ISO T separator)
)
# Match Chinese date format: 2024年5月7日 / 2024年05月07日 (with optional HH:MM)
_CN_DATE_RE = re.compile(
    r"((?:19|20)\d{2})年(\d{1,2})月(\d{1,2})日"
    r"(?:\s*(\d{1,2})[时:](\d{2})分?)?"
)
# Match a standalone HH:MM or HH:MM:SS
_TIME_ONLY_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")
# Match MM-DD HH:MM (no year — needs fallback_date for year)
# Used when high-quality scan has "07-17 14:30" without year prefix
_MD_TIME_RE = re.compile(
    r"(?<!\d)(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$"
)
# 「仅时刻 + 中文单位」（B1-16）：`09 时 00 分` / `08时 09分` / `19 时 15 分`。
# 需 fallback_date 补年月日（与 `_TIME_ONLY_RE` 同契约）。
#
# ⚠️ 三条硬约束，改动前务必读完（B1-16 实测）：
#   ① **整串锚定**。同一语料里还有 `22108时26分`、`2109时31分`、
#      `15时36分008232-2412017` 这类"批号/日期与时刻粘连"的噪声 ——
#      锚定后它们**仍然判不可解析**（判不了 ≠ 判据确凿；宁可缺，不可错）。
#   ② **分钟必须两位**（与 `_TIME_ONLY_RE` / `_CN_DATE_RE` 同一约定）：
#      放成 `\d{1,2}` 会让 `13时6` 被读成 13:06，而一位分钟在 OCR 语料里
#      与"被截断的数字"不可区分（p6 的 `13:6 m^3` 正是该风险的真实样本）。
#   ③ 不认"时/分"以外的单位，也不接受 `~` / `-` 区间形态（`01:01 ~ 01:27`）。
_CN_TIME_ONLY_RE = re.compile(r"^\s*(\d{1,2})\s*时\s*(\d{2})\s*分?\s*$")
# 「N日 + 时刻」：`21日 00 时36分` / `21日07时49分` / `20 日 17 时 29 分`。
# 月份/年份由 fallback_date 推定，故必须保守（见 `_DAY_WINDOW_DAYS`）。
_CN_DAY_TIME_RE = re.compile(
    r"^\s*(\d{1,2})\s*日\s*(\d{1,2})\s*时\s*(\d{2})\s*分?\s*$"
)
# `N日H时M分` 里"日"与 fallback 生产日期允许相差的天数。
#
# 为什么是 1：生产记录跨午夜是常态（同日或前后一天），此范围内**月份是确定的**。
# 再放宽就必须在"用本月还是相邻月"之间猜 —— 而 TODO B1-16 明确要求
# **不得猜月**，且实测 p15 的 `21日` 配 `production_date=1月27日`（差 6 天）、
# p46 的 `23日` 配一个伪造的当天日期（差 5 天）都属"输入里没有可用锚点"。
# ⇒ 超窗口一律返回 None：降级为"判不了"，不伪造结论。
_DAY_WINDOW_DAYS = 1
# Glued name+date like "庞明女署2027.01.17" — we already extract via _DATE_RE,
# but keep a fallback for cases without separator inside the date.
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
# OCR串扰: "2022/4/202205.07" -> take the trailing "2022.05.07".
# Allow optional separator between MM and DD (e.g. ".07" instead of "07").
_OCR_NOISE_DATE_RE = re.compile(
    r"(20\d{2})[/.\-]?(\d{1,2})?[/.\-](20\d{2})[.\-/]?(\d{2})[.\-/]?(\d{2})"
)


def _parse_time(s: Optional[str], fallback_date: Optional[str] = None) -> Optional[datetime]:
    """Parse a time string into datetime.

    Supported formats (in priority order):
      - "2015.01.27 14:30" / "2015-01-27 14:30" / "2015/1/7 9:05"
      - "2015.01.27 14:30:45" (with seconds)
      - "2015-01-27T14:30:00" (ISO 8601)
      - "2015.01.27"        / "2015-01-27"      / "2015/1/7"
      - "2024年5月7日" / "2024年05月07日 14时30分" (Chinese format)
      - "07-17 14:30"        -> uses fallback_date for year (no year prefix)
      - "11:04" / "11:04:30" -> uses fallback_date (e.g. page production_date)
      - "09 时 00 分" / "08时 09分" -> 中文单位时刻, uses fallback_date 的年月日
      - "21日07时49分" / "20 日 17 时 29 分" -> 日 + 中文单位时刻, uses fallback_date
        的年月, **仅当"日"与生产日期相差 <= `_DAY_WINDOW_DAYS` 天**才接受
      - "2022/4/202205.07"   -> OCR noise, clean to "2022.05.07"
      - "庞明女署2027.01.17"  -> extract via regex

    Returns None on parse failure (rule layer skips, does NOT raise).
    """
    if not s or not isinstance(s, str):
        return None
    raw = s.strip()
    if not raw:
        return None

    # 1) Standalone HH:MM or HH:MM:SS
    m = _TIME_ONLY_RE.match(raw)
    if m and fallback_date:
        fb = _parse_time(fallback_date)
        if fb:
            ss = int(m.group(3)) if m.group(3) else 0
            # 对抗审查 P1-5：_TIME_ONLY_RE 允许 "99:99" 类越界值（OCR 手写
            # 时间噪声高频出现），datetime.replace(hour=99) 抛 ValueError —
            # 本分支是全部 5 个分支中唯一漏掉 try/except 的，异常会传播出
            # 规则层直接炸掉整个 Stage 3（job error 而非 partial_review）。
            # docstring 承诺 "parse failure → None, does NOT raise"。
            try:
                return fb.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=ss)
            except ValueError:
                return None
        return None
    if m and not fallback_date:
        return None

    # 1b) MM-DD HH:MM (no year — needs fallback_date)
    m = _MD_TIME_RE.match(raw)
    if m and fallback_date:
        fb = _parse_time(fallback_date)
        if fb:
            try:
                ss = int(m.group(5)) if m.group(5) else 0
                return fb.replace(month=int(m.group(1)), day=int(m.group(2)),
                                  hour=int(m.group(3)), minute=int(m.group(4)), second=ss)
            except ValueError:
                return None
        return None

    # 1c) 「N日 + 时刻」`21日07时49分` / `20 日 17 时 29 分`（B1-16）
    #     年月靠 fallback 生产日期推定 ⇒ 只在"日"与生产日期足够近时才接受，
    #     超出窗口返回 None（不猜月）。阈值依据见 `_DAY_WINDOW_DAYS` 注释。
    m = _CN_DAY_TIME_RE.match(raw)
    if m:
        fb = _parse_time(fallback_date) if fallback_date else None
        if not fb:
            return None
        try:
            cand = fb.replace(day=int(m.group(1)), hour=int(m.group(2)),
                              minute=int(m.group(3)), second=0)
        except ValueError:
            return None
        if abs((cand.date() - fb.date()).days) > _DAY_WINDOW_DAYS:
            return None
        return cand

    # 1d) 「仅时刻 + 中文单位」`09 时 00 分` / `08时 09分`（B1-16）
    #     与 `_TIME_ONLY_RE` 同契约：整个年月日都取自 fallback 生产日期。
    m = _CN_TIME_ONLY_RE.match(raw)
    if m:
        fb = _parse_time(fallback_date) if fallback_date else None
        if not fb:
            return None
        try:
            return fb.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0)
        except ValueError:
            return None

    # 2) OCR noise pattern "2022/4/202205.07"
    m = _OCR_NOISE_DATE_RE.search(raw)
    if m:
        year = m.group(3)
        mon = m.group(4)
        day = m.group(5)
        try:
            return datetime(int(year), int(mon), int(day))
        except ValueError:
            pass

    # 3) Chinese date format "2024年5月7日" / "2024年05月07日 14时30分"
    m = _CN_DATE_RE.search(raw)
    if m:
        year, mon, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4)) if m.group(4) else 0
        mm = int(m.group(5)) if m.group(5) else 0
        try:
            return datetime(year, mon, day, hh, mm)
        except ValueError:
            return None

    # 4) Normal date / datetime (YYYY.MM.DD / YYYY-MM-DD / YYYY/MM/DD, optional HH:MM:SS)
    m = _DATE_RE.search(raw)
    if m:
        year, mon, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4)) if m.group(4) else 0
        mm = int(m.group(5)) if m.group(5) else 0
        ss = int(m.group(6)) if m.group(6) else 0
        try:
            return datetime(year, mon, day, hh, mm, ss)
        except ValueError:
            return None

    # 5) Bare year "2022"
    m = _YEAR_RE.search(raw)
    if m:
        try:
            return datetime(int(m.group(1)), 1, 1)
        except ValueError:
            return None

    return None


def _extract_year(s: Optional[str]) -> Optional[int]:
    """Extract just the year from a date-ish string."""
    dt = _parse_time(s)
    if dt:
        return dt.year
    m = _YEAR_RE.search(str(s or ""))
    if m:
        return int(m.group(1))
    return None


# Match whether a time string carries an explicit time-of-day part
# ("14:30", "9:05", "14时30分"). Used to distinguish point-in-time values
# from date-only values (which span the whole day).
#
# ⚠️ B1-16：分隔符两侧**必须容忍空白**。实测本语料大量时刻写作 `09 时 00 分` /
# `08时 09分`（时/分两侧带空格）—— 旧式 `\d{1,2}[:时]\d{2}` 认不出它们，
# 于是**同一种形态只因空格**被判成两种精度：`21日07时49分` 是精确点，
# `09 时 00 分` 却成了"整天"区间 ⇒ 区间被放宽 ⇒ `_interval_after` 更难成立
# ⇒ 时序倒序被**系统性漏报**（判据与解析器不同源）。
_TIME_OF_DAY_RE = re.compile(r"\d{1,2}\s*[:时]\s*\d{2}")

def _parse_time_interval(
    s: Optional[str], fallback_date: Optional[str] = None
) -> Optional[tuple[datetime, datetime, bool]]:
    """Parse a time string into a (start, end, precise) interval.

    date-only strings ("2024-01-01") span the whole day:
    (00:00:00, next-day 00:00:00), precise=False — the true moment is
    somewhere in that day. Strings with an explicit time of day
    ("2024-01-01 14:30") collapse to a point (t, t), precise=True.

    Rule layer must compare intervals, not raw datetimes: comparing a
    date-only value (parsed as 00:00) against a datetime on the same day
    produces false time_reversal/signature_time_anomaly findings (a
    date-only "2024-01-01" would falsely look earlier than "2024-01-01 14:30").

    Returns None on parse failure (same contract as _parse_time).
    """
    dt = _parse_time(s, fallback_date)
    if dt is None:
        return None
    if _TIME_OF_DAY_RE.search(str(s or "")):
        return (dt, dt, True)
    return (dt, dt + timedelta(days=1), False)


def _interval_after(
    a: tuple[datetime, datetime, bool], b: tuple[datetime, datetime, bool]
) -> bool:
    """True when interval A lies entirely after interval B (start-side after end-side).

    Comparison semantics for date-only values (a[2] or b[2] is False) use the
    open interval bound: e.g. start="2024-01-02" (whole day) vs
    end="2024-01-01 14:30" is a real reversal, while start="2024-01-01 14:30"
    vs end="2024-01-01" (whole day) is NOT (they may coincide that day).
    """
    a_start, _a_end, a_prec = a
    b_start, b_end, b_prec = b
    if a_start > b_end:
        return True
    if a_start == b_end and not b_prec:
        return True
    return False


def _interval_before(
    a: tuple[datetime, datetime, bool], b: tuple[datetime, datetime, bool]
) -> bool:
    """True when interval A lies entirely before interval B (end-side before start-side).

    Mirror of _interval_after: a date-only A (open end bound) that touches
    B's start still counts as entirely before (e.g. whole-day "2024-01-01"
    vs point "2024-01-02 00:00"); two precise equal points do not.
    """
    a_start, a_end, a_prec = a
    b_start, _b_end, _b_prec = b
    if a_end < b_start:
        return True
    if a_end == b_start and not a_prec:
        return True
    return False


# ---------------------------------------------------------------------------
# 页级日期锚点 / 跨零点判定（R99：CR-5、CR-6）
# ---------------------------------------------------------------------------

def literal_has_date(lit) -> bool:
    """时刻字面量是否**自带**日期成分（年-月-日 或 月-日）。

    `_parse_time` 对"只有时刻"的输入（`11:04`）以及"无年份"的输入
    （`07-17 14:30`）都会用 `fallback_date` 补全。补出来的日期**不是记录里
    写的事实** ⇒ 跨日/跨页判序不成立。
    """
    if not lit or not isinstance(lit, str):
        return False
    return bool(
        _DATE_RE.search(lit)
        or _CN_DATE_RE.search(lit)
        or _MD_TIME_RE.search(lit)
    )


def _date_key(value) -> Optional[str]:
    """把日期/时刻字面量归一成 `YYYY-MM-DD`；取不到 ⇒ None（不猜）。"""
    if not value:
        return None
    text = value if isinstance(value, str) else str(value)
    dt = _parse_time(text)
    return dt.strftime("%Y-%m-%d") if dt else None


def page_anchor_date(page: dict) -> Optional[str]:
    """页级**日期锚点**：`production_date`，缺失时回落到该页**签名日期众数**。

    CR-5（R99）实测：10 页语料的 `production_date` **10/10 页全空**，于是
    `_parse_time("12:00", "")` 一律返回 None ⇒ 时序检查**静默全线失效**，
    却把正常的 `12:00`/`14:00` 报成"时间格式无法解析"（4 条）。

    签名栏上的日期是**记录里写的事实**，比"没有锚点"强，故作为兜底：
    取该页 `steps[].signatures[].sign_time` 里出现次数最多的日期；
    票数相同取**先出现**的那个（按阅读顺序，可复现，不做随机选择）。

    ⚠️ 签名日期 ≠ 作业日期（可能是次日复核签署）。调用方必须把"日期来自
    推定"写进证据注、且**不得**据此给 critical —— 见
    `rule_time._evidence_notes`。

    仍取不到 ⇒ None。调用方**必须**如实说"无法核对"，不得说"格式错"。
    """
    info = page.get("page_info") or {}
    pd = info.get("production_date")
    if isinstance(pd, str) and pd.strip():
        return pd.strip()
    counts: dict[str, int] = {}
    first_seen: dict[str, int] = {}
    for step in page.get("steps") or []:
        for sig in step.get("signatures") or []:
            if not isinstance(sig, dict):
                continue
            key = _date_key(sig.get("sign_time"))
            if not key:
                continue
            if key not in counts:
                first_seen[key] = len(first_seen)
            counts[key] = counts.get(key, 0) + 1
    if not counts:
        return None
    return max(counts, key=lambda k: (counts[k], -first_seen[k]))


#: "跨零点"允许的最大**隐含时长**（小时）。
#:
#: 跨零点的解释力有上限：它说的是"这条记录一直做到过了午夜"。若隐含时长
#: 逼近 24 小时，这个解释就退化成"第二天的同一钟点"——对**相邻**记录而言
#: 不是正常形态，此时原来的"倒序"判定应当保留。
#: 实测标定（真实语料）：p24 `14:12→08:18` 隐含 **18.1h**（浓缩过夜，真跨零点）；
#: p11 `23:04→00:04` 1.0h；p33 `20:21→00:17` 3.9h；而 `09:10→08:50`（同一天
#: 参数矩阵倒退）隐含 **23.7h** ⇒ 必须仍报。20h 把 18.1 与 23.7 分开。
_MAX_MIDNIGHT_WRAP_HOURS = 20.0


def crosses_midnight(prev_raw, curr_raw, prev_dt, curr_dt) -> bool:
    """两个**都不带日期**的时刻若 curr < prev，按**跨零点**处理，而不是"倒序"。

    CR-6（R99）：批记录里 `14:12 → 08:18`、`23:04 → 00:04` 是**跨日生产**的
    正常写法（含参数矩阵跨午夜继续取样）。缺日期时，"同一天倒序"与"跨零点"
    在结构化数据上**无法区分** ⇒ 按跨零点处理，不报。

    任一侧自带日期 ⇒ 事实可判，不走本分支（真正的跨日倒序仍会报）。
    ⚠️ 隐含时长 > `_MAX_MIDNIGHT_WRAP_HOURS` ⇒ 跨零点的解释力不够，仍按倒序处理
    （否则"同日倒退 20 分钟"会被当成"跨了 23 小时 40 分"，等于把参数矩阵的
    行序错误全部静默掉 —— 实测 `09:10 → 08:50` 就是这种形态）。
    """
    if prev_dt is None or curr_dt is None:
        return False
    if literal_has_date(prev_raw) or literal_has_date(curr_raw):
        return False
    delta_hours = (curr_dt - prev_dt).total_seconds() / 3600.0
    # 只有"往回不到一天"的两个时刻才谈得上跨零点。差值已超过 24 小时 ⇒ 两者
    # 本就不在同一天（锚点不同），"跨零点"无从谈起，交给调用方的锚点闸门。
    # ⚠️ 少了这一条，(curr−prev)+24 会变成**负数**，`<= 20` 恒真 ⇒ 任何
    # 跨页倒退都被当成跨零点（R99 变异 M11 实测暴露）。
    if delta_hours <= -24.0 or delta_hours >= 0.0:
        return False
    wrap_hours = delta_hours + 24.0
    return wrap_hours <= _MAX_MIDNIGHT_WRAP_HOURS
