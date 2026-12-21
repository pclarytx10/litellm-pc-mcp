import json
import unittest
import urllib.error
import urllib.request

from litellm_pc_mcp import mcp
from litellm_pc_mcp.audit import Audit
from litellm_pc_mcp.server import Service, make_handler
from litellm_pc_mcp.tokens import TokenStore
from http.server import ThreadingHTTPServer
import threading

from tests.fakes import Env


def rpc(method, params=None, mid=1):
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}


class McpHandleTests(Env):
    def setUp(self):
        super().setUp()
        self.app = mcp.App(self.cfg, self.proxy, Audit(self.cfg.audit_path))
        self.two_hosts()

    def call(self, name, args=None, scope="read"):
        r = mcp.handle(self.app, rpc("tools/call", {"name": name, "arguments": args or {}}), "tester", scope)
        return r

    def payload(self, r):
        return json.loads(r["result"]["content"][0]["text"])

    def test_initialize_ping_list_notification(self):
        r = mcp.handle(self.app, rpc("initialize", {"protocolVersion": "2025-06-18"}), "t", "read")
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("read-only", r["result"]["instructions"])
        self.assertEqual(mcp.handle(self.app, rpc("ping"), "t", "read")["result"], {})
        names = [t["name"] for t in mcp.handle(self.app, rpc("tools/list"), "t", "read")["result"]["tools"]]
        self.assertEqual(names, ["get_pool", "get_deployment", "list_hosts", "check_pool", "get_audit_log"])
        self.assertIsNone(mcp.handle(self.app, {"jsonrpc": "2.0", "method": "notifications/initialized"}, "t", "read"))
        self.assertEqual(mcp.handle(self.app, rpc("nope"), "t", "read")["error"]["code"], -32601)
        self.assertEqual(mcp.handle(self.app, "junk", "t", "read")["error"]["code"], -32600)

    def test_every_tool_is_read_only_annotated_and_strict(self):
        for t in mcp.handle(self.app, rpc("tools/list"), "t", "read")["result"]["tools"]:
            self.assertTrue(t["annotations"]["readOnlyHint"])
            self.assertFalse(t["inputSchema"]["additionalProperties"])

    def test_read_tools_work(self):
        self.assertEqual(self.payload(self.call("get_pool"))["groups"][0]["group"], "grp")
        self.assertEqual(self.payload(self.call("get_deployment", {"id": "host-b-m"}))["id"], "host-b-m")
        self.assertEqual(self.payload(self.call("list_hosts"))["managed_groups"], ["grp"])
        self.assertTrue(self.payload(self.call("check_pool", {"chat": "none"}))["ok"])
        self.assertEqual(self.payload(self.call("get_audit_log")), {"entries": []})

    def test_argument_validation(self):
        for name, args, text in [
            ("get_deployment", {}, "missing argument: id"),
            ("get_deployment", {"id": 5}, "id must be a string"),
            ("get_deployment", {"id": "x", "extra": 1}, "unknown argument: extra"),
            ("check_pool", {"chat": "loud"}, "chat must be one of"),
            ("get_audit_log", {"limit": 0}, "limit must be between"),
            ("get_audit_log", {"limit": True}, "limit must be a integer"),
            ("get_deployment", {"id": "x" * 300}, "too long"),
        ]:
            r = self.call(name, args)
            self.assertTrue(r["result"]["isError"], name)
            self.assertIn(text, self.payload(r)["error"])
        self.assertTrue(self.call("get_pool", "notanobject")["result"]["isError"])

    def test_unknown_tool_and_errors_are_clean(self):
        self.assertEqual(self.call("rm_rf")["error"]["message"], "unknown tool")
        self.proxy_srv.stop()
        r = self.call("get_pool")
        self.assertTrue(r["result"]["isError"])
        self.assertIn("cannot reach the LiteLLM proxy", self.payload(r)["error"])

    def test_control_scope_gate(self):
        t = mcp.Tool("do_change", "control", lambda a, g: {"changed": g.get("x")}, "test only", {"x": {"type": "string"}}, [], {})
        mcp.TOOLS.append(t)
        mcp.TOOLS_BY_NAME[t.name] = t
        self.addCleanup(lambda: (mcp.TOOLS.remove(t), mcp.TOOLS_BY_NAME.pop(t.name)))
        self.assertEqual(self.call("do_change", {"x": "1"}, scope="read")["error"]["message"], "this token is read-only")
        self.assertNotIn("do_change", [x["name"] for x in mcp.handle(self.app, rpc("tools/list"), "t", "read")["result"]["tools"]])
        self.assertIn("do_change", [x["name"] for x in mcp.handle(self.app, rpc("tools/list"), "t", "control")["result"]["tools"]])
        self.assertEqual(self.payload(self.call("do_change", {"x": "1"}, scope="control")), {"changed": "1"})
        e = self.app.audit.tail()[0]  # control calls are audited with the token name
        self.assertEqual((e["token"], e["tool"], e["args"], e["result"]), ("tester", "do_change", {"x": "1"}, "ok"))
        self.call("do_change", {"y": 1}, scope="control")
        self.assertTrue(self.app.audit.tail()[0]["result"].startswith("error:"))

    def test_read_calls_are_not_audited(self):
        self.call("get_pool")
        self.assertEqual(self.app.audit.tail(), [])


class HttpTests(Env):
    def setUp(self):
        super().setUp()
        self.two_hosts()
        self.svc = Service(self.cfg)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.svc))
        threading.Thread(target=lambda: self.httpd.serve_forever(0.01), daemon=True).start()
        self.addCleanup(lambda: (self.httpd.shutdown(), self.httpd.server_close()))
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.token = self.svc.tokens.make("t", "read")

    def post(self, body, token="default", path="/mcp", raw=None):
        tok = self.token if token == "default" else token
        h = {"Content-Type": "application/json"}
        if tok:
            h["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(self.base + path, data=raw if raw is not None else json.dumps(body).encode(), headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_auth_required_and_audited(self):
        code, _ = self.post(rpc("ping"), token=None)
        self.assertEqual(code, 401)
        code, _ = self.post(rpc("ping"), token="lpm_wrong")
        self.assertEqual(code, 401)
        ev = self.svc.audit.tail()
        self.assertEqual([e["event"] for e in ev], ["auth_failed", "auth_failed"])
        with open(self.cfg.audit_path) as f:
            self.assertNotIn("lpm_wrong", f.read())

    def test_roundtrip_batch_notification_and_errors(self):
        code, body = self.post(rpc("tools/call", {"name": "list_hosts", "arguments": {}}))
        self.assertEqual(code, 200)
        self.assertIn("host-a", json.loads(body)["result"]["content"][0]["text"])
        code, body = self.post([rpc("ping", mid=1), rpc("ping", mid=2)])
        self.assertEqual([r["id"] for r in json.loads(body)], [1, 2])
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        self.assertEqual(self.post(None, raw=b"{bad")[0], 400)
        self.assertEqual(self.post(None, raw=b"x" * 70000)[0], 413)
        self.assertEqual(self.post(rpc("ping"), path="/other")[0], 404)

    def test_health_is_open_and_minimal(self):
        with urllib.request.urlopen(self.base + "/health", timeout=5) as r:
            self.assertEqual(set(json.loads(r.read())), {"ok", "version"})

    def test_revoked_token_stops_working(self):
        self.svc.tokens.revoke("t")
        self.assertEqual(self.post(rpc("ping"))[0], 401)


if __name__ == "__main__":
    unittest.main()
