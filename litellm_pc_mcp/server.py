"""HTTP front end: POST /mcp (bearer token), GET /health. Also the token commands."""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import __version__
from .audit import Audit
from .config import Config, ConfigError, load, read_secret
from .litellm_api import Proxy
from .mcp import App, handle
from .tokens import TokenStore

MAX_BODY = 65536


class Service:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tokens = TokenStore(cfg.tokens_path)
        self.audit = Audit(cfg.audit_path)
        self.app = App(cfg, Proxy(cfg), self.audit)


def make_handler(svc: Service):
    class H(BaseHTTPRequestHandler):
        server_version = "litellm-pc-mcp"

        def _ip(self) -> str:
            """Behind a local reverse proxy every request comes from loopback; trust X-Forwarded-For only from there."""
            peer = self.client_address[0]
            xff = self.headers.get("X-Forwarded-For", "")
            return xff.split(",")[0].strip() if peer in ("127.0.0.1", "::1") and xff else peer

        def _send(self, code: int, body: Any, ctype: str = "application/json", headers=()) -> None:
            raw = body if isinstance(body, bytes) else (json.dumps(body) if not isinstance(body, str) else body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/health":
                return self._send(200, {"ok": True, "version": __version__})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/mcp":
                return self._send(404, {"error": "not found"})
            ip = self._ip()
            who = svc.tokens.check(self.headers.get("Authorization"), ip)
            if not who:
                svc.audit.write(event="auth_failed", ip=ip, locked_out=svc.tokens.locked_out(ip))
                return self._send(401, {"error": "bad or missing token"}, headers=[("WWW-Authenticate", "Bearer")])
            try:
                n = int(self.headers.get("Content-Length", 0))
                if n > MAX_BODY:
                    return self._send(413, {"error": "request too large"})
                msg = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            batch = msg if isinstance(msg, list) else [msg]
            out = [r for r in (handle(svc.app, m, *who) for m in batch) if r]
            if not out:
                return self._send(202, b"")
            self._send(200, out if isinstance(msg, list) else out[0])

        def log_message(self, *a):
            pass

    return H


def serve(cfg: Config, host: str = None, port: int = None) -> ThreadingHTTPServer:
    read_secret(cfg.admin_key_file)  # fail at start, not on the first call, if the credential file is wrong
    return ThreadingHTTPServer((host or cfg.listen_host, port if port is not None else cfg.listen_port), make_handler(Service(cfg)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="litellm-pc-mcp")
    ap.add_argument("--config", default="~/litellm-pc-mcp/config.json")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--check-config", action="store_true", help="validate the config and key files, then exit")
    ap.add_argument("--make-token", metavar="NAME", help="create an access token (shown once)")
    ap.add_argument("--scope", choices=["read", "control"], default="read")
    ap.add_argument("--revoke-token", metavar="NAME")
    ap.add_argument("--list-tokens", action="store_true")
    a = ap.parse_args(argv)
    try:
        cfg = load(a.config)
        if a.make_token or a.revoke_token or a.list_tokens:
            ts = TokenStore(cfg.tokens_path)
            if a.make_token:
                tok = ts.make(a.make_token, a.scope)
                print(f"Token for '{a.make_token}' ({a.scope}). Copy it now; it is not stored and cannot be shown again:\n\n{tok}\n")
            elif a.revoke_token:
                ts.revoke(a.revoke_token)
                print("revoked")
            else:
                for k, v in ts.list().items():
                    print(f"{k:20} {v['scope']:8} created {v['created']}")
            return 0
        srv = serve(cfg, a.host, a.port)
        if a.check_config:
            srv.server_close()
            print("config ok")
            return 0
    except (ConfigError, ValueError, OSError) as e:
        print("error:", e, file=sys.stderr)
        return 2
    print(f"litellm-pc-mcp {__version__} listening on {srv.server_address[0]}:{srv.server_address[1]}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
