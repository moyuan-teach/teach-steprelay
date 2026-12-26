import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path

from controlled_agent import Engine
from controlled_agent.__main__ import workers
from controlled_agent.api import Server
from controlled_agent.tools import incident_plan


class HTTPContractTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.engine = Engine(self.root / "db.sqlite3", backoff=.01)
        self.start()

    def start(self, users=None):
        server = Server(self.engine, port=0, users_file=users)
        self.port = server.server_port
        process = threading.Thread(target=server.serve_forever, args=(.025,), daemon=True)
        process.start()
        self.addCleanup(process.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def request(self, path, expect=200, token=None, data=None, headers=None):
        params = dict(headers or {})
        if token:
            params["Authorization"] = "Bearer " + token
        if data is not None:
            params["Content-Type"] = "application/json"
            if not isinstance(data, bytes):
                data = json.dumps(data).encode()
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("POST" if data is not None else "GET", path, body=data, headers=params)
            resp = conn.getresponse()
            result = json.loads(resp.read())
            self.assertEqual(resp.status, expect, result)
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
            return result
        finally:
            conn.close()

    def poll(self, url, token, status):
        for _ in range(100):
            state = self.request(url, token=token)
            if state["status"] == status:
                return state
            time.sleep(.03)
        self.fail(f"did not reach {status}")

    def test_cli_submission_approval_api_replay_and_compensation(self):
        def cli(*args):
            data = subprocess.check_output(
                [sys.executable, "-B", "-m", "controlled_agent", *args, "--port", str(self.port)],
                timeout=5, env={k:v for k,v in os.environ.items() if k != "CA_TOKEN"})
            return json.loads(data)
        session = self.request("/api/session")
        token = session["sessions"]["operator"]
        plan = self.root / "test.json"
        plan.write_text(json.dumps(incident_plan(rollback=True)))
        with workers(self.engine, 3):
            rid = cli("submit", str(plan), "--key", "check")["id"]
            self.assertEqual(cli("submit", str(plan), "--key", "check")["id"], rid)
            url = "/api/runs/" + rid
            pending = self.poll(url, token, "waiting")
            gate = next(n for n in pending["nodes"] if n["status"]=="waiting")
            cli("review", rid, gate["id"], gate["fingerprint"], "approve")
            final = self.poll(url, token, "failed")
            events = cli("events", rid, "--after", str(pending["seq"]))
            self.assertEqual(events[0]["kind"], "approval.approve")
            self.assertEqual(events[-2]["kind"], "outbox.revoked")
            self.assertEqual(cli("replay", rid, str(final["seq"])), final)
            self.assertEqual(cli("outbox", rid)[0]["state"], "revoked")
            self.request(url+"/events?after=9999999", 400, token)
            self.request(url+"/replay?at=-1", 400, token)

    def test_auth_host_origin_length_and_shape(self):
        self.request("/api/session", 403, headers={"Host":"example.invalid"})
        self.request("/api/session", 403, headers={"Origin":"https://example.invalid"})
        self.request("/api/session", 403, headers={"Sec-Fetch-Site":"cross-site"})
        self.request("/api/runs", 401)
        token = self.request("/api/session")["sessions"]["operator"]
        self.request("/api/runs", 400, token, data=b'{"k":1,"k":2}')
        self.request("/api/runs", 413, token, data=b"x"*65537)
        self.request("/api/runs", 400, token, data=incident_plan())
        self.request("/api/runs", 400, token, data=b'{"name":NaN}')
        self.request("/api/runs", 400, token, data={"tenant":"forged",**incident_plan()},
                     headers={"Idempotency-Key":"x"})
        self.assertEqual([], self.request("/api/runs",token=token))

    def test_private_configuration_has_no_demo_credentials_or_cross_workspace_reads(self):
        path=self.root / "users.json"
        path.write_text(json.dumps({
            "A"*40:dict(tenant="north", name="alice",role="operator"),
            "B"*40:dict(tenant="south", name="alice",role="operator"),
            "C"*40:dict(tenant="north", name="carol",role="viewer")}))
        self.start(path)
        self.assertEqual(self.request("/api/session"), {"demo":False,"sessions":{}})
        self.request("/api/runs", 401, token="not-a-token")
        headers={"Idempotency-Key":"trial"}
        run = self.request("/api/runs",token="A"*40,data=incident_plan(),headers=headers)
        self.request("/api/runs",403,"C"*40, data=incident_plan(),headers=headers)
        self.request("/api/runs",409,"A"*40, data=incident_plan(rollback=True),headers=headers)
        url = "/api/runs/"+run["id"]
        self.assertEqual([],self.request("/api/runs",token="B"*40))
        for suffix in ("", "/outbox", "/events", "/replay"):
            self.request(url+suffix,404,"B"*40)
        self.request(url+"/cancel",403,"C"*40,data={})
        self.request(url+"/cancel",404,"B"*40,data={})
        cancelled=self.request(url+"/cancel",token="A"*40,data={})
        self.assertEqual(cancelled["status"],"cancelled")
        self.assertEqual(self.request(url+"/replay",token="C"*40),cancelled)
