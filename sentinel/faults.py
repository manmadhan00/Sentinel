"""Failure catalogue. Each fault knows how it starts, how it hurts the cluster each
minute, and which remediation really fixes it. The agent never reads this file:
it only sees metrics, logs, deploys and config, like an on-call engineer would."""
from __future__ import annotations


def _bad_deploy_inject(c, f):
    c._deploy(f.service, note=f.data.get("note", "feat: new release"))
    f.data["version"] = c.version[f.service]


def _bad_deploy_effect(c, f, own):
    own[f.service]["err"] = max(own[f.service]["err"], 0.32)
    if c.rng.random() < 0.8:
        c.flog(f.service, f"ERROR NullPointerException at {f.service.title()}Handler.handle ({f.data['version']})")


def _leak_inject(c, f):
    c._deploy(f.service, note="perf: in-process caching")


def _leak_effect(c, f, own):
    s = f.service
    c.mem[s] = min(99.5, c.mem[s] + f.data.setdefault("rate", 1.8 + c.rng.random() * 1.6))
    if c.mem[s] > 90:
        own[s]["lat"] += 450
        own[s]["err"] = max(own[s]["err"], 0.12)
        if c.rng.random() < 0.5:
            c.flog(s, "WARN heap usage above 90%, full GC took 1830ms")
    if c.mem[s] > 97:
        c.flog(s, "ERROR container killed: OOMKilled (exit 137), restarting")
        c.mem[s] = 70.0
        own[s]["err"] = max(own[s]["err"], 0.4)


def _pool_inject(c, f):
    c.config[f.service]["pool_size"] = 5
    c._deploy(f.service, note="tune db pool for cost", kind="config", diff={"pool_size": [50, 5]})


def _pool_effect(c, f, own):
    own[f.service]["err"] = max(own[f.service]["err"], 0.28)
    own[f.service]["lat"] += 900
    if c.rng.random() < 0.6:
        c.flog(f.service, "ERROR PoolTimeoutException: timed out waiting for connection from pool (max=5, waiting=37)")


def _cache_inject(c, f):
    c.flog("cache", "ERROR redis-server terminated: signal 9")


def _cache_effect(c, f, own):
    own["cache"]["err"] = 1.0
    own["db"]["cpu"] = 94.0
    own["db"]["lat"] += 260
    for s in ("orders", "inventory", "auth"):
        own[s]["err"] = max(0.0, own[s]["err"] - 0.0)   # clients fall back to db
    if c.rng.random() < 0.8:
        c.flog(c.rng.choice(["orders", "inventory", "auth"]), "WARN cache unavailable (connect ECONNREFUSED cache:6379), falling back to db")


def _cert_inject(c, f):
    c.cert_ok = False


def _cert_effect(c, f, own):
    own[f.service]["err"] = max(own[f.service]["err"], 0.9)
    if c.rng.random() < 0.9:
        c.flog(f.service, "ERROR TLS handshake failed: x509: certificate has expired or is not yet valid")


def _disk_inject(c, f):
    c.disk["db"] = 99.0


def _disk_effect(c, f, own):
    c.disk["db"] = min(100.0, c.disk["db"] + 0.2)
    own["db"]["err"] = max(own["db"]["err"], 0.22)
    if c.rng.random() < 0.85:
        c.flog("db", "ERROR could not write to WAL: No space left on device")


def _slow_inject(c, f):
    pass


def _slow_effect(c, f, own):
    if c.provider_failover:
        return
    own["payments"]["lat"] += 2600
    own["payments"]["err"] = max(own["payments"]["err"], 0.14)
    if c.rng.random() < 0.8:
        c.flog("payments", "ERROR card-provider API timeout after 2500ms (provider=primary)")


def _storm_inject(c, f):
    c.config[f.service]["retries"] = 6
    c._deploy(f.service, note="improve resilience", kind="config", diff={"retries": [1, 6]})


def _storm_effect(c, f, own):
    from .sim import DEPS
    own[f.service]["cpu"] = 78.0
    for d in DEPS[f.service]:
        if d in ("db", "cache"):
            continue
        own[d]["rps_mult"] = 3.8
        own[d]["lat"] += 700
        own[d]["err"] = max(own[d]["err"], 0.09)
        if c.rng.random() < 0.4:
            c.flog(d, "WARN request queue length 412 exceeds limit 200, shedding load")


