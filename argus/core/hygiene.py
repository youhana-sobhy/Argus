"""Fabric hygiene report.

Read-only checks over one normalized snapshot. Every finding says what is wrong, why it
matters and what to do, so the report doubles as a clean-up backlog. The report never
changes the fabric: a clean-up still goes through a change request (dry-run, four-eyes
approval, execute) in Argus or Hydra/AWX.

Severity:
  * high:   can cause or is causing an outage, or blocks safe changes
  * medium: waste or risk that should be cleaned up soon
  * low:    convention or tidiness issue
"""

from __future__ import annotations

import ipaddress
from collections import Counter
from datetime import datetime, timezone
from typing import Any

from argus.core.model import Snapshot

SEVERITY_WEIGHT = {"high": 15, "medium": 5, "low": 1}
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
SYSTEM_TENANTS = {"common", "infra", "mgmt"}
SUFFIX = {"bridge_domain": "_BD", "app_profile": "_AP", "epg": "_EPG", "vrf": "_VRF"}

#: Every check the report runs, so the UI can show what was checked even when it passed.
CHECKS: list[dict[str, str]] = [
    {"id": "link.down", "category": "Fabric health", "name": "Fabric links are up"},
    {"id": "node.down", "category": "Fabric health", "name": "Nodes are up"},
    {"id": "node.version", "category": "Fabric health", "name": "Switches run the same software"},
    {"id": "epg.bd_missing", "category": "Configuration errors", "name": "Every EPG has a valid bridge domain"},
    {"id": "bd.vrf_missing", "category": "Configuration errors", "name": "Every bridge domain has a valid VRF"},
    {"id": "subnet.overlap", "category": "Configuration errors", "name": "No overlapping subnets in a VRF"},
    {"id": "bd.unused", "category": "Clean-up", "name": "No unused bridge domains"},
    {"id": "ap.empty", "category": "Clean-up", "name": "No empty application profiles"},
    {"id": "vrf.unused", "category": "Clean-up", "name": "No unused VRFs"},
    {"id": "bd.no_subnet", "category": "Clean-up", "name": "Routed bridge domains have a gateway"},
    {"id": "vrf.unenforced", "category": "Security", "name": "VRFs enforce contracts"},
    {"id": "bd.flooding", "category": "Best practice", "name": "Bridge domain flooding settings are consistent"},
    {"id": "name.convention", "category": "Best practice", "name": "Names follow the team convention"},
]
_CHECK = {c["id"]: c for c in CHECKS}


def _finding(cid: str, severity: str, obj: dict[str, str], title: str, detail: str, action: str) -> dict[str, Any]:
    return {
        "check": cid, "category": _CHECK[cid]["category"], "severity": severity,
        "object": obj, "title": title, "detail": detail, "recommendation": action,
    }


def _obj(kind: str, name: str, tenant: str = "", app_profile: str = "") -> dict[str, str]:
    return {"type": kind, "name": name, "tenant": tenant, "app_profile": app_profile}


def _vrf_owner(s: Snapshot, tenant: str, vrf: str) -> str | None:
    """Tenant that owns the VRF a BD points at: its own tenant first, then common (ACI lookup order)."""
    t = s.tenant(tenant)
    if t and t.vrf(vrf):
        return tenant
    common = s.tenant("common")
    if common and common.vrf(vrf):
        return "common"
    return None


