"""P0-2 同页同类型聚合：SSR 与 AJAX 两条出口的结构与守恒。

**要防的失效模式**

复核页的主要噪声不是"误报多"，而是**粒度碎 + 同页重复**（实测 r14：51 页
229 条 finding，32 组同页同类型重复、69 行冗余）。聚合把同页同 type 的条目
收进一个 `<details>`，summary 上给组级批量裁决。

两条铁律必须由测试钉住：

1. **条目一条不少**：聚合是呈现层折叠，不是删除。组内每条的 id / data-status
   都必须在 SSR 输出里，AJAX 的 `finding_groups` 骨架也必须覆盖全部 finding。
2. **分组后仍能逐条裁决**：单条卡片标记不因分组而丢失（否则标注模式、
   键盘逐条裁决、审计链全部失效）。

⚠️ 同时钉住 AJAX 的**载荷形状**：骨架只带 `finding_ids`，不重复回传完整
items —— 否则同一页 200 条时载荷翻倍。
"""
from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

JOB = "p02-group-job"
SAME_TYPE_PAGE = 1


@pytest_asyncio.fixture
async def group_client(test_db):
    from config import config as _cfg
    from pathlib import Path

    output_dir = Path(_cfg["app"].output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    await test_db.execute(
        "INSERT INTO jobs (id, filename, pdf_path, status, total_pages) "
        "VALUES (?, ?, ?, ?, ?)",
        (JOB, "g.pdf", str(output_dir / "g.pdf"), "review", 2),
    )
    rows = [
        # 同页同类型 3 条（应聚成 1 组，且组内 1 条 critical）
        (SAME_TYPE_PAGE, "completeness", "info", "同组条目甲"),
        (SAME_TYPE_PAGE, "completeness", "critical", "同组条目乙"),
        (SAME_TYPE_PAGE, "completeness", "warning", "同组条目丙"),
        # 同页不同型 → 单独成组（普通卡片）
        (SAME_TYPE_PAGE, "param_out_of_spec", "warning", "越界条目"),
        # 不同页同型 → 不得跨页合并
        (2, "completeness", "info", "第二页条目"),
    ]
    for page, ftype, sev, desc in rows:
        await test_db.execute(
            "INSERT INTO findings (job_id, page, type, severity, source, "
            "description, ocr_text, status) "
            "VALUES (?, ?, ?, ?, 'rule', ?, ?, 'pending')",
            (JOB, page, ftype, sev, desc, desc),
        )
    await test_db.commit()

    from main import app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost:8000"
    ) as c:
        yield c


class TestAjaxGroups:
    @pytest.mark.asyncio
    async def test_skeleton_covers_every_finding_once(self, group_client):
        r = await group_client.get(f"/api/jobs/{JOB}/findings?page={SAME_TYPE_PAGE}")
        assert r.status_code == 200
        d = r.json()
        ids = [f["id"] for f in d["findings"]]
        grouped = [i for g in d["finding_groups"] for i in g["finding_ids"]]
        assert sorted(grouped) == sorted(ids), "分组骨架必须覆盖全部 finding（防假删）"
        assert len(grouped) == len(set(grouped)), "同一 finding 不得出现在两个组"
        # 同页同型 3 条合成一组；另一条自成一组的骨架仍保留（前端据此决定是否折叠）
        sizes = sorted(len(g["finding_ids"]) for g in d["finding_groups"])
        assert sizes == [1, 3]

    @pytest.mark.asyncio
    async def test_skeleton_is_ids_only(self, group_client):
        """骨架不得回传完整 items —— 同一 finding 出现两遍会让载荷翻倍。"""
        r = await group_client.get(f"/api/jobs/{JOB}/findings?page={SAME_TYPE_PAGE}")
        for g in r.json()["finding_groups"]:
            assert set(g) == {"page", "type", "severity", "finding_ids"}

    @pytest.mark.asyncio
    async def test_group_severity_is_max(self, group_client):
        d = (await group_client.get(
            f"/api/jobs/{JOB}/findings?page={SAME_TYPE_PAGE}"
        )).json()
        completeness = [g for g in d["finding_groups"] if g["type"] == "completeness"]
        assert len(completeness) == 1
        assert completeness[0]["severity"] == "critical", \
            "组级严重度必须取最高（否则 critical 会藏进折叠区）"


class TestSsrGroups:
    @pytest.mark.asyncio
    async def test_group_is_a_details_and_keeps_all_cards(self, group_client):
        r = await group_client.get(f"/jobs/{JOB}/review?page={SAME_TYPE_PAGE}")
        assert r.status_code == 200
        html = r.text
        main_part = html.split('id="manual-check-list"')[0]
        assert main_part.count('<details class="finding-group') == 1, \
            "同页同型 3 条应聚合为 1 组"
        # 条目一条不少：3 张卡 + 1 张独立卡
        assert main_part.count('id="finding-') == 4
        for desc in ("同组条目甲", "同组条目乙", "同组条目丙", "越界条目"):
            assert desc in main_part
        # 组级批量裁决入口在首屏就可用（不依赖 JS 加载）
        assert "全部确认" in main_part and "全部驳回" in main_part
        assert "· 3 条" in main_part and "· 3 条待复核" in main_part

    @pytest.mark.asyncio
    async def test_different_pages_not_merged(self, group_client):
        html = (await group_client.get(f"/jobs/{JOB}/review?page=2")).text
        assert '<details class="finding-group' not in html
        assert "第二页条目" in html
