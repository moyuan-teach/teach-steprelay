"""Loopback HTTP server. Authentication and workspace identity never come from a plan."""
from __future__ import annotations

import json
import re
import secrets
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .plans import Actor, Fault, canonical, require
from .tools import incident_plan


STATIC = Path(__file__).with_name("static")
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css")}
RUN_PATH = re.compile(r"/api/runs/([a-f0-9]{32})(?:/(events|replay|review|cancel|outbox))?")


def parse_json(data: bytes):
    def pairs(items):
        value = dict(items)
        require(len(value) == len(items), "JSON 中存在重复字段")
        return value

    try:
        payload = json.loads(data.decode(), object_pairs_hook=pairs)
        require(isinstance(payload, dict), "请求必须是 JSON 对象")
        # Reject lone surrogate characters, NaN, and overflow to infinity.
        canonical(payload).encode()
        return payload
    except (ValueError, RecursionError, OverflowError):
        raise Fault("无法读取 JSON 对象") from None


def credentials(path=None):
    if not path:
        return {secrets.token_urlsafe(32): Actor("local", name, role)
                for name, role in [("lin", "operator"), ("chen", "reviewer")]}
    data = parse_json(Path(path).read_bytes())
    require(0 < len(data) <= 100, "账户文件需要 1 至 100 个令牌")
    users = {}
    for token, spec in data.items():
        require(re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token), "请使用独立的长随机令牌")
        require(isinstance(spec, dict) and set(spec) == {"tenant", "name", "role"}, "账户格式错误")
        users[token] = Actor(**spec)
    return users


class Server(ThreadingHTTPServer):
    def __init__(self, engine, port=8765, users_file=None, *, container=False):
        self.engine = engine
        self.users = credentials(users_file)
        self.demo = not users_file
        self.healthy = lambda: True
        super().__init__(("0.0.0.0" if container else "127.0.0.1", port), Handler)
        self.hosts = {"127.0.0.1:" + str(self.server_port), "localhost:" + str(self.server_port)}


class Handler(BaseHTTPRequestHandler):
    server_version = "ControlledAgent"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, *args):
        pass  # Requests may contain sensitive workflow IDs or filters.

    def send(self, code, body, media="application/json"):
        if media == "application/json":
            body = canonical(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", media + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def request_json(self):
        require(self.headers.get_content_type() == "application/json", "需要 application/json", 415)
        lengths = self.headers.get_all("Content-Length", [])
        require(not self.headers.get("Transfer-Encoding") and len(lengths) == 1
                and re.fullmatch(r"[0-9]{1,8}", lengths[0]), "无效的请求长度", 411)
        length = int(lengths[0])
        require(0 < length <= 65536, "请求大小超出限制", 413)
        return parse_json(self.rfile.read(length))

    def route(self):
        host = self.headers.get("Host")
        require(host in self.server.hosts and len(self.headers.get_all("Host")) == 1, "主机名不匹配", 403)
        require(self.headers.get("Origin") in (None, "http://" + host)
                and self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none"),
                "只接受同源访问", 403)
        url = urlsplit(self.path)
        require(not url.scheme and not url.netloc, "无效路径")
        path = url.path
        write = self.command == "POST"
        engine = self.server.engine
        if not write and path in FILES:
            file, mime = FILES[path]
            return self.send(200, (STATIC / file).read_bytes(), mime)
        if not write and path == "/health":
            healthy = self.server.healthy()
            return self.send(200 if healthy else 503, {"healthy": healthy})
        if not write and path == "/api/session":
            # Demo mode deliberately lets the local learner try both roles.
            sessions = {user.role: token for token, user in self.server.users.items()} if self.server.demo else {}
            return self.send(200, {"demo": self.server.demo, "sessions": sessions})
        auth = self.headers.get("Authorization", "")
        actor = self.server.users.get(auth[7:]) if auth.startswith("Bearer ") else None
        require(actor, "请使用有效令牌登录", 401)
        if not write and path == "/api/catalog":
            return self.send(200, {"actor": vars(actor), "tools": engine.registry.catalog(),
                                   "plans": [incident_plan(), incident_plan(rollback=True)]})
        if path == "/api/runs":
            if write:
                plan = self.request_json()
                return self.send(200, engine.submit(actor, plan, self.headers.get("Idempotency-Key")))
            return self.send(200, engine.list(actor))

        params = parse_qs(url.query, keep_blank_values=True)

        def cursor(key, fallback):
            if key not in params:
                return fallback
            require(len(params[key]) == 1 and re.fullmatch("[0-9]{1,18}", params[key][0]), "游标无效")
            return int(params[key][0])

        if not write and path == "/api/deliveries":
            require(params.keys() <= {"after", "limit"}, "只接受 after 和 limit")
            return self.send(200, engine.deliveries(actor, cursor("after", 0), cursor("limit", 100)))
        match = RUN_PATH.fullmatch(path)
        require(match, "找不到接口", 404)
        rid, action = match.groups()
        if write:
            body = self.request_json()
            if action == "review":
                require(body.keys() == {"node", "fingerprint", "decision"}
                        and all(isinstance(value, str) for value in body.values()), "审批参数错误")
                return self.send(200, engine.review(actor, rid, **body))
            if action == "cancel":
                require(not body, "取消操作使用空对象")
                return self.send(200, engine.cancel(actor, rid))
            raise Fault("请求方法错误", 405)

        if not action:
            return self.send(200, engine.get(actor, rid))
        if action == "events":
            return self.send(200, engine.events(actor, rid, cursor("after", 0)))
        if action == "replay":
            return self.send(200, engine.replay(actor, rid, cursor("at", None)))
        if action == "outbox":
            return self.send(200, engine.outbox(actor, rid))
        raise Fault("请求方法错误", 405)

    def do_GET(self):
        try:
            self.route()
        except Fault as exc:
            self.send(exc.status, {"error": str(exc)})
        except (ConnectionError, socket.timeout):
            return
        except Exception:
            self.send(500, {"error": "请求处理失败，请检查本地服务"})

    do_POST = do_GET
