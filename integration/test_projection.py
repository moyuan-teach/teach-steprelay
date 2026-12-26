import copy
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path

from controlled_agent import Actor, Engine, Fault, Registry, Tool
from controlled_agent.api import Server
from controlled_agent.projection import TicketProjection


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "workflow.sqlite3"
        self.target = self.root / "tickets.sqlite3"
        self.projection = TicketProjection(self.target)
        self.registry = Registry()
        self.registry.add("publish", Tool("发单", {}, lambda ctx: {"ticket":ctx.idempotency_key}, publish=True))
        self.registry.add("confirm", Tool("核对", {}, lambda ctx: {"ok": True}))
        self.engine = Engine(self.source, registry=self.registry)
        self.a = Actor("north", "alice", "operator")
        self.b = Actor("south", "alice", "operator")

    def issue(self, actor, key):
        plan = {"name":"工单", "nodes":[
            {"id":"write","tool":"publish"},
            {"id":"confirm","tool":"confirm","needs":["write"]},
        ]}
        run = self.engine.submit(actor, plan, key)
        reviewer = Actor(actor.tenant, "bob", "reviewer")
        self.engine.review(reviewer, run["id"], "write", run["nodes"][0]["fingerprint"], "approve")
        self.assertTrue(self.engine.execute(self.engine.claim("worker", run["id"])))
        return run["id"]

    def test_workspace_order_history_backfill_and_restart(self):
        revoked = self.issue(self.a, "one")
        other = self.issue(self.b, "one")
        self.engine.cancel(self.a, revoked)
        active = self.issue(self.a, "two")
        first = self.engine.deliveries(self.a, limit=1)
        self.assertTrue(first["has_more"])
        self.assertEqual(first["items"][0]["kind"], "published")
        page = self.engine.deliveries(self.a, first["next"])
        self.assertEqual([(i["cursor"], i["run_id"], i["kind"]) for i in page["items"]],
                         [(2,revoked,"revoked"), (3,active,"published")])
        self.assertFalse(page["has_more"])
        self.assertNotIn(other, json.dumps(page))
        self.assertEqual(self.engine.deliveries(self.b)["next"], 1)
        self.assertEqual(self.projection.apply(first)["active"], 1)
        summary = TicketProjection(self.target).apply(page)
        self.assertEqual((summary["active"], summary["revoked"]), (1,1))
        expected = self.engine.deliveries(self.a)["items"]
        # Recreate a pre-feed schema in this test's temporary source database.
        with self.engine.transaction(write=True) as db:
            db.execute("DROP TRIGGER index_delivery")
            db.execute("DROP TABLE delivery_index")
            db.execute("DROP TABLE delivery_source")
            db.execute("PRAGMA user_version=1")
        self.engine = Engine(self.source, registry=self.registry)
        self.assertEqual(self.engine.deliveries(self.a)["items"], expected)
        after_restart = Engine(self.source, registry=self.registry)
        self.assertEqual(after_restart.deliveries(self.a), self.engine.deliveries(self.a))

    def test_reject_gaps_reordering_stale_content_and_cross_workspace_reuse(self):
        self.engine.cancel(self.a, self.issue(self.a, "one"))
        page = self.engine.deliveries(self.a)
        for broken in [self.engine.deliveries(self.a, after=1),
                       {**page,"items":list(reversed(page["items"]))},
                       {**page,"next":3},
                       {**page,"items":[{**page["items"][0],"kind":"revoked"}],"next":1}]:
            with self.assertRaises(Fault):
                self.projection.apply(broken)
            self.assertEqual(self.projection.cursor(), 0)
        self.assertEqual(self.projection.apply(page)["applied"],2)
        changed = copy.deepcopy(page)
        changed["items"][0]["body"] = {"different":True}
        fork = self.engine.deliveries(self.a, after=2)
        fork["checkpoint"] = "wrong"
        for wrong in [changed, fork, {**page,"source":"different"}, self.engine.deliveries(self.b)]:
            with self.assertRaises(Fault):
                self.projection.apply(wrong)
        # Even a stale "published" page must not resurrect a revoked ticket.
        stale = self.projection.apply(self.engine.deliveries(self.a,limit=1))
        self.assertEqual((stale["cursor"],stale["applied"],stale["active"]), (2,0,0))

    def test_concurrent_redelivery_commits_once(self):
        self.engine.cancel(self.a, self.issue(self.a, "one"))
        batch = self.engine.deliveries(self.a)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(self.projection.apply, [batch]*12))
        self.assertEqual(sum(row["applied"] for row in results), 2)
        self.assertEqual(self.projection.cursor(), 2)
        with self.assertRaises(Fault):
            TicketProjection(self.source)
        with self.assertRaises(Fault):
            Engine(self.target)

    def test_process_exit_between_ticket_and_receipt_rolls_back(self):
        rid = self.issue(self.a, "one")
        page = self.engine.deliveries(self.a)
        # Exit after writing the ticket, before its receipt or transaction commit.
        script = """
import json, os, sys
from controlled_agent.projection import TicketProjection
class Crash(TicketProjection):
    def _project(self, db, item):
        super()._project(db, item)
        os._exit(23)
Crash(sys.argv[1]).apply(json.load(sys.stdin))
"""
        proc = subprocess.run([sys.executable, "-B", "-c", script, str(self.target)],
                              input=json.dumps(page), text=True, timeout=6)
        self.assertEqual(proc.returncode, 23)
        fresh = TicketProjection(self.target)
        self.assertEqual(fresh.cursor(), 0)
        with fresh.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
        self.assertEqual(fresh.apply(page)["active"], 1)
        self.engine.cancel(self.a, rid)
        result = fresh.apply(self.engine.deliveries(self.a))
        self.assertEqual((result["active"],result["revoked"],result["applied"]), (0,1,1))

    def test_external_cli_resumes_via_authenticated_http(self):
        users = self.root / "users.json"
        token = "a"*36
        users.write_text(json.dumps({
            token: dict(tenant="north", name="observer", role="viewer"),
            "b"*36: dict(tenant="south", name="observer", role="viewer")}))
        server = Server(self.engine, port=0,users_file=users)
        thread = threading.Thread(target=server.serve_forever, args=(.025,),daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def command():
            result = subprocess.check_output(
                [sys.executable,"-B","-m","controlled_agent","project","--db",str(self.target),
                 "--port",str(server.server_port),"--batch","1"], text=True,timeout=10,
                env={**os.environ,"CA_TOKEN":token})
            return [json.loads(line) for line in result.splitlines()]
        def get(path, expected=200, auth=token):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            try:
                conn.request("GET","/api/deliveries"+path,headers={"Authorization":"Bearer "+auth})
                reply=conn.getresponse()
                self.assertEqual(reply.status, expected)
                return json.loads(reply.read())
            finally:
                conn.close()
        first = self.issue(self.a, "one")
        foreign = self.issue(self.b, "one")
        get("",401,"invalid")
        get("?tenant=south",400)
        get("?limit=0",400)
        get("?limit=201",400)
        get("?after=99",409)
        self.assertNotIn(foreign,json.dumps(get("")))
        self.assertEqual(command()[-1]["active"],1)
        self.engine.cancel(self.a, first)
        self.issue(self.a,"two")
        updates = command()
        self.assertEqual([item["cursor"] for item in updates],[2,3])
        self.assertEqual(command()[-1],dict(tenant="north",cursor=3,applied=0,active=1,revoked=1))
        with sqlite3.connect(self.target) as db:
            self.assertEqual(db.execute("SELECT status FROM tickets WHERE run_id=?",(first,)).fetchone(),
                             ("revoked",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0],3)
