"""Thin clients for the LiteLLM proxy and for an inference engine's OpenAI-compatible endpoint (standard library only)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from .config import Config, Host, read_secret

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never go through an environment proxy


class ProxyError(Exception):
    """The proxy could not be reached or refused. The message never contains a key."""

    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind


class EngineError(Exception):
    pass


def _http(method: str, url: str, headers: Dict[str, str], body: Any, timeout: float) -> Tuple[int, Dict[str, str], bytes]:
    data = json.dumps(body).encode() if body is not None else None
    h = dict(headers)
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read(65536)
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        raise ConnectionError(type(reason).__name__ if not isinstance(reason, str) else reason)


class Proxy:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _call(self, method: str, path: str, body: Any = None, key: Optional[str] = None, timeout: Optional[float] = None):
        key = key or read_secret(self.cfg.admin_key_file)
        try:
            status, headers, raw = _http(method, self.cfg.litellm_url + path, {"Authorization": "Bearer " + key}, body,
                                         timeout or self.cfg.proxy_timeout)
        except ConnectionError as e:
            raise ProxyError("unreachable", f"cannot reach the LiteLLM proxy ({e})")
        if status in (401, 403):
            raise ProxyError("auth", f"the proxy rejected the credential for {path} (HTTP {status})")
        if status >= 400:
            raise ProxyError("http", f"{method} {path} failed with HTTP {status}")
        try:
            return headers, json.loads(raw or b"null")
        except ValueError:
            raise ProxyError("bad_response", f"{path} did not return JSON")

    def model_info(self) -> List[Dict[str, Any]]:
        _, d = self._call("GET", "/model/info")
        if not isinstance(d, dict) or not isinstance(d.get("data"), list):
            raise ProxyError("bad_response", "/model/info has an unexpected shape")
        return [m for m in d["data"] if isinstance(m, dict)]

    # Model management: database-stored deployments only (the proxy refuses entries defined in config.yaml). Request bodies
    # carry backend keys and replies may carry (encrypted) parameters, so neither is ever returned or put in an error.
    # An "unreachable" error on a write means the outcome is unknown: re-read the pool before retrying.
    def model_new(self, model_name: str, litellm_params: Dict[str, Any], model_info: Dict[str, Any]) -> None:
        self._call("POST", "/model/new", {"model_name": model_name, "litellm_params": litellm_params, "model_info": model_info})

    def model_update(self, dep_id: str, litellm_params: Dict[str, Any]) -> None:
        self._call("POST", "/model/update", {"model_info": {"id": dep_id}, "litellm_params": litellm_params})

    def model_delete(self, dep_id: str) -> None:
        self._call("POST", "/model/delete", {"id": dep_id})

    def router_settings(self) -> Dict[str, Any]:
        """Best effort: the routing and retry settings in effect. An empty dict if the proxy does not say."""
        try:
            _, d = self._call("GET", "/router/settings")
        except ProxyError:
            return {}
        cur = d.get("current_values") if isinstance(d, dict) else None
        return cur if isinstance(cur, dict) else {}

    def readiness(self) -> Dict[str, Any]:
        _, d = self._call("GET", "/health/readiness")
        return d if isinstance(d, dict) else {}

    def chat(self, model: str, key: str, max_tokens: int = 8) -> Dict[str, Any]:
        """One tiny chat through the proxy with the test key. Returns status, serving deployment id (header) and seconds; never the reply."""
        t = time.time()
        try:
            status, headers, raw = _http("POST", self.cfg.litellm_url + "/v1/chat/completions",
                                         {"Authorization": "Bearer " + key},
                                         {"model": model, "messages": [{"role": "user", "content": "Say OK"}], "max_tokens": max_tokens},
                                         self.cfg.chat_timeout)
        except ConnectionError as e:
            return {"ok": False, "status": None, "error": f"no answer ({e})", "seconds": round(time.time() - t, 2)}
        out = {"ok": status == 200, "status": status, "served_by": headers.get("x-litellm-model-id"), "seconds": round(time.time() - t, 2)}
        if status != 200:
            out["error"] = f"HTTP {status}"
        return out


def engine_models(api_base: str, host: Optional[Host], timeout: float) -> List[str]:
    """Ask an engine directly which model ids it serves (GET <api_base>/models)."""
    headers = {}
    if host and host.api_key_file:
        headers["Authorization"] = "Bearer " + read_secret(host.api_key_file)
    try:
        status, _, raw = _http("GET", api_base.rstrip("/") + "/models", headers, None, timeout)
    except ConnectionError as e:
        raise EngineError(f"engine not reachable ({e})")
    if status != 200:
        raise EngineError(f"engine answered HTTP {status}")
    try:
        data = json.loads(raw)["data"]
        return [m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)]
    except (ValueError, KeyError, TypeError):
        raise EngineError("engine /models has an unexpected shape")
