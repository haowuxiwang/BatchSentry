"""在真实库副本上回放**库上折叠**链路，量测族阈值泛化（T4）。

为什么不用 ``scripts/eval_noise_reduction.py``
----------------------------------------------
那个脚本回放的是 **Stage 3 内存链路**（reduce_* 纯函数），用于量测"降噪本身"；
而新 job 在**写入期**就已折叠（``stage3_persisted`` 的四个 ``_collapse_persisted_*``），
内存链路的增量≈0。要检验族阈值在**新语料**上是否误合并，必须回放库上那条链路。

做法
----
``--db`` 复制到临时文件 ⇒ 迁移到当前 SCHEMA_VERSION ⇒ 按 ``stage3.py`` 的**同序同参**
调用四个折叠函数 ⇒ 输出前后条数、每族触发页数/成员数、页级证据覆盖。

- 默认只读：线上库**永不写**（只读副本）。
- 不迁移线上库：迁移发生在副本上（线上仍是旧 schema，直到应用下次启动）。
- 不改判定逻辑：直接调用生产函数，参数从 ``jobs.total_pages`` / ``page_cache`` 复算。

用法
----
  python scripts/replay_persisted_collapse.py                      # 全部 job
  python scripts/replay_persisted_collapse.py --job 83a0219d-e0b
  python scripts/replay_persisted_collapse.py --job a,b --json
  python scripts/replay_persisted_collapse.py --db path/to/data.db
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

DEFAULT_DB = Path(os.path.expandvars(r"%APPDATA%\PBC\data.db"))


def _copy_with_wal(src: Path, dst: Path) -> None:
    """连同 ``-wal`` / ``-shm`` 一起复制，避免漏掉未 checkpoint 的提交。"""
    shutil.copy2(src, dst)
    for suffix in ("-wal", "-shm"):
        side = Path(str(src) + suffix)
        if side.exists() and side.stat().st_size:
            shutil.copy2(side, Path(str(dst) + suffix))


async def _load_structure(db, job_id: str):
    """重建 blank_form 判据所需的页结构（与 stage3 同口径）。"""
    structured_by_page: dict = {}
    raw_by_page: dict = {}
    cur = await db.execute(
        "SELECT page, structured_json, raw_html FROM page_cache "
        "WHERE job_id = ? ORDER BY page",
        (job_id,),
    )
    for page, structured_json, raw_html in await cur.fetchall():
        raw_by_page[page] = raw_html or ""
        if not structured_json:
            continue
        try:
            structured_by_page[page] = json.loads(structured_json)
        except (TypeError, ValueError):
            continue
    return structured_by_page, raw_by_page


async def _counts(db, job_id: str) -> dict:
    cur = await db.execute(
        "SELECT type, source, COUNT(*) n, SUM(aggregate_meta IS NOT NULL) agg "
        "FROM findings WHERE job_id = ? GROUP BY type, source",
        (job_id,),
    )
    by_type: dict[str, int] = {}
    by_source: dict[str, int] = {}
    aggregated = 0
    total = 0
    for ftype, source, n, agg in await cur.fetchall():
        by_type[ftype] = by_type.get(ftype, 0) + n
        by_source[source] = by_source.get(source, 0) + n
        aggregated += agg or 0
        total += n
    return {"total": total, "by_type": by_type, "by_source": by_source,
            "aggregated_rows": aggregated}


async def _summary_ids(db, job_id: str) -> set[int]:
    cur = await db.execute(
        "SELECT id FROM findings WHERE job_id = ? AND aggregate_meta IS NOT NULL",
        (job_id,),
    )
    return {r[0] for r in await cur.fetchall()}


async def _family_rows(db, job_id: str, *, with_members: bool = False) -> list[dict]:
    """解析汇总行的 aggregate_meta，按族列出覆盖页与成员数。"""
    cur = await db.execute(
        "SELECT id, page, type, aggregate_meta FROM findings "
        "WHERE job_id = ? AND aggregate_meta IS NOT NULL",
        (job_id,),
    )
    out: list[dict] = []
    for fid, page, ftype, meta in await cur.fetchall():
        if not meta:
            continue
        try:
            data = json.loads(meta)
        except (TypeError, ValueError):
            continue
        members = data.get("members") or []
        pages = {page} | {
            int(str(m.get("page"))) for m in members
            if isinstance(m, dict) and m.get("page") is not None
        }
        out.append({
            "id": fid,
            "page": page,
            "type": ftype,
            "family": data.get("family"),
            "count": data.get("count") or len(members),
            "scope": data.get("scope", "page"),
            "pages": sorted(pages),
            "members": [
                {"page": m.get("page"), "description": m.get("description")}
                for m in members if isinstance(m, dict)
            ] if with_members else [],
        })
    return out


async def _page_coverage(db, job_id: str) -> set[int]:
    """证据覆盖：逐条命中的页 ∪ 汇总行成员页（折叠后不得丢页）。"""
    covered: set[int] = set()
    cur = await db.execute(
        "SELECT page, aggregate_meta FROM findings WHERE job_id = ?", (job_id,)
    )
    for page, meta in await cur.fetchall():
        if page is not None:
            covered.add(int(page))
        if not meta:
            continue
        try:
            data = json.loads(meta)
        except (TypeError, ValueError):
            continue
        for m in data.get("members") or []:
            if isinstance(m, dict) and m.get("page") is not None:
                covered.add(int(m["page"]))
    return covered


async def export_findings(db, job_id: str) -> list[dict]:
    """导出折叠后的 findings（T5），喂 ``scripts/prelabel_annotations.py``。

    排序键 ``(page, id)`` 与 ``score_real_run.assign_uids`` 一致 ⇒ 标注表的
    「页号#序号」就是 uid。``aggregate_meta`` 解析成对象，标注侧可见成员明细。
    """
    cur = await db.execute(
        "SELECT id, page, type, severity, description, ocr_text, source, "
        "confidence, evidence_strength, aggregate_meta FROM findings "
        "WHERE job_id = ? ORDER BY page, id",
        (job_id,),
    )
    rows: list[dict] = []
    for r in await cur.fetchall():
        d = dict(r)
        if d.get("aggregate_meta"):
            try:
                d["aggregate_meta"] = json.loads(d["aggregate_meta"])
            except (TypeError, ValueError):
                pass
        rows.append(d)
    return rows


async def replay_job(db, job_id: str, *, with_members: bool = False) -> dict:
    from core.blank_form import unfilled_pages
    from core.pipeline.stage3_persisted import (
        _collapse_persisted_blank_form,
        _collapse_persisted_completeness,
        _collapse_persisted_document_facts,
        _suppress_persisted_llm_noise,
    )

    cur = await db.execute(
        "SELECT total_pages FROM jobs WHERE id = ?", (job_id,)
    )
    row = await cur.fetchone()
    total_pages = int(row[0]) if row and row[0] else None

    before = await _counts(db, job_id)
    pages_before = await _page_coverage(db, job_id)

    structured_by_page, raw_by_page = await _load_structure(db, job_id)
    blank_pages = unfilled_pages(structured_by_page, raw_by_page)

    steps: dict[str, dict] = {}
    seen: set[int] = await _summary_ids(db, job_id)

    async def _run_step(name: str, coro) -> dict:
        """执行一步并记录它**新增**了哪些摘要行（族归因不能跨步骤混算）。"""
        nonlocal seen
        plan = await coro
        now = await _summary_ids(db, job_id)
        new_ids = sorted(now - seen)
        seen = now
        info = {
            "update": len(plan.get("update") or {}),
            "delete": len(plan.get("delete_ids") or []),
            "groups": len(plan.get("groups") or {}),
            "summary_ids": new_ids,
        }
        steps[name] = info
        return info

    await _run_step(
        "document_facts", _collapse_persisted_document_facts(db, job_id)
    )
    await _run_step(
        "llm_noise", _suppress_persisted_llm_noise(db, job_id)
    )
    await _run_step(
        "blank_form", _collapse_persisted_blank_form(db, job_id, blank_pages)
    )
    await _run_step(
        "completeness",
        _collapse_persisted_completeness(db, job_id, total_pages=total_pages),
    )

    after = await _counts(db, job_id)
    pages_after = await _page_coverage(db, job_id)
    families = await _family_rows(db, job_id, with_members=with_members)

    step_of: dict[int, str] = {}
    for name, info in steps.items():
        for sid in info["summary_ids"]:
            step_of[sid] = name

    by_family: dict[str, dict] = {}
    for f in families:
        key = str(f["family"])
        d = by_family.setdefault(key, {"summaries": 0, "covered": 0,
                                       "pages": set(), "scope_document": 0,
                                       "produced_by": set()})
        d["summaries"] += 1
        d["covered"] += int(f["count"] or 0)
        d["pages"] |= set(f["pages"])
        if f["scope"] == "document":
            d["scope_document"] += 1
        if f["id"] in step_of:
            d["produced_by"].add(step_of[f["id"]])
    for d in by_family.values():
        d["pages"] = len(d["pages"])
        d["produced_by"] = sorted(d["produced_by"])

    return {
        "job_id": job_id,
        "total_pages": total_pages,
        "blank_pages": len(blank_pages),
        "before": before,
        "after": after,
        "steps": steps,
        "families": by_family,
        "family_rows": families,
        "page_coverage": {
            "before": len(pages_before),
            "after": len(pages_after),
            "lost": sorted(pages_before - pages_after),
        },
    }


async def main_async(args) -> int:
    src = Path(args.db) if args.db else DEFAULT_DB
    if not src.exists():
        raise SystemExit(f"数据库不存在：{src}")
    tmp_dir = Path(tempfile.mkdtemp(prefix="pbc_replay_"))
    dst = tmp_dir / "replay.db"
    _copy_with_wal(src, dst)

    import aiosqlite
    from db.client import migrate

    db = await aiosqlite.connect(dst)
    db.row_factory = aiosqlite.Row
    try:
        await migrate(db)
        if args.job:
            job_ids = [j.strip() for j in args.job.split(",") if j.strip()]
        else:
            cur = await db.execute(
                "SELECT job_id FROM findings GROUP BY job_id ORDER BY COUNT(*) DESC"
            )
            job_ids = [r[0] for r in await cur.fetchall()]

        results = []
        for job_id in job_ids:
            results.append(
                await replay_job(db, job_id, with_members=args.members > 0)
            )
        if args.export_findings:
            if len(job_ids) != 1:
                raise SystemExit("--export-findings 需要用 --job 指定单个 job")
            rows = await export_findings(db, job_ids[0])
            out_path = Path(args.export_findings)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps({"job_id": job_ids[0], "findings": rows},
                           ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            print(f"已导出 {len(rows)} 条 findings → {out_path}")
    finally:
        await db.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    for r in results:
        b, a = r["before"], r["after"]
        print(f"\n=== job {r['job_id']}  页数={r['total_pages']} "
              f"空白模板页={r['blank_pages']} ===")
        print(f"  条数：{b['total']} → {a['total']} "
              f"({a['total'] - b['total']:+d})  汇总行 {a['aggregated_rows']}")
        print(f"  步骤：{json.dumps(r['steps'], ensure_ascii=False)}")
        if r["families"]:
            print(f"  {'族':<22}{'摘要':>5}{'覆盖条数':>9}{'页数':>6}"
                  f"{'文档级':>7}  产出链路")
            for fam, d in sorted(r["families"].items()):
                print(f"  {fam:<22}{d['summaries']:>5}{d['covered']:>9}"
                      f"{d['pages']:>6}{d['scope_document']:>7}  "
                      f"{'+'.join(d['produced_by']) or '-'}")
        if args.members > 0:
            for row in r.get("family_rows", []):
                print(f"  -- {row['family']} @p{row['page']} "
                      f"({row['scope']}, {row['count']} 条) --")
                for m in row["members"][:args.members]:
                    desc = (m.get("description") or "").replace("\n", " ")
                    print(f"     p{m.get('page')}: {desc[:args.members_chars]}")
        cov = r["page_coverage"]
        lost = cov["lost"]
        print(f"  页级证据覆盖：{cov['before']} → {cov['after']} 页 "
              f"{'无丢失' if not lost else '丢失 ' + str(lost)}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="在真实库副本上回放库上折叠链路（T4 族阈值泛化）"
    )
    ap.add_argument("--db", default=None,
                    help=r"数据库路径（默认 %APPDATA%\PBC\data.db）")
    ap.add_argument("--job", default=None, help="job_id，逗号分隔（默认全部）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--export-findings", default=None, metavar="PATH",
                    help="把折叠后的 findings 导出为 JSON（需 --job 指定单个 job）")
    ap.add_argument("--members", type=int, default=0,
                    help="每条摘要最多打印 N 条成员原文（0=不打印）")
    ap.add_argument("--members-chars", type=int, default=80,
                    help="成员原文截断长度（默认 80 字）")
    args = ap.parse_args(argv)
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
