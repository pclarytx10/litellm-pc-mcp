"""Every change to the pool goes through Changer.run: one at a time, backed up, verified, and rolled back if it fails.

Rollback is scoped: it touches only the deployments the call touched, and only while they still look the way the call
left them. If someone else has changed one, nothing is overwritten and the difference is reported."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional

from . import catalog, impact, pool
from .config import Config, ConfigError, read_secret
from .litellm_api import Proxy, ProxyError

# Never written to a backup or sent back to the proxy: backend keys come from the host registry.
_CREDENTIALS = {"api_key", "aws_access_key_id", "aws_secret_access_key", "aws_session_token", "azure_ad_token", "client_secret",
                "vertex_credentials", "headers", "extra_headers"}
# /model/info pads model_info with the proxy's cost-map data; keep only what was configured by hand.
_INFO_KEEP = ("id", "mode", "base_model") + catalog.LIMITS
_BACKUP_NAME = re.compile(r"\d{8}T\d{6}\.\d{6}Z\.json")

Snap = Optional[Dict[str, Any]]  # a deployment's restorable state; None means it does not exist


def snapshot(entry: Optional[Dict[str, Any]]) -> Snap:
    if entry is None:
        return None
    lp = {k: v for k, v in (entry.get("litellm_params") or {}).items() if k not in _CREDENTIALS and v is not None}
    mi = {k: v for k, v in (entry.get("model_info") or {}).items()
          if v is not None and (k in _INFO_KEEP or (k.startswith("supports_") and v))}
    return {"model_name": entry.get("model_name"), "litellm_params": lp, "model_info": mi}


def find(entries: List[Dict[str, Any]], dep_id: str) -> Optional[Dict[str, Any]]:
    same = [m for m in entries if (m.get("model_info") or {}).get("id") == dep_id]
    return next((m for m in same if m["model_info"].get("db_model")), same[0] if same else None)


def matches(snap: Snap, expect: Snap) -> bool:
    """expect may be partial: only what it names is compared. None means the deployment must be gone."""
    if expect is None or snap is None:
        return snap is None and expect is None
    if expect.get("model_name") is not None and snap["model_name"] != expect["model_name"]:
        return False
    return all(snap[part].get(k) == v for part in ("litellm_params", "model_info") for k, v in expect.get(part, {}).items())


def differing(a: Snap, b: Snap) -> List[str]:
    """Field names only; values stay out of reports."""
    if a is None or b is None:
        return [] if a is b else ["exists" if a else "removed"]
    out = ["model_name"] if a["model_name"] != b["model_name"] else []
    for part in ("litellm_params", "model_info"):
        out += sorted(k for k in set(a[part]) | set(b[part]) if a[part].get(k) != b[part].get(k))
    return out


def _write_private(path: str, data: Any, exclusive: bool = False) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    target = path if exclusive else path + ".tmp"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC), 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    if not exclusive:
        os.replace(target, path)


class Plan(NamedTuple):
    write: Optional[Callable[[], None]]  # None: already in the wanted state
    expect: Dict[str, Snap]   # touched id -> what it must look like afterwards (partial is fine)
    verify: List[str]         # ids that must serve after the change (engine check and pinned chat)
    actions: List[str]        # what will happen, for dry_run
    info: Optional[Dict[str, Any]] = None  # added to the result


class Changer:
    def __init__(self, cfg: Config, proxy: Proxy):
        self.cfg, self.proxy = cfg, proxy
        self._lock = threading.Lock()  # covers this process only; the state check covers other writers
        self._deleted: set = set()     # ids the current call deleted, so a half-done re-create is known to be ours
        self._state_path = os.path.join(cfg.state_dir, "last_written.json")
        self._drained_path = os.path.join(cfg.state_dir, "drained.json")

    # -- backups and what this tool last wrote

    def backup(self, entries: List[Dict[str, Any]]) -> str:
        now = time.time()
        name = time.strftime("%Y%m%dT%H%M%S", time.gmtime(now)) + ".%06dZ.json" % (now % 1 * 1_000_000)
        deps = [dict(snapshot(m), db_model=bool((m.get("model_info") or {}).get("db_model"))) for m in entries]
        _write_private(os.path.join(self.cfg.backup_dir, name), {"deployments": deps}, exclusive=True)
        return name

    def read_backup(self, name: str) -> List[Dict[str, Any]]:
        if not _BACKUP_NAME.fullmatch(name):
            raise ValueError("not a backup name")
        try:
            with open(os.path.join(self.cfg.backup_dir, name)) as f:
                return json.load(f)["deployments"]
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError("no such backup, or it cannot be read")

    def last_written(self) -> Dict[str, Snap]:
        return self._read_state(self._state_path)

    def drained(self) -> Dict[str, float]:
        """id -> the weight it had before drain."""
        return self._read_state(self._drained_path)

    def remember_drained(self, dep_id: str, weight: float) -> None:
        _write_private(self._drained_path, dict(self.drained(), **{dep_id: weight}))

    def forget_drained(self, dep_id: str) -> None:
        d = self.drained()
        if d.pop(dep_id, None) is not None:
            _write_private(self._drained_path, d)

    @staticmethod
    def _read_state(path: str) -> Dict[str, Any]:
        try:
            with open(path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise ConfigError(f"{os.path.basename(path)} cannot be read")

    def _record(self, states: Dict[str, Snap]) -> None:
        _write_private(self._state_path, dict(self.last_written(), **states))

    # -- writing one deployment to a wanted state

    def _api_key(self, snap: Dict[str, Any]) -> str:
        host = self.cfg.host_for_base(snap["litellm_params"].get("api_base"))
        if host is None:
            raise ValueError("cannot restore a deployment whose api_base is not in the host registry")
        return read_secret(host.api_key_file) if host.api_key_file else catalog.NO_KEY

    def apply(self, dep_id: str, current: Snap, target: Snap) -> None:
        """Update in place when that can produce target; otherwise delete and re-create."""
        if current == target:
            return
        if target is None:
            return self._delete(dep_id)
        create = dict(target, litellm_params=dict(target["litellm_params"], api_key=self._api_key(target)))
        if current is not None:
            old, new = current["litellm_params"], target["litellm_params"]
            # an update merges: it cannot unset a parameter, move groups or change model_info
            if set(old) <= set(new) and current["model_name"] == target["model_name"] and current["model_info"] == target["model_info"]:
                return self.proxy.model_update(dep_id, {k: v for k, v in new.items() if old.get(k) != v})
            self._delete(dep_id)
        self.proxy.model_new(create["model_name"], create["litellm_params"], create["model_info"])

    def _delete(self, dep_id: str) -> None:
        self.proxy.model_delete(dep_id)
        self._deleted.add(dep_id)

    # -- the guarded change

    def _states(self, ids) -> Dict[str, Snap]:
        entries = self.proxy.model_info()
        return {i: snapshot(find(entries, i)) for i in ids}

    def _wait(self, expect: Dict[str, Snap]):
        """Poll until the proxy lists the expected state. -> (matched, last states seen)"""
        end = time.time() + self.cfg.verify_timeout
        while True:
            seen = self._states(expect)
            if all(matches(seen[i], e) for i, e in expect.items()):
                return True, seen
            if time.time() >= end:
                return False, seen
            time.sleep(0.2)

    def verify(self, ids: List[str]) -> Dict[str, Any]:
        """status: ok | not confirmed (no test key, so no pinned chat) | failed."""
        if not ids:
            return {"status": "ok", "checks": []}
        test_key = read_secret(self.cfg.test_key_file) if self.cfg.test_key_file else None
        end = time.time() + self.cfg.verify_timeout
        while True:
            entries = self.proxy.model_info()
            checks = []
            for i in ids:
                m = find(entries, i)
                if m is None:
                    checks.append({"id": i, "status": "fail", "problems": ["the proxy does not list it"]})
                else:
                    checks.append(pool._check_one(self.cfg, pool.clean_deployment(self.cfg, m), "all", test_key, self.proxy))
            if all(c["status"] == "ok" for c in checks):
                return {"status": "ok" if test_key else "not confirmed", "checks": checks}
            if time.time() >= end:
                return {"status": "failed", "checks": checks}
            time.sleep(1)

    def run(self, plan_fn: Callable[[List[Dict[str, Any]]], Plan], dry_run: bool = False) -> Dict[str, Any]:
        """plan_fn gets the current /model/info under the lock and returns the Plan (or raises ValueError to refuse)."""
        if not self._lock.acquire(blocking=False):
            raise ValueError("another change is in progress")
        try:
            entries = self.proxy.model_info()
            plan = plan_fn(entries)
            info = plan.info or {}
            if plan.write is None:
                return dict(info, ok=True, unchanged=True, actions=plan.actions, dry_run=dry_run, post_swap_checklist=[])
            info = dict(info, **impact.describe(self.proxy, entries, plan.expect))
            before = {}
            for i, expect in plan.expect.items():
                m = find(entries, i)
                before[i] = snapshot(m)
                for s in (before[i], expect):
                    if s is not None and s.get("model_name") is not None and s["model_name"] not in self.cfg.groups:
                        raise ValueError("group is not in this tool's allow-list")
                if m is not None:
                    if not m["model_info"].get("db_model"):
                        raise ValueError(f"{i} is defined in config.yaml and cannot be changed through the API")
                    self._api_key(before[i])  # refuse up front what could not be rolled back
            if dry_run:
                return dict(info, ok=True, dry_run=True, actions=plan.actions)
            if plan.verify and self.cfg.test_key_file:
                read_secret(self.cfg.test_key_file)
            out: Dict[str, Any] = dict(info, ok=False, actions=plan.actions, backup=self.backup(entries))
            after, error = None, None
            self._deleted = set()
            try:
                plan.write()
                seen_all, seen = self._wait(plan.expect)
                if seen_all:
                    after = seen
                    self._record(after)
                    out["verification"] = self.verify(plan.verify)
                    if out["verification"]["status"] == "failed":
                        error = "verification failed"
                else:
                    error = f"the change did not show up within {self.cfg.verify_timeout:g}s"
            except (ProxyError, ConfigError) as e:
                error = str(e)
            if error is None:
                return dict(out, ok=True)
            out["error"] = error
            out["rollback"] = self._rollback(plan, before, after)
            return out
        finally:
            self._lock.release()

    def _rollback(self, plan: Plan, before: Dict[str, Snap], after: Optional[Dict[str, Snap]]) -> Dict[str, Any]:
        try:
            cur = self._states(before)
            changed = [i for i in before if cur[i] != before[i]]
            if not changed:
                return {"status": "nothing to undo",
                        "note": "the proxy shows no change; if the write outcome was unknown it may still arrive, so check get_pool"}
            # "ours": exactly what was read back after the write, or (no read-back) what the write meant to produce
            conflicts = {i: differing(cur[i], after[i] if after else plan.expect[i]) for i in changed
                         if not (cur[i] == after[i] if after else
                                 matches(cur[i], plan.expect[i]) or (cur[i] is None and i in self._deleted))}
            if conflicts:
                return {"status": "stopped",
                        "note": "someone else changed these after this call wrote them; nothing was overwritten",
                        "differences": conflicts}
            for i in sorted(changed, key=lambda i: before[i] is None):  # put deployments back before removing any
                self.apply(i, cur[i], before[i])
            restored, seen = self._wait(before)
            if not restored:
                return {"status": "failed", "note": "the previous state did not show up; restore from the backup by hand"}
            self._record(seen)
            served = [i for i in plan.verify if before.get(i) is not None]
            return {"status": "done", "restored": changed, "verification": self.verify(served)["status"]}
        except (ProxyError, ConfigError, ValueError) as e:
            return {"status": "failed", "note": f"{e}; restore from the backup by hand"}

    # -- restore from a named backup

    def restore_backup(self, name: str, ids: List[str], dry_run: bool = False) -> Dict[str, Any]:
        saved = {d["model_info"].get("id"): d for d in self.read_backup(name)}
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise ValueError("name at least one deployment id")

        def plan(entries):
            written = self.last_written()
            current, target = {}, {}
            for i in ids:
                current[i] = snapshot(find(entries, i))
                target[i] = {k: v for k, v in saved[i].items() if k != "db_model"} if i in saved else None
                if i not in written:
                    raise ValueError(f"{i}: this tool never wrote it, so there is nothing of its own to undo")
                if current[i] != written[i]:
                    raise ValueError(f"{i}: changed since this tool last wrote it ({', '.join(differing(current[i], written[i]))}); "
                                     "not overwriting")
            todo = [i for i in ids if current[i] != target[i]]
            actions = [f"{i}: " + ("remove" if target[i] is None else "re-create" if current[i] is None else
                                   "revert " + ", ".join(differing(current[i], target[i]))) for i in todo]

            def write():
                for i in sorted(todo, key=lambda i: target[i] is None):
                    self.apply(i, current[i], target[i])

            serving = [i for i in todo if target[i] and target[i]["litellm_params"].get("weight") != 0]
            return Plan(write, {i: target[i] for i in ids}, serving, actions)

        return self.run(plan, dry_run)
