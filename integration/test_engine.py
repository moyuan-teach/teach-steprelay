import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from controlled_agent import Actor, Engine, Fault, Field, Registry, Tool
from controlled_agent.tools import incident_plan, registry

OP = Actor("north", "alice", "operator")
REVIEW = Actor("north", "bob", "reviewer")


def gate_of(run):
    return next(n for n in run["nodes"] if n["status"] == "waiting")


def plan(*nodes, **kwargs):
    return {"name": "test", "nodes": list(nodes), **kwargs}


def check(key, failures=0, attempts=1, delay=0, needs=None):
    return {"id": key, "tool": "check", "args": {"duration_ms": delay,
            "temporary_failures": failures}, "attempts": attempts, "needs": needs or []}


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "runs.sqlite3"
        self.engine = Engine(self.path, backoff=.01)

    def launch(self, workflow, key="scenario"):
        return self.engine.submit(OP, workflow, key)["id"]

    def test_preflight_checks_entire_graph_before_writes(self):
        for invalid in [
            plan(check("same"), check("same")),
            plan(check("one", needs=["absent"])),
            plan(check("one", needs=["two"]), check("two", needs=["one"])),
            plan(check("one"), {"id": "exec", "tool": "shell"}),
            plan(check("one", delay=True)),
            plan(check("one", attempts=6)),
            plan({"id": "act", "tool": "dispatch", "args": {"queue": "x"}}),
            plan({**check("x"), "publish": False}),
            plan({**check("x"), "tenant": "other"}),
            plan(check("one"), timeout=-1), plan(check("one"), budget=False),
            plan(*[check(f"x{i}") for i in range(41)]),
        ]:
            with self.subTest(workflow=invalid), self.assertRaises(Fault):
                self.launch(invalid)
        self.assertEqual([], self.engine.list(OP))

    def test_submission_race_is_content_bound(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(lambda _: self.launch(incident_plan()), range(16)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.engine.list(OP)), 1)
        with self.assertRaises(Fault) as conflict:
            self.launch(incident_plan(rollback=True))
        self.assertEqual(conflict.exception.status, 409)

    def test_parallel_fanout_and_exact_join_inputs(self):
        barrier = threading.Barrier(2, timeout=4)
        reg = Registry()
        def rendezvous(ctx):
            barrier.wait()
            return {"name": ctx.node}
        reg.add("arrive", Tool("Barrier", {}, rendezvous))
        reg.add("merge", Tool("Merge", {}, lambda ctx: {"names": sorted(ctx.inputs)}))
        engine = Engine(self.path, registry=reg)
        workflow = plan({"id": "result", "needs": ["a", "b"], "tool": "merge"},
                        {"id": "a", "tool": "arrive"}, {"id": "b", "tool": "arrive"})
        rid = engine.submit(OP, workflow, "join")["id"]
        run = engine.drain(OP, rid, workers=2)
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["nodes"][-1]["output"], {"names": ["a", "b"]})
        self.assertEqual(run, engine.replay(OP, rid))

    def test_crash_inside_handler_reopens_checkpoint_and_retries_only_lost_node(self):
        # Kill an actual subprocess *inside* its handler, without cleanup or completion.
        script = """
import os,sys
from controlled_agent import Engine, Actor, Tool
from controlled_agent.tools import registry
r=registry()
r.add('interrupt',Tool('interrupt',{},lambda ctx: os._exit(17)))
e=Engine(sys.argv[1], registry=r, clock=lambda:100, lease_seconds=1)
op=Actor('north','alice','operator')
run=e.submit(op,{'name':'test','nodes':[
    {'id':'saved','tool':'check','args':{'duration_ms':0,'temporary_failures':0}},
    {'id':'lost','tool':'interrupt','needs':['saved'],'attempts':2}]},'crash')
e.execute(e.claim('killed'))
e.execute(e.claim('killed'))
"""
        child = subprocess.run([sys.executable, "-B", "-c", script, str(self.path)], timeout=10)
        self.assertEqual(child.returncode, 17)
        reg = registry()
        reg.add("interrupt", Tool("interrupt", {}, lambda ctx: {"prior": ctx.inputs["saved"]}))
        recovered = Engine(self.path, registry=reg, clock=lambda: 102, lease_seconds=1, backoff=0)
        rid = recovered.list(OP)[0]["id"]
        run = recovered.drain(OP, rid)
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual([node["attempt"] for node in run["nodes"]], [1, 2])
        retry, = [event for event in recovered.events(OP, rid) if event["kind"] == "node.retry"]
        self.assertEqual(retry["details"]["reason"], "lease_expired")
        self.assertEqual(run, recovered.replay(OP, rid))

    def test_expired_worker_cannot_commit_after_replacement(self):
        now = [10.]
        self.engine = Engine(self.path, clock=lambda: now[0], lease_seconds=1, backoff=0)
        rid = self.launch(plan(check("job", attempts=2)))
        first = self.engine.claim("first")
        now[0] += 1.1
        second = self.engine.claim("second")
        self.assertNotEqual(first.token, second.token)
        self.assertFalse(self.engine.renew(first))
        self.assertFalse(self.engine._commit(first, '{"wrong":true}', None, False))
        self.assertTrue(self.engine.execute(second))
        self.assertFalse(self.engine.execute(second))
        self.assertTrue(self.engine.get(OP, rid)["nodes"][0]["output"]["checked"])

    def test_heartbeat_keeps_long_running_node(self):
        self.engine = Engine(self.path, lease_seconds=.3)
        rid = self.launch(plan(check("slow", delay=780)))
        run = self.engine.drain(OP, rid, workers=3)
        self.assertEqual(run["status"], "succeeded")
        self.assertEqual(run["nodes"][0]["attempt"], 1)

    def test_cancel_fences_live_tool(self):
        entered, release = threading.Event(), threading.Event()
        reg = Registry()
        def blocked(ctx):
            entered.set()
            release.wait(4)
            return {"ignored": True}
        reg.add("blocked", Tool("hold", {}, blocked))
        self.engine = Engine(self.path, registry=reg)
        rid = self.launch(plan({"tool":"blocked", "id":"x"}))
        with ThreadPoolExecutor(max_workers=1) as pool:
            call = pool.submit(self.engine.execute, self.engine.claim("active"))
            self.assertTrue(entered.wait(2))
            before = self.engine.cancel(OP, rid)
            release.set()
            self.assertFalse(call.result())
        self.assertEqual(before, self.engine.cancel(OP, rid))
        self.assertIsNone(before["nodes"][0]["output"])
        self.assertEqual(before, self.engine.replay(OP, rid))

    def test_budget_exhaustion_and_non_retryable_error(self):
        rid = self.launch(plan(check("x", failures=1, attempts=4), check("y", needs=["x"]), budget=2))
        result = self.engine.drain(OP, rid)
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.engine.events(OP, rid)[-1]["details"]["reason"], "budget_exhausted")
        def broken(ctx):
            raise RuntimeError("untrusted upstream details")
        self.engine.registry.add("broken", Tool("broken", {}, broken))
        rid = self.launch(plan({"tool":"broken", "id":"job", "attempts":5}), key="broken")
        result = self.engine.drain(OP, rid)
        self.assertEqual(result["nodes"][0]["attempt"], 1)
        self.assertEqual(result["nodes"][0]["error"], "tool_error")
        self.assertNotIn("untrusted upstream details", json.dumps(self.engine.events(OP, rid)))

    def test_deadline_rejects_even_if_no_worker_active(self):
        now = [10.]
        reg = Registry()
        reg.add("gate", Tool("gate", {}, lambda ctx: {}, publish=True))
        self.engine = Engine(self.path, registry=reg, clock=lambda: now[0])
        rid = self.launch(plan({"id":"gate","tool":"gate"},timeout=1))
        gate = gate_of(self.engine.get(OP, rid))
        now[0] = 11
        with self.assertRaises(Fault):
            self.engine.review(REVIEW, rid, "gate", gate["fingerprint"], "approve")
        self.assertEqual(self.engine.get(OP, rid)["status"], "failed")
        self.assertFalse(self.engine.outbox(OP, rid))

    def test_review_binding_isolation_restart_and_duplicate_delivery(self):
        rid = self.launch(incident_plan())
        pending = self.engine.drain(OP, rid)
        gate = gate_of(pending)
        self.assertEqual(self.engine.outbox(OP, rid), [])
        other = Actor("south", "alice", "operator")
        for read in [self.engine.get, self.engine.events, self.engine.replay, self.engine.outbox]:
            with self.assertRaises(Fault) as hidden:
                read(other, rid)
            self.assertEqual(hidden.exception.status, 404)
        self.assertEqual(self.engine.list(other), [])
        for bad in [Actor("north","alice","reviewer"), OP, Actor("south","bob","reviewer")]:
            with self.assertRaises(Fault):
                self.engine.review(bad, rid, gate["id"], gate["fingerprint"], "approve")
        with self.assertRaises(Fault):
            self.engine.review(REVIEW, rid, gate["id"], "stale", "approve")
        restored = Engine(self.path)
        def vote(_):
            return restored.review(REVIEW, rid, gate["id"], gate["fingerprint"], "approve")
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(vote, range(12)))
        self.assertEqual(sum(e["kind"] == "approval.approve" for e in restored.events(OP,rid)), 1)
        final = restored.drain(OP, rid)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(len(restored.outbox(OP, rid)), 1)
        self.assertEqual(vote(0), final)
        with self.assertRaises(Fault):
            restored.review(REVIEW, rid, gate["id"], gate["fingerprint"], "reject")
        self.assertEqual(restored.replay(OP, rid, pending["seq"]), pending)
        self.assertEqual(restored.replay(OP, rid), final)
        self.assertIsNone(restored.replay(OP, rid, 1)["nodes"][0]["output"])
        self.assertEqual(restored.events(OP, rid, after=final["seq"]), [])
        with self.assertRaises(sqlite3.IntegrityError), restored.transaction(write=True) as db:
            db.execute("DELETE FROM events WHERE run_id=?", (rid,))

    def test_multiple_effects_compensate_in_reverse_commit_order(self):
        reg = registry()
        reg.add("gate", Tool("approval", {"label": Field(str,20)}, lambda ctx: ctx.args, publish=True))
        self.engine = Engine(self.path, registry=reg, backoff=0)
        rid = self.launch(plan({"tool":"gate", "id":"first","args":{"label":"one"}},
                               {"tool":"gate", "id":"second", "args":{"label":"two"}, "needs":["first"]},
                               check("last", failures=2, attempts=2, needs=["second"])))
        for _ in range(2):
            gate = gate_of(self.engine.drain(OP, rid))
            self.engine.review(REVIEW, rid, gate["id"], gate["fingerprint"], "approve")
        final = self.engine.drain(OP, rid)
        self.assertEqual(final["status"], "failed")
        self.assertEqual([item["state"] for item in self.engine.outbox(OP, rid)], ["revoked", "revoked"])
        self.assertEqual([ev["node"] for ev in self.engine.events(OP, rid)
                          if ev["kind"]=="outbox.revoked"], ["second","first"])
        self.assertEqual(self.engine.replay(OP, rid), final)

    def test_unavailable_tool_revision_stops_before_user_code(self):
        rid = self.launch(plan(check("x")))
        engine = Engine(self.path, registry=Registry())
        final = engine.drain(OP, rid)
        self.assertEqual(final["nodes"][0]["error"], "tool_revision_mismatch")

    def test_secret_fields_are_not_recorded_on_input_or_output(self):
        p = incident_plan()
        p["nodes"][0]["args"]["title"] = "Bearer fake_for_unit_testing"
        with self.assertRaises(Fault):
            self.launch(p)
        self.engine.registry.add("session", Tool("account", {},
            lambda ctx: {"nested":[{"api-key":"fake_for_unit_testing"}]}))
        rid = self.launch(plan({"id":"record", "tool":"session"}))
        final = self.engine.drain(OP, rid)
        self.assertEqual(final["nodes"][0]["error"], "invalid_output")
        self.assertNotIn("fake_for_unit_testing", json.dumps(self.engine.events(OP, rid)))

    def test_reject_prevents_write_and_stale_decision(self):
        rid = self.launch(incident_plan())
        gate = gate_of(self.engine.drain(OP, rid))
        final = self.engine.review(REVIEW, rid, gate["id"], gate["fingerprint"], "reject")
        self.assertEqual(final["status"], "failed")
        self.assertEqual(self.engine.outbox(OP, rid), [])
        self.assertEqual(final, self.engine.review(REVIEW, rid, gate["id"], gate["fingerprint"], "reject"))
        with self.assertRaises(Fault):
            self.engine.review(REVIEW, rid, gate["id"], gate["fingerprint"], "approve")
        self.assertEqual(final, self.engine.replay(OP, rid))