def _dns_inject(c, f):
    pass


def _dns_effect(c, f, own):
    own["orders"]["err"] = max(own["orders"]["err"], 0.18)
    if c.rng.random() < 0.7:
        c.flog("orders", "ERROR lookup payments.svc.cluster.local: SERVFAIL (resolver 10.0.0.10)")


CATALOG = {
    "bad_deploy":       {"services": ["orders", "payments", "inventory", "auth"],    "inject": _bad_deploy_inject, "effect": _bad_deploy_effect, "fix": "rollback_deploy",
                         "title": "Bad release of orders service"},
    "memory_leak":      {"services": ["inventory", "orders", "payments"], "inject": _leak_inject, "effect": _leak_effect, "fix": "rollback_deploy",
                         "title": "Memory leak in inventory release"},
    "pool_exhaustion":  {"services": ["payments", "orders", "inventory"],  "inject": _pool_inject, "effect": _pool_effect, "fix": "rollback_config",
                         "title": "DB connection pool shrunk by config change"},
    "cache_outage":     {"services": ["cache"],     "inject": _cache_inject, "effect": _cache_effect, "fix": "restart_service",
                         "title": "Redis cache crashed"},
    "cert_expiry":      {"services": ["auth", "gateway"],      "inject": _cert_inject, "effect": _cert_effect, "fix": "rotate_certificate",
                         "title": "Expired TLS certificate on auth"},
    "disk_full":        {"services": ["db"],        "inject": _disk_inject, "effect": _disk_effect, "fix": "cleanup_disk",
                         "title": "Database disk full"},
    "slow_dependency":  {"services": ["payments"],  "inject": _slow_inject, "effect": _slow_effect, "fix": "failover_provider",
                         "title": "Third-party payment provider degraded"},
    "retry_storm":      {"services": ["gateway", "orders"],   "inject": _storm_inject, "effect": _storm_effect, "fix": "rollback_config",
                         "title": "Retry storm from gateway config change"},
    # Not covered by any runbook: the right move is to escalate, not to guess.
    "dns_failure":      {"services": ["orders"],    "inject": _dns_inject, "effect": _dns_effect, "fix": "fix_dns",
                         "title": "Cluster DNS resolver failing", "unknown": True},
}


def apply_action(c, action: str, service: str) -> str:
    """Execute a remediation against the simulator and say what happened."""
    if action == "restart_service":
        c.transient[service] = 1
        c.log(service, "INFO pods restarted (rolling)")
        c.mem[service] = 62.0                # a leak looks fixed... for a while
        for f in c.faults:
            if f.active and CATALOG[f.kind]["fix"] == action and f.service == service:
                f.active = False
        return f"restarted {service}"
    if action == "rollback_deploy":
        last = [d for d in c.deploys if d.service == service and d.kind == "image"]
        if not last:
            return f"no previous release of {service} to roll back"
        d = last[-1]
        c.version[service] = d.prev
        c.log(service, f"INFO rolled back {d.version} -> {d.prev}")
        c.mem[service] = 60.0
    elif action == "rollback_config":
        last = [d for d in c.deploys if d.service == service and d.kind == "config"]
        if not last:
            return f"no config change on {service} to roll back"
        for k, (old, _new) in last[-1].diff.items():
            c.config[service][k] = old
        c.log(service, f"INFO config restored: {last[-1].diff}")
    elif action == "rotate_certificate":
        c.cert_ok = True
        c.log(service, "INFO certificate renewed, valid for 90 days")
    elif action == "cleanup_disk":
        c.disk[service] = 61.0
        c.log(service, "INFO removed 38GB of archived WAL segments")
    elif action == "failover_provider":
        c.provider_failover = True
        c.log(service, "INFO switched card provider: primary -> secondary")
    elif action == "scale_service":
        c.config[service]["replicas"] += 2
        c.log(service, f"INFO scaled to {c.config[service]['replicas']} replicas")
        return f"scaled {service}"
    else:
        return f"unknown action {action}"
    for f in c.faults:
        if f.active and CATALOG[f.kind]["fix"] == action and f.service == service:
            f.active = False
    return f"{action} on {service} done"
