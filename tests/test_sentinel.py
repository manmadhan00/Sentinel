import pytest
from fastapi.testclient import TestClient

from sentinel import CATALOG, Cluster, Policy, Sentinel, incident, naive_responder
from sentinel.memory import IncidentMemory


def test_cluster_is_healthy_without_faults():
    c = Cluster(seed=3)
    c.step(20)
    assert c.all_healthy()


@pytest.mark.parametrize("kind", [k for k, v in CATALOG.items() if not v.get("unknown")])
def test_agent_finds_root_cause_and_fixes(kind):
    c = incident(kind, seed=7)
    truth = c.faults[0].service
    r = Sentinel(c, policy=Policy(auto_approve_up_to="high")).run()
    assert r.resolved
    assert (r.root_cause.kind, r.root_cause.service) == (kind, truth)
    c.step(15)
    assert c.all_healthy()          # the fix holds


def test_unknown_fault_is_escalated_not_guessed():
    r = Sentinel(incident("dns_failure", seed=4), policy=Policy(auto_approve_up_to="high")).run()
    assert not r.resolved and not any(a["executed"] for a in r.actions)


def test_high_risk_action_needs_human():
    c = incident("slow_dependency", seed=2)
    asked = []
    r = Sentinel(c, policy=Policy(auto_approve_up_to="medium", approver=lambda *a: asked.append(a) or False)).run()
    assert asked and asked[0][0] == "failover_provider"
    assert not r.resolved and r.actions[0]["executed"] is False


def test_restart_does_not_fool_verification_on_memory_leak():
    c = incident("memory_leak", seed=5, service="orders")
    tried = []
    s = Sentinel(c, policy=Policy(auto_approve_up_to="high"))
    r = s.run()
    tried = [a["action"] for a in r.actions]
    assert "rollback_deploy" in tried and r.resolved


def test_baseline_cannot_fix_config_problems():
    ok, _, _ = naive_responder(incident("pool_exhaustion", seed=1))
    assert not ok


def test_memory_recognises_repeat_incidents(tmp_path):
    mem = IncidentMemory(str(tmp_path / "m.json"))
    mem.add("cert_expiry", "auth", ["ERROR TLS handshake failed: x509: certificate has expired"])
    assert IncidentMemory(str(tmp_path / "m.json")).similarity("cert_expiry", ["[t=4] ERROR TLS handshake failed: x509: certificate has expired"]) > 0.8


def test_api_runs_an_incident_end_to_end():
    from app.main import app
    cl = TestClient(app)
    assert len(cl.get("/api/faults").json()["faults"]) == len(CATALOG)
    rid = cl.post("/api/incidents", json={"fault": "disk_full", "pace": 0}).json()["id"]
    with cl.stream("GET", f"/api/incidents/{rid}/stream") as s:
        last = [l for l in s.iter_lines() if l.startswith("data:")][-1]
    assert '"type": "done"' in last
    rep = cl.get(f"/api/incidents/{rid}").json()
    assert rep["resolved"] and rep["root_cause"]["kind"] == "disk_full"
