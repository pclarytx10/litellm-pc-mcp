"""The control tools. Each one only builds a Plan; changes.Changer does the backup, write, verification and rollback."""
from __future__ import annotations

from typing import Any, Dict, List

from . import catalog
from .changes import Changer, Plan, differing, find, snapshot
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
