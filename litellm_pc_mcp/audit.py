"""Append-only JSON-lines audit log. Credential-shaped values are redacted before anything is written."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

_SECRET = re.compile(r"(key|secret|token|password|authorization|credential)", re.I)
MAX_STR = 500
# Top-level fields this tool writes itself: the token's *name* is not a credential, so these skip the key-name check
# (their values are still truncated, and anything nested inside them is still redacted by key name).
SAFE_FIELDS = {"token", "tool", "event", "ip", "locked_out", "args", "result"}


def redact(v: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "<deep>"
    if isinstance(v, dict):
        return {str(k): ("<redacted>" if _SECRET.search(str(k)) else redact(x, depth + 1)) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [redact(x, depth + 1) for x in v[:50]]
    if isinstance(v, str):
        return v if len(v) <= MAX_STR else v[:MAX_STR] + "..."
    return v


class Audit:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    def write(self, **fields: Any) -> None:
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        for k, v in fields.items():
            entry[k] = redact(v) if k in SAFE_FIELDS else redact({k: v})[k]
        line = json.dumps(entry, default=str, separators=(",", ":"))
        with self._lock:
            os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
            new = not os.path.exists(self.path)
            with open(self.path, "a") as f:
                f.write(line + "\n")
            if new:
                os.chmod(self.path, 0o600)

    def tail(self, limit: int = 50, tool: Optional[str] = None, token: Optional[str] = None) -> List[Dict[str, Any]]:
        try:
            with open(self.path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 1_000_000))
                lines = f.read().decode(errors="replace").splitlines()
        except OSError:
            return []
        out: List[Dict[str, Any]] = []
        for ln in reversed(lines):
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if tool and e.get("tool") != tool:
                continue
            if token and e.get("token") != token:
                continue
            out.append(e)
            if len(out) >= limit:
                break
        return out
