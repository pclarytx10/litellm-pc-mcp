"""Configuration: where the proxy is, and which hosts and groups this tool may touch."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,40}")


class ConfigError(Exception):
    pass


def norm_base(url: str) -> str:
    return url.strip().rstrip("/")


@dataclass(frozen=True)
class Host:
    name: str
    api_base: str
    note: str = ""
    api_key_file: Optional[str] = None  # only for engines that check a key; never returned by any tool


@dataclass
class Config:
    litellm_url: str
    admin_key_file: str
    state_dir: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 8091
    test_key_file: Optional[str] = None
    hosts: Dict[str, Host] = field(default_factory=dict)
    groups: List[str] = field(default_factory=list)
    group_aliases: Dict[str, str] = field(default_factory=dict)  # short name used in new deployment ids: <host>-<alias>
    engine_timeout: float = 5.0
    proxy_timeout: float = 15.0
    chat_timeout: float = 60.0
    control_calls_per_minute: int = 20  # per token, dry runs included
    verify_timeout: float = 30.0  # how long a change may take to show up, and to pass its checks

    @property
    def tokens_path(self) -> str:
        return os.path.join(self.state_dir, "tokens.json")

    @property
    def audit_path(self) -> str:
        return os.path.join(self.state_dir, "audit.jsonl")

    @property
    def backup_dir(self) -> str:
        return os.path.join(self.state_dir, "backups")

    def host_for_base(self, api_base: Optional[str]) -> Optional[Host]:
        if not api_base:
            return None
        b = norm_base(api_base)
        for h in self.hosts.values():
            if h.api_base == b:
                return h
        return None


_KEYS = {"litellm_url", "admin_key_file", "state_dir", "listen_host", "listen_port", "test_key_file", "hosts", "groups",
         "group_aliases", "engine_timeout", "proxy_timeout", "chat_timeout", "verify_timeout", "control_calls_per_minute"}
_HOST_KEYS = {"api_base", "note", "api_key_file"}


def _path(p: str) -> str:
    return os.path.abspath(os.path.expanduser(p))


def _url(v, what: str) -> str:
    if not isinstance(v, str) or not re.match(r"https?://[^\s/]+", v):
        raise ConfigError(f"{what} must be an http:// or https:// URL")
    return norm_base(v)


def parse(raw: dict) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    unknown = sorted(set(raw) - _KEYS)
    if unknown:
        raise ConfigError("unknown config key(s): " + ", ".join(unknown))
    for k in ("litellm_url", "admin_key_file"):
        if k not in raw:
            raise ConfigError(f"missing config key: {k}")
    hosts: Dict[str, Host] = {}
    seen_bases: Dict[str, str] = {}
    if not isinstance(raw.get("hosts", {}), dict):
        raise ConfigError("hosts must be an object of name -> {api_base, note}")
    for name, h in (raw.get("hosts") or {}).items():
        if not NAME_RE.fullmatch(name):
            raise ConfigError(f"host name {name!r}: lowercase letters, digits, . _ - only")
        if not isinstance(h, dict) or "api_base" not in h:
            raise ConfigError(f"host {name}: needs an api_base")
        extra = sorted(set(h) - _HOST_KEYS)
        if extra:
            raise ConfigError(f"host {name}: unknown key(s): " + ", ".join(extra))
        base = _url(h["api_base"], f"host {name} api_base")
        if base in seen_bases:
            raise ConfigError(f"hosts {seen_bases[base]} and {name} have the same api_base")
        seen_bases[base] = name
        akf = h.get("api_key_file")
        hosts[name] = Host(name, base, str(h.get("note", ""))[:200], _path(akf) if akf else None)
    groups = raw.get("groups", [])
    if not isinstance(groups, list) or not all(isinstance(g, str) and g for g in groups):
        raise ConfigError("groups must be a list of group (model_name) strings")
    aliases = raw.get("group_aliases", {})
    if not isinstance(aliases, dict) or not all(isinstance(v, str) and NAME_RE.fullmatch(v) for v in aliases.values()):
        raise ConfigError("group_aliases must map a group to a short name (lowercase letters, digits, . _ -)")
    if set(aliases) - set(groups):
        raise ConfigError("group_aliases names a group that is not in groups")
    if len({aliases.get(g, g) for g in groups}) != len(set(groups)):
        raise ConfigError("two groups have the same alias")
    port = raw.get("listen_port", 8091)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ConfigError("listen_port must be 1-65535")
    nums = {}
    for k, d in (("engine_timeout", 5.0), ("proxy_timeout", 15.0), ("chat_timeout", 60.0), ("verify_timeout", 30.0)):
        v = raw.get(k, d)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 3600:
            raise ConfigError(f"{k} must be a number of seconds, greater than 0 and at most 3600")
        nums[k] = float(v)
    rate = raw.get("control_calls_per_minute", 20)
    if not isinstance(rate, int) or isinstance(rate, bool) or not 1 <= rate <= 600:
        raise ConfigError("control_calls_per_minute must be 1-600")
    tkf = raw.get("test_key_file")
    return Config(
        litellm_url=_url(raw["litellm_url"], "litellm_url"),
        admin_key_file=_path(raw["admin_key_file"]),
        state_dir=_path(raw.get("state_dir", "~/litellm-pc-mcp")),
        listen_host=str(raw.get("listen_host", "127.0.0.1")),
        listen_port=port,
        test_key_file=_path(tkf) if tkf else None,
        hosts=hosts,
        groups=list(dict.fromkeys(groups)),
        group_aliases=dict(aliases),
        control_calls_per_minute=rate,
        **nums,
    )


def load(path: str) -> Config:
    try:
        with open(_path(path)) as f:
            raw = json.load(f)
    except OSError as e:
        raise ConfigError(f"cannot read config: {e.strerror}")
    except ValueError as e:
        raise ConfigError(f"config is not valid JSON: {e}")
    return parse(raw)


def read_secret(path: str) -> str:
    """Read a key file. Refuses one that group or others can read. The value is never logged or returned by a tool."""
    name = os.path.basename(path)
    try:
        st = os.stat(path)
    except OSError:
        raise ConfigError(f"key file {name} is missing or unreadable")
    if st.st_mode & 0o077:
        raise ConfigError(f"key file {name} must not be readable by group or others (chmod 600)")
    with open(path) as f:
        v = f.read().strip()
    if not v:
        raise ConfigError(f"key file {name} is empty")
    return v
