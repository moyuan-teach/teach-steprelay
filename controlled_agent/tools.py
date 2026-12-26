"""Offline incident triage. Each handler prepares data, never performs an external write."""
import time

from .plans import Field, Invocation, Registry, Rejected, Retryable, Tool


def source(ctx: Invocation):
    return dict(ctx.args)


def severity(ctx: Invocation):
    event = next(iter(ctx.inputs.values()))
    exposure = event["affected"] * event["minutes"]
    return {"level": "P0" if exposure >= 10000 else "P1" if exposure >= 1000 else "P2",
            "exposure_minutes": exposure}


def sla(ctx: Invocation):
    if ctx.attempt <= ctx.args["temporary_failures"]:
        raise Retryable()
    event = next(iter(ctx.inputs.values()))
    delta = ctx.args["limit"] - event["minutes"]
    return {"overdue": delta < 0, "remaining_minutes": delta}


def brief(ctx: Invocation):
    facts = {k: v for obj in ctx.inputs.values() for k, v in obj.items()}
    late = facts["overdue"]
    return {"title": f"[{facts['level']}] {facts['title']}",
            "description": f"已持续 {facts['minutes']} 分钟，影响 {facts['affected']} 人，"
                           f"累计 {facts['exposure_minutes']} 人·分钟。"
                           + ("已过响应时限，立即升级。" if late else "请值班组跟进。"),
            "escalate": late or facts["level"] == "P0"}


def dispatch(ctx: Invocation):
    return {"queue": ctx.args["queue"], "payload": next(iter(ctx.inputs.values())),
            "delivery_id": ctx.idempotency_key}


def check(ctx: Invocation):
    # Cooperative delay is capped to keep training runs bounded.
    finish = time.monotonic() + ctx.args["duration_ms"] / 1000
    while time.monotonic() < finish:
        if ctx.cancelled():
            raise Rejected()
        time.sleep(min(.05, max(0, finish - time.monotonic())))
    if ctx.attempt <= ctx.args["temporary_failures"]:
        raise Retryable()
    return {"checked": True, "inputs": list(ctx.inputs)}


def registry() -> Registry:
    r = Registry()
    r.add("incident", Tool("记录事件", {"title": Field(str, 140), "affected": Field(int, 10000000, 1),
                                      "minutes": Field(int, 10080, 1)}, source, ()))
    r.add("severity", Tool("影响评估", {}, severity, ("incident",)))
    r.add("sla", Tool("响应时限", {"limit": Field(int, 1440, 1), "temporary_failures": Field(int, 4)},
                      sla, ("incident",)))
    r.add("brief", Tool("合并报告", {}, brief, ("incident", "severity", "sla")))
    r.add("dispatch", Tool("写入工单", {"queue": Field(str, 60)}, dispatch, ("brief",), publish=True))
    r.add("check", Tool("回执检查", {"duration_ms": Field(int, 5000),
                                   "temporary_failures": Field(int, 5)}, check))
    return r


def incident_plan(*, rollback=False):
    return {"name": "工单回执异常 · 补偿演练" if rollback else "订单接口延迟 · 事件分级",
            "budget": 10, "timeout": 1800, "nodes": [
                {"id": "receive", "tool": "incident", "args": {"title": "订单接口延迟", "affected": 860,
                                                                "minutes": 18}},
                {"id": "priority", "tool": "severity", "needs": ["receive"]},
                {"id": "deadline", "tool": "sla", "needs": ["receive"], "attempts": 3,
                 "args": {"limit": 15, "temporary_failures": 1}},
                {"id": "report", "tool": "brief", "needs": ["receive", "priority", "deadline"]},
                {"id": "ticket", "tool": "dispatch", "needs": ["report"], "args": {"queue": "订单值班组"}},
                {"id": "confirm", "tool": "check", "needs": ["ticket"], "attempts": 2,
                 "args": {"duration_ms": 250, "temporary_failures": 2 if rollback else 0}},
            ]}
