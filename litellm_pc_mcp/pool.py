"""Read-only views of the LiteLLM pools, and the verification that changes nothing."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .config import Config, norm_base, read_secret, ConfigError
from .litellm_api import EngineError, Proxy, ProxyError, engine_models

_PARAMS = ("weight", "order", "max_parallel_requests", "rpm", "tpm", "timeout", "stream_timeout")
_INFO = ("max_input_tokens", "max_output_tokens")
_ROUTER = ("routing_strategy", "num_retries", "allowed_fails", "cooldown_time", "enable_pre_call_checks",
           "optional_pre_call_checks", "deployment_affinity_ttl_seconds", "fallbacks")


def _eff_weight(d: Dict[str, Any]) -> float:
    w = d.get("weight")
    return 1.0 if w is None else float(w)  # an unset weight counts as 1 in a weighted pick


def clean_deployment(cfg: Config, m: Dict[str, Any]) -> Dict[str, Any]:
    """Whitelist what a tool may show. Anything not named here (api_key, headers, custom auth) never leaves the proxy client."""
    lp = m.get("litellm_params") or {}
    mi = m.get("model_info") or {}
    model = lp.get("model") if isinstance(lp.get("model"), str) else None
    base = norm_base(lp["api_base"]) if isinstance(lp.get("api_base"), str) else None
    host = cfg.host_for_base(base)
    d: Dict[str, Any] = {
        "id": mi.get("id"),
        "group": m.get("model_name"),
        "model": model,
        "served_model": model.split("/", 1)[1] if model and "/" in model else model,
        "api_base": base,
        "host": host.name if host else None,
        "registered": host is not None,
        "source": "database" if mi.get("db_model") else "yaml",
    }
    for k in _PARAMS:
        d[k] = lp.get(k)
    for k in _INFO:
        d[k] = mi.get(k)
    # LiteLLM fills in about 45 supports_* flags, nearly all false by default; only the ones that are on say anything.
    d["capabilities"] = sorted(k for k, v in mi.items() if k.startswith("supports_") and v)
    d["active"] = _eff_weight(d) > 0
    return d


def deployments(cfg: Config, proxy: Proxy) -> List[Dict[str, Any]]:
    out = [clean_deployment(cfg, m) for m in proxy.model_info()]
    return sorted(out, key=lambda d: (str(d["group"]), str(d["id"])))


def _group_view(cfg: Config, name: str, deps: List[Dict[str, Any]]) -> Dict[str, Any]:
    active = [d for d in deps if d["active"]]
    total = sum(_eff_weight(d) for d in active)
    for d in deps:
        d["configured_share"] = round(_eff_weight(d) / total, 3) if d["active"] and total else 0.0
    warnings = []
    if not active:
        warnings.append("no deployment has a weight above 0; the proxy still routes, but to any of them")
    if len(deps) == 1:
        warnings.append("single deployment: any change to this group is a client-visible outage")
    if any(d["source"] == "yaml" for d in deps):
        warnings.append("some deployments are defined in config.yaml and cannot be changed through the API")
    if any(not d["registered"] for d in deps):
        warnings.append("some deployments use an api_base that is not in the host registry")
    return {"group": name, "managed": name in cfg.groups, "deployments": deps, "active_count": len(active),
            "total_weight": total, "warnings": warnings}


def router_summary(proxy: Proxy) -> Dict[str, Any]:
    cur = proxy.router_settings()
    picked = {k: cur[k] for k in _ROUTER if k in cur and cur[k] not in (None, [], {})}
    parts = []
    if "routing_strategy" in picked:
        parts.append(f"strategy {picked['routing_strategy']}")
    if "num_retries" in picked:
        parts.append(f"{picked['num_retries']} retries")
    if "cooldown_time" in picked:
        parts.append(f"cooldown {picked['cooldown_time']}s after {picked.get('allowed_fails', '?')} failures")
    if "deployment_affinity_ttl_seconds" in picked:
        parts.append(f"session affinity {picked['deployment_affinity_ttl_seconds']}s")
    return {"summary": "; ".join(parts) or "not reported by the proxy", "settings": picked}


def get_pool(cfg: Config, proxy: Proxy, group: Optional[str] = None) -> Dict[str, Any]:
    by_group: Dict[str, List[Dict[str, Any]]] = {}
    for d in deployments(cfg, proxy):
        by_group.setdefault(str(d["group"]), []).append(d)
    if group is not None and group not in by_group:
        raise ValueError("unknown group")
    groups = [_group_view(cfg, g, ds) for g, ds in sorted(by_group.items()) if group in (None, g)]
    return {"groups": groups, "router": router_summary(proxy),
            "note": "Weights are configured values. Live health, cooldowns and routing history are in hermes-stats-dash, not here."}


def get_deployment(cfg: Config, proxy: Proxy, dep_id: str) -> Dict[str, Any]:
    deps = deployments(cfg, proxy)
    d = next((x for x in deps if x["id"] == dep_id), None)
    if d is None:
        raise ValueError("unknown deployment id")
    peers = [x for x in deps if x["group"] == d["group"]]
    view = _group_view(cfg, d["group"], peers)
    return next(x for x in view["deployments"] if x["id"] == dep_id) | {
        "managed": view["managed"], "group_peers": [x["id"] for x in peers if x["id"] != dep_id], "warnings": view["warnings"]}


def list_hosts(cfg: Config, proxy: Proxy) -> Dict[str, Any]:
    deps = deployments(cfg, proxy)
    hosts = []
    for h in cfg.hosts.values():
        used = [{"id": d["id"], "group": d["group"], "weight": d["weight"]} for d in deps if d["host"] == h.name]
        hosts.append({"name": h.name, "api_base": h.api_base, "note": h.note, "used_by": used})
    other = [{"id": d["id"], "group": d["group"], "api_base": d["api_base"]} for d in deps if not d["registered"]]
    return {"hosts": hosts, "not_in_registry": other, "managed_groups": cfg.groups}


def _check_one(cfg: Config, d: Dict[str, Any], chat_mode: str, test_key: Optional[str], proxy: Proxy) -> Dict[str, Any]:
    res: Dict[str, Any] = {"id": d["id"], "group": d["group"], "host": d["host"], "weight": d["weight"], "problems": [], "notes": []}
    if not d["registered"]:
        res["problems"].append("api_base is not in the host registry")
    if d["source"] == "yaml":
        res["notes"].append("defined in config.yaml: cannot be changed through the API")
    if d["api_base"]:
        host = cfg.host_for_base(d["api_base"])
        try:
            ids = engine_models(d["api_base"], host, cfg.engine_timeout)
            res["engine"] = {"reachable": True, "serves_declared_model": d["served_model"] in ids, "models": ids[:10]}
            if d["served_model"] not in ids:
                res["problems"].append(f"engine does not serve {d['served_model']!r}")
        except (EngineError, ConfigError) as e:
            res["engine"] = {"reachable": False, "error": str(e)}
            res["problems"].append(str(e))
    else:
        res["problems"].append("deployment has no api_base")
    do_chat = chat_mode == "all" or (chat_mode == "active" and d["active"])
    if do_chat and test_key and d["id"]:
        c = proxy.chat(d["id"], test_key)
        res["chat"] = c
        if not c["ok"]:
            hint = " (the test key must allow this deployment id as a model, not only its group)" if c.get("status") == 403 else ""
            res["problems"].append("pinned chat through the proxy failed: " + str(c.get("error")) + hint)
        elif c.get("served_by") != d["id"]:
            res["problems"].append(f"pinned chat was served by {c.get('served_by')!r}, not this deployment")
    elif do_chat:
        res["chat"] = {"skipped": "no test key configured"}
    else:
        res["chat"] = {"skipped": "drained (weight 0)" if chat_mode == "active" and not d["active"] else "chat check off"}
    res["status"] = "fail" if res["problems"] else "ok"
    return res


def check_pool(cfg: Config, proxy: Proxy, group: Optional[str] = None, chat: str = "active") -> Dict[str, Any]:
    """Verify without changing anything: each engine serves what the deployment declares, and a chat pinned to each
    deployment's id comes back from that deployment. chat: none | active (weight above 0) | all."""
    if chat not in ("none", "active", "all"):
        raise ValueError("chat must be none, active or all")
    groups = [group] if group else list(cfg.groups)
    if group and group not in cfg.groups:
        raise ValueError("group is not in this tool's allow-list")
    if not groups:
        raise ValueError("no managed groups are configured")
    test_key = None
    if chat != "none" and cfg.test_key_file:
        test_key = read_secret(cfg.test_key_file)
    deps = [d for d in deployments(cfg, proxy) if d["group"] in groups]
    by_group: Dict[str, List[Dict[str, Any]]] = {}
    for d in deps:
        by_group.setdefault(d["group"], []).append(d)
    results = []
    for g in groups:
        ds = by_group.get(g, [])
        view = _group_view(cfg, g, ds)
        checks = [_check_one(cfg, d, chat, test_key, proxy) for d in ds]
        problems = [] if ds else ["group has no deployments"]
        if ds and not view["active_count"]:
            problems.append("no active deployment (all weights 0)")
        results.append({"group": g, "ok": not problems and all(c["status"] == "ok" for c in checks), "problems": problems,
                        "warnings": view["warnings"], "deployments": checks})
    return {"ok": all(r["ok"] for r in results), "chat_mode": chat, "groups": results,
            "note": "Read-only. Chat checks send one tiny request per deployment through the proxy."}
