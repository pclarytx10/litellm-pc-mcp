"""MCP over HTTP (JSON-RPC): the tool registry, argument validation, scope checks and audit of control calls."""
from __future__ import annotations

import json
import math
import sys
import threading
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional

from . import __version__, catalog, control, pool
from .audit import Audit, redact
from .changes import Changer
from .config import Config, ConfigError
from .litellm_api import EngineError, Proxy, ProxyError


class Tool(NamedTuple):
    name: str
    scope: str  # read | control
    fn: Callable[["App", Dict[str, Any]], Any]
    description: str
    properties: Dict[str, Any]
    required: List[str]
    annotations: Dict[str, Any]


def validate(tool: Tool, args: Any) -> Dict[str, Any]:
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    for k in args:
        if k not in tool.properties:
            raise ValueError(f"unknown argument: {k}")
    for k in tool.required:
        if k not in args:
            raise ValueError(f"missing argument: {k}")
    types = {"string": str, "integer": int, "boolean": bool, "number": (int, float), "array": list}
    for k, v in args.items():
        p = tool.properties[k]
        t = p["type"]
        if not isinstance(v, types[t]) or (t in ("integer", "number") and isinstance(v, bool)):
            raise ValueError(f"{k} must be a {t}")
        if "enum" in p and v not in p["enum"]:
            raise ValueError(f"{k} must be one of: " + ", ".join(p["enum"]))
        if t == "number" and not math.isfinite(v):
            raise ValueError(f"{k} must be a finite number")
        if t in ("integer", "number") and not p.get("minimum", -10**9) <= v <= p.get("maximum", 10**9):
            raise ValueError(f"{k} must be between {p.get('minimum')} and {p.get('maximum')}")
        if t == "string" and len(v) > p.get("maxLength", 200):
            raise ValueError(f"{k} is too long")
        if t == "array" and (len(v) > p.get("maxItems", 50) or not all(isinstance(x, str) and len(x) <= 200 for x in v)):
            raise ValueError(f"{k} must be a short list of strings")
    return args


class App:
    def __init__(self, cfg: Config, proxy: Proxy, audit: Audit):
        self.cfg, self.proxy, self.audit = cfg, proxy, audit
        self.changes = Changer(cfg, proxy)
        self._calls: Dict[str, List[float]] = {}
        self._calls_lock = threading.Lock()

    def allow_control(self, token: str) -> bool:
        now = time.monotonic()
        with self._calls_lock:
            recent = [t for t in self._calls.get(token, []) if now - t < 60]
            ok = len(recent) < self.cfg.control_calls_per_minute
            self._calls[token] = recent + [now] if ok else recent
        return ok


def _t(name, fn, desc, props=None, required=None, scope="read", **ann):
    return Tool(name, scope, fn, desc, props or {}, required or [], ann)


def _control(name, fn, desc, props=None, required=None, destructive=False):
    """A tool that changes the pool: control tokens only, audited, and always offers dry_run."""
    props = dict(props or {}, dry_run={"type": "boolean", "description": "Return the plan and change nothing."})
    return _t(name, fn, desc, props, required, scope="control", destructiveHint=destructive)


