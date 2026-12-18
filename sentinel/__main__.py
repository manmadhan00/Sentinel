"""Command line: python -m sentinel [fault] [--seed N] [--noise X] [--service S]"""
import argparse

from . import CATALOG, Policy, Sentinel, incident


def main():
    ap = argparse.ArgumentParser(prog="sentinel", description="Run one simulated incident and watch the agent handle it.")
    ap.add_argument("fault", nargs="?", default="bad_deploy", choices=list(CATALOG))
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--noise", type=float, default=1.0)
    ap.add_argument("--service")
    ap.add_argument("--postmortem", action="store_true", help="print the full postmortem")
    a = ap.parse_args()
    c = incident(a.fault, seed=a.seed, noise=a.noise, service=a.service)
    print(f"Injected: {CATALOG[a.fault]['title']} on {c.faults[0].service} (hidden from the agent)\n")
    r = Sentinel(c, policy=Policy(auto_approve_up_to="high"), emit=lambda e: print(f"[t={e['t']:>3}] {e['step']:<11} {e['text']}")).run()
    print(f"\n{'RESOLVED in ' + str(r.mttr) + ' min' if r.resolved else 'ESCALATED to a human'} · {r.tool_calls} tool calls")
    if a.postmortem:
        print("\n" + r.postmortem)


if __name__ == "__main__":
    main()
