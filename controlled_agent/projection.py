"""A separate, transactional consumer database. No access to producer tables."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .plans import canonical, digest, identity, require


APPLICATION_ID = 0x43415052
DDL = (
    "CREATE TABLE origin (id INTEGER PRIMARY KEY CHECK(id=1), source TEXT NOT NULL, tenant TEXT NOT NULL)",
    "CREATE TABLE receipts (cursor INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL)",
    """CREATE TABLE tickets (
        run_id TEXT NOT NULL, node TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
        published_cursor INTEGER NOT NULL, revoked_cursor INTEGER,
        PRIMARY KEY (run_id,node)
    )""",
)


def position(db):
    return db.execute("SELECT COALESCE(MAX(cursor),0) FROM receipts").fetchone()[0]


class TicketProjection:
    """Bind a file to one source/workspace. A committed receipt is the durable cursor."""

    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.transaction() as db:
            kind = db.execute("PRAGMA application_id").fetchone()[0]
            if kind != APPLICATION_ID:
                require(kind == 0 and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone(),
                        "请选择新的投影文件，不能写入服务库或其他数据库")
                db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                for stmt in DDL:
                    db.execute(stmt)
                db.execute("PRAGMA user_version=1")
            require(db.execute("PRAGMA user_version").fetchone()[0] == 1, "不支持的投影版本")

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        finally:
            db.close()  # Roll back any uncommitted batch on error.

    def cursor(self):
        with self.transaction() as db:
            return position(db)

    @staticmethod
    def _project(db, item):
        key = (item["run_id"], item["node"])
        body = canonical(item["body"])
        current = db.execute("SELECT status,body FROM tickets WHERE run_id=? AND node=?", key).fetchone()
        if item["kind"] == "published":
            require(not current, "同一工单不能再次发布", 409)
            db.execute("INSERT INTO tickets VALUES(?,?,?,'active',?,NULL)", (*key, body, item["cursor"]))
        else:
            require(item["kind"] == "revoked" and current == ("active", body),
                    "撤销事件缺少对应的有效工单", 409)
            db.execute("UPDATE tickets SET status='revoked',revoked_cursor=? WHERE run_id=? AND node=?",
                       (item["cursor"], *key))

    def apply(self, page):
        source, tenant = page["source"], page["tenant"]
        require(isinstance(source, str) and source and identity(tenant), "交付来源无效")
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO origin VALUES(1,?,?)", (source, tenant))
            origin = db.execute("SELECT source,tenant FROM origin").fetchone()
            require(origin == (source, tenant), "来源或工作区不一致，请使用单独的投影库", 409)
            last, applied = position(db), 0
            previous = page["after"]
            require(type(previous) is int and 0 <= previous <= last, "消费位置不连续", 409)
            if previous:
                receipt = db.execute("SELECT fingerprint FROM receipts WHERE cursor=?", (previous,)).fetchone()
                require(receipt == (page["checkpoint"],), "流边界与本机消费记录不一致", 409)
            require(page["items"] or not page["has_more"], "缺少下一批交付事件", 409)
            for item in page["items"]:
                cursor = item["cursor"]
                require(type(cursor) is int and cursor == previous + 1, "交付事件失序或缺项", 409)
                previous = cursor
                checksum = digest(item)
                if cursor <= last:
                    saved = db.execute("SELECT fingerprint FROM receipts WHERE cursor=?", (cursor,)).fetchone()
                    require(saved == (checksum,), "同一游标出现不同事件", 409)
                    continue
                self._project(db, item)
                db.execute("INSERT INTO receipts VALUES(?,?)", (cursor, checksum))
                last, applied = cursor, applied + 1
            require(previous == page["next"], "批次游标与内容不匹配", 409)
            return dict(tenant=tenant, cursor=last, applied=applied,
                        active=db.execute("SELECT COUNT(*) FROM tickets WHERE status='active'").fetchone()[0],
                        revoked=db.execute("SELECT COUNT(*) FROM tickets WHERE status='revoked'").fetchone()[0])
