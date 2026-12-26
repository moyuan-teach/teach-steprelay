"""Durable DAG scheduler. No user code runs under a database write lock."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from .plans import (Actor, Invocation, Registry, Rejected, Retryable, bounded_int, canonical,
                    digest, plain_text, recordable, require)
from .storage import TERMINAL, Store, journal, snapshot, task
from .tools import registry as default_registry


@dataclass(frozen=True)
class Claim:
    tenant: str
    run_id: str
    node: str
    tool: str
    revision: int
    attempt: int
    token: str
    worker: str
    args: dict
    inputs: dict


def _run(db, rid):
    return db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()


def _specs(run):
    return {n["id"]: n for n in json.loads(run["plan"])["nodes"]}


def _inputs(db, rid, spec):
    return {key: json.loads(task(db, rid, key)["output"]) for key in spec["needs"]}


def _binding(db, run, spec):
    return digest(dict(run=run["id"], plan=run["digest"], creator=run["creator"],
                       spec=spec, inputs=_inputs(db, run["id"], spec)))


def _finish(db, rid, now, state, reason, actor="scheduler"):
    """Fence every in-flight worker, then reverse local effects in commit order."""
    if state != "succeeded":
        pending = db.execute(
            "SELECT id FROM nodes WHERE run_id=? AND status IN ('running','ready','blocked','waiting','retry')",
            (rid,)).fetchall()
        for row in pending:
            db.execute("UPDATE nodes SET status='cancelled', lease=NULL, lease_until=NULL, worker=NULL "
                       "WHERE run_id=? AND id=?", (rid, row["id"]))
            journal(db, rid, now, "node.cancelled", actor, row["id"], reason=reason)
        effects = db.execute("SELECT node FROM outbox WHERE run_id=? AND state='active' "
                             "ORDER BY published_seq DESC", (rid,)).fetchall()
        for row in effects:
            db.execute("UPDATE outbox SET state='revoked', revoked_at=? WHERE run_id=? AND node=?",
                       (now, rid, row["node"]))
            db.execute("UPDATE nodes SET status='compensated' WHERE run_id=? AND id=?", (rid, row["node"]))
            journal(db, rid, now, "outbox.revoked", actor, row["node"], reason=reason)
    db.execute("UPDATE runs SET status=? WHERE id=?", (state, rid))
    journal(db, rid, now, "run." + state, actor, reason=reason)


def _advance(db, rid, now):
    """Unlock a node only after all of its inputs are durably committed."""
    run = _run(db, rid)
    nodes = {n["id"]: n["status"] for n in db.execute(
        "SELECT id,status FROM nodes WHERE run_id=?", (rid,))}
    for key, spec in _specs(run).items():
        if nodes[key] != "blocked" or not all(nodes[dep] == "succeeded" for dep in spec["needs"]):
            continue
        binding = _binding(db, run, spec) if spec["publish"] else None
        nodes[key] = "waiting" if binding else "ready"
        db.execute("UPDATE nodes SET status=?, fingerprint=?, available=? WHERE run_id=? AND id=?",
                   (nodes[key], binding, now, rid, key))
        journal(db, rid, now, "approval.requested" if binding else "node.ready", node=key)
    states = set(nodes.values())
    if states == {"succeeded"}:
        _finish(db, rid, now, "succeeded", "all_completed")
        return
    status = "running" if states.intersection({"running", "ready", "retry"}) else "waiting"
    if status != run["status"]:
        db.execute("UPDATE runs SET status=? WHERE id=?", (status, rid))
        journal(db, rid, now, "run." + status)


class Engine(Store):
    def __init__(self, path, registry: Registry | None = None, *, clock=time.time,
                 lease_seconds=15.0, backoff=.5):
        super().__init__(path, clock)
        require(.1 <= lease_seconds <= 3600 and 0 <= backoff <= 30, "租约或退避时间无效")
        self.registry = registry if registry is not None else default_registry()
        self.lease_seconds = lease_seconds
        self.backoff = backoff

    def submit(self, actor: Actor, plan: dict, key: str):
        require(actor.role == "operator", "需要操作员权限", 403)
        require(plain_text(key, 120), "需要有效的 Idempotency-Key")
        normalized = self.registry.validate(plan)
        frozen = canonical(normalized)
        checksum = digest(normalized)
        with self.transaction(write=True) as db:
            prior = db.execute("SELECT * FROM runs WHERE tenant=? AND creator=? AND idem=?",
                               (actor.tenant, actor.name, key)).fetchone()
            if prior:
                require(prior["digest"] == checksum, "同一幂等键已经绑定另一份计划", 409)
                return snapshot(db, prior)
            now, rid = self.clock(), uuid.uuid4().hex
            db.execute("INSERT INTO runs (id, tenant, creator, idem, plan, digest, status, "
                       "remaining, deadline, created, updated) VALUES(?,?,?,?,?,?,'running',?,?,?,?)",
                       (rid, actor.tenant, actor.name, key, frozen, checksum, normalized["budget"],
                        now + normalized["timeout"], now, now))
            db.executemany("INSERT INTO nodes(run_id,id) VALUES(?,?)",
                           [(rid, n["id"]) for n in normalized["nodes"]])
            journal(db, rid, now, "run.submitted", actor.name, digest=checksum)
            _advance(db, rid, now)
            return snapshot(db, _run(db, rid))

    def review(self, actor: Actor, rid: str, node: str, fingerprint: str, decision: str):
        require(actor.role == "reviewer", "需要复核员权限", 403)
        require(decision in ("approve", "reject"), "无效的审批动作")
        expired = False
        with self.transaction(write=True) as db:
            run = self.visible(db, actor, rid)
            require(actor.name != run["creator"], "不能复核自己提交的流程", 403)
            item = task(db, rid, node)
            require(item["fingerprint"] and item["fingerprint"] == fingerprint,
                    "审批指纹不匹配，请重新读取流程", 409)
            if item["decision"]:
                require((actor.name, decision) == (item["reviewer"], item["decision"]), "审批已经生效", 409)
                return snapshot(db, run)
            require(item["status"] == "waiting" and run["status"] not in TERMINAL, "审批已失效", 409)
            require(_binding(db, run, _specs(run)[node]) == fingerprint, "审批输入发生变化", 409)
            now = self.clock()
            if now >= run["deadline"]:
                _finish(db, rid, now, "failed", "deadline")
                expired = True
            else:
                status = "ready" if decision == "approve" else "rejected"
                db.execute("UPDATE nodes SET reviewer=?, decision=?, status=? WHERE run_id=? AND id=?",
                           (actor.name, decision, status, rid, node))
                journal(db, rid, now, "approval." + decision, actor.name, node, fingerprint=fingerprint)
                if decision == "reject":
                    _finish(db, rid, now, "failed", "approval_rejected", actor.name)
                else:
                    _advance(db, rid, now)
            result = snapshot(db, _run(db, rid))
        require(not expired, "流程已超时，审批失效", 409)
        return result

    def cancel(self, actor: Actor, rid: str):
        with self.transaction(write=True) as db:
            run = self.visible(db, actor, rid)
            require(actor.role == "operator" and actor.name == run["creator"], "仅发起人可取消", 403)
            if run["status"] == "cancelled":
                return snapshot(db, run)
            require(run["status"] not in TERMINAL, "流程已经结束", 409)
            _finish(db, rid, self.clock(), "cancelled", "user_cancelled", actor.name)
            return snapshot(db, _run(db, rid))

    def _fail(self, db, rid, node, now, reason, retry, worker):
        run = _run(db, rid)
        spec = _specs(run)[node]
        attempt = task(db, rid, node)["attempt"]
        retry = retry and attempt < spec["attempts"] and run["remaining"] > 0
        available = now + min(60, self.backoff * 2 ** (attempt - 1)) if retry else 0
        db.execute("UPDATE nodes SET status=?,error=?,available=?,lease=NULL,lease_until=NULL,worker=NULL "
                   "WHERE run_id=? AND id=?", ("retry" if retry else "failed", reason, available, rid, node))
        journal(db, rid, now, "node.retry" if retry else "node.failed", worker, node, reason=reason)
        if not retry:
            _finish(db, rid, now, "failed", reason)

    def _recover(self, db, rid, now):
        due = db.execute("SELECT id FROM runs WHERE status IN ('running','waiting') "
                         "AND deadline<=? AND (? IS NULL OR id=?) LIMIT 50", (now, rid, rid)).fetchall()
        for run in due:
            _finish(db, run["id"], now, "failed", "deadline")
        expired = db.execute("SELECT run_id,id FROM nodes WHERE status='running' AND lease_until<=? "
                             "AND (? IS NULL OR run_id=?) LIMIT 50", (now, rid, rid)).fetchall()
        for row in expired:
            if task(db, row["run_id"], row["id"])["status"] == "running":
                self._fail(db, row["run_id"], row["id"], now, "lease_expired", True, "scheduler")

    def claim(self, worker: str, rid=None) -> Claim | None:
        """Trusted worker API: claim across workspaces, or constrain to one authorized run."""
        with self.transaction(write=True) as db:
            now = self.clock()
            self._recover(db, rid, now)
            row = db.execute(
                "SELECT n.* FROM nodes n JOIN runs r ON n.run_id=r.id "
                "WHERE n.status IN ('ready','retry') AND n.available<=? AND r.status='running' "
                "AND r.deadline>? AND (? IS NULL OR n.run_id=?) "
                "ORDER BY n.available,r.updated,n.rowid LIMIT 1", (now, now, rid, rid)).fetchone()
            if row is None:
                return None
            rid, node = row["run_id"], row["id"]
            run = _run(db, rid)
            spec = _specs(run)[node]
            if run["remaining"] == 0:
                _finish(db, rid, now, "failed", "budget_exhausted")
                return None
            if spec["publish"] and (row["decision"] != "approve" or
                                    row["fingerprint"] != _binding(db, run, spec)):
                _finish(db, rid, now, "failed", "approval_drift")
                return None
            token = secrets.token_hex(24)
            db.execute("UPDATE nodes SET status='running',attempt=attempt+1,lease=?,lease_until=?,"
                       "worker=?,error=NULL WHERE run_id=? AND id=?",
                       (token, now + self.lease_seconds, worker, rid, node))
            db.execute("UPDATE runs SET remaining=remaining-1 WHERE id=?", (rid,))
            journal(db, rid, now, "node.claimed", worker, node)
            return Claim(run["tenant"], rid, node, spec["tool"], spec["revision"], row["attempt"]+1,
                         token, worker, spec["args"], _inputs(db, rid, spec))

    def renew(self, claim: Claim) -> bool:
        with self.transaction(write=True) as db:
            now = self.clock()
            return bool(db.execute(
                "UPDATE nodes SET lease_until=? WHERE run_id=? AND id=? AND lease=? AND lease_until>? "
                "AND (SELECT deadline FROM runs WHERE id=?)>?",
                (now + self.lease_seconds, claim.run_id, claim.node, claim.token, now, claim.run_id, now)
            ).rowcount)

    def _valid(self, claim):
        with self.transaction() as db:
            now = self.clock()
            return db.execute("SELECT 1 FROM nodes n JOIN runs r ON r.id=n.run_id WHERE n.run_id=? "
                              "AND n.id=? AND n.lease=? AND n.lease_until>? AND r.deadline>?",
                              (claim.run_id, claim.node, claim.token, now, now)).fetchone() is not None

    def execute(self, claim: Claim) -> bool:
        """Run the handler outside the lock. Late or duplicate completions are discarded."""
        if not self._valid(claim):
            return False
        done = threading.Event()

        def heartbeat():
            while not done.wait(self.lease_seconds / 3):
                try:
                    if not self.renew(claim):
                        return
                except sqlite3.OperationalError:
                    return  # Persisted expiry and the commit fence remain authoritative.

        heart = threading.Thread(target=heartbeat, daemon=True)
        heart.start()
        error, retry, body = None, False, None
        try:
            tool = self.registry.tools.get(claim.tool)
            if tool is None or tool.revision != claim.revision:
                error = "tool_revision_mismatch"
            else:
                ctx = Invocation(claim.tenant, claim.run_id, claim.node, claim.attempt, claim.args,
                                 claim.inputs, lambda: not self._valid(claim))
                output = tool.execute(ctx)
                if not isinstance(output, dict) or not recordable(output):
                    error = "invalid_output"
                else:
                    body = canonical(output)
                    if len(body.encode()) > 16384:
                        error = "output_too_large"
        except Retryable:
            error, retry = "transient_error", True
        except Rejected:
            error = "tool_rejected"
        except Exception:
            # Never copy exception text or a traceback into the audit trail.
            error = "tool_error"
        finally:
            done.set()
            heart.join()
        return self._commit(claim, body, error, retry)

    def _commit(self, claim, body, error, retry):
        rid, node = claim.run_id, claim.node
        with self.transaction(write=True) as db:
            now = self.clock()
            row = task(db, rid, node)
            if row["lease"] != claim.token or now >= row["lease_until"]:
                return False
            run = _run(db, rid)
            if now >= run["deadline"]:
                _finish(db, rid, now, "failed", "deadline")
                return False
            if error:
                self._fail(db, rid, node, now, error, retry, claim.worker)
                return True
            spec = _specs(run)[node]
            if spec["publish"]:
                db.execute("INSERT INTO outbox VALUES(?,?,?,?, 'active',NULL)", (rid, node, run["seq"]+1, body))
            db.execute("UPDATE nodes SET status='succeeded',lease=NULL,lease_until=NULL,worker=NULL,output=? "
                       "WHERE run_id=? AND id=?", (body, rid, node))
            journal(db, rid, now, "outbox.published" if spec["publish"] else "node.succeeded",
                    claim.worker, node)
            _advance(db, rid, now)
            return True

    def work(self, stop: threading.Event, worker: str, rid=None, interval=.15):
        while not stop.is_set():
            claim = self.claim(worker, rid)
            if claim:
                self.execute(claim)
            else:
                stop.wait(interval)

    def drain(self, actor: Actor, rid: str, *, workers=4, timeout=60):
        """Embedded runner: drive one graph until blocked on a human decision or finished."""
        require(bounded_int(workers, 1, 32), "工作线程数应在 1 至 32 之间")
        run = self.get(actor, rid)
        require(actor.role == "operator" and actor.name == run["creator"], "仅发起人可驱动流程", 403)
        cutoff = time.monotonic() + timeout
        stop = threading.Event()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self.work, stop, f"inline-{i}", rid, .03) for i in range(workers)]
            try:
                while True:
                    for future in futures:
                        if future.done():
                            future.result()
                    run = self.get(actor, rid)
                    if run["status"] != "running":
                        return run
                    if time.monotonic() >= cutoff:
                        raise TimeoutError("等待超时，流程仍保存在数据库中")
                    time.sleep(.02)
            finally:
                stop.set()
