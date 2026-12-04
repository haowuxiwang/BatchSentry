"""模板规格知识库 DB CRUD（同步 sqlite3.Connection）。

表结构权威在 db/schema.sql（v25）；本模块不携带 DDL 副本（防漂移）。
所有函数只收连接、不做连接管理。
"""
from __future__ import annotations

import sqlite3

_SPEC_STATUSES = {"pending", "confirmed", "disabled", "needs_review"}

_SPEC_COLUMNS = (
    "file_code", "version", "page", "param_name", "spec_raw", "unit",
    "record_field", "critical", "evidence", "status", "review_reason",
)


def _rows_dicts(cur: sqlite3.Cursor) -> list[dict]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def register_template(conn: sqlite3.Connection, probe: dict) -> int:
    """按 md5 幂等登记模板，返回既有或新 id。

    status 只有 active/skipped（schema CHECK）；探测分类
    （corrupt/scanned/duplicate）落 skip_reason 留痕。
    """
    ok = probe.get("status") == "ok"
    status = "active" if ok else "skipped"
    skip_reason = probe.get("skip_reason") or ("" if ok else str(probe.get("status", "")))
    conn.execute(
        "INSERT OR IGNORE INTO templates "
        "(md5, filename, file_code, version, title, page_count, status, skip_reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (probe.get("md5", ""), probe.get("filename", ""),
         probe.get("file_code", ""), probe.get("version", ""),
         probe.get("title", ""), probe.get("page_count", 0),
         status, skip_reason),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM templates WHERE md5 = ?", (probe.get("md5", ""),)
    ).fetchone()
    return row[0]


def insert_specs(conn: sqlite3.Connection, template_id: int, specs: list[dict]) -> None:
    conn.executemany(
        "INSERT INTO template_specs "
        "(template_id, file_code, version, page, param_name, spec_raw, unit, "
        " record_field, critical, evidence, status, review_reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (template_id,
             s.get("file_code", ""), s.get("version", ""), s.get("page", 0),
             s.get("param_name", ""), s.get("spec_raw", ""), s.get("unit", ""),
             s.get("record_field", ""), int(bool(s.get("critical"))),
             s.get("evidence", ""), s.get("status", "pending"),
             s.get("review_reason", ""))
            for s in specs
        ],
    )
    conn.commit()


def list_templates(conn: sqlite3.Connection) -> list[dict]:
    cur = conn.execute("SELECT * FROM templates ORDER BY id")
    return _rows_dicts(cur)


def list_specs(
    conn: sqlite3.Connection,
    status: str | None = None,
    template_id: int | None = None,
) -> list[dict]:
    sql = "SELECT * FROM template_specs WHERE 1=1"
    params: list = []
    if status is not None:
        sql += " AND status = ?"
        params.append(status)
    if template_id is not None:
        sql += " AND template_id = ?"
        params.append(template_id)
    sql += " ORDER BY id"
    return _rows_dicts(conn.execute(sql, params))


def set_spec_status(
    conn: sqlite3.Connection,
    spec_id: int,
    status: str,
    reviewer_note: str = "",
) -> bool:
    """更新规格状态；confirmed 时写 confirmed_at。返回是否命中行。"""
    if status not in _SPEC_STATUSES:
        raise ValueError(f"非法规格状态: {status!r}")
    if status == "confirmed":
        cur = conn.execute(
            "UPDATE template_specs SET status = ?, reviewer_note = ?, "
            "confirmed_at = datetime('now','localtime') WHERE id = ?",
            (status, reviewer_note, spec_id),
        )
    else:
        cur = conn.execute(
            "UPDATE template_specs SET status = ?, reviewer_note = ? WHERE id = ?",
            (status, reviewer_note, spec_id),
        )
    conn.commit()
    return cur.rowcount > 0


def get_confirmed_specs(
    conn: sqlite3.Connection, file_code: str, version: str
) -> list[dict]:
    cur = conn.execute(
        "SELECT * FROM template_specs "
        "WHERE file_code = ? AND version = ? AND status = 'confirmed' ORDER BY id",
        (file_code, version),
    )
    return _rows_dicts(cur)


def list_confirmed_specs(conn: sqlite3.Connection) -> list[dict]:
    """全部 confirmed 规格（engine 注入用：version 归一匹配在 inject 侧做）。"""
    cur = conn.execute(
        "SELECT * FROM template_specs WHERE status = 'confirmed' ORDER BY id"
    )
    return _rows_dicts(cur)