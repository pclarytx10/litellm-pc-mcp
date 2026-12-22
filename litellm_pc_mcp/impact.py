"""What a change will do beyond the write itself: what is left of the group, bound sessions, and what to update elsewhere."""
from __future__ import annotations

from typing import Any, Dict, List

from . import pool
from .litellm_api import Proxy

Change = Dict[str, Any]  # id -> the deployment afterwards (a partial snapshot), or None for removed


def describe(proxy: Proxy, entries: List[Dict[str, Any]], expect: Change) -> Dict[str, Any]:
    now: Dict[str, Dict[str, Any]] = {}
    for m in entries:
        mi = m.get("model_info") or {}
        if mi.get("id") not in now or mi.get("db_model"):
            lp = m.get("litellm_params") or {}
            now[mi.get("id")] = {"group": m.get("model_name"), "weight": lp.get("weight"), "model": lp.get("model")}
    after = dict(now)
    for i, e in expect.items():
        if e is None:
            after.pop(i, None)
        else:
            lp = e.get("litellm_params", {})
            base = after.get(i, {"group": e.get("model_name"), "weight": None, "model": None})
            after[i] = dict(base, **{k: lp[k] for k in ("weight", "model") if k in lp})

    def active(d):
        return d["weight"] is None or d["weight"] > 0

    groups = sorted({d["group"] for i in expect for d in (now.get(i), after.get(i)) if d})
    group_after = {}
    for g in groups:
        ds = [d for d in after.values() if d["group"] == g]
        group_after[g] = {"deployments": len(ds), "active": sum(map(active, ds)), "empty": not ds}

    lost = sorted(i for i in expect if i in now and active(now[i]) and (i not in after or not active(after[i])))
    ttl = pool.router_summary(proxy)["settings"].get("deployment_affinity_ttl_seconds")
    affinity = None
    if lost and ttl:
        affinity = (f"session affinity is {ttl}s: sessions bound to {', '.join(lost)} move to another deployment and must "
                    "re-process their whole prompt")

    def served(state):
        return sorted({d["model"].split("/", 1)[-1] for d in state.values() if d["group"] in groups and active(d) and d["model"]})

    checklist = []
    moved = [i for i in expect if (i in now) != (i in after)]
    if moved or served(now) != served(after):
        checklist.append({"item": "check the hermes-stats-dash model map (Setup page)",
                          "reason": f"deployments or served models change: {', '.join(served(now)) or 'none'} -> "
                                    f"{', '.join(served(after)) or 'none'}"})
    return {"group_after": group_after, "session_affinity": affinity, "post_swap_checklist": checklist}
