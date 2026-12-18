"""Sentinel: the on-call agent.

Loop:  detect -> localize -> investigate -> hypothesize -> act (policy-gated) -> verify -> learn -> report
It keeps a list of competing hypotheses with confidence scores, gathers the evidence
that separates them, and only accepts a fix once the cluster has actually recovered.
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field

from .memory import IncidentMemory
from .sim import BASE_RPS, DEPS, Cluster
from .tools import Policy, Toolbox

RUNBOOK = {
    "bad_deploy": "rollback_deploy", "memory_leak": "rollback_deploy", "pool_exhaustion": "rollback_config",
    "cache_outage": "restart_service", "cert_expiry": "rotate_certificate", "disk_full": "cleanup_disk",
    "slow_dependency": "failover_provider", "retry_storm": "rollback_config",
}
UPSTREAM = re.compile(r"upstream call to")


@dataclass
class Hypothesis:
    kind: str
    service: str
    score: float
    evidence: list[str] = field(default_factory=list)

    @property
    def action(self) -> str:
        return RUNBOOK[self.kind]


@dataclass
class Report:
    resolved: bool
    root_cause: Hypothesis | None
    actions: list[dict]
    tool_calls: int
    detected_at: int
    resolved_at: int | None
    hypotheses: list[Hypothesis]
    timeline: list[dict]
    postmortem: str = ""

    @property
    def mttr(self) -> int | None:
        return None if self.resolved_at is None else self.resolved_at - self.detected_at


class Sentinel:
    def __init__(self, cluster: Cluster, policy: Policy | None = None, memory: IncidentMemory | None = None,
                 emit=None, llm=None, verify_minutes: int = 6):
        self.c = cluster
        self.tb = Toolbox(cluster)
        self.policy = policy or Policy()
        self.memory = memory or IncidentMemory()
        self.emit_cb = emit
        self.llm = llm
        self.verify_minutes = verify_minutes
        self.timeline: list[dict] = []

    def emit(self, step: str, text: str, **data):
        ev = {"t": self.c.t, "step": step, "text": text, "calls": self.tb.calls, **data}
        self.timeline.append(ev)
        if self.emit_cb:
            self.emit_cb(ev)

    # ------------------------------------------------------------------ main loop
    def run(self) -> Report:
        detected = self.c.t
        alerts = self.tb.call("list_alerts")
        self.emit("detect", f"{len(alerts)} SLO alert(s): " + "; ".join(f"{a['service']} ({a['why']})" for a in alerts), alerts=alerts)
        if not alerts:
            return Report(True, None, [], self.tb.calls, detected, detected, [], self.timeline)

        suspects = self.localize(alerts)
        evidence = self.investigate(suspects)
        tried: set[tuple[str, str]] = set()
        actions: list[dict] = []
        hyps: list[Hypothesis] = []
        waited = 0
        for attempt in range(4):
            hyps = [h for h in self.hypothesize(evidence) if (h.kind, h.service) not in tried]
            if (not hyps or hyps[0].score < 0.45) and waited < 2:
                waited += 1
                self.emit("observe", "Evidence is still thin - watching the system for 3 more minutes before acting.")
                self.c.step(3)
                evidence = self.investigate(self.localize(self.tb.call("list_alerts") or alerts))
                continue
            if not hyps or hyps[0].score < 0.45:
                self.emit("escalate", "No hypothesis is strong enough to act on safely - paging a human with the evidence collected.")
                break
            h = self.choose(hyps)
            self.emit("hypothesis", f"Most likely: {h.kind} on {h.service} (confidence {h.score:.0%})",
                      hypotheses=[{"kind": x.kind, "service": x.service, "score": round(x.score, 2), "evidence": x.evidence} for x in hyps[:4]])
            tried.add((h.kind, h.service))
            tool = self.tb.tools[h.action]
            ok, why = self.policy.check(tool, h.service, f"{h.kind}: {'; '.join(h.evidence[:2])}")
            if not ok:
                self.emit("blocked", f"{h.action}({h.service}) not executed: {why}")
                actions.append({"action": h.action, "service": h.service, "executed": False, "reason": why})
                break
            result = self.tb.call(h.action, service=h.service)
            actions.append({"action": h.action, "service": h.service, "executed": True, "result": result})
            self.emit("act", f"{h.action}({h.service}) -> {result}", risk=tool.risk, approved_by=self.policy.audit[-1]["approved_by"])
            if self.verify():
                self.memory.add(h.kind, h.service, evidence.get(h.service, {}).get("logs", []))
                rep = Report(True, h, actions, self.tb.calls, detected, self.c.t, hyps, self.timeline)
                rep.postmortem = self.postmortem(rep)
                self.emit("resolved", f"Recovered after {rep.mttr} min. Postmortem written.")
                return rep
            self.emit("verify", "Not recovered - discarding this hypothesis and re-investigating.")
            evidence = self.investigate(self.localize(self.tb.call("list_alerts") or alerts))
        rep = Report(False, hyps[0] if hyps else None, actions, self.tb.calls, detected, None, hyps, self.timeline)
        rep.postmortem = self.postmortem(rep)
        return rep

    # ------------------------------------------------------------------ localize
    def localize(self, alerts: list[dict]) -> list[str]:
        """Walk the dependency graph: a failing service whose own dependencies are
        healthy is a likelier origin than one that is only reporting upstream errors."""
        graph = self.tb.call("dependency_graph")
        bad = {a["service"] for a in alerts}
        changed = {c["service"] for c in self.tb.call("recent_changes", window=30)}
        rank = {}
        for s in self.c.services:
            score = 0.0
            if s in bad:
                score += 1.0 if not (set(graph[s]) & bad) else 0.4
            if s in changed:
                score += 0.6
            if any(s in graph[x] for x in bad) and s not in bad:
                score += 0.2              # silent dependency of a failing service
            if score:
                rank[s] = score
        order = sorted(rank, key=rank.get, reverse=True)
        self.emit("localize", "Suspects by dependency analysis and recent changes: " + ", ".join(f"{s} ({rank[s]:.1f})" for s in order),
                  suspects=order)
        return order[:5]

    # ------------------------------------------------------------------ evidence
    def investigate(self, suspects: list[str]) -> dict:
        ev = {"changes": self.tb.call("recent_changes", window=30)}
        for s in suspects:
            ev[s] = {"metrics": self.tb.call("get_metrics", service=s, window=20), "logs": self.tb.call("search_logs", service=s, window=20),
                     "config": self.tb.call("get_config", service=s)}
        self.c.step(1)                        # investigating costs time
        n_err = sum(1 for s in suspects for l in ev[s]["logs"] if "ERROR" in l)
        self.emit("investigate", f"Pulled metrics, logs and config for {len(suspects)} services, {len(ev['changes'])} recent changes, {n_err} error lines.")
        return ev

    def hypothesize(self, ev: dict) -> list[Hypothesis]:
        out: list[Hypothesis] = []
        changes = ev["changes"]
        for s, e in ev.items():
            if s == "changes":
                continue
            m, logs = e["metrics"], e["logs"]
            own_errors = [l for l in logs if "ERROR" in l and not UPSTREAM.search(l)]
            joined = "\n".join(logs)
            img = [c for c in changes if c["service"] == s and c["kind"] == "image"]
            cfg = [c for c in changes if c["service"] == s and c["kind"] == "config"]

            def H(kind, parts):
                score = min(1.0, sum(w for w, _ in parts))
                if score > 0:
                    out.append(Hypothesis(kind, s, score, [t for w, t in parts if w > 0]))

            # bad release: new image + errors that started after it + exceptions in its own code
            if img:
                d = img[-1]
                k = len(m["error_rate"]) - d["minutes_ago"]
                before, after = m["error_rate"][:max(k, 1)], m["error_rate"][max(k, 0):]
                rise = statistics.mean(after or [0]) - statistics.mean(before or [0])
                exc = [l for l in own_errors if re.search(r"Exception|panic|Traceback|TypeError", l) and d["version"] in l or
                       re.search(r"Exception|panic|Traceback", l) and int(re.search(r"t=(\d+)", l).group(1)) >= self.c.t - d["minutes_ago"]]
                deps_failing = any(self.c.now()[x]["error_rate"] > 0.05 for x in DEPS[s])
                H("bad_deploy", [(0.35, f"{d['version']} released {d['minutes_ago']} min ago ({d['note']})"),
                                 ((0.1 if deps_failing and not exc else 0.3) if rise > 0.05 else 0,
                                  f"error rate +{rise:.0%} since release" + (" (but its dependencies are failing too)" if deps_failing and not exc else "")),
                                 (0.3 if exc else 0, f"new exceptions: {exc[-1].split('] ', 1)[-1][:80]}" if exc else "")])
            # memory leak: monotonic heap growth / OOM kills
            mem = m["mem"]
            slope = (mem[-1] - mem[max(0, len(mem) - 8)]) / 7
            oom = "OOMKilled" in joined
            if slope > 1.0 or oom:
                H("memory_leak", [(0.4 if slope > 1.0 else 0, f"memory climbing {slope:.1f}%/min"),
                                  (0.35 if oom else 0, "containers OOMKilled"),
                                  (0.2 if img else 0, "started after a release")])
            # connection-pool exhaustion after a config change
            if re.search(r"pool", joined, re.I):
                pool_cut = [c for c in cfg if "pool_size" in c["diff"] and c["diff"]["pool_size"][1] < c["diff"]["pool_size"][0]]
                H("pool_exhaustion", [(0.45, "pool timeout errors in logs"),
                                      (0.45 if pool_cut else 0, f"pool_size changed {pool_cut[-1]['diff']['pool_size']}" if pool_cut else "")])
            # cache down
            if "hit_rate" in m and m["hit_rate"][-1] < 0.3:
                H("cache_outage", [(0.6, f"cache hit rate {m['hit_rate'][-1]:.0%}"), (0.3 if m["error_rate"][-1] > 0.5 else 0, "cache rejecting connections")])
            # certificates
            if re.search(r"x509|certificate has expired", joined):
                H("cert_expiry", [(0.9, "TLS handshake failures: certificate expired")])
            # disk
            if m["disk"][-1] > 95 or "No space left" in joined:
                H("disk_full", [(0.5 if m["disk"][-1] > 95 else 0, f"disk at {m['disk'][-1]:.0f}%"), (0.45 if "No space left" in joined else 0, "write failures: no space left")])
            # external provider
            if re.search(r"provider.*timeout|timeout.*provider", joined, re.I):
                H("slow_dependency", [(0.5, "third-party provider timeouts"), (0.3 if m["latency_p95"][-1] > 1500 else 0, f"p95 {m['latency_p95'][-1]:.0f}ms")])
            # retry storm: retries raised here, callees flooded
            raised = [c for c in cfg if "retries" in c["diff"] and c["diff"]["retries"][1] > c["diff"]["retries"][0]]
            if raised:
                flooded = [d for d in self.c.services if d in ev and d != s and ev[d]["metrics"]["rps"][-1] > 2 * BASE_RPS[d]]
                H("retry_storm", [(0.4, f"retries raised {raised[-1]['diff']['retries']}"), (0.45 if flooded else 0, f"traffic amplified on {', '.join(flooded)}")])
        # experience: similar incidents seen before get a small boost
        for h in out:
            sim = self.memory.similarity(h.kind, ev.get(h.service, {}).get("logs", []))
            if sim > 0.3:
                h.score = min(1.0, h.score + 0.1)
                h.evidence.append(f"matches a past {h.kind} incident ({sim:.0%} similar)")
        out.sort(key=lambda h: h.score, reverse=True)
        return out

    def choose(self, hyps: list[Hypothesis]) -> Hypothesis:
        if self.llm and len(hyps) > 1 and hyps[0].score - hyps[1].score < 0.15:
            pick = self.llm.choose(hyps[:3])
            if pick is not None:
                self.emit("llm", f"Close call - LLM second opinion picked {hyps[pick].kind} on {hyps[pick].service}")
                return hyps[pick]
        return hyps[0]

    def verify(self) -> bool:
        """A fix only counts if every SLO is green and nothing is still trending
        towards failure (a restarted memory leak looks healthy for a few minutes)."""
        self.c.step(self.verify_minutes)
        rising = [s for s in self.c.services
                  if (lambda mem: (mem[-1] - mem[0]) / max(len(mem) - 1, 1))(self.tb.call("get_metrics", service=s, window=4)["mem"]) > 1.0]
        alerts = self.tb.list_alerts()
        healthy = not alerts and not rising
        if healthy:
            self.emit("verify", f"All SLOs green and stable for {self.verify_minutes} min.")
        else:
            why = [a["service"] for a in alerts] + [f"{s} memory still rising" for s in rising]
            self.emit("verify", "Still unhealthy: " + ", ".join(why))
        return healthy

    # ------------------------------------------------------------------ report
    def postmortem(self, r: Report) -> str:
        h = r.root_cause
        lines = [f"# Incident postmortem", "",
                 f"**Status:** {'Resolved' if r.resolved else 'Escalated to on-call engineer'}  ",
                 f"**Detected:** t={r.detected_at} min  " + (f"**Time to recover:** {r.mttr} min" if r.resolved else ""), ""]
        if h:
            lines += ["## Root cause", f"`{h.kind}` on **{h.service}** (confidence {h.score:.0%})", "", "### Evidence"] + [f"- {e}" for e in h.evidence]
        lines += ["", "## Actions"] + [f"- {a['action']}({a['service']}): {a.get('result') or a.get('reason')}" for a in r.actions]
        lines += ["", "## Timeline"] + [f"- t={e['t']} **{e['step']}** — {e['text']}" for e in r.timeline]
        follow = {"bad_deploy": "Add a canary stage with automatic rollback on error-rate regression.",
                  "memory_leak": "Add a heap-growth alert and a memory soak test to CI.",
                  "pool_exhaustion": "Require review for pool/timeout config changes; alert on pool wait time.",
                  "cache_outage": "Run Redis with a replica and sentinel failover.",
                  "cert_expiry": "Automate certificate renewal and alert 21 days before expiry.",
                  "disk_full": "Alert at 80% disk and automate WAL archiving.",
                  "slow_dependency": "Add a circuit breaker with automatic provider failover.",
                  "retry_storm": "Use retry budgets with exponential backoff and jitter."}
        if h:
            lines += ["", "## Follow-up", f"- {follow[h.kind]}"]
        text = "\n".join(lines)
        if self.llm:
            better = self.llm.summarize(text)
            if better:
                text = better + "\n\n---\n" + text
        return text


def naive_responder(cluster: Cluster, max_attempts: int = 3) -> tuple[bool, int, int]:
    """Baseline that many teams start with: restart whatever is failing loudest."""
    tb = Toolbox(cluster)
    start = cluster.t
    for _ in range(max_attempts):
        alerts = tb.call("list_alerts")
        if not alerts:
            break
        worst = max(alerts, key=lambda a: cluster.now()[a["service"]]["error_rate"])["service"]
        tb.call("restart_service", service=worst)
        cluster.step(6)
    ok = cluster.all_healthy()
    return ok, (cluster.t - start), tb.calls
