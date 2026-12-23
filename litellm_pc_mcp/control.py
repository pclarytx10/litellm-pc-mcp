"""The control tools. Each one only builds a Plan; changes.Changer does the backup, write, verification and rollback."""
from __future__ import annotations

from typing import Any, Dict, List

from . import catalog
from .changes import Changer, Plan, Snap, find, snapshot
from .config import Config
from .litellm_api import EngineError, engine_models


def add_deployment(cfg: Config, changes: Changer, settings: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
    """Idempotent on the deployment id (host plus group alias): the same model on the same host is not added twice."""
    payload = catalog.new_deployment(cfg, settings)
    dep_id, want = payload["model_info"]["id"], snapshot(payload)
    host = cfg.hosts[settings["host"]]

    def plan(entries):
        have = snapshot(find(entries, dep_id))
        if have is not None:
            identity = ("model", "api_base")
            if have["model_name"] == want["model_name"] and all(have["litellm_params"].get(k) == want["litellm_params"][k]
                                                               for k in identity):
                ignored = sorted(k for k, v in settings.items()
                                 if k in catalog.PARAMS and have["litellm_params"].get(k) != v
                                 or k in catalog.LIMITS + catalog.FLAGS and have["model_info"].get(k, False) != v)
                return Plan(None, {}, [], [f"{dep_id} already exists; nothing to add"],
                            {"id": dep_id, "settings_not_applied": ignored})
            raise ValueError(f"{dep_id} already exists with a different model or api_base; remove_deployment it first")
        try:
            served = engine_models(host.api_base, host, cfg.engine_timeout)
        except EngineError as e:
            raise ValueError(f"cannot check {host.name}: {e}")
        if settings["served_model"] not in served:
            raise ValueError(f"{host.name} does not serve {settings['served_model']!r}; it serves: {', '.join(served[:10]) or 'nothing'}")
        return Plan(lambda: changes.proxy.model_new(**payload), {dep_id: want}, [dep_id],
                    [f"{dep_id}: add to {want['model_name']} serving {settings['served_model']} on {host.name} "
                     f"at weight {want['litellm_params']['weight']:g}"], {"id": dep_id})

    return changes.run(plan, dry_run)


# -- weight, drain, restore, remove

def _managed(cfg: Config, entries: List[Dict[str, Any]], dep_id: str) -> Snap:
    snap = snapshot(find(entries, dep_id))
    if snap is None:
        raise ValueError("unknown deployment id")
    catalog.check_group(cfg, snap["model_name"])
    return snap


def _active(snap: Dict[str, Any]) -> bool:
    w = snap["litellm_params"].get("weight")
    return w is None or w > 0  # an unset weight counts as 1


def _group(entries: List[Dict[str, Any]], group: str) -> Dict[str, Dict[str, Any]]:
    ids = [(m.get("model_info") or {}).get("id") for m in entries if m.get("model_name") == group]
    return {i: snapshot(find(entries, i)) for i in ids}


def _keep_one_active(entries, dep_id: str, snap: Dict[str, Any]) -> None:
    others = [d for i, d in _group(entries, snap["model_name"]).items() if i != dep_id]
    if _active(snap) and not any(_active(d) for d in others):
        raise ValueError("that would leave every deployment in the group at weight 0; raise another one first")


def _weight_plan(changes: Changer, dep_id: str, snap, weight: float, then=None) -> Plan:
    old = snap["litellm_params"].get("weight")

    def write():
        changes.proxy.model_update(dep_id, {"weight": weight})

    return Plan(write, {dep_id: {"litellm_params": {"weight": weight}}}, [dep_id] if weight > 0 else [],
                [f"{dep_id}: weight {'unset' if old is None else format(old, 'g')} -> {weight:g}"], {"id": dep_id})


def set_weight(cfg: Config, changes: Changer, dep_id: str, weight: float, dry_run: bool = False) -> Dict[str, Any]:
    catalog.check("weight", weight)

    def plan(entries):
        snap = _managed(cfg, entries, dep_id)
        if snap["litellm_params"].get("weight") == weight:
            return Plan(None, {}, [], [f"{dep_id} already has weight {weight:g}"], {"id": dep_id})
        if weight == 0:
            _keep_one_active(entries, dep_id, snap)
        return _weight_plan(changes, dep_id, snap, weight)

    out = changes.run(plan, dry_run)
    if out["ok"] and not dry_run and weight > 0:
        changes.forget_drained(dep_id)  # an explicit weight replaces whatever drain remembered
    return out


def drain(cfg: Config, changes: Changer, dep_id: str, dry_run: bool = False) -> Dict[str, Any]:
    """Weight to 0, remembering the old weight for restore. Requests already in flight are not interrupted."""
    previous = {}

    def plan(entries):
        snap = _managed(cfg, entries, dep_id)
        if not _active(snap):
            return Plan(None, {}, [], [f"{dep_id} is already drained"], {"id": dep_id})
        _keep_one_active(entries, dep_id, snap)
        previous["weight"] = snap["litellm_params"].get("weight")
        previous["weight"] = 1 if previous["weight"] is None else previous["weight"]
        if not dry_run:
            changes.remember_drained(dep_id, previous["weight"])  # before the write: a crash must not lose it
        return _weight_plan(changes, dep_id, snap, 0)

    out = changes.run(plan, dry_run)
    if previous and not dry_run and not out["ok"] and out.get("rollback", {}).get("status") in ("done", "nothing to undo"):
        changes.forget_drained(dep_id)
    return out


def restore(cfg: Config, changes: Changer, dep_id: str, dry_run: bool = False) -> Dict[str, Any]:
    def plan(entries):
        snap = _managed(cfg, entries, dep_id)
        remembered = changes.drained().get(dep_id)
        if remembered is None:
            raise ValueError(f"{dep_id} was not drained by this tool; use set_weight")
        if _active(snap):
            raise ValueError(f"{dep_id} is no longer drained (someone set a weight); use set_weight")
        return _weight_plan(changes, dep_id, snap, remembered)

    out = changes.run(plan, dry_run)
    if out["ok"] and not dry_run:
        changes.forget_drained(dep_id)
    return out


def remove_deployment(cfg: Config, changes: Changer, dep_id: str, confirm_outage: bool = False,
                      dry_run: bool = False) -> Dict[str, Any]:
    def plan(entries):
        snap = _managed(cfg, entries, dep_id)
        others = [d for i, d in _group(entries, snap["model_name"]).items() if i != dep_id]
        left = len(others)
        # an outage: nothing left, or this one takes traffic and all that stay are at weight 0
        outage = not left or (_active(snap) and not any(_active(d) for d in others))
        if outage and not confirm_outage and not dry_run:
            why = "is the last deployment in" if not left else "is the only deployment with weight above 0 in"
            raise ValueError(f"{dep_id} {why} {snap['model_name']}; pass confirm_outage=true to take the group down")
        action = f"{dep_id}: remove from {snap['model_name']}, leaving {left} deployment(s)"
        if outage:
            action += " (OUTAGE: needs confirm_outage=true)"
        return Plan(lambda: changes.proxy.model_delete(dep_id), {dep_id: None}, [], [action], {"id": dep_id})

    out = changes.run(plan, dry_run)
    if out["ok"] and not dry_run:
        changes.forget_drained(dep_id)
    return out
