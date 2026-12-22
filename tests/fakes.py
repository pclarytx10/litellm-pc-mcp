"""A fake LiteLLM proxy and a fake engine, as real HTTP servers on localhost, so the tool's own HTTP code is exercised."""
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from litellm_pc_mcp import config
from litellm_pc_mcp.litellm_api import Proxy

ADMIN, TESTKEY, BACKEND_SECRET = "sk-admin-TESTVALUE", "sk-test-TESTVALUE", "BACKEND-SECRET-TESTVALUE"


class FakeHTTP:
    def __init__(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length", 0) or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                outer.requests.append((self.command, self.path, self.headers.get("Authorization")))
                status, headers, payload = outer.handle(self.command, self.path, self.headers.get("Authorization"), body)
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _do

            def log_message(self, *a):
                pass

        self.requests = []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=lambda: self.httpd.serve_forever(0.01), daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeEngine(FakeHTTP):
    def __init__(self, ids, status=200, key=None):
        self.ids, self.status, self.key = ids, status, key
        super().__init__()

    def handle(self, method, path, auth, body):
        if self.key and auth != "Bearer " + self.key:
            return 401, {}, {"error": "no"}
        if path == "/v1/models":
            return self.status, {}, {"data": [{"id": i} for i in self.ids]}
        return 404, {}, {}


def entry(dep_id, group, api_base, weight=1, model="openai/Qwen-test", db=True, **params):
    lp = {"model": model, "api_base": api_base, "api_key": BACKEND_SECRET, "weight": weight, "max_parallel_requests": 8,
          "timeout": 3600.0, "stream_timeout": 900.0, "custom_llm_provider": "openai"}
    lp.update(params)
    return {"model_name": group, "litellm_params": lp,
            "model_info": {"id": dep_id, "db_model": db, "supports_reasoning": True, "supports_vision": False, "max_input_tokens": 120000,
                           "key": "model-info-secret"}}


class FakeProxy(FakeHTTP):
    def __init__(self):
        self.models = []
        self.router = {"routing_strategy": "simple-shuffle", "num_retries": 1, "allowed_fails": 3, "cooldown_time": 30,
                       "deployment_affinity_ttl_seconds": 3600, "fallbacks": None}
        self.chat_status = {}
        self.chat_served_by = {}
        self.down_paths = set()
        self.backend_keys = {}  # id -> api_key sent to /model/new; like the real proxy, /model/info never lists it
        self.writes = []        # (path, body) of every model-management call
        self.ignore_writes = False  # answer 200 but apply nothing (a change that never reaches the router)
        self.on_chat = None     # called before a chat is answered, e.g. to change the pool mid-call
        super().__init__()

    def _write(self, path, body):
        self.writes.append((path, body))
        if self.ignore_writes:
            return 200, {}, {"message": "ok"}
        dep_id = body.get("id") if path == "/model/delete" else body["model_info"].get("id")
        same = [m for m in self.models if m["model_info"]["id"] == dep_id]
        db = next((m for m in same if m["model_info"].get("db_model")), None)
        if path == "/model/new":
            if db:  # assumption: not verified against a real proxy
                return 400, {}, {"error": "model id already exists"}
            lp = dict(body["litellm_params"])
            self.backend_keys[dep_id] = lp.pop("api_key", None)
            # a database entry replaces a config.yaml entry with the same id (verified on a scratch proxy)
            self.models = [m for m in self.models if m not in same]
            self.models.append({"model_name": body["model_name"], "litellm_params": lp,
                                "model_info": dict(body["model_info"], db_model=True)})
            return 200, {}, {"model_id": dep_id}
        if not db:
            if path == "/model/update" and same:
                return 400, {}, {"error": "Model in config. Store model in db via `/model/new`"}
            return 400, {}, {"error": "not found in db"}
        if path == "/model/update":
            db["litellm_params"] = dict(db["litellm_params"], **body["litellm_params"])
        else:
            self.models.remove(db)
        return 200, {}, {"message": "ok"}

    def handle(self, method, path, auth, body):
        if path in self.down_paths:
            return 503, {}, {"error": "down"}
        if path == "/v1/chat/completions":
            if auth != "Bearer " + TESTKEY:
                return 401, {}, {"error": "bad key"}
            model = body["model"]
            if self.on_chat:
                self.on_chat(model)
            ids = [m["model_info"]["id"] for m in self.models]
            if model not in ids:
                return 400, {}, {"error": "model not found"}
            st = self.chat_status.get(model, 200)
            return st, {"x-litellm-model-id": self.chat_served_by.get(model, model)}, {"choices": [{"message": {"content": "OK"}}]}
        if auth != "Bearer " + ADMIN:
            return 401, {}, {"error": "bad key"}
        if method == "POST" and path in ("/model/new", "/model/update", "/model/delete"):
            return self._write(path, body)
        if path == "/model/info":
            return 200, {}, {"data": self.models}
        if path == "/router/settings":
            return 200, {}, {"fields": [], "current_values": self.router}
        if path == "/health/readiness":
            return 200, {}, {"status": "healthy", "db": "connected"}
        return 404, {}, {"error": "nope"}


class Env(unittest.TestCase):
    """A temp state dir, key files (0600), a fake proxy and two fake engines, and a Config pointing at them."""
    GROUPS = ["grp"]

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proxy_srv = FakeProxy()
        self.eng_a = FakeEngine(["Qwen-test"])
        self.eng_b = FakeEngine(["Qwen-test"])
        for s in (self.proxy_srv, self.eng_a, self.eng_b):
            self.addCleanup(s.stop)
        self.admin_file = self.key_file("admin.key", ADMIN)
        self.test_file = self.key_file("test.key", TESTKEY)
        self.cfg = self.make_cfg()
        self.proxy = Proxy(self.cfg)

    def key_file(self, name, value, mode=0o600):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(value + "\n")
        os.chmod(p, mode)
        return p

    def make_cfg(self, **over):
        raw = {"litellm_url": self.proxy_srv.url, "admin_key_file": self.admin_file, "test_key_file": self.test_file,
               "state_dir": os.path.join(self.tmp, "state"), "groups": self.GROUPS,
               "hosts": {"host-a": {"api_base": self.eng_a.url + "/v1", "note": "first"},
                         "host-b": {"api_base": self.eng_b.url + "/v1"}},
               "engine_timeout": 3, "proxy_timeout": 5, "chat_timeout": 10, "verify_timeout": 0.3}
        raw.update(over)
        return config.parse(raw)

    def load(self, *entries):
        self.proxy_srv.models = list(entries)

    def two_hosts(self):
        self.load(entry("host-a-m", "grp", self.eng_a.url + "/v1", weight=0), entry("host-b-m", "grp", self.eng_b.url + "/v1", weight=10))
