"""Incident memory: remembers the log 'shape' of past incidents so a repeat is
recognised faster. Log lines are normalised (numbers, ids removed) and compared
with Jaccard similarity over token sets."""
from __future__ import annotations

import json
import re
from pathlib import Path


def signature(lines: list[str]) -> set[str]:
    toks = set()
    for l in lines:
        l = re.sub(r"\[t=\d+\]", "", l)
        l = re.sub(r"\b[v]?\d[\w.]*", "#", l.lower())
        toks |= {w for w in re.findall(r"[a-z_]{3,}", l)}
    return toks


class IncidentMemory:
    def __init__(self, path: str | None = None):
        self.path = Path(path) if path else None
        self.items: list[dict] = []
        if self.path and self.path.exists():
            self.items = json.loads(self.path.read_text())

    def add(self, kind: str, service: str, logs: list[str]):
        self.items.append({"kind": kind, "service": service, "sig": sorted(signature(logs))})
        if self.path:
            self.path.write_text(json.dumps(self.items, indent=1))

    def similarity(self, kind: str, logs: list[str]) -> float:
        sig = signature(logs)
        best = 0.0
        for it in self.items:
            if it["kind"] != kind or not sig:
                continue
            other = set(it["sig"])
            best = max(best, len(sig & other) / max(len(sig | other), 1))
        return best
