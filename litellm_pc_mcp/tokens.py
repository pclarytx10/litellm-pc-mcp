"""Access tokens: scoped read or control, stored hashed, shown once. Failed attempts from one address are rate limited."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from typing import Dict, Optional, Tuple

NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,40}")
SCOPES = ("read", "control")
FAIL_LIMIT, FAIL_WINDOW = 10, 300


class TokenStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._fails: Dict[str, list] = {}

    def _load(self) -> Dict[str, dict]:
        try:
            with open(self.path) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, t: Dict[str, dict]) -> None:
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(t, f, indent=1)
        os.replace(tmp, self.path)

    def make(self, name: str, scope: str) -> str:
        if scope not in SCOPES:
            raise ValueError("scope must be read or control")
        with self._lock:
            t = self._load()
            if not NAME_RE.fullmatch(name) or name in t:
                raise ValueError("name: lowercase letters, digits, . _ - (and not already used)")
            tok = "lpm_" + secrets.token_urlsafe(32)
            t[name] = {"hash": hashlib.sha256(tok.encode()).hexdigest(), "scope": scope, "created": time.strftime("%F %T")}
            self._save(t)
        return tok

    def revoke(self, name: str) -> None:
        with self._lock:
            t = self._load()
            if t.pop(name, None) is None:
                raise ValueError("no such token")
            self._save(t)

    def list(self) -> Dict[str, dict]:
        return {k: {"scope": v.get("scope"), "created": v.get("created")} for k, v in self._load().items()}

    def check(self, header: Optional[str], ip: str) -> Optional[Tuple[str, str]]:
        """-> (name, scope), or None. Too many failures from one address lock it out for a few minutes."""
        now = time.time()
        with self._lock:
            recent = [x for x in self._fails.get(ip, []) if now - x < FAIL_WINDOW]
            self._fails[ip] = recent
            if len(recent) >= FAIL_LIMIT:
                return None
        h = header or ""
        if h.lower().startswith("bearer "):
            digest = hashlib.sha256(h[7:].strip().encode()).hexdigest()
            found = None
            for name, v in self._load().items():  # compare against every entry: no early exit on a match
                if hmac.compare_digest(digest, str(v.get("hash", ""))):
                    found = (name, v.get("scope", "read"))
            if found:
                return found
        with self._lock:
            self._fails.setdefault(ip, []).append(now)
        return None

    def locked_out(self, ip: str) -> bool:
        now = time.time()
        with self._lock:
            return len([x for x in self._fails.get(ip, []) if now - x < FAIL_WINDOW]) >= FAIL_LIMIT
