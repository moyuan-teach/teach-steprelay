"""Validate untrusted plans before queueing any node. Tools come from trusted Python code."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Callable


class Fault(Exception):
    """An error safe to display to a client."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def require(condition, message, status=400):
    if not condition:
        raise Fault(message, status)


def identity(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}", value) is not None


def bounded_int(value, low, high):
    return type(value) is int and low <= value <= high


def recordable(value, depth=0):
    """Reject credential-shaped public fields before recording a plan or tool output."""
    if depth > 24:
        return False
    if isinstance(value, dict):
        return all(isinstance(key, str) and key.casefold().replace("-", "_") not in {
            "authorization", "proxy_authorization", "access_token", "refresh_token", "password",
            "api_key", "apikey", "client_secret", "private_key", "cookie", "set_cookie"
        } and recordable(item, depth + 1) for key, item in value.items())
    if isinstance(value, (tuple, list)):
        return all(recordable(item, depth + 1) for item in value)
    if isinstance(value, str):
        return not re.search(r"(?i)\bbearer\s+[a-z0-9._~+/-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----", value)
    return type(value) in (int, float, bool, type(None))


def plain_text(value, maximum):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= maximum
            and all(c.isprintable() or c in "\n\t" for c in value))


@dataclass(frozen=True)
class Actor:
    tenant: str
    name: str
    role: str

    def __post_init__(self):
        require(identity(self.tenant) and identity(self.name), "工作区或用户名无效")
        require(self.role in ("operator", "reviewer", "viewer"), "角色无效")


@dataclass(frozen=True)
class Field:
    kind: type
    maximum: int
    minimum: int = 0

    def check(self, value) -> bool:
        if self.kind is int:
            return bounded_int(value, self.minimum, self.maximum)
        return self.kind is str and plain_text(value, self.maximum)


@dataclass(frozen=True)
class Invocation:
    tenant: str
    run_id: str
    node: str
    attempt: int
    args: dict
    inputs: dict
    cancelled: Callable[[], bool]

    @property
    def idempotency_key(self) -> str:
        return f"{self.tenant}/{self.run_id}/{self.node}"


class Retryable(Exception):
    """A tool may explicitly request retry on a transient failure."""


class Rejected(Exception):
    """A terminal policy or downstream check failed."""


@dataclass(frozen=True)
class Tool:
    title: str
    fields: dict[str, Field]
    execute: Callable[[Invocation], dict]
    # None accepts any dependency set. A tuple requires that exact set of tool types.
    consumes: tuple[str, ...] | None = None
    revision: int = 1
    publish: bool = False


@dataclass
class Registry:
    tools: dict[str, Tool] = field(default_factory=dict)

    def add(self, name: str, tool: Tool):
        require(identity(name) and name not in self.tools, "工具名称无效或重复")
        require(bounded_int(tool.revision, 1, 1000000), "工具版本需要正整数")
        self.tools[name] = tool

    def catalog(self):
        return [
            dict(name=name, title=tool.title, revision=tool.revision, publish=tool.publish,
                 consumes=tool.consumes, fields={k: {"type": f.kind.__name__, "max": f.maximum,
                                                     "min": f.minimum} for k, f in tool.fields.items()})
            for name, tool in self.tools.items()
        ]

    def validate(self, plan: dict) -> dict:
        require(isinstance(plan, dict) and plan.keys() <= {"name", "nodes", "timeout", "budget"},
                "只接受 name、nodes、timeout、budget")
        require(plain_text(plan.get("name"), 80), "请填写 1 到 80 字的流程名称")
        raw = plan.get("nodes")
        require(isinstance(raw, list) and 1 <= len(raw) <= 40, "节点数须在 1 到 40 之间")
        require(recordable(plan), "计划包含敏感字段或不支持的数据类型")
        nodes = {}
        for spec in raw:
            require(isinstance(spec, dict) and spec.keys() <= {"id", "tool", "args", "needs", "attempts"},
                    "节点含未知字段")
            key, name = spec.get("id"), spec.get("tool")
            require(identity(key) and key not in nodes, "节点 id 必须唯一，且用字母开头")
            require(identity(name) and name in self.tools, f"{key} 使用未注册工具")
            tool = self.tools[name]
            args, needs, attempts = spec.get("args", {}), spec.get("needs", []), spec.get("attempts", 1)
            require(isinstance(args, dict) and args.keys() == tool.fields.keys(), f"{key} 的参数不匹配")
            for arg, shape in tool.fields.items():
                require(shape.check(args[arg]), f"{key}.{arg} 类型或范围不符合工具定义")
            require(isinstance(needs, list) and all(map(identity, needs)) and len(needs) <= 12
                    and len(needs) == len(set(needs)), f"{key} 的依赖项无效")
            require(bounded_int(attempts, 1, 5), f"{key} 的执行次数须在 1 到 5 之间")
            nodes[key] = dict(id=key, tool=name, needs=needs, args=args, attempts=attempts,
                              revision=tool.revision, publish=tool.publish)

        # A stable topological order also makes the editor's preview deterministic.
        ordered = {}
        for spec in nodes.values():
            require(set(spec["needs"]) <= nodes.keys(), f"{spec['id']} 引用了不存在的前置节点")
            needs = self.tools[spec["tool"]].consumes
            if needs is not None:
                require(sorted(nodes[k]["tool"] for k in spec["needs"]) == sorted(needs),
                        f"{spec['id']} 的输入工具应为 {', '.join(needs) or '无'}")
        while len(ordered) < len(nodes):
            ready = [v for k, v in nodes.items() if k not in ordered and set(v["needs"]) <= ordered.keys()]
            require(ready, "依赖图存在环路")
            ordered.update((spec["id"], spec) for spec in ready)

        budget = plan.get("budget", sum(n["attempts"] for n in nodes.values()))
        timeout = plan.get("timeout", 1800)
        require(bounded_int(timeout, 1, 86400), "流程超时须在 1 至 86400 秒之间")
        require(bounded_int(budget, len(nodes), 200), "执行预算至少覆盖全部节点，最多 200 次")
        result = dict(name=plan["name"], nodes=list(ordered.values()), budget=budget, timeout=timeout)
        require(len(canonical(result).encode()) <= 65536, "工作流超过 64 KiB")
        return result
