# -*- coding: utf-8 -*-
"""F2（a7b）护栏：**只写审计 + commit** 的路径必须持 `db_lock`。

缺陷
----
单连接 = 所有协程共享同一个 SQLite 隐式事务。没有 `db_lock` 的 `commit()`
会把**其他协程尚未完成**的语句一并提交：那边随后失败/回滚时，前半段已经
落地，原子性被悄悄破坏。审计类写入（report_export / settings_* / feishu_*）
只是"写一行 + commit"，锁的代价可以忽略，因此必须入锁。

确定性
------
本用例不靠 sleep 碰运气：先让 A 协程**持锁**写一半，再放审计协程进来；
审计协程若没拿锁会**当场完成**并把 A 的前半段提交出去（随后 A 回滚也撤不
回来）。用例因此有两条互补断言：修好后审计协程**必须仍在等锁**；A 回滚
后**一行都不能残留**。

⚠️ 与 `test_finding_update_audit_race.py` 同款：用**本用例私有**锁 +
`patch("core.pipeline.db_lock", ...)`，不去 acquire 全局锁 —— 后者一旦有
等待者就绑定当前 event loop，pytest-asyncio 每用例新 loop，会把锁绑死在
旧 loop 上。生产代码在函数内 `from core.pipeline import db_lock`，patch 包
属性即可命中。
"""
import asyncio
from unittest.mock import patch

import pytest


@pytest.mark.asyncio
async def test_report_audit_commit_waits_for_db_lock(test_db):
    from api.report import _audit_report_export

    lock = asyncio.Lock()
    started = asyncio.Event()
    release = asyncio.Event()

    async def half_committed_writer():
        async with lock:
            await test_db.execute(
                "INSERT INTO jobs (id, filename, pdf_path, status, total_pages) "
                "VALUES ('held-a', 'a.pdf', '/tmp/a.pdf', 'pending', 1)")
            started.set()
            await release.wait()
            await test_db.execute(
                "INSERT INTO jobs (id, filename, pdf_path, status, total_pages) "
                "VALUES ('held-b', 'b.pdf', '/tmp/b.pdf', 'pending', 1)")
            await test_db.rollback()  # 模拟：后半段失败，本组整体作废

    with patch("core.pipeline.db_lock", lock):
        holder = asyncio.create_task(half_committed_writer())
        await started.wait()

        audit = asyncio.create_task(_audit_report_export("job-audit", "md", 10))

        # 拿锁的实现会**一直卡住**；没拿锁的实现几十毫秒内就会写完 + commit。
        # 用 wait_for + shield：超时只判"仍在运行"，不取消审计任务。
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(audit), timeout=0.5)

        assert not audit.done(), (
            "审计 commit 没等 db_lock：它把另一个协程未完成的事务提交了（F2）")

        release.set()
        await holder
        await audit

    cur = await test_db.execute("SELECT id FROM jobs WHERE id LIKE 'held-%'")
    assert [r["id"] for r in await cur.fetchall()] == [], \
        "A 协程已回滚，前半段却仍留在库里 —— 被裸 commit 提前提交了"

    cur = await test_db.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action = 'report_export'")
    assert (await cur.fetchone())[0] == 1, "审计行本身没有落库"
