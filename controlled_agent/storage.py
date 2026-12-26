"""SQLite persistence and the read side of the event journal."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .plans import Actor, bounded_int, canonical, digest, require


SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, tenant TEXT NOT NULL, creator TEXT NOT NULL,
    idem TEXT NOT NULL, plan TEXT NOT NULL, digest TEXT NOT NULL,
    status TEXT NOT NULL, remaining INTEGER NOT NULL, deadline REAL NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL, seq INTEGER NOT NULL DEFAULT 0,
    UNIQUE (tenant, creator, idem)
);
CREATE INDEX IF NOT EXISTS runs_by_tenant ON runs (tenant, created DESC);
CREATE INDEX IF NOT EXISTS runs_by_deadline ON runs (status, deadline);
CREATE TABLE IF NOT EXISTS nodes (
    run_id TEXT NOT NULL REFERENCES runs(id), id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'blocked', attempt INTEGER NOT NULL DEFAULT 0,
    available REAL NOT NULL DEFAULT 0, lease TEXT, lease_until REAL, worker TEXT,
    fingerprint TEXT, decision TEXT, reviewer TEXT, output TEXT, error TEXT,
    PRIMARY KEY (run_id, id)
);
CREATE INDEX IF NOT EXISTS runnable ON nodes (status, available);
CREATE INDEX IF NOT EXISTS abandoned ON nodes (status, lease_until);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL,
    at REAL NOT NULL, kind TEXT NOT NULL, actor TEXT NOT NULL, node TEXT,
    payload TEXT NOT NULL, PRIMARY KEY (run_id, seq)
);
CREATE TRIGGER IF NOT EXISTS no_event_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'immutable journal'); END;
CREATE TRIGGER IF NOT EXISTS no_event_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'immutable journal'); END;
CREATE TABLE IF NOT EXISTS outbox (
    run_id TEXT NOT NULL, node TEXT NOT NULL, published_seq INTEGER NOT NULL,
    body TEXT NOT NULL, state TEXT NOT NULL, revoked_at REAL,
    PRIMARY KEY (run_id, node), FOREIGN KEY (run_id,node) REFERENCES nodes(run_id,id)
);
-- A workspace cursor crosses run boundaries; the original event sequence stays run-local.
-- On a v1 database only, seed the stream in journal insertion order under the same lock.
CREATE TABLE IF NOT EXISTS delivery_source (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), identity TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_index (
    tenant TEXT NOT NULL, cursor INTEGER NOT NULL, run_id TEXT NOT NULL, seq INTEGER NOT NULL,
    PRIMARY KEY (tenant,cursor), UNIQUE (run_id,seq),
    FOREIGN KEY (run_id,seq) REFERENCES events(run_id,seq)
);
INSERT INTO delivery_index(tenant,cursor,run_id,seq)
SELECT r.tenant, ROW_NUMBER() OVER (PARTITION BY r.tenant ORDER BY e.rowid), e.run_id, e.seq
FROM events e JOIN runs r ON r.id=e.run_id
WHERE NOT EXISTS (SELECT 1 FROM delivery_source)
  AND e.kind IN ('outbox.published','outbox.revoked');
INSERT OR IGNORE INTO delivery_source VALUES(1,lower(hex(randomblob(16))));
CREATE TRIGGER IF NOT EXISTS index_delivery AFTER INSERT ON events
WHEN NEW.kind IN ('outbox.published','outbox.revoked')
BEGIN
    INSERT INTO delivery_index(tenant,cursor,run_id,seq)
    SELECT r.tenant, COALESCE((SELECT MAX(cursor) FROM delivery_index WHERE tenant=r.tenant),0)+1,
           NEW.run_id, NEW.seq
    FROM runs r WHERE r.id=NEW.run_id;
END;
PRAGMA user_version = 2;
COMMIT;
"""

TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


def task(db, rid, key):
    result = db.execute("SELECT * FROM nodes WHERE run_id=? AND id=?", (rid, key)).fetchone()
    require(result, "找不到节点", 404)
    return result


def node_view(row):
    return dict(status=row["status"], attempt=row["attempt"], available=row["available"],
                error=row["error"], output=json.loads(row["output"]) if row["output"] else None,
                fingerprint=row["fingerprint"], reviewer=row["reviewer"], decision=row["decision"],
                worker=row["worker"])


def journal(db, rid, at, kind, actor="scheduler", node=None, **details):
    """Append a state delta in the same transaction as its domain change."""
    db.execute("UPDATE runs SET seq=seq+1, updated=? WHERE id=?", (at, rid))
    run = db.execute("SELECT status,remaining,seq FROM runs WHERE id=?", (rid,)).fetchone()
    delta = dict(status=run["status"], remaining=run["remaining"], details=details)
    if node:
        delta["state"] = node_view(task(db, rid, node))
    db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)",
               (rid, run["seq"], at, kind, actor, node, canonical(delta)))


def _event(row):
    return dict(seq=row["seq"], at=row["at"], actor=row["actor"], kind=row["kind"],
                node=row["node"], **json.loads(row["payload"]))


