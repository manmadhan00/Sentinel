"""Tools the agent can call. Every tool has a JSON schema (so an LLM can call it the
same way) and a risk level that the policy engine checks before any action runs."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from .faults import apply_action
from .sim import DEPS, Cluster


@dataclass
class Tool:
    name: str
    description: str
    params: dict
    fn: Callable
    kind: str = "read"        # read | action
    risk: str = "none"        # none | low | medium | high

    def schema(self) -> dict:
        return {"name": self.name, "description": self.description, "risk": self.risk,
                "parameters": {"type": "object", "properties": self.params, "required": list(self.params)}}


class Toolbox:
    def __init__(self, cluster: Cluster):
        self.c = cluster
        svc = {"type": "string", "enum": cluster.services}
        win = {"type": "integer", "description": "minutes to look back", "minimum": 1, "maximum": 60}
        R = lambda n, d, p, f: Tool(n, d, p, f)
        A = lambda n, d, f, risk: Tool(n, d, {"service": svc}, f, "action", risk)
        self.tools = {t.name: t for t in [
            R("list_alerts", "Services currently violating their SLO (error rate, latency, saturation).", {}, self.list_alerts),
            R("dependency_graph", "Which services each service calls.", {}, lambda: DEPS),
            R("get_metrics", "Recent metric series for one service.", {"service": svc, "window": win}, self.get_metrics),
            R("search_logs", "Log lines for a service at WARN/ERROR level.", {"service": svc, "window": win}, self.search_logs),
            R("recent_changes", "Deploys and config changes across the cluster.", {"window": win}, self.recent_changes),
            R("get_config", "Current runtime config of a service.", {"service": svc}, lambda service: dict(self.c.config[service])),
            A("restart_service", "Rolling restart of a service's pods.", lambda service: apply_action(self.c, "restart_service", service), "low"),
            A("scale_service", "Add two replicas.", lambda service: apply_action(self.c, "scale_service", service), "low"),
            A("rollback_deploy", "Roll back the last release of a service.", lambda service: apply_action(self.c, "rollback_deploy", service), "medium"),
            A("rollback_config", "Revert the last config change of a service.", lambda service: apply_action(self.c, "rollback_config", service), "medium"),
            A("rotate_certificate", "Issue and install a new TLS certificate.", lambda service: apply_action(self.c, "rotate_certificate", service), "medium"),
            A("cleanup_disk", "Delete archived logs/WAL segments to free disk.", lambda service: apply_action(self.c, "cleanup_disk", service), "medium"),
            A("failover_provider", "Switch an external provider to its secondary (affects money flow).", lambda service: apply_action(self.c, "failover_provider", service), "high"),
        ]}
        self.calls = 0

    def call(self, name: str, **args):
        self.calls += 1
        return self.tools[name].fn(**args)

    # --------------------------------------------------------------- read tools
    def list_alerts(self):
        m = self.c.now()
        out = []
        for s in self.c.services:
            if not self.c.healthy(s):
                x = m[s]
                why = []
                if x["error_rate"] >= 0.05: why.append(f"errors {x['error_rate']:.0%}")
                if x["latency_p95"] >= 2.5 * self.c._baseline_lat(s): why.append(f"p95 {x['latency_p95']:.0f}ms")
                if x["cpu"] >= 90: why.append(f"cpu {x['cpu']:.0f}%")
                if x["mem"] >= 92: why.append(f"mem {x['mem']:.0f}%")
                if x["disk"] >= 92: why.append(f"disk {x['disk']:.0f}%")
                out.append({"service": s, "why": ", ".join(why)})
        return out

    def get_metrics(self, service: str, window: int = 15):
        h = self.c.history[-window:]
        keys = list(h[-1]["m"][service])
        return {k: [x["m"][service][k] for x in h] for k in keys}

    def search_logs(self, service: str, window: int = 15):
        t0 = self.c.t - window
        return [f"[t={t}] {line}" for t, s, line in self.c.logs if s == service and t > t0 and re.match(r"(WARN|ERROR)", line)][-25:]

    def recent_changes(self, window: int = 30):
        t0 = self.c.t - window
        return [{"t": d.t, "minutes_ago": self.c.t - d.t, "service": d.service, "kind": d.kind, "version": d.version,
                 "previous": d.prev, "note": d.note, "diff": d.diff} for d in self.c.deploys if d.t > t0]


class Policy:
    """Guardrails: risk-based approval, an action budget and an audit log."""

    def __init__(self, auto_approve_up_to: str = "medium", max_actions: int = 3, approver: Callable | None = None):
        self.order = ["none", "low", "medium", "high"]
        self.limit = auto_approve_up_to
        self.max_actions = max_actions
        self.approver = approver
        self.used = 0
        self.audit: list[dict] = []

    def check(self, tool: Tool, service: str, reason: str) -> tuple[bool, str]:
        if self.used >= self.max_actions:
            return False, "action budget exhausted - escalating to a human"
        if self.order.index(tool.risk) > self.order.index(self.limit):
            ok = bool(self.approver and self.approver(tool.name, service, reason))
            self.audit.append({"action": tool.name, "service": service, "risk": tool.risk, "approved_by": "human" if ok else None})
            if not ok:
                return False, f"{tool.risk}-risk action needs human approval"
        else:
            self.audit.append({"action": tool.name, "service": service, "risk": tool.risk, "approved_by": "policy"})
        self.used += 1
        return True, "approved"
