"""A small but realistic microservice cluster simulator.

Each tick is one simulated minute. Services expose metrics, logs, deploy history
and config, and failures propagate to their callers through the dependency graph,
just like in production: the service that alerts first is rarely the one that broke.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

DEPS = {
    "gateway": ["auth", "orders"],
    "auth": ["cache"],
    "orders": ["payments", "inventory", "db", "cache"],
    "payments": ["db"],
    "inventory": ["db", "cache"],
    "db": [],
    "cache": [],
}
BASE_LAT = {"gateway": 40, "auth": 25, "orders": 60, "payments": 80, "inventory": 45, "db": 12, "cache": 2}
BASE_RPS = {"gateway": 900, "auth": 900, "orders": 600, "payments": 220, "inventory": 600, "db": 1800, "cache": 2400}

BENIGN = [
    "WARN slow query took {n}ms (threshold 100ms)",
    "INFO GC pause {n}ms",
    "WARN retrying request to metrics-exporter (attempt 1)",
    "INFO health check ok",
    "WARN deprecated header X-Client-Ver used by {n} requests",
    "WARN handled IOException in metrics exporter, will retry ({n}ms)",
]


@dataclass
class Deploy:
    t: int
    service: str
    version: str
    prev: str
    kind: str = "image"          # image | config
    note: str = ""
    diff: dict = field(default_factory=dict)


@dataclass
class Fault:
    kind: str
    service: str
    start: int
    active: bool = True
    data: dict = field(default_factory=dict)


class Cluster:
    def __init__(self, seed: int = 0, noise: float = 1.0):
        self.rng = random.Random(seed)
        self.noise = noise
        self.t = 0
        self.services = list(DEPS)
        self.version = {s: f"v{self.rng.randint(1, 4)}.{self.rng.randint(0, 9)}.{self.rng.randint(0, 9)}" for s in self.services}
        self.config = {s: {"replicas": 3, "timeout_ms": 2000, "retries": 1, "pool_size": 50} for s in self.services}
        self.deploys: list[Deploy] = []
        self.logs: list[tuple[int, str, str]] = []
        self.history: list[dict] = []
        self.faults: list[Fault] = []
        self.mem = {s: 55.0 + self.rng.random() * 8 for s in self.services}
        self.disk = {s: 40.0 + self.rng.random() * 15 for s in self.services}
        self.cert_ok = True
        self.transient: dict[str, int] = {}      # service -> ticks of restart blip left
        self.provider_failover = False
        for _ in range(30):
            self.step()

    # ------------------------------------------------------------------ faults
    def inject(self, kind: str, service: str | None = None) -> Fault:
        from .faults import CATALOG
        spec = CATALOG[kind]
        f = Fault(kind, service or self.rng.choice(spec["services"]), self.t)
        spec["inject"](self, f)
        self.faults.append(f)
        # realistic noise: unrelated, harmless changes land around the same time
        others = [s for s in self.services if s != f.service]
        if self.noise > 0:
            self._deploy(self.rng.choice(others), note="chore: update log format", kind="image")
        if self.noise > 2:
            self._deploy(self.rng.choice(others), note="feat: new feature flag", kind="image")
        if self.noise > 1:
            s = self.rng.choice(others)
            self.config[s]["timeout_ms"] = 2500
            self._deploy(s, note="raise client timeout", kind="config", diff={"timeout_ms": [2000, 2500]})
        return f

    def _deploy(self, service: str, note: str, kind: str = "image", diff: dict | None = None) -> Deploy:
        prev = self.version[service]
        if kind == "image":
            major, minor, patch = prev[1:].split(".")
            new = f"v{major}.{minor}.{int(patch) + 1}"
            self.version[service] = new
        else:
            new = prev
        d = Deploy(self.t, service, new, prev, kind, note, diff or {})
        self.deploys.append(d)
        self.log(service, f"INFO deployed {new} ({kind}): {note}")
        return d

    def active(self, kind: str, service: str | None = None) -> Fault | None:
        for f in self.faults:
            if f.active and f.kind == kind and (service is None or f.service == service):
                return f
        return None

    # ------------------------------------------------------------------ metrics
    def log(self, service: str, line: str):
        self.logs.append((self.t, service, line))

    def flog(self, service: str, line: str):
        """Fault symptom log: at higher noise levels symptoms are logged less reliably."""
        if self.rng.random() < 1.0 / max(1.0, self.noise) ** 0.8:
            self.log(service, line)

    def _own(self) -> dict:
        own = {s: {"err": 0.0, "lat": 0.0, "cpu": 25.0 + self.rng.random() * 10, "rps_mult": 1.0} for s in self.services}
        from .faults import CATALOG
        for f in self.faults:
            if f.active:
                CATALOG[f.kind]["effect"](self, f, own)
        for s, left in list(self.transient.items()):
            own[s]["err"] = max(own[s]["err"], 0.25)
            self.transient[s] = left - 1
            if self.transient[s] <= 0:
                del self.transient[s]
        return own

    def step(self, n: int = 1):
        for _ in range(n):
            self.t += 1
            own = self._own()
            m: dict[str, dict] = {}
            for s in reversed(self._topo()):        # dependencies first
                deps = DEPS[s]
                ok = 1.0 - own[s]["err"]
                for d in deps:
                    ok *= 1.0 - 0.85 * m[d]["error_rate"]
                lat = BASE_LAT[s] * (0.9 + self.rng.random() * 0.2) + own[s]["lat"]
                if deps:
                    lat += 0.9 * max(m[d]["latency_p95"] for d in deps)
                callers_mult = max([own[c]["rps_mult"] for c in self.services if s in DEPS[c]] + [1.0])
                err = min(1.0, max(0.0, 1.0 - ok) + self.rng.random() * 0.004)
                m[s] = {
                    "error_rate": round(err, 4),
                    "latency_p95": round(min(lat, 30000), 1),
                    "cpu": round(min(99.0, own[s]["cpu"] + (callers_mult - 1) * 22), 1),
                    "mem": round(self.mem[s], 1),
                    "disk": round(self.disk[s], 1),
                    "rps": round(BASE_RPS[s] * callers_mult * own[s]["rps_mult"] * (0.95 + self.rng.random() * 0.1)),
                }
            m["cache"]["hit_rate"] = round(0.0 if self.active("cache_outage") else 0.92 + self.rng.random() * 0.05, 3)
            self.history.append({"t": self.t, "m": m})
            if self.noise and self.rng.random() < 0.6 * self.noise:
                s = self.rng.choice(self.services)
                self.log(s, self.rng.choice(BENIGN).format(n=self.rng.randint(80, 240)))
            for s in self.services:
                if m[s]["error_rate"] > 0.05 and s != "db" and self.rng.random() < 0.7:
                    bad = [d for d in DEPS[s] if m[d]["error_rate"] > 0.05 or m[d]["latency_p95"] > 3 * BASE_LAT[d] + 50]
                    if bad:
                        self.log(s, f"ERROR upstream call to {self.rng.choice(bad)} failed: timeout after {self.config[s]['timeout_ms']}ms")

    def _topo(self) -> list[str]:
        out, seen = [], set()
        def visit(s):
            if s in seen:
                return
            seen.add(s)
            for d in DEPS[s]:
                visit(d)
            out.append(s)
        for s in self.services:
            visit(s)
        return list(reversed(out))

    def now(self) -> dict:
        return self.history[-1]["m"]

    def healthy(self, s: str, m: dict | None = None) -> bool:
        m = (m or self.now())[s]
        return m["error_rate"] < 0.05 and m["latency_p95"] < 2.5 * self._baseline_lat(s) and m["cpu"] < 90 and m["mem"] < 92 and m["disk"] < 92

    def _baseline_lat(self, s: str) -> float:
        b = BASE_LAT[s]
        for d in DEPS[s]:
            b += 0.9 * self._baseline_lat(d)
        return b

    def all_healthy(self) -> bool:
        return all(self.healthy(s) for s in self.services)
