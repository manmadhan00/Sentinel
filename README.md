# 🛡️ Sentinel — Autonomous On-Call (SRE) Agent

[![CI](https://github.com/manmadhan00/Sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/manmadhan00/Sentinel/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)
![Agent](https://img.shields.io/badge/agent-tool--calling%20%7C%20policy--gated-8b5cf6)
![License](https://img.shields.io/badge/license-MIT-22c55e)

Sentinel is an AI agent that does the 3 a.m. on-call job. When production breaks, it:

1. **detects** SLO violations;
2. **localizes** the likely origin by walking the service dependency graph;
3. **investigates** with tools (metrics, logs, deploys, config);
4. weighs **competing root-cause hypotheses**;
5. **fixes** the problem through a policy engine that asks a human before risky actions;
6. **verifies** the fix actually held, and backs off if it did not;
7. **writes the postmortem**.

When it cannot explain a failure, it **escalates instead of guessing**.

![Sentinel console](docs/console.webp)

## Why this is hard (and what Sentinel does about it)

| Real on-call problem | How Sentinel handles it |
|---|---|
| The service that alerts is usually not the one that broke | It walks the dependency graph: a failing service whose own dependencies are healthy is a stronger suspect. |
| Every incident comes with red herrings (unrelated deploys, noisy WARN logs) | It keeps several hypotheses and scores each one on evidence. A deploy only counts if errors started after it *in that service's own code*. |
| A restart can make a memory leak *look* fixed | Verification checks SLOs **and** trends. A heap still rising means the fix is rejected and the agent re-investigates. |
| Thin evidence early in an incident | It observes for a few more minutes before acting. It does not act on a hunch. |
| Some actions move money or are hard to undo | Each tool carries a risk level. A policy engine auto-approves low/medium and asks a human for high (configurable). There is an action budget and an audit log. |
| Unknown failure modes | Below a confidence threshold it pages a human with all the evidence collected. |

## Architecture

```
            ┌──────────────── Sentinel agent loop ────────────────┐
alerts ──►  detect → localize → investigate → hypothesize → act → verify ──► postmortem
            │            │            │             │          │        │
            │   dependency graph   tools (JSON    evidence   Policy   SLO + trend
            │   + recent changes   schemas)       scoring    engine   checks
            │                                     + memory   (risk,
            │                                       │        approval,
            │                         incident memory (past   budget)
            │                         incident log signatures)
            └─ optional LLM (Ollama / OpenAI-compatible): breaks close calls, writes exec summary
```

| Module | What it does |
|---|---|
| `sentinel/sim.py` | 7-service microservice cluster simulator (gateway, auth, orders, payments, inventory, db, cache) with metrics, logs, deploy history and config. Failures propagate to callers. |
| `sentinel/faults.py` | 9 incident types modelled on real outages: bad release, memory leak, connection-pool exhaustion, cache crash, expired TLS cert, full disk, degraded payment provider, retry storm, and DNS failure. DNS failure is deliberately left out of the runbooks to test escalation. |
| `sentinel/tools.py` | 13 tools with JSON schemas (6 read, 7 action), plus the `Policy` guardrail engine. |
| `sentinel/agent.py` | The agent: localization, evidence gathering, hypothesis scoring, policy-gated remediation, verification with retry, postmortem. |
| `sentinel/memory.py` | Incident memory: normalised log signatures with Jaccard similarity, so repeat incidents are recognised faster. |
| `sentinel/llm.py` | Optional LLM layer. The agent is fully functional offline. |
| `app/` | FastAPI + Server-Sent Events console: inject incidents, watch the reasoning live, approve or deny risky actions, read the postmortem. |
| `bench/run_bench.py` | Reproducible benchmark against a baseline. |

## Results

`python bench/run_bench.py --seeds 30` covers 810 incidents: 9 fault types × 30 **held-out** seeds × 3 noise levels. Seeds 0–9 were used during development. Noise adds unrelated deploys, unrelated config changes and noisy logs, and makes symptom logs sparser. A fix only counts if the cluster **stays** healthy for 20 more minutes.

| Fault | Sentinel: correct root cause + fix | Baseline: "restart the loudest service" |
|---|---|---|
| Bad release | 100% | 0% |
| Memory leak | 100% | 0% (restart hides it, leak returns) |
| DB pool exhaustion | 98.9% | 0% |
| Cache crash | 100% | 100% |
| Expired certificate | 97.8% | 0% |
| Disk full | 100% | 0% |
| Payment provider degraded | 98.9% | 0% |
| Retry storm | 100% | 0% |
| DNS failure (no runbook) | **100% escalated safely, no action taken** | 0% |

- **Root cause + fix accuracy: 99.4%** (100% / 99.6% / 98.8% at normal / high / chaos noise)
- **Wrong actions executed: 0.** The 4 misses were all safe escalations to a human.
- **Median time to recover: 7 min** (simulated), averaging about 33 tool calls per incident.
- **Baseline fixes 12.5%** of incidents.

> **Honest scope:** these numbers come from a simulator whose failure signatures I designed from common real-world outages. They show that the reasoning, safety and verification logic works. They are not a claim of 99% accuracy on a real production system. To use it for real, the tools would call Prometheus, Loki/ELK, Kubernetes and the deploy system instead of the simulator. The `Toolbox` interface is built for that swap.

## Run it

**Windows:** double-click `run.bat`. It creates a virtual environment, runs the tests and the benchmark, and opens the console at http://localhost:8400.

**Any OS:**

```bash
pip install -r requirements.txt
python -m pytest -q                      # 15 tests
python bench/run_bench.py --seeds 30     # full benchmark (~3 s)
python -m sentinel retry_storm --seed 3  # one incident in the terminal
uvicorn app.main:app --port 8400         # live console
```

**Optional LLM:** set `LLM_BASE_URL=http://localhost:11434/v1` and `LLM_MODEL=llama3.1` (Ollama), or any OpenAI-compatible endpoint.

**Docker:** `docker build -t sentinel . && docker run -p 8400:8400 sentinel`

### Example run

```
Injected: Retry storm from gateway config change on gateway (hidden from the agent)

[t= 31] detect      6 SLO alert(s): gateway (errors 16%), auth (errors 9%), orders (errors 10%), db (cpu 96%) ...
[t= 31] localize    Suspects by dependency analysis and recent changes: gateway (1.0), auth (1.0), db (1.0) ...
[t= 32] investigate Pulled metrics, logs and config for 5 services, 2 recent changes
[t= 32] hypothesis  Most likely: retry_storm on gateway (confidence 85%)
[t= 32] act         rollback_config(gateway) -> rollback_config on gateway done
[t= 38] verify      All SLOs green and stable for 6 min.
[t= 38] resolved    Recovered after 7 min. Postmortem written.
```

## Roadmap

- Real adapters: Prometheus (metrics), Loki (logs), Kubernetes (restart/rollback), Argo CD (deploys)
- LLM-driven tool selection (ReAct), with the deterministic engine as the safety net
- Slack approval flow for high-risk actions

---
Built by **Madhan V** · MIT License