def _summary(row):
    return dict(id=row["id"], name=json.loads(row["plan"])["name"], creator=row["creator"],
                status=row["status"], created=row["created"], updated=row["updated"],
                seq=row["seq"], deadline=row["deadline"], remaining=row["remaining"],
                digest=row["digest"])


def _definition(row):
    plan = json.loads(row["plan"])
    return dict(**_summary(row), budget=plan["budget"], timeout=plan["timeout"],
                nodes=[dict(**spec, status="blocked", attempt=0, available=0, worker=None,
                            decision=None, reviewer=None, fingerprint=None, error=None, output=None)
                       for spec in plan["nodes"]])


def snapshot(db, row):
    result = _definition(row)
    by_id = {item["id"]: item for item in result["nodes"]}
    for node in db.execute("SELECT * FROM nodes WHERE run_id=?", (row["id"],)):
        by_id[node["id"]].update(node_view(node))
    return result


class Store:
    def __init__(self, path, clock=time.time):
        require(str(path) != ":memory:", "多工作线程需要文件数据库")
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.clock = clock
        with self.connection() as db:
            require(db.execute("PRAGMA application_id").fetchone()[0] == 0, "不能将投影数据库作为工作流数据库")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            require(version in (0, 1, 2), "数据库版本超出支持范围")
            db.execute("PRAGMA journal_mode=WAL")
            if version < 2:
                db.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self, write=False):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    @staticmethod
    def visible(db, actor, rid):
        row = db.execute("SELECT * FROM runs WHERE id=? AND tenant=?", (rid, actor.tenant)).fetchone()
        require(row, "找不到流程", 404)
        return row

    def get(self, actor: Actor, rid: str):
        with self.transaction() as db:
            return snapshot(db, self.visible(db, actor, rid))

    def list(self, actor: Actor, limit=50):
        with self.transaction() as db:
            return [_summary(row) for row in db.execute(
                "SELECT * FROM runs WHERE tenant=? ORDER BY created DESC, rowid DESC LIMIT ?",
                (actor.tenant, max(1, min(200, limit))))]

    def events(self, actor: Actor, rid: str, after=0):
        with self.transaction() as db:
            run = self.visible(db, actor, rid)
            require(0 <= after <= run["seq"], "事件游标越界")
            return [_event(row) for row in db.execute(
                "SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq", (rid, after))]

    def replay(self, actor: Actor, rid: str, at=None):
        """Fold the immutable graph and journal only. Never reads live node results or calls tools."""
        with self.transaction() as db:
            run = self.visible(db, actor, rid)
            cursor = run["seq"] if at is None else at
            require(1 <= cursor <= run["seq"], "回放序号越界")
            result = _definition(run)
            by_id = {node["id"]: node for node in result["nodes"]}
            for row in db.execute("SELECT * FROM events WHERE run_id=? AND seq<=? ORDER BY seq", (rid, cursor)):
                event = _event(row)
                result.update(status=event["status"], remaining=event["remaining"],
                              updated=event["at"], seq=event["seq"])
                if event["node"]:
                    by_id[event["node"]].update(event["state"])
            return result

    def outbox(self, actor: Actor, rid: str):
        with self.transaction() as db:
            self.visible(db, actor, rid)
            return [dict(node=row["node"], state=row["state"], body=json.loads(row["body"]),
                         published_seq=row["published_seq"], revoked_at=row["revoked_at"])
                    for row in db.execute("SELECT * FROM outbox WHERE run_id=? ORDER BY published_seq", (rid,))]

    def deliveries(self, actor: Actor, after=0, limit=100):
        """Serve the original event payload, not the latest state of the mutable outbox."""
        require(bounded_int(after, 0, 2**63-1) and bounded_int(limit, 1, 200), "交付游标或分页数量无效")
        with self.transaction() as db:
            source = db.execute("SELECT identity FROM delivery_source").fetchone()[0]
            latest = db.execute("SELECT COALESCE(MAX(cursor),0) FROM delivery_index WHERE tenant=?",
                                (actor.tenant,)).fetchone()[0]
            require(after <= latest, "消费位置超出事件流，检查工作区和数据库来源", 409)
            rows = db.execute(
                "SELECT d.cursor,e.run_id,e.seq,e.kind,e.node,e.at,e.payload FROM delivery_index d "
                "JOIN events e ON e.run_id=d.run_id AND e.seq=d.seq "
                "WHERE d.tenant=? AND d.cursor>=? ORDER BY d.cursor LIMIT ?",
                (actor.tenant, max(1, after), limit + int(after > 0)))
            items = [dict(cursor=r["cursor"], run_id=r["run_id"], seq=r["seq"], node=r["node"],
                          kind=r["kind"].split(".")[1], at=r["at"],
                          body=json.loads(r["payload"])["state"]["output"]) for r in rows]
            # A restored or forked producer may reuse its original database ID.
            # Check the boundary event as well, including on empty follow polls.
            if after:
                require(items and items[0]["cursor"] == after, "找不到消费位置对应的事件", 409)
            checkpoint = digest(items.pop(0)) if after else None
            cursor = items[-1]["cursor"] if items else after
            return dict(source=source, tenant=actor.tenant, after=after, next=cursor,
                        checkpoint=checkpoint, has_more=cursor < latest, items=items)