def fabric_report(s: Snapshot) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    names = {n.id: n.name for n in s.nodes}

    # ---------------------------------------------------------------- fabric health
    for l in s.links:
        if l.status != "up":
            a, b = names.get(l.a, l.a), names.get(l.b, l.b)
            out.append(_finding("link.down", "high", _obj("link", f"{a} {l.a_port} - {b} {l.b_port}"),
                                f"Link {a} to {b} is down",
                                f"The fabric link {a} {l.a_port} to {b} {l.b_port} is down. Both nodes now run with less redundancy.",
                                "Check the optic and cable, then the interface counters on both ends."))
    for n in s.nodes:
        if n.status == "down":
            out.append(_finding("node.down", "high", _obj("node", n.name), f"Node {n.name} is down",
                                f"{n.role.capitalize()} {n.name} (node {n.id}) is not active in the fabric.",
                                "Check power and console access, then the fabric membership on the APIC."))
    switch_versions = Counter(n.version for n in s.nodes if n.role != "controller" and n.version)
    if len(switch_versions) > 1:
        target, _ = switch_versions.most_common(1)[0]
        for n in s.nodes:
            if n.role != "controller" and n.version and n.version != target:
                out.append(_finding("node.version", "medium", _obj("node", n.name), f"{n.name} runs {n.version}",
                                    f"Most switches run {target}, but {n.name} runs {n.version}. Mixed versions make upgrades and support harder.",
                                    f"Plan an upgrade of {n.name} to {target}."))

    # ---------------------------------------------------------------- per tenant
    subnets_by_vrf: dict[tuple[str, str], list[tuple[str, str, ipaddress.IPv4Network | ipaddress.IPv6Network]]] = {}
    vrf_in_use: set[tuple[str, str]] = set()

    for t in s.tenants:
        system = t.name in SYSTEM_TENANTS
        used_bds = {e.bridge_domain for e in t.epgs()}

        for e in t.epgs():
            if not e.bridge_domain or not t.bd(e.bridge_domain):
                out.append(_finding("epg.bd_missing", "high", _obj("epg", e.name, t.name, e.app_profile),
                                    f"EPG {e.name} has no valid bridge domain",
                                    f"EPG {e.app_profile}/{e.name} points at bridge domain '{e.bridge_domain or 'none'}', which does not exist in {t.name}. Endpoints in it cannot forward.",
                                    "Bind the EPG to an existing bridge domain."))

        for b in t.bridge_domains:
            owner = _vrf_owner(s, t.name, b.vrf) if b.vrf else None
            if owner is None:
                out.append(_finding("bd.vrf_missing", "high", _obj("bridge_domain", b.name, t.name),
                                    f"Bridge domain {b.name} has no valid VRF",
                                    f"{b.name} points at VRF '{b.vrf or 'none'}', which exists neither in {t.name} nor in common.",
                                    "Bind the bridge domain to an existing VRF."))
            else:
                vrf_in_use.add((owner, b.vrf))
                for sn in b.subnets:
                    try:
                        net = ipaddress.ip_interface(sn.gateway).network
                    except ValueError:
                        continue
                    subnets_by_vrf.setdefault((owner, b.vrf), []).append((f"{t.name}/{b.name}", sn.gateway, net))

            if system:
                continue
            if b.name not in used_bds:
                out.append(_finding("bd.unused", "medium", _obj("bridge_domain", b.name, t.name),
                                    f"Bridge domain {b.name} is not used",
                                    f"No EPG uses {b.name}" + (f", but it still holds {', '.join(x.gateway for x in b.subnets)}." if b.subnets else "."),
                                    "Confirm with the owner, then delete it with a change request to free the subnet."))
            if b.unicast_route and not b.subnets:
                out.append(_finding("bd.no_subnet", "low", _obj("bridge_domain", b.name, t.name),
                                    f"Bridge domain {b.name} has no gateway",
                                    f"Unicast routing is on for {b.name}, but it has no subnet, so hosts get no default gateway in the fabric.",
                                    "Add a gateway subnet, or turn unicast routing off if it is meant to be L2 only."))
            if b.l2_unknown_unicast == "flood" and not b.arp_flood:
                out.append(_finding("bd.flooding", "low", _obj("bridge_domain", b.name, t.name),
                                    f"Unusual flooding settings on {b.name}",
                                    f"{b.name} floods L2 unknown unicast but not ARP. This mix is unusual and often a mistake.",
                                    "Use hardware proxy for both, or flood both if the application needs it."))
            if not b.name.endswith(SUFFIX["bridge_domain"]):
                out.append(_finding("name.convention", "low", _obj("bridge_domain", b.name, t.name),
                                    f"Bridge domain {b.name} breaks the naming convention",
                                    f"Bridge domain names should end with '{SUFFIX['bridge_domain']}'.", "Rename it the next time it is rebuilt."))

        for o in t.l3outs:
            owner = _vrf_owner(s, t.name, o.vrf) if o.vrf else None
            if owner:
                vrf_in_use.add((owner, o.vrf))

        if system:
            continue
        for a in t.app_profiles:
            if not a.epgs:
                out.append(_finding("ap.empty", "medium", _obj("app_profile", a.name, t.name),
                                    f"Application profile {a.name} is empty",
                                    f"{a.name} has no EPGs." + (f" Description: {a.descr}." if a.descr else ""),
                                    "Confirm with the owner, then delete it with a change request."))
            if not a.name.endswith(SUFFIX["app_profile"]):
                out.append(_finding("name.convention", "low", _obj("app_profile", a.name, t.name),
                                    f"Application profile {a.name} breaks the naming convention",
                                    f"Application profile names should end with '{SUFFIX['app_profile']}'.", "Rename it the next time it is rebuilt."))
            for e in a.epgs:
                if not e.name.endswith(SUFFIX["epg"]):
                    out.append(_finding("name.convention", "low", _obj("epg", e.name, t.name, a.name),
                                        f"EPG {e.name} breaks the naming convention",
                                        f"EPG names should end with '{SUFFIX['epg']}'.", "Rename it the next time it is rebuilt."))

    # ---------------------------------------------------------------- VRF-wide checks
    for t in s.tenants:
        for v in t.vrfs:
            if v.policy_enforcement == "unenforced" and t.name not in SYSTEM_TENANTS:
                out.append(_finding("vrf.unenforced", "medium", _obj("vrf", v.name, t.name),
                                    f"VRF {v.name} does not enforce contracts",
                                    f"Policy enforcement is off on {t.name}/{v.name}, so every EPG in it can talk to every other EPG.",
                                    "Turn enforcement on after the needed contracts are in place."))
            if (t.name, v.name) not in vrf_in_use and t.name not in SYSTEM_TENANTS:
                out.append(_finding("vrf.unused", "low", _obj("vrf", v.name, t.name), f"VRF {v.name} is not used",
                                    f"No bridge domain or L3Out uses {t.name}/{v.name}.", "Delete it if nobody plans to use it."))

    for (owner, vrf), items in subnets_by_vrf.items():
        for i, (who_a, gw_a, net_a) in enumerate(items):
            for who_b, gw_b, net_b in items[i + 1:]:
                if net_a.version == net_b.version and net_a.overlaps(net_b):
                    tn, bd = who_a.split("/", 1)
                    out.append(_finding("subnet.overlap", "high", _obj("bridge_domain", bd, tn),
                                        f"Overlapping subnets in VRF {vrf}",
                                        f"{gw_a} ({who_a}) overlaps {gw_b} ({who_b}) in VRF {owner}/{vrf}. Traffic can go to the wrong place.",
                                        "Re-address one of the two bridge domains."))

    out.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["category"], f["object"]["tenant"], f["object"]["name"]))
    counts = {sev: sum(1 for f in out if f["severity"] == sev) for sev in SEVERITY_ORDER}
    score = max(0, 100 - sum(SEVERITY_WEIGHT[f["severity"]] for f in out))
    failing = {f["check"] for f in out}
    checks = [c | {"findings": sum(1 for f in out if f["check"] == c["id"]), "passed": c["id"] not in failing} for c in CHECKS]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "target": s.target,
        "collected_at": s.collected_at.isoformat(),
        "score": score,
        "grade": "good" if score >= 90 else "fair" if score >= 70 else "poor",
        "counts": counts,
        "total": len(out),
        "checks": checks,
        "findings": out,
    }


CSV_COLUMNS = ["severity", "category", "check", "tenant", "object_type", "object", "title", "detail", "recommendation"]


def report_rows(report: dict[str, Any]) -> list[list[str]]:
    """Flat rows for CSV / Excel export."""
    rows = [CSV_COLUMNS]
    for f in report["findings"]:
        o = f["object"]
        name = f"{o['app_profile']}/{o['name']}" if o.get("app_profile") else o["name"]
        rows.append([f["severity"], f["category"], f["check"], o["tenant"], o["type"], name, f["title"], f["detail"], f["recommendation"]])
    return rows


def summary_text(report: dict[str, Any], limit: int = 8) -> str:
    """Short plain-text summary, used by the assistant."""
    c = report["counts"]
    lines = [f"Hygiene score {report['score']}/100 ({report['grade']}): {c['high']} high, {c['medium']} medium, {c['low']} low finding(s)."]
    for f in report["findings"][:limit]:
        lines.append(f"- [{f['severity']}] {f['title']}. {f['recommendation']}")
    if report["total"] > limit:
        lines.append(f"- ...and {report['total'] - limit} more")
    return "\n".join(lines)
