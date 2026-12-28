# -*- coding: utf-8 -*-
"""SQLite 作业持久化层。

替代原 jobs.json 文件存储，使用 stdlib sqlite3（零新依赖）。
首次启动时自动从 jobs.json 导入历史数据（一次性迁移），之后仅读写 SQLite。
"""
import json
import logging
import os
import sqlite3
import time
from typing import Any, cast

from app.config import DATA_DIR, KEEP_DAYS
from app.models import StoredJob

log = logging.getLogger(__name__)

DB_PATH = os.path.join(DATA_DIR, "jobs.db")

_SCHEMA = """\
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    name        TEXT,
    size        INTEGER DEFAULT 0,
    copies      INTEGER DEFAULT 1,
    duplex      TEXT    DEFAULT 'off',
    paper       TEXT    DEFAULT 'A4',
    dpi         INTEGER DEFAULT 600,
    fit         INTEGER DEFAULT 0,
    rotate      INTEGER DEFAULT 0,
    scale       INTEGER DEFAULT 100,
    rotate_shrink INTEGER DEFAULT 0,
    pages       TEXT,
    status      TEXT    DEFAULT 'pending',
    message     TEXT,
    client_ip   TEXT,
    created_ts  REAL,
    finished_ts REAL,
    kpsl_size   INTEGER,
    file        TEXT,
    files       TEXT,
    per_page    TEXT,
    sheets      INTEGER
);
"""

# job dict ↔ DB row 字段映射（顺序与 _SCHEMA 一致）
_FIELDS = (
    "id", "name", "size", "copies", "duplex", "paper", "dpi",
    "fit", "rotate", "scale", "rotate_shrink", "pages", "status", "message",
    "client_ip", "created_ts", "finished_ts", "kpsl_size", "file", "files",
    "per_page", "sheets",
)

# 建表/升级后必须具备的列（老库缺少的列由 _ensure_columns 用 ALTER TABLE 补）。
# 顺序即 _SCHEMA 里的列序；新增列时同时改 _SCHEMA、_FIELDS 与这里。
_COLUMNS = _FIELDS


def _conn() -> sqlite3.Connection:
    """返回一个启用 WAL 的连接。

    WAL 是**库文件级**的持久属性，`PRAGMA journal_mode=WAL` 只需在 init_db 设一次；
    以前每条连接都执行一次，等于每次连接都发起一次写事务（每个作业会开 2~3 条），
    在只有一个写线程的场景里纯属白付 I/O。
    """
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _row_to_dict(row: sqlite3.Row) -> StoredJob:
    """DB row → job dict；pages/files 从 JSON 反序列化，fit 转 bool。"""
    d = dict(row)
    # pages: "[start,end]" | null → list | None
    raw_pages = d.get("pages")
    if raw_pages:
        try:
            d["pages"] = json.loads(raw_pages)
        except (json.JSONDecodeError, TypeError):
            d["pages"] = None
    else:
        d["pages"] = None
    # files: '["a.pdf"]' | null → list
    raw_files = d.get("files")
    if raw_files:
        try:
            d["files"] = json.loads(raw_files)
        except (json.JSONDecodeError, TypeError):
            d["files"] = []
    else:
        d["files"] = []
    # per_page: '{"2":{...}}' | null → dict（逐页旋转/缩放设置）
    raw_per_page = d.get("per_page")
    if raw_per_page:
        try:
            parsed = json.loads(raw_per_page)
            d["per_page"] = parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError):
            d["per_page"] = {}
    else:
        d["per_page"] = {}
    # fit: 0/1 → bool
    d["fit"] = bool(d.get("fit"))
    # rotate_shrink: 0/1 → bool（老库补列前的记录为 NULL → False = 撑满，与新默认一致）
    d["rotate_shrink"] = bool(d.get("rotate_shrink"))
    # 键集合就是 _FIELDS（22 个），与 StoredJob 的必选/可选键一一对应
    return cast(StoredJob, d)


def _dict_to_values(job: StoredJob) -> tuple[Any, ...]:
    """job dict → INSERT/REPLACE 值元组。"""
    pages = job.get("pages")
    files = job.get("files")
    return (
        job.get("id"),
        job.get("name"),
        job.get("size", 0),
        job.get("copies", 1),
        job.get("duplex", "off"),
        job.get("paper", "A4"),
        job.get("dpi", 600),
        int(bool(job.get("fit"))),
        job.get("rotate", 0),
        int(job.get("scale") or 100),
        int(bool(job.get("rotate_shrink"))),
        json.dumps(pages) if pages is not None else None,
        job.get("status", "pending"),
        job.get("message"),
        job.get("client_ip"),
        job.get("created_ts"),
        job.get("finished_ts"),
        job.get("kpsl_size"),
        job.get("file"),
        json.dumps(files) if files is not None else None,
        json.dumps(job.get("per_page")) if job.get("per_page") else None,
        # 实体张数：只有作业成功时才有值，失败/未完成一律 NULL（**不要** int() 硬转，
        # None → 0 会让「没打过」和「打了 0 张」在本口径里混为一谈）
        job.get("sheets"),
    )


