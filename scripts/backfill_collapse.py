"""对**线上库**做库上折叠的一次性回填（T9）。

与 ``scripts/replay_persisted_collapse.py`` 的分工：replay 永远只写临时副本
（量测族阈值泛化）；本脚本 ``--apply`` 时才真正写线上库，把旧 schema 时期落库的
job 升级到与新 job 相同的「已折叠」状态。默认 dry-run，走与 replay 相同的
临时副本路径，线上库零改动。

安全序列（fail-closed，逐步不可跳过）
------------------------------------
1. **实例锁**：``acquire_data_dir_lock(库父目录)`` 失败 ⇒ 应用正在运行，
   拒绝执行（两个进程同时写同一个库是不受支持的用法）；
2. **备份**：``data.db`` + ``-wal``/``-shm`` → ``backups/data_<时间戳>.db``，
   大小不一致即中止；
3. **迁移**：``db.client.migrate``（幂等，已是当前版本则不动）；
4. **回填**：逐 job 调 ``replay_job``（与 stage3 同序同参的四步折叠；折叠函数
   内部 commit 并写审计链 ⇒ 回填动作本身可追溯）；
5. **验证**：页级证据零丢失；有丢失 ⇒ 退出码 1 并提示从备份恢复。

幂等：折叠计划跳过已聚合行与已裁决行 ⇒ 第二次运行各步 update/delete 全 0。

用法
----
  python scripts/backfill_collapse.py                 # dry-run（只读副本）
  python scripts/backfill_collapse.py --apply         # 锁 → 备份 → 迁移 → 回填 → 验证
  python scripts/backfill_collapse.py --apply --job a,b
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.replay_persisted_collapse import (  # noqa: E402
    DEFAULT_DB,
    _copy_with_wal,
    replay_job,
)


async def _select_jobs(db, job_arg: str | None) -> list[str]:
    if job_arg:
        return [j.strip() for j in job_arg.split(",") if j.strip()]
    cur = await db.execute(
        "SELECT job_id FROM findings GROUP BY job_id ORDER BY COUNT(*) DESC"
    )
    return [r[0] for r in await cur.fetchall()]


async def _open(path: Path):
    import aiosqlite

    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA busy_timeout=5000")
    return db


async def run_dry(src: Path, job_arg: str | None) -> list[dict]:
    """临时副本上迁移 + 回填，线上库永不写。"""
    from db.client import migrate

    tmp_dir = Path(tempfile.mkdtemp(prefix="pbc_backfill_dry_"))
    dst = tmp_dir / "replay.db"
    _copy_with_wal(src, dst)
    db = await _open(dst)
    try:
        await migrate(db)
        return [await replay_job(db, j) for j in await _select_jobs(db, job_arg)]
    finally:
        await db.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _backup(src: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dst = backup_dir / f"data_{stamp}.db"
    if dst.exists():
        raise SystemExit(f"备份目标已存在：{dst}")
    _copy_with_wal(src, dst)
    if dst.stat().st_size != src.stat().st_size:
        raise SystemExit("备份大小与源库不一致 —— 中止，未做任何写入")
    return dst


async def run_apply(src: Path, job_arg: str | None,
                    backup_dir: Path | None = None) -> dict:
    """锁 → 备份 → 迁移 → 回填 → 验证。返回 {backup, results, lost}。"""
    from core.instance_lock import acquire_data_dir_lock, release_data_dir_lock
    from db.client import migrate

    if not acquire_data_dir_lock(src.parent):
        raise SystemExit(
            f"数据目录被另一个进程持有（{src.parent}）—— "
            "请先关闭正在运行的应用，再重试"
        )
    try:
        backup = _backup(src, backup_dir or src.parent / "backups")
        db = await _open(src)
        try:
            await db.execute("PRAGMA journal_mode=WAL")
            await migrate(db)
            results = [
                await replay_job(db, j) for j in await _select_jobs(db, job_arg)
            ]
            await db.commit()
            # 回填完成后收拢 WAL，让 data.db 自包含（备份/拷贝不再依赖侧车）。
            await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            await db.close()
    finally:
        release_data_dir_lock()
    lost = sorted({p for r in results for p in r["page_coverage"]["lost"]})
    return {"backup": str(backup), "results": results, "lost": lost}


def _print_results(results: list[dict]) -> None:
    for r in results:
        b, a = r["before"], r["after"]
        cov = r["page_coverage"]
        print(f"job {r['job_id']}: {b['total']} → {a['total']} "
              f"({a['total'] - b['total']:+d})  页覆盖 {cov['before']} → "
              f"{cov['after']}  丢失={cov['lost']}")
        print(f"  步骤: {json.dumps(r['steps'], ensure_ascii=False)}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="线上库库上折叠回填（默认 dry-run；--apply 先备份再写）"
    )
    ap.add_argument("--db", default=None,
                    help=r"数据库路径（默认 %APPDATA%\PBC\data.db）")
    ap.add_argument("--job", default=None, help="job_id，逗号分隔（默认全部）")
    ap.add_argument("--apply", action="store_true",
                    help="真正写线上库（默认 dry-run，只读副本）")
    ap.add_argument("--backup-dir", default=None,
                    help=r"备份目录（默认 <库目录>\backups）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    src = Path(args.db) if args.db else DEFAULT_DB
    if not src.exists():
        raise SystemExit(f"数据库不存在：{src}")

    if args.apply:
        out = asyncio.run(run_apply(
            src, args.job,
            Path(args.backup_dir) if args.backup_dir else None,
        ))
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"已备份 → {out['backup']}")
            _print_results(out["results"])
            if out["lost"]:
                print(f"页级证据丢失 {out['lost']} —— 请从备份恢复并排查")
            else:
                print("页级证据零丢失；回填完成")
        return 1 if out["lost"] else 0

    results = asyncio.run(run_dry(src, args.job))
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print("（dry-run：临时副本，线上库未写）")
        _print_results(results)
    return 0


if __name__ == "__main__":
    sys.exit(main())