TOOLS: List[Tool] = [
    _t("get_pool", lambda a, g: pool.get_pool(a.cfg, a.proxy, g.get("group")),
       "The current pool: every model group with its deployments (id, api_base and registered host, configured weight and share, max parallel "
       "requests, timeouts, capability flags, whether it is stored in the database or defined in config.yaml), warnings per group, and a "
       "one-line summary of routing, retry and session-affinity settings. 'managed' says whether this tool may change the group. Weights are "
       "configured values, not live health or traffic.",
       {"group": {"type": "string", "description": "Only this group (model_name)."}}),
    _t("get_deployment", lambda a, g: pool.get_deployment(a.cfg, a.proxy, g["id"]),
       "One deployment in full, with the other deployments in its group. id is model_info.id from get_pool.",
       {"id": {"type": "string"}}, ["id"]),
    _t("list_hosts", lambda a, g: pool.list_hosts(a.cfg, a.proxy),
       "The host registry (the only api_base values this tool may ever point a deployment at), which deployments use each host, "
       "deployments whose api_base is not in the registry, and the groups this tool is allowed to manage."),
    _t("check_pool", lambda a, g: pool.check_pool(a.cfg, a.proxy, g.get("group"), g.get("chat", "active")),
       "Verify without changing anything: each engine is asked directly (/models) whether it serves the model the deployment declares, and, "
       "with a test key configured, one tiny chat pinned to each deployment's id must come back from that deployment. chat: none, active "
       "(deployments with weight above 0, the default) or all (also drained ones). Without group it checks every managed group.",
       {"group": {"type": "string"}, "chat": {"type": "string", "enum": ["none", "active", "all"]}}),
    _t("get_audit_log", lambda a, g: {"entries": a.audit.tail(g.get("limit", 50), g.get("tool"), g.get("token"))},
       "Recent audited calls (control calls and rejected logins), newest first: time, token name, tool, arguments, result.",
       {"limit": {"type": "integer", "minimum": 1, "maximum": 200}, "tool": {"type": "string"}, "token": {"type": "string"}}),
    _control("add_deployment",
             lambda a, g: control.add_deployment(a.cfg, a.changes, {k: v for k, v in g.items() if k != "dry_run"}, g.get("dry_run", False)),
             "Add a deployment to a managed group on a registered host. First checks the engine really serves served_model, then adds, "
             "verifies with a pinned chat and rolls back on failure. weight defaults to 0 (no traffic). The id is host plus group alias, "
             "so a retry does not create a duplicate. Pass the capability flags and token limits the model has; they are not guessed.",
             catalog.PROPERTIES, list(catalog.REQUIRED)),
    _control("set_weight", lambda a, g: control.set_weight(a.cfg, a.changes, g["id"], g["weight"], g.get("dry_run", False)),
             "Change a deployment's routing weight, then verify it (if above 0). Refuses to leave every deployment in the group at 0.",
             {"id": {"type": "string"}, "weight": catalog.PROPERTIES["weight"]}, ["id", "weight"]),
    _control("drain", lambda a, g: control.drain(a.cfg, a.changes, g["id"], g.get("dry_run", False)),
             "Set weight to 0 and remember the old weight for restore. Requests in flight are not interrupted and are not reported. "
             "Refuses to leave every deployment in the group at 0.", {"id": {"type": "string"}}, ["id"]),
    _control("restore", lambda a, g: control.restore(a.cfg, a.changes, g["id"], g.get("dry_run", False)),
             "Give a drained deployment its previous weight back, and verify it.", {"id": {"type": "string"}}, ["id"]),
    _control("remove_deployment",
             lambda a, g: control.remove_deployment(a.cfg, a.changes, g["id"], g.get("confirm_outage", False), g.get("dry_run", False)),
             "Remove a deployment from a managed group (a backup is taken first). Refuses to remove the last one, or the only one "
             "with weight above 0, unless confirm_outage is true, which takes the group down.",
             {"id": {"type": "string"}, "confirm_outage": {"type": "boolean"}}, ["id"], destructive=True),
    _control("restore_backup", lambda a, g: a.changes.restore_backup(g["backup"], g["ids"], g.get("dry_run", False)),
             "Put only the named deployments back to how they were in a backup taken before an earlier change. Refuses if any of them "
             "changed since this tool last wrote it. The result's ok is false if the restore failed; read 'rollback'.",
             {"backup": {"type": "string", "description": "Backup name, as returned by the change."},
              "ids": {"type": "array", "items": {"type": "string"}, "description": "Deployment ids to restore."}},
             ["backup", "ids"], destructive=True),
]
TOOLS_BY_NAME = {t.name: t for t in TOOLS}

INSTRUCTIONS = (
    "Manage which engines and models are in a LiteLLM proxy's pools. Changes (add_deployment, set_weight, drain, restore, remove_deployment, restore_backup) need a control token; use dry_run first. Look at the pool (get_pool), one deployment "
    "(get_deployment), the host registry (list_hosts) and verify it (check_pool). Weights are configured values; for live health and traffic "
    "use hermes-stats-dash. Deployment ids (model_info.id) are the stable names for deployments. Never ask for or expect credentials: none "
    "are ever returned.")


def _tool_list(scope: str) -> List[Dict[str, Any]]:
    out = []
    for t in TOOLS:
        if t.scope == "control" and scope != "control":
            continue
        out.append({"name": t.name, "description": t.description,
                    "inputSchema": {"type": "object", "properties": t.properties, "required": t.required, "additionalProperties": False},
                    "annotations": {"readOnlyHint": t.scope == "read", **t.annotations}})
    return out


def handle(app: App, msg: Any, token_name: str, scope: str) -> Optional[Dict[str, Any]]:
    """One JSON-RPC message -> response dict, or None for a notification."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None

    def ok(r):
        return {"jsonrpc": "2.0", "id": mid, "result": r}

    def err(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion", "2025-03-26") if isinstance(params, dict) else "2025-03-26",
                   "capabilities": {"tools": {}}, "serverInfo": {"name": "litellm-pc-mcp", "version": __version__},
                   "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": _tool_list(scope)})
    if method == "tools/call":
        if not isinstance(params, dict):
            return err(-32602, "invalid params")
        name, args = params.get("name"), params.get("arguments") or {}
        tool = TOOLS_BY_NAME.get(name) if isinstance(name, str) else None
        if tool is None:
            return err(-32602, "unknown tool")
        if tool.scope == "control" and scope != "control":
            app.audit.write(token=token_name, tool=name, args=redact(args), result="denied: read-only token")
            return err(-32602, "this token is read-only")
        if tool.scope == "control" and not app.allow_control(token_name):
            app.audit.write(token=token_name, tool=name, args=redact(args), result="denied: rate limit")
            return err(-32000, "too many control calls; wait a minute")
        bad, res = False, None
        try:
            res = tool.fn(app, validate(tool, args))
        except ValueError as e:
            bad, res = True, {"error": str(e)}
        except (ProxyError, EngineError, ConfigError) as e:
            bad, res = True, {"error": str(e)}
        except Exception as e:  # never leak internals; the type name is enough to find it in the service log
            print(f"tool {name} failed: {type(e).__name__}", file=sys.stderr)
            bad, res = True, {"error": "internal error"}
        if tool.scope == "control":
            app.audit.write(token=token_name, tool=name, args=redact(args), result="error: " + res["error"] if bad else
                            "failed: " + str(res.get("error")) if isinstance(res, dict) and res.get("ok") is False else "ok")
        return ok({"content": [{"type": "text", "text": json.dumps(res, indent=1, default=str)}], "isError": bad})
    return err(-32601, "method not found")
