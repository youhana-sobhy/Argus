"""Impact view: "what depends on this?".

For one object (VRF, bridge domain, application profile, EPG or L3Out) it lists what the
object relies on (upstream) and everything that relies on it (downstream), with a blast
radius and a plain-language verdict on whether it is safe to change or delete.

It is read-only and works on the normalized snapshot, so it is vendor-neutral. It follows the same
dependency rules as the delete pre-checks in the change planner.
"""

from __future__ import annotations

from typing import Any

from argus.core.model import Snapshot, Tenant

OBJECT_TYPES = ("tenant", "vrf", "bridge_domain", "app_profile", "epg", "l3out")
PROTECTED_TENANTS = {"common", "infra", "mgmt"}
LABEL = {"tenant": "Tenant", "vrf": "VRF", "bridge_domain": "Bridge domain", "app_profile": "Application profile",
         "epg": "EPG", "l3out": "L3Out", "subnet": "Subnet"}


def _n(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def label_lower(kind: str) -> str:
    """'Bridge domain' -> 'bridge domain', but keep acronyms such as VRF and EPG."""
    lab = LABEL.get(kind, kind)
    return lab if lab.isupper() or lab.startswith("L3") else lab.lower()


class ImpactError(ValueError):
    pass


def _ref(kind: str, name: str, tenant: str, relation: str, app_profile: str = "", detail: str = "") -> dict[str, str]:
    return {"type": kind, "name": name, "tenant": tenant, "app_profile": app_profile, "relation": relation, "detail": detail}


def _bds_on_vrf(s: Snapshot, owner: str, vrf: str) -> list[tuple[Tenant, Any]]:
    """BDs bound to VRF owner/vrf. A VRF in common is visible to BDs of every tenant that has no VRF of that name."""
    out = []
    for t in s.tenants:
        for b in t.bridge_domains:
            if b.vrf != vrf:
                continue
            if t.name == owner or (owner == "common" and not t.vrf(vrf)):
                out.append((t, b))
    return out


def _l3outs_on_vrf(s: Snapshot, owner: str, vrf: str) -> list[tuple[Tenant, Any]]:
    out = []
    for t in s.tenants:
        for o in t.l3outs:
            if o.vrf == vrf and (t.name == owner or (owner == "common" and not t.vrf(vrf))):
                out.append((t, o))
    return out


def _vrf_owner(s: Snapshot, tenant: str, vrf: str) -> str:
    t = s.tenant(tenant)
    if t and t.vrf(vrf):
        return tenant
    common = s.tenant("common")
    return "common" if common and common.vrf(vrf) else tenant


def analyze(s: Snapshot, tenant: str, object_type: str, name: str, app_profile: str = "") -> dict[str, Any]:
    if object_type not in OBJECT_TYPES:
        raise ImpactError(f"Unknown object type '{object_type}'. Use one of: {', '.join(OBJECT_TYPES)}.")
    t = s.tenant(tenant)
    if t is None:
        raise ImpactError(f"Tenant {tenant} not found on {s.target}.")

    up: list[dict[str, str]] = []
    down: list[dict[str, str]] = []
    related: list[dict[str, str]] = []  # shown for context, not counted in the blast radius
    subnets: list[str] = []
    notes: list[str] = []

    if object_type == "tenant":
        name = t.name
        for v in t.vrfs:
            down.append(_ref("vrf", v.name, t.name, "contains"))
        for b in t.bridge_domains:
            down.append(_ref("bridge_domain", b.name, t.name, "contains", detail=f"VRF {b.vrf}"))
            subnets += [x.gateway for x in b.subnets]
        for a in t.app_profiles:
            down.append(_ref("app_profile", a.name, t.name, "contains", detail=f"{len(a.epgs)} EPG(s)"))
            down += [_ref("epg", e.name, t.name, "contains", a.name, f"BD {e.bridge_domain}") for e in a.epgs]
        down += [_ref("l3out", o.name, t.name, "contains", detail=f"VRF {o.vrf}") for o in t.l3outs]
        if t.name == "common":
            shared = sorted({tn.name for tn in s.tenants if tn.name != "common"
                             for b in tn.bridge_domains if b.vrf and not tn.vrf(b.vrf) and t.vrf(b.vrf)})
            if shared:
                notes.append("Objects in common are shared. Tenants using them: " + ", ".join(shared) + ".")

    elif object_type == "vrf":
        v = t.vrf(name)
        if v is None:
            raise ImpactError(f"VRF {name} not found in {tenant}.")
        up.append(_ref("tenant", t.name, t.name, "lives in"))
        for bt, b in _bds_on_vrf(s, t.name, name):
            down.append(_ref("bridge_domain", b.name, bt.name, "bound to this VRF", detail=", ".join(x.gateway for x in b.subnets) or "no subnet"))
            subnets += [x.gateway for x in b.subnets]
            down += [_ref("epg", e.name, bt.name, f"uses BD {b.name}", e.app_profile) for e in bt.epgs() if e.bridge_domain == b.name]
        for ot, o in _l3outs_on_vrf(s, t.name, name):
            down.append(_ref("l3out", o.name, ot.name, "external routing for this VRF"))
        if v.policy_enforcement == "unenforced":
            notes.append("Contracts are not enforced in this VRF, so every EPG in it can reach every other EPG.")

    elif object_type == "bridge_domain":
        b = t.bd(name)
        if b is None:
            raise ImpactError(f"Bridge domain {name} not found in {tenant}.")
        owner = _vrf_owner(s, t.name, b.vrf)
        up.append(_ref("tenant", t.name, t.name, "lives in"))
        if b.vrf:
            up.append(_ref("vrf", b.vrf, owner, "routes in", detail="shared from common" if owner != t.name else ""))
        subnets = [x.gateway for x in b.subnets]
        down += [_ref("subnet", x.gateway, t.name, "gateway on this BD", detail=x.scope) for x in b.subnets]
        down += [_ref("epg", e.name, t.name, "uses this BD", e.app_profile) for e in t.epgs() if e.bridge_domain == b.name]
        for ot, o in _l3outs_on_vrf(s, owner, b.vrf):
            notes.append(f"Its subnets can be advertised outside the fabric through L3Out {ot.name}/{o.name} (same VRF).")

    elif object_type == "app_profile":
        a = t.ap(name)
        if a is None:
            raise ImpactError(f"Application profile {name} not found in {tenant}.")
        up.append(_ref("tenant", t.name, t.name, "lives in"))
        down += [_ref("epg", e.name, t.name, "member of this profile", a.name, f"BD {e.bridge_domain}") for e in a.epgs]
        bds = sorted({e.bridge_domain for e in a.epgs if e.bridge_domain})
        up += [_ref("bridge_domain", bd, t.name, "used by its EPGs") for bd in bds]
        if a.epgs:
            notes.append("Endpoints in these EPGs lose connectivity if the profile is deleted.")

    elif object_type == "epg":
        a = t.ap(app_profile) if app_profile else next((x for x in t.app_profiles if any(e.name == name for e in x.epgs)), None)
        e = next((x for x in a.epgs if x.name == name), None) if a else None
        if e is None:
            raise ImpactError(f"EPG {(app_profile + '/') if app_profile else ''}{name} not found in {tenant}.")
        app_profile = a.name
        up.append(_ref("app_profile", a.name, t.name, "member of"))
        b = t.bd(e.bridge_domain)
        if b:
            up.append(_ref("bridge_domain", b.name, t.name, "forwards in", detail=", ".join(x.gateway for x in b.subnets)))
            subnets = [x.gateway for x in b.subnets]
            if b.vrf:
                up.append(_ref("vrf", b.vrf, _vrf_owner(s, t.name, b.vrf), "routes in"))
            peers = [x for x in t.epgs() if x.bridge_domain == b.name and x.name != e.name]
            related += [_ref("epg", p.name, t.name, f"shares BD {b.name}", p.app_profile) for p in peers]
        notes.append("Learned endpoints and contracts are not in the model yet, so workloads inside the EPG are not listed.")

    else:  # l3out
        o = next((x for x in t.l3outs if x.name == name), None)
        if o is None:
            raise ImpactError(f"L3Out {name} not found in {tenant}.")
        owner = _vrf_owner(s, t.name, o.vrf)
        up.append(_ref("tenant", t.name, t.name, "lives in"))
        if o.vrf:
            up.append(_ref("vrf", o.vrf, owner, "external routing for"))
        for bt, b in _bds_on_vrf(s, owner, o.vrf):
            down.append(_ref("bridge_domain", b.name, bt.name, "reaches outside through it", detail=", ".join(x.gateway for x in b.subnets)))
            subnets += [x.gateway for x in b.subnets]

    # ---------------------------------------------------------------- verdict
    dependents = [d for d in down if d["type"] != "subnet"]
    epgs = sum(1 for d in down if d["type"] == "epg")
    tenants_hit = sorted({d["tenant"] for d in down} | {t.name})
    blast = len(dependents)
    protected = t.name in PROTECTED_TENANTS
    if protected:
        risk = "high"
    elif blast == 0:
        risk = "low"
    elif blast <= 3 and len(tenants_hit) == 1:
        risk = "medium"
    else:
        risk = "high"

    deletable_types = {"bridge_domain", "app_profile", "epg"}
    if protected:
        safe, reason = False, f"{t.name} is a system tenant. Deleting from it is blocked by policy."
    elif object_type == "bridge_domain" and epgs:
        safe, reason = False, f"{_n(epgs, 'EPG')} still use it. Move or delete them first."
    elif object_type in ("vrf", "l3out", "tenant") and dependents:
        safe, reason = False, f"{_n(blast, 'object')} depend on it."
    elif object_type == "app_profile" and dependents:
        safe, reason = True, f"Deleting it also deletes {_n(blast, 'EPG')}. The change planner will warn about this."
    elif object_type == "epg":
        safe, reason = True, "Nothing else in the model depends on it, but endpoints in it will lose connectivity."
    else:
        safe, reason = True, "Nothing depends on it."

    label = LABEL[object_type]
    full = f"{app_profile}/{name}" if object_type == "epg" else name
    if object_type == "tenant":
        summary = f"Tenant {t.name} contains {_n(blast, 'object')}" + (f", including {_n(epgs, 'EPG')}" if epgs else "") + "."
    elif dependents:
        summary = (f"{label} {full} in {t.name} has {_n(blast, 'dependent object')}"
                   + (f" across {len(tenants_hit)} tenants" if len(tenants_hit) > 1 else "")
                   + (f", including {_n(epgs, 'EPG')}" if epgs and object_type not in ("epg", "app_profile") else "") + ".")
    else:
        summary = f"Nothing depends on {label_lower(object_type)} {full} in {t.name}."

    return {
        "target": s.target,
        "object": {"type": object_type, "name": name, "tenant": t.name, "app_profile": app_profile, "label": label},
        "upstream": up,
        "downstream": down,
        "related": related,
        "subnets": subnets,
        "blast_radius": blast,
        "tenants": tenants_hit,
        "risk": risk,
        "summary": summary,
        "notes": notes,
        "delete": {"supported": object_type in deletable_types, "safe": safe, "reason": reason},
    }


def find_object(s: Snapshot, name: str) -> tuple[str, str, str] | None:
    """Resolve a bare object name to (tenant, type, app_profile). Most specific type wins."""
    low = name.lower()
    for t in s.tenants:
        for a in t.app_profiles:
            for e in a.epgs:
                if e.name.lower() == low:
                    return t.name, "epg", a.name
    for kind, attr in (("bridge_domain", "bridge_domains"), ("app_profile", "app_profiles"), ("l3out", "l3outs"), ("vrf", "vrfs")):
        for t in s.tenants:
            for o in getattr(t, attr):
                if o.name.lower() == low and o.name != "default":
                    return t.name, kind, ""
    t = s.tenant(name) or next((x for x in s.tenants if x.name.lower() == low), None)
    return (t.name, "tenant", "") if t else None
