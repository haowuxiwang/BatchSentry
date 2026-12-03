"""finding 版本化结构指纹（fp-v1）—— 阶段③ T3-1 拍板 d 的唯一实现点。

与 ``scripts/score_real_run.finding_fingerprint``（sha1 内容键）的分工：
- 那是 gold/回归钉子的**内容键**，随文案变，gold 文件已依赖它，**不动**；
- 这是裁决回流的**结构键**：由 job 无关的结构化字段派生，文案变不断主键
  （降噪只改措辞时，裁决历史与仲裁结果仍能按结构身份对上）。

取舍（诚实披露）：同 page+source+type+rule_id+user_rule_id 的不同 finding
（如同页同规则多次命中、两条不同文案的 LLM 独断）会**共享指纹** —— 台账仍按
finding_id 逐行记录、逐行计数，指纹只用于「同一结构身份」的冲突仲裁
（人工仲裁 xlsx > UI 裁决，拍板 c，消费侧实现）。

算法升级必须改 ``FP_VERSION`` 并显式声明新旧不可比：指纹自带版本前缀，
消费侧按前缀分组，跨版本不得合并计数。
"""
from __future__ import annotations

import hashlib

FP_VERSION = "fp-v1"


def structured_fingerprint(f: dict) -> str:
    """纯函数：结构化字段 → ``fp-v1:<sha256 前 16 位>``。

    只取 job 无关的结构字段：page / source / type / rule_id / user_rule_id。
    刻意排除 description/ocr_text（文案）、job_id/id（实例）、
    severity/status/reviewer_note（裁决态）—— 它们都不应改变结构身份。
    """
    parts = [
        str(int(f.get("page") or 0)),
        str(f.get("source") or "").strip().lower(),
        str(f.get("type") or "").strip().lower(),
        str(f.get("rule_id") or "").strip(),
        str(f.get("user_rule_id") or "").strip(),
    ]
    raw = "|".join(parts)
    return f"{FP_VERSION}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"