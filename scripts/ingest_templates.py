"""模板规格知识库摄取 CLI。

用法：
  python scripts/ingest_templates.py --dry-run           # 只探测，清单落 data/
  python scripts/ingest_templates.py --extract [--limit N]  # 真实 LLM 抽取写 app DB

隐私口径：模板内容 / 派生清单只落 data/template_specs/（gitignored），
本脚本源码不含任何真实模板内容。corrupt / scanned / duplicate 一律跳过并打印原因；
乱码页（page_quality=False）跳过并计数（fail-closed）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from core.template_spec.extract import extract_page_specs
from core.template_spec.ingest import page_quality, probe_dir
from core.template_spec.store import (
    insert_specs,
    register_template,
)

MANIFEST_PATH = REPO_ROOT / "data" / "template_specs" / "manifest.json"
# DDL 权威在 db/schema.sql（v25）；IF NOT EXISTS 幂等，旧库/新库均可执行。
SCHEMA_SQL_PATH = REPO_ROOT / "db" / "schema.sql"


def _db_path() -> Path:
    from config import config
    return Path(config["app"].database_path)


def _make_llm(provider: str = "internal"):
    from llm.client import LLMClient
    return LLMClient(provider)


def _write_manifest(probes: list[dict]) -> Path:
    """清单不含 page_texts（正文留内存，清单只存元数据）。"""
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    entries = [{k: v for k, v in p.items() if k != "page_texts"} for p in probes]
    MANIFEST_PATH.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return MANIFEST_PATH


async def _extract_all(ok_probes: list[dict], conn: sqlite3.Connection, llm) -> dict:
    counts = {"templates": 0, "pages": 0, "garbled_pages": 0,
              "specs": 0, "pending": 0, "needs_review": 0}
    for probe in ok_probes:
        tid = register_template(conn, probe)
        counts["templates"] += 1
        for page_no, text in enumerate(probe["page_texts"], start=1):
            if not page_quality(text):
                counts["garbled_pages"] += 1
                continue
            specs = await extract_page_specs(
                text, page_no=page_no,
                file_code=probe["file_code"], version=probe["version"],
                llm=llm,
            )
            insert_specs(conn, tid, specs)
            counts["pages"] += 1
            counts["specs"] += len(specs)
            counts["pending"] += sum(1 for s in specs if s["status"] == "pending")
            counts["needs_review"] += sum(
                1 for s in specs if s["status"] == "needs_review"
            )
    return counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="模板规格知识库摄取")
    ap.add_argument("--dir", default=str(REPO_ROOT / "docs" / "空白"))
    ap.add_argument("--dry-run", action="store_true", help="只探测不抽取")
    ap.add_argument("--extract", action="store_true", help="真实 LLM 抽取写 app DB")
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 个可用模板")
    ap.add_argument("--provider", default="internal",
                    help="LLM provider（默认内网网关 internal）")
    args = ap.parse_args(argv)

    probes = probe_dir(args.dir)
    manifest = _write_manifest(probes)

    by_status: dict[str, list[dict]] = {}
    for p in probes:
        by_status.setdefault(p["status"], []).append(p)
    ok = by_status.get("ok", [])
    if args.limit > 0:
        ok = ok[: args.limit]

    print(f"探测 {len(probes)} 份 → 可用 {len(by_status.get('ok', []))}，"
          f"corrupt {len(by_status.get('corrupt', []))}，"
          f"scanned {len(by_status.get('scanned', []))}，"
          f"duplicate {len(by_status.get('duplicate', []))}")
    for p in probes:
        if p["status"] != "ok":
            print(f"  跳过 [{p['status']}] {p['filename']}: {p['skip_reason']}")
    print(f"清单: {manifest}")

    if not args.extract:
        print("dry-run：未调用 LLM、未写 DB")
        return 0

    conn = sqlite3.connect(str(_db_path()))
    try:
        conn.executescript(SCHEMA_SQL_PATH.read_text(encoding="utf-8"))
        counts = asyncio.run(_extract_all(ok, conn, _make_llm(args.provider)))
    finally:
        conn.close()
    print(f"抽取汇总: 模板 {counts['templates']}，页 {counts['pages']}，"
          f"乱码页跳过 {counts['garbled_pages']}，规格 {counts['specs']}"
          f"（pending {counts['pending']} / needs_review {counts['needs_review']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())