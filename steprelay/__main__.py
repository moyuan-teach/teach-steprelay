"""Command line for the local service, independent workers and API client."""
import argparse
import json
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path

from .api import Server, parse_json
from .engine import Engine
from .plans import Actor, Fault, require
from .projection import TicketProjection
from .tools import incident_plan


def show(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


@contextmanager
def workers(engine, count):
    require(0 <= count <= 32, "工作线程数量须在 0 到 32 之间")
    stop = threading.Event()
    threads = [threading.Thread(target=engine.work, args=(stop, f"pid{os.getpid()}-{i}"),
                                daemon=True) for i in range(count)]
    for thread in threads:
        thread.start()
    try:
        yield lambda: all(t.is_alive() for t in threads)
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=2)


def demo(rollback):
    with tempfile.TemporaryDirectory() as root:
        engine = Engine(Path(root) / "demo.sqlite3", backoff=.05)
        operator = Actor("local", "lin", "operator")
        reviewer = Actor("local", "chen", "reviewer")
        run = engine.submit(operator, incident_plan(rollback=rollback), "trial")
        rid = run["id"]
        gate = next(n for n in engine.drain(operator, rid)["nodes"] if n["status"] == "waiting")
        engine.review(reviewer, rid, gate["id"], gate["fingerprint"], "approve")
        final = engine.drain(operator, rid)
        restored = engine.replay(operator, rid)
        require(final == restored, "终态与回放不一致")
        require(final["status"] == ("failed" if rollback else "succeeded"), "未达到预期演练结果")
        for event in engine.events(operator, rid):
            print(f"{event['seq']:02}  {event['kind']:22} {event['node'] or '—'}")
        show({"status": final["status"], "outbox": engine.outbox(operator, rid), "replay_matches": True})


def client(args):
    def request(path, *, body=None, token=None, key=None):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        if key:
            headers["Idempotency-Key"] = key
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode()
        conn = HTTPConnection("127.0.0.1", args.port, timeout=10)
        try:
            conn.request("GET" if body is None else "POST", "/api/" + path, body=body, headers=headers)
            response = conn.getresponse()
            data = json.loads(response.read())
            if response.status >= 400:
                raise Fault(data["error"])
            return data
        finally:
            conn.close()

    def authenticate():
        token = os.environ.get("CA_TOKEN")
        if not token:
            sessions = request("session")["sessions"]
            token = sessions.get("reviewer" if args.command == "review" else "operator")
            require(token, "请设置 CA_TOKEN")
        return token

    if args.command == "project":
        target = TicketProjection(args.db)
        first = True
        while True:
            try:
                # The local demo rotates its session tokens on every service restart.
                token = authenticate()
                after = target.cursor()
                page = request(f"deliveries?after={after}&limit={args.batch}", token=token)
            except OSError:
                if not args.follow:
                    raise
                print("等待回环服务恢复，保留已提交的消费位置", file=sys.stderr)
                time.sleep(2)
                continue
            summary = target.apply(page)
            if first or summary["applied"]:
                print(json.dumps(summary, ensure_ascii=False), flush=True)
            first = False
            if not page["has_more"]:
                if not args.follow:
                    return
                time.sleep(1)
    token = authenticate()
    if args.command == "list":
        return show(request("runs", token=token))
    if args.command == "submit":
        plan = parse_json(args.plan.read_bytes()) if args.plan else incident_plan()
        return show(request("runs", token=token, body=plan, key=args.key or uuid.uuid4().hex))
    path = "runs/" + args.run
    if args.command == "review":
        return show(request(path + "/review", token=token, body={
            "node": args.node, "fingerprint": args.fingerprint, "decision": args.decision}))
    if args.command == "cancel":
        return show(request(path + "/cancel", token=token, body={}))
    if args.command == "events":
        path += f"/events?after={args.after}"
    if args.command == "replay":
        path += f"/replay?at={args.at}"
    if args.command == "outbox":
        path += "/outbox"
    show(request(path, token=token))


def default_db():
    if "CA_DB" in os.environ:
        return os.environ["CA_DB"]
    state = Path.home() / ".local/state"
    current = state / "steprelay/runs.sqlite3"
    previous = state / "controlled-agent/runs.sqlite3"
    return previous if not current.exists() and previous.is_file() else current


def main():
    program = "python3 -m steprelay" if Path(sys.argv[0]).name == "__main__.py" else None
    parser = argparse.ArgumentParser(prog=program, description="StepRelay · 本地 Agent 工作流服务")
    subs = parser.add_subparsers(dest="command", required=True)
    for command in ("demo", "example", "serve", "worker", "list", "submit", "status", "review",
                    "cancel", "events", "replay", "outbox", "project"):
        p = subs.add_parser(command)
        if command in ("demo", "example"):
            p.add_argument("--rollback", action="store_true", help="演练工单补偿")
            continue
        if command != "worker":
            p.add_argument("--port", type=int, default=8765)
        if command in ("serve", "worker"):
            p.add_argument("--db", default=default_db())
            p.add_argument("--workers", type=int, default=4)
            if command == "serve":
                p.add_argument("--users", default=os.getenv("CA_USERS"), help="账户 JSON 文件路径")
                p.add_argument("--container", action="store_true", help="仅容器内使用，端口须映射至回环地址")
        elif command == "project":
            p.add_argument("--db", required=True, type=Path, help="独立工单投影数据库")
            p.add_argument("--batch", type=int, default=100, help="每批 1 至 200 项")
            p.add_argument("--follow", action="store_true", help="持续增量读取")
        elif command == "submit":
            p.add_argument("plan", nargs="?", type=Path)
            p.add_argument("--key")
        elif command != "list":
            p.add_argument("run")
            if command == "review":
                p.add_argument("node")
                p.add_argument("fingerprint")
                p.add_argument("decision", choices=("approve", "reject"))
            elif command == "replay":
                p.add_argument("at", type=int)
            elif command == "events":
                p.add_argument("--after", type=int, default=0)
    args = parser.parse_args()
    if args.command == "demo":
        return demo(args.rollback)
    if args.command == "example":
        return show(incident_plan(rollback=args.rollback))
    if args.command not in ("serve", "worker"):
        return client(args)

    def terminate(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    engine = Engine(args.db)
    if args.command == "worker":
        require(args.workers > 0, "独立 worker 至少需要一个工作线程")
        with workers(engine, args.workers) as healthy:
            print(f"启动 {args.workers} 个工作线程", flush=True)
            while healthy():
                threading.Event().wait(1)
            raise Fault("工作线程意外停止")
    with Server(engine, args.port, args.users, container=args.container) as server:
        with workers(engine, args.workers) as healthy:
            server.healthy = healthy
            mode = "本机演示 · 可切换角色" if server.demo else "令牌登录"
            print(f"StepRelay · {mode} · http://127.0.0.1:{server.server_port}/", flush=True)
            server.serve_forever()


def entrypoint():
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (Fault, OSError, ValueError, sqlite3.Error) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    entrypoint()
