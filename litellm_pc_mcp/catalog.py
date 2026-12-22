"""The only settings a control tool may put on a deployment, each typed and limited, and the request built from them.

Nothing else reaches the proxy: api_base and the backend key come from the host registry, the group from the allow-list,
and the deployment id is derived from host and group (or its alias), so it stays the same when a host switches model."""
from __future__ import annotations

import math
import re
from typing import Any, Dict

from .config import Config, read_secret

# Engines that check no key still need some value, or LiteLLM's OpenAI client refuses to call them.
NO_KEY = "none"
_SERVED = re.compile(r"[A-Za-z0-9/][A-Za-z0-9._:/@+-]{0,199}")

FLAGS = ("supports_reasoning", "supports_function_calling", "supports_vision")
LIMITS = ("max_input_tokens", "max_output_tokens")  # model_info; pre-call checks use them to route
PARAMS = ("weight", "max_parallel_requests", "timeout", "stream_timeout")  # copied into litellm_params

# JSON-schema properties, shared with the control tools' input schemas.
PROPERTIES: Dict[str, Dict[str, Any]] = {
    "group": {"type": "string", "description": "Model group (model_name); must be in the allow-list."},
    "host": {"type": "string", "description": "Host name from the registry (list_hosts)."},
    "served_model": {"type": "string", "description": "Model id exactly as the engine reports it on /models."},
    "weight": {"type": "number", "minimum": 0, "maximum": 100, "description": "Routing weight; 0 is drained."},
    "max_parallel_requests": {"type": "integer", "minimum": 1, "maximum": 1000},
    "timeout": {"type": "number", "minimum": 1, "maximum": 7200, "description": "Seconds."},
    "stream_timeout": {"type": "number", "minimum": 1, "maximum": 7200, "description": "Seconds."},
    **{n: {"type": "integer", "minimum": 1, "maximum": 10_000_000} for n in LIMITS},
    **{f: {"type": "boolean"} for f in FLAGS},
}
REQUIRED = ("group", "host", "served_model")


def check(name: str, value: Any) -> Any:
    """One value against the catalog. Raises ValueError; returns the value."""
    p = PROPERTIES.get(name)
    if p is None:
        raise ValueError(f"unknown setting: {name}")
    types = {"string": str, "integer": int, "boolean": bool, "number": (int, float)}
    if not isinstance(value, types[p["type"]]) or (p["type"] != "boolean" and isinstance(value, bool)):
        raise ValueError(f"{name} must be a {p['type']}")
    if p["type"] in ("integer", "number"):
        if not math.isfinite(value) or not p["minimum"] <= value <= p["maximum"]:
            raise ValueError(f"{name} must be between {p['minimum']} and {p['maximum']}")
    return value


def check_group(cfg: Config, group: str) -> str:
    if group not in cfg.groups:
        raise ValueError("group is not in this tool's allow-list")
    return group


def validate(cfg: Config, settings: Dict[str, Any]) -> Dict[str, Any]:
    """The settings for a new deployment, checked. weight defaults to 0, so an add takes no traffic until asked to."""
    s = {k: check(k, v) for k, v in settings.items()}
    for k in REQUIRED:
        if k not in s:
            raise ValueError(f"missing setting: {k}")
    check_group(cfg, s["group"])
    if s["host"] not in cfg.hosts:
        raise ValueError("host is not in the registry")
    if not _SERVED.fullmatch(s["served_model"]):
        raise ValueError("served_model has characters that are not allowed")
    s.setdefault("weight", 0)
    return s


def deployment_id(cfg: Config, host: str, group: str) -> str:
    return f"{host}-{cfg.group_aliases.get(group, group)}"


def new_deployment(cfg: Config, settings: Dict[str, Any]) -> Dict[str, Any]:
    """Keyword arguments for Proxy.model_new. Holds the backend key: pass it on, never return or log it."""
    s = validate(cfg, settings)
    host = cfg.hosts[s["host"]]
    params = {"model": "openai/" + s["served_model"], "custom_llm_provider": "openai", "api_base": host.api_base,
              "api_key": read_secret(host.api_key_file) if host.api_key_file else NO_KEY}
    params.update({k: s[k] for k in PARAMS if k in s})
    info = {"id": deployment_id(cfg, host.name, s["group"])}
    info.update({k: s[k] for k in LIMITS + FLAGS if k in s})
    return {"model_name": s["group"], "litellm_params": params, "model_info": info}