def _ensure_columns(conn: sqlite3.Connection) -> list[str]:
    """老库补列：返回本次用 ALTER TABLE 新增的列名（新库返回空）。

    `CREATE TABLE IF NOT EXISTS` 不会给已存在的表加列，所以 v2.0.2 时期建的
    jobs.db 没有 `per_page`。没有这一步，升级后每次写入都会
    `table jobs has no column named per_page` 而整条记录存不进去。
    （只加列、不删不改：SQLite 的 ALTER TABLE ADD COLUMN 是廉价的 O(1) 操作。）
    """
    present = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
    added = []
    for column in _COLUMNS:
        if column in present:
            continue
        conn.execute("ALTER TABLE jobs ADD COLUMN %s" % column)
        added.append(column)
    if added:
        conn.commit()
        log.info("_ensure_columns: 已补列 %s", ", ".join(added))
    return added


def init_db() -> None:
    """建表（含老库补列）+ 首次启动时从 jobs.json 导入（一次性迁移）。"""
    conn = _conn()
    try:
        conn.execute("PRAGMA journal_mode=WAL")      # 库文件级持久设置，设一次即可
        conn.executescript(_SCHEMA)
        conn.commit()
        _ensure_columns(conn)
        # 检查是否已有数据
        count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        if count == 0:
            _migrate_json(conn)
    finally:
        conn.close()
    log.info("init_db: SQLite 就绪 (%s)", DB_PATH)


def _migrate_json(conn: sqlite3.Connection) -> None:
    """从 jobs.json 导入历史作业到 SQLite（仅首次、表为空时执行）。"""
    json_path = os.path.join(DATA_DIR, "jobs.json")
    if not os.path.exists(json_path):
        log.warning("_migrate_json: jobs.json 不存在，跳过迁移")
        return
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            records = json.load(f)
        migrated = 0
        for job in records:
            # 重启时中断的任务标记为 error
            if job.get("status") in ("pending", "printing"):
                job["status"] = "error"
                job["message"] = "服务重启，任务已中断"
            placeholders = ", ".join(["?"] * len(_FIELDS))
            conn.execute(
                f"INSERT OR REPLACE INTO jobs ({', '.join(_FIELDS)}) VALUES ({placeholders})",
                _dict_to_values(job),
            )
            migrated += 1
        conn.commit()
        log.info("_migrate_json: 从 %s 导入 %d 条记录", json_path, migrated)
    except Exception as e:
        log.error("_migrate_json: 导入失败: %s", e, exc_info=True)


def save_job(job: StoredJob) -> None:
    """INSERT OR REPLACE 一条作业记录。"""
    conn = _conn()
    try:
        placeholders = ", ".join(["?"] * len(_FIELDS))
        conn.execute(
            f"INSERT OR REPLACE INTO jobs ({', '.join(_FIELDS)}) VALUES ({placeholders})",
            _dict_to_values(job),
        )
        conn.commit()
    finally:
        conn.close()


def update_job(job_id: str, **fields: Any) -> None:
    """UPDATE 指定作业的若干字段。"""
    if not fields:
        return
    # 序列化特殊字段
    if "pages" in fields:
        p = fields["pages"]
        fields["pages"] = json.dumps(p) if p is not None else None
    if "files" in fields:
        f = fields["files"]
        fields["files"] = json.dumps(f) if f is not None else None
    if "fit" in fields:
        fields["fit"] = int(bool(fields["fit"]))
    if "rotate_shrink" in fields:
        fields["rotate_shrink"] = int(bool(fields["rotate_shrink"]))
    if "per_page" in fields:
        p = fields["per_page"]
        fields["per_page"] = json.dumps(p) if p else None

    set_clause = ", ".join(f"{k} = ?" for k in fields)
    values = list(fields.values()) + [job_id]
    conn = _conn()
    try:
        conn.execute(f"UPDATE jobs SET {set_clause} WHERE id = ?", values)
        conn.commit()
    finally:
        conn.close()


def load_all_jobs(limit: int | None = None, offset: int = 0) -> list[StoredJob]:
    """按创建时间倒序返回作业；可选分页。

    历史记录是长期保留的（只回收文件、不删行），所以“全量返回”会随时间
    线性变慢。这里在 SQL 层支持 LIMIT/OFFSET，调用方不传就是旧行为。
    """
    sql = "SELECT * FROM jobs ORDER BY created_ts DESC"
    params: list[Any] = []
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params = [max(0, int(limit)), max(0, int(offset))]
    conn = _conn()
    try:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def expired_job_ids(keep_days: int = KEEP_DAYS) -> list[str]:
    """返回原始文件需要回收的过期记录 id；不删除任何 DB 行。

    终态（done/error）按 finished_ts 计龄，未打印按 created_ts 计龄；
    pending/printing 正在处理，不回收。历史记录永久保留，只回收文件。
    """
    cutoff = time.time() - keep_days * 86400
    conn = _conn()
    try:
        rows = conn.execute(
            """SELECT id FROM jobs WHERE
               (status IN ('done', 'error') AND COALESCE(finished_ts, created_ts) < ?)
               OR (status = 'unprinted' AND created_ts < ?)""",
            (cutoff, cutoff),
        ).fetchall()
        ids = [r["id"] for r in rows]
        if ids:
            log.info("expired_job_ids: %d 条记录的文件可回收", len(ids))
        return ids
    finally:
        conn.close()


def delete_job(job_id: str) -> None:
    """删除单条记录行（仅供预览建档回滚；正常历史永不删行）。

    与 delete_expired 的「只回收文件、保留行」语义不同：这里连行一起删，
    调用方必须自己保证只传该删的 id（jobs.discard_preview_record 只传 unprinted）。
    """
    conn = _conn()
    try:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        conn.commit()
    finally:
        conn.close()
