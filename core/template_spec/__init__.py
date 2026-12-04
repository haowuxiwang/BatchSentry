"""模板规格知识库（Template Spec KB）—— 从空白批记录模板抽取印刷规格范围。

流水线：probe_dir（本地探测，零 LLM）→ extract_page_specs（fail-closed 抽取，
LLM 可注入）→ store（SQLite CRUD，人工确认）→ backfill_specs（纯函数回填，
交给既有 R3 判定超差）。

隐私口径：真实模板内容与派生数据只落 data/ / devlogs/（均 gitignored），
本包代码与测试只含合成内容。
"""
from core.template_spec.ingest import page_quality, probe_dir
from core.template_spec.extract import extract_page_specs
from core.template_spec.inject import backfill_specs
from core.template_spec import store

__all__ = [
    "probe_dir",
    "page_quality",
    "extract_page_specs",
    "backfill_specs",
    "store",
]