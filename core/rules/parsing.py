"""解析原语门面（TODO 0-86 拆分）：只做稳定导出，不承载实现。

- ``parsing_time`` —— 日期/时刻解析、区间与跨零点判据；
- ``parsing_batch`` —— 批号归一与兼容性判定；
- ``parsing_spec`` —— 数值/规格/单位解析与形态合理性。

调用方继续 ``from core.rules.parsing import ...``，无需关心实现在哪个子模块；
拆分前后解析行为**逐字不变**。
"""
from __future__ import annotations

from core.rules.parsing_batch import (
    _BATCH_MIN_PREFIX_LEN,
    _BATCH_SEP_RE,
    _BATCH_SYMBOL_RE,
    _BATCH_TRAILING_DIGITS_RE,
    _FULLWIDTH_MAP,
    _OCR_DIGIT_MAP,
    _batch_prefixes_compatible,
    _edit_distance_le1,
    _normalize_batch_no,
    batch_keys_compatible,
    parse_batch_key,
)
from core.rules.parsing_spec import (
    SpecBounds,
    _CLOCK_VALUE_RE,
    _DECIMAL_LOSS_FACTORS,
    _DECIMAL_LOSS_RATIO_HIGH,
    _DECIMAL_LOSS_RATIO_LOW,
    _FULLWIDTH_SPEC_TRANS,
    _LIMIT_LITERAL_RE,
    _NUM_ALL_RE,
    _PAREN_WRAP_RE,
    _PM_RE,
    _RATIO_IMPLAUSIBLE,
    _SPEC_OPERATOR_RE,
    _SUPERSCRIPT_MAP,
    _UNIT_BETWEEN_RE,
    _UNIT_CONVERSIONS,
    _UNIT_RE,
    _decimal_loss_factor,
    _expand_power_notation,
    _extract_unit,
    _judge,
    _normalize_spec_notation,
    _parse_number,
    _parse_spec,
    _sign_convention_uncertain,
    _try_unit_normalize,
    _violated_bound,
    bound_plausibility_reason,
    is_multi_range_spec,
    spec_shape_reason,
    value_shape_reason,
)
from core.rules.parsing_time import (
    _CN_DATE_RE,
    _CN_DAY_TIME_RE,
    _CN_TIME_ONLY_RE,
    _DATE_RE,
    _DAY_WINDOW_DAYS,
    _MAX_MIDNIGHT_WRAP_HOURS,
    _MD_TIME_RE,
    _OCR_NOISE_DATE_RE,
    _TIME_OF_DAY_RE,
    _TIME_ONLY_RE,
    _YEAR_RE,
    _date_key,
    _extract_year,
    _interval_after,
    _interval_before,
    _parse_time,
    _parse_time_interval,
    crosses_midnight,
    literal_has_date,
    page_anchor_date,
)

__all__ = [
    # time
    "_CN_DATE_RE", "_CN_DAY_TIME_RE", "_CN_TIME_ONLY_RE", "_DATE_RE",
    "_DAY_WINDOW_DAYS", "_MAX_MIDNIGHT_WRAP_HOURS", "_MD_TIME_RE",
    "_OCR_NOISE_DATE_RE", "_TIME_OF_DAY_RE", "_TIME_ONLY_RE", "_YEAR_RE",
    "_date_key", "_extract_year", "_interval_after", "_interval_before",
    "_parse_time", "_parse_time_interval", "crosses_midnight",
    "literal_has_date", "page_anchor_date",
    # batch
    "_BATCH_MIN_PREFIX_LEN", "_BATCH_SEP_RE", "_BATCH_SYMBOL_RE",
    "_BATCH_TRAILING_DIGITS_RE", "_FULLWIDTH_MAP", "_OCR_DIGIT_MAP",
    "_batch_prefixes_compatible", "_edit_distance_le1", "_normalize_batch_no",
    "batch_keys_compatible", "parse_batch_key",
    # spec
    "SpecBounds", "_CLOCK_VALUE_RE", "_DECIMAL_LOSS_FACTORS",
    "_DECIMAL_LOSS_RATIO_HIGH", "_DECIMAL_LOSS_RATIO_LOW",
    "_FULLWIDTH_SPEC_TRANS", "_LIMIT_LITERAL_RE", "_NUM_ALL_RE",
    "_PAREN_WRAP_RE", "_PM_RE", "_RATIO_IMPLAUSIBLE", "_SPEC_OPERATOR_RE",
    "_SUPERSCRIPT_MAP", "_UNIT_BETWEEN_RE", "_UNIT_CONVERSIONS", "_UNIT_RE",
    "_decimal_loss_factor", "_expand_power_notation", "_extract_unit",
    "_judge", "_normalize_spec_notation", "_parse_number", "_parse_spec",
    "_sign_convention_uncertain", "_try_unit_normalize", "_violated_bound",
    "bound_plausibility_reason", "is_multi_range_spec", "spec_shape_reason",
    "value_shape_reason",
]
