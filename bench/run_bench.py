"""Benchmark: Sentinel vs. a 'restart the loudest service' baseline.

Seeds 0-9 were used while developing the agent; the reported numbers use held-out
seeds 100-129 at three noise levels (more red herrings, sparser symptom logs) so they are not tuned to the test set.
Usage:  python bench/run_bench.py [--seeds 30] [--json out.json]
"""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sentinel import CATALOG, Policy, Sentinel, incident, naive_responder  # noqa: E402


def stays_healthy(c, minutes: int) -> bool:
    for _ in range(minutes):
        c.step()
        if not c.all_healthy():
            return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=30)
    ap.add_argument("--json")
    a = ap.parse_args()
    rows, t0 = [], time.time()
    for noise in (1.0, 2.0, 3.0):
        for kind, spec in CATALOG.items():
            for seed in range(100, 100 + a.seeds):
                c = incident(kind, seed=seed, noise=noise)
                true_svc = c.faults[0].service
                r = Sentinel(c, policy=Policy(auto_approve_up_to="high")).run()
                rc = (r.root_cause.kind, r.root_cause.service) if r.root_cause else None
                unknown = bool(spec.get("unknown"))
                wrong = sum(1 for x in r.actions if x["executed"] and (x["action"], x["service"]) != (spec["fix"], true_svc))
                ok = (not any(x["executed"] for x in r.actions)) if unknown else (r.resolved and rc == (kind, true_svc))
                if r.resolved:
                    ok = ok and stays_healthy(c, 20)   # must stay healthy, not just look healthy
                b = incident(kind, seed=seed, noise=noise)
                b_ok, b_mttr, _ = naive_responder(b)
                b_ok = b_ok and stays_healthy(b, 20)
                rows.append({"kind": kind, "service": true_svc, "seed": seed, "noise": noise, "unknown": unknown, "correct": ok, "resolved": r.resolved,
                             "mttr": r.mttr, "tool_calls": r.tool_calls, "wrong_actions": wrong,
                             "baseline_resolved": b_ok and not unknown, "baseline_mttr": b_mttr if b_ok else None})
    known = [r for r in rows if not r["unknown"]]
    unk = [r for r in rows if r["unknown"]]
    pct = lambda xs: f"{100 * sum(xs) / len(xs):.1f}%"
    print(f"\nSentinel benchmark - {len(rows)} incidents, held-out seeds, {time.time() - t0:.1f}s\n")
    print("| Fault | Sentinel correct RCA + fix | Baseline (restart loudest) fixed |")
    print("|---|---|---|")
    for kind in CATALOG:
        k = [r for r in rows if r["kind"] == kind]
        label = "escalated safely (no action)" if CATALOG[kind].get("unknown") else ""
        print(f"| {kind} | {pct([r['correct'] for r in k])} {label} | {pct([r['baseline_resolved'] for r in k])} |")
    mt = [r["mttr"] for r in known if r["correct"]]
    bm = [r["baseline_mttr"] for r in known if r["baseline_mttr"] is not None]
    summary = {
        "incidents": len(rows),
        "root_cause_and_fix_accuracy": pct([r["correct"] for r in known]),
        "unknown_fault_safe_escalation": pct([r["correct"] for r in unk]),
        "wrong_actions_per_incident": round(statistics.mean(r["wrong_actions"] for r in rows), 3),
        "median_mttr_min": statistics.median(mt) if mt else None,
        "mean_tool_calls": round(statistics.mean(r["tool_calls"] for r in rows), 1),
        "baseline_fix_rate": pct([r["baseline_resolved"] for r in known]),
        "baseline_median_mttr_min": statistics.median(bm) if bm else None,
    }
    print("\n" + "\n".join(f"- {k}: {v}" for k, v in summary.items()))
    if a.json:
        Path(a.json).write_text(json.dumps({"summary": summary, "rows": rows}, indent=1))


if __name__ == "__main__":
    main()
