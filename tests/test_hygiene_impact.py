"""Fabric hygiene report and impact view: rules, API, RBAC, audit and the offline assistant."""

import copy

from argus.core import hygiene, impact
from argus.core.inventory import get_inventory
from argus.core.model import BridgeDomain, Subnet, VRF


def _snap():
    return get_inventory().snapshot(refresh=True)


def _checks(report):
    return {(f["check"], f["object"]["name"]) for f in report["findings"]}


# ---------------------------------------------------------------- hygiene rules
def test_hygiene_finds_seed_issues():
    r = hygiene.fabric_report(_snap())
    found = _checks(r)
    assert ("bd.unused", "LEGACY_BD") in found
    assert ("ap.empty", "oss-sandbox") in found
    assert ("name.convention", "oss-sandbox") in found
    assert any(c == "link.down" for c, _ in found)
    # BDs that EPGs use are not flagged, and system tenants are skipped
    assert ("bd.unused", "WEB_BD") not in found and ("bd.unused", "default") not in found
    assert r["counts"]["high"] >= 1 and 0 <= r["score"] < 100
    assert r["findings"][0]["severity"] == "high"  # most severe first
    assert {c["id"] for c in r["checks"]} == {c["id"] for c in hygiene.CHECKS}


def test_hygiene_detects_overlap_missing_vrf_and_unenforced():
    s = copy.deepcopy(_snap())
    core = s.tenant("VF-CORE")
    core.bridge_domains.append(BridgeDomain(name="DUP_BD", tenant="VF-CORE", vrf="PROD_VRF", subnets=[Subnet(gateway="10.10.10.129/25")]))
    core.bridge_domains.append(BridgeDomain(name="ORPHAN_BD", tenant="VF-CORE", vrf="NO_SUCH_VRF"))
    core.vrfs.append(VRF(name="OPEN_VRF", tenant="VF-CORE", policy_enforcement="unenforced"))
    found = _checks(hygiene.fabric_report(s))
    assert any(c == "subnet.overlap" for c, _ in found)
    assert ("bd.vrf_missing", "ORPHAN_BD") in found
    assert ("bd.no_subnet", "ORPHAN_BD") in found
    assert ("vrf.unenforced", "OPEN_VRF") in found and ("vrf.unused", "OPEN_VRF") in found


def test_hygiene_csv_rows():
    rows = hygiene.report_rows(hygiene.fabric_report(_snap()))
    assert rows[0] == hygiene.CSV_COLUMNS and len(rows) > 1


# ---------------------------------------------------------------- impact rules
def test_impact_vrf_carries_bds_epgs_and_l3out():
    r = impact.analyze(_snap(), "VF-CORE", "vrf", "PROD_VRF")
    names = {(d["type"], d["name"]) for d in r["downstream"]}
    assert {("bridge_domain", "WEB_BD"), ("epg", "WEB_EPG"), ("l3out", "CORE_L3OUT")} <= names
    assert ("bridge_domain", "MGMT_BD") not in names  # other VRF
    assert r["risk"] == "high" and not r["delete"]["safe"]


def test_impact_bd_in_use_vs_unused():
    s = _snap()
    used = impact.analyze(s, "VF-5GC", "bridge_domain", "UPF_BD")
    assert not used["delete"]["safe"] and used["blast_radius"] == 1
    assert sorted(used["subnets"]) == ["10.50.3.1/24", "10.50.4.1/24"]
    unused = impact.analyze(s, "VF-5GC", "bridge_domain", "LEGACY_BD")
    assert unused["delete"]["safe"] and unused["blast_radius"] == 0 and unused["risk"] == "low"


def test_impact_epg_peers_are_related_not_blast():
    r = impact.analyze(_snap(), "VF-OSS", "epg", "MONITORING_EPG", "OSS_AP")
    assert r["blast_radius"] == 0 and [d["name"] for d in r["related"]] == ["INVENTORY_EPG"]
    assert {d["type"] for d in r["upstream"]} == {"app_profile", "bridge_domain", "vrf"}


def test_impact_common_vrf_is_shared_across_tenants():
    s = copy.deepcopy(_snap())
    s.tenant("VF-OSS").bridge_domains.append(BridgeDomain(name="SHARED_BD", tenant="VF-OSS", vrf="default"))
    r = impact.analyze(s, "common", "vrf", "default")
    assert ("VF-OSS", "SHARED_BD") in {(d["tenant"], d["name"]) for d in r["downstream"]}
    assert len(r["tenants"]) > 1 and r["risk"] == "high"


def test_impact_unknown_object():
    import pytest

    with pytest.raises(impact.ImpactError):
        impact.analyze(_snap(), "VF-CORE", "bridge_domain", "NOPE_BD")
    assert impact.find_object(_snap(), "upf_bd") == ("VF-5GC", "bridge_domain", "")


# ---------------------------------------------------------------- API / RBAC / audit / assistant
def test_hygiene_and_impact_api(login):
    view, eng, appr = login("viewer"), login("engineer"), login("approver")
    r = view.get("/api/hygiene").json()
    assert r["target"] and "findings" in r
    assert view.get("/api/hygiene/export").status_code == 403  # viewer cannot export
    csv = eng.get("/api/hygiene/export?format=csv")
    assert csv.status_code == 200 and "attachment" in csv.headers["content-disposition"] and "LEGACY_BD" in csv.text
    assert eng.get("/api/hygiene/export?format=json").json()["score"] == r["score"]
    assert "hygiene.export" in [e["action"] for e in appr.get("/api/audit").json()]

    imp = view.get("/api/impact", params={"tenant": "VF-5GC", "type": "bridge_domain", "name": "AMF_BD"}).json()
    assert imp["downstream"][-1]["name"] == "AMF_EPG"
    assert view.get("/api/impact", params={"tenant": "VF-5GC", "type": "bridge_domain", "name": "NOPE"}).status_code == 404
    assert view.get("/api/impact", params={"tenant": "VF-5GC", "type": "router", "name": "x"}).status_code == 404


def test_hygiene_requires_login(app):
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        assert c.get("/api/hygiene").status_code == 401
        assert c.get("/api/impact?tenant=VF-CORE&type=vrf&name=PROD_VRF").status_code == 401


def test_assistant_offline_impact_and_hygiene(login):
    eng = login("engineer")
    a = eng.post("/api/chat", json={"question": "What depends on PROD_VRF?"}).json()
    assert a["proposal"] is None and "WEB_EPG" in a["answer"]
    safe = eng.post("/api/chat", json={"question": "Is it safe to delete LEGACY_BD?"}).json()
    assert safe["proposal"] is None and "Safe to delete" in safe["answer"]
    h = eng.post("/api/chat", json={"question": "Give me the hygiene report"}).json()
    assert "Hygiene score" in h["answer"]
