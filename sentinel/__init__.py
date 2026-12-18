"""Sentinel - an autonomous on-call (SRE) agent."""
from .agent import Sentinel, naive_responder
from .faults import CATALOG
from .sim import Cluster
from .tools import Policy

__all__ = ["Sentinel", "Cluster", "Policy", "CATALOG", "naive_responder", "incident"]


def incident(kind: str, seed: int = 0, noise: float = 1.0, max_wait: int = 25, service: str | None = None) -> Cluster:
    """Create a cluster, inject a fault and advance time until monitoring alerts."""
    c = Cluster(seed=seed, noise=noise)
    c.inject(kind, service)
    for _ in range(max_wait):
        c.step()
        if not c.all_healthy():
            break
    return c
