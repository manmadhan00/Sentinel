"""Sentinel web console: inject an incident, watch the agent work live (SSE),
approve risky actions, and read the postmortem."""
from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from sentinel import CATALOG, Policy, Sentinel, incident
from sentinel.llm import LLM
from sentinel.memory import IncidentMemory
from sentinel.sim import DEPS

app = FastAPI(title="Sentinel - autonomous on-call agent")
STATIC = Path(__file__).parent / "static"
MEMORY = IncidentMemory(str(Path(__file__).resolve().parents[1] / "incident_memory.json"))
RUNS: dict[str, dict] = {}


class Start(BaseModel):
    fault: str = "random"
    service: str | None = None
    noise: float = 1.0
    approval: str = "high"          # auto-approve up to: low | medium | high
    pace: float = 0.7               # seconds between steps, so humans can follow


class Decision(BaseModel):
    approve: bool


def snapshot(c) -> dict:
    m = c.now()
    return {"t": c.t, "services": {s: {**m[s], "healthy": c.healthy(s)} for s in c.services}}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/faults")
def faults():
    return {"faults": [{"kind": k, "title": v["title"], "services": v["services"], "unknown": bool(v.get("unknown"))} for k, v in CATALOG.items()],
            "graph": DEPS}


@app.post("/api/incidents")
def start(req: Start):
    import random
    kind = req.fault if req.fault in CATALOG else random.choice(list(CATALOG))
    seed = random.randint(1000, 99999)
    rid = uuid.uuid4().hex[:8]
    q: queue.Queue = queue.Queue()
    run = {"id": rid, "kind": kind, "seed": seed, "queue": q, "pending": None, "decision": threading.Event(), "approved": False, "report": None}
    RUNS[rid] = run

    def approver(action, service, reason):
        run["pending"] = {"action": action, "service": service, "reason": reason}
        q.put({"type": "approval", "action": action, "service": service, "reason": reason})
        got = run["decision"].wait(timeout=180)
        run["pending"] = None
        run["decision"].clear()
        return got and run["approved"]

    def work():
        c = incident(kind, seed=seed, noise=req.noise, service=req.service if req.service in CATALOG[kind]["services"] else None)
        q.put({"type": "start", "fault": kind, "title": CATALOG[kind]["title"], "service": c.faults[0].service, "seed": seed, **snapshot(c)})

        def emit(ev):
            q.put({"type": "event", **ev, "state": snapshot(c)})
            time.sleep(req.pace)

        agent = Sentinel(c, policy=Policy(auto_approve_up_to=req.approval, approver=approver), memory=MEMORY, emit=emit, llm=LLM.from_env())
        rep = agent.run()
        run["report"] = {"resolved": rep.resolved, "mttr": rep.mttr, "tool_calls": rep.tool_calls, "postmortem": rep.postmortem,
                         "root_cause": rep.root_cause.__dict__ if rep.root_cause else None, "actions": rep.actions,
                         "truth": {"fault": kind, "service": c.faults[0].service}, "audit": agent.policy.audit}
        q.put({"type": "done", **run["report"], "state": snapshot(c)})

    threading.Thread(target=work, daemon=True).start()
    return {"id": rid}


@app.get("/api/incidents/{rid}/stream")
async def stream(rid: str):
    run = RUNS.get(rid) or HTTPException(404)
    if isinstance(run, HTTPException):
        raise run

    async def gen():
        while True:
            try:
                ev = run["queue"].get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.1)
                continue
            yield f"data: {json.dumps(ev, default=str)}\n\n"
            if ev["type"] == "done":
                break
    return StreamingResponse(gen(), media_type="text/event-stream")


@app.post("/api/incidents/{rid}/decision")
def decide(rid: str, d: Decision):
    run = RUNS.get(rid)
    if not run or not run["pending"]:
        raise HTTPException(409, "nothing waiting for approval")
    run["approved"] = d.approve
    run["decision"].set()
    return {"ok": True}


@app.get("/api/incidents/{rid}")
def report(rid: str):
    run = RUNS.get(rid)
    if not run:
        raise HTTPException(404)
    return run["report"] or {"status": "running"}
