import json
import unittest

from litellm_pc_mcp import catalog, mcp, pool
from litellm_pc_mcp.audit import Audit
from litellm_pc_mcp.config import ConfigError
from litellm_pc_mcp.litellm_api import ProxyError
from tests.fakes import BACKEND_SECRET, Env, entry

GOOD = {"group": "grp", "host": "host-a", "served_model": "Qwen-test"}


class CatalogTests(Env):
    def test_new_deployment_takes_base_and_key_from_the_registry(self):
        d = catalog.new_deployment(self.cfg, dict(GOOD, max_parallel_requests=4, supports_reasoning=True))
        self.assertEqual(d["model_name"], "grp")
        self.assertEqual(d["model_info"], {"id": "host-a-grp", "supports_reasoning": True})
        self.assertEqual(d["litellm_params"], {"model": "openai/Qwen-test", "custom_llm_provider": "openai",
                                               "api_base": self.eng_a.url + "/v1", "api_key": catalog.NO_KEY,
                                               "weight": 0, "max_parallel_requests": 4})

    def test_id_alias_and_token_limits(self):
        cfg = self.make_cfg(group_aliases={"grp": "short"})
        d = catalog.new_deployment(cfg, dict(GOOD, max_input_tokens=120000, max_output_tokens=4096))
        self.assertEqual(d["model_info"], {"id": "host-a-short", "max_input_tokens": 120000, "max_output_tokens": 4096})
        for bad in ({"grp": "Bad Name"}, {"other": "x"}):
            with self.assertRaises(ConfigError):
                self.make_cfg(group_aliases=bad)

    def test_backend_key_file(self):
        keyfile = self.key_file("host.key", BACKEND_SECRET)
        cfg = self.make_cfg(hosts={"host-a": {"api_base": self.eng_a.url + "/v1", "api_key_file": keyfile}})
        self.assertEqual(catalog.new_deployment(cfg, GOOD)["litellm_params"]["api_key"], BACKEND_SECRET)
        self.key_file("host.key", BACKEND_SECRET)
        import os
        os.chmod(keyfile, 0o644)
        with self.assertRaises(ConfigError):
            catalog.new_deployment(cfg, GOOD)

    def test_rejected_settings(self):
        for over, text in [
            ({"api_base": "http://evil"}, "unknown setting"), ({"api_key": "x"}, "unknown setting"),
            ({"group": "other"}, "allow-list"), ({"host": "nope"}, "not in the registry"),
            ({"served_model": "a b"}, "not allowed"), ({"served_model": "x" * 201}, "not allowed"),
            ({"weight": -1}, "between"), ({"weight": 101}, "between"), ({"weight": float("nan")}, "between"),
            ({"weight": True}, "must be a number"), ({"max_parallel_requests": 1.5}, "must be a integer"),
            ({"timeout": 0}, "between"), ({"supports_vision": 1}, "must be a boolean"),
        ]:
            with self.assertRaisesRegex(ValueError, text, msg=str(over)):
                catalog.validate(self.cfg, dict(GOOD, **over))
        with self.assertRaisesRegex(ValueError, "missing setting: host"):
            catalog.validate(self.cfg, {"group": "grp", "served_model": "m"})


class ProxyWriteTests(Env):
    def only(self):
        return pool.deployments(self.cfg, self.proxy)

    def test_add_update_delete(self):
        self.proxy.model_new(**catalog.new_deployment(self.cfg, GOOD))
        d = self.only()[0]
        self.assertEqual((d["id"], d["source"], d["weight"], d["host"]), ("host-a-grp", "database", 0, "host-a"))
        self.assertEqual(self.proxy_srv.backend_keys, {"host-a-grp": catalog.NO_KEY})
        self.proxy.model_update("host-a-grp", {"weight": 5})
        d = self.only()[0]
        self.assertEqual((d["weight"], d["served_model"]), (5, "Qwen-test"))  # other params are kept
        self.proxy.model_delete("host-a-grp")
        self.assertEqual(self.only(), [])

    def test_yaml_entries_are_refused_without_echoing_the_body(self):
        self.load(entry("y1", "grp", self.eng_a.url + "/v1", db=False))
        for call in (lambda: self.proxy.model_update("y1", {"api_key": BACKEND_SECRET}), lambda: self.proxy.model_delete("y1")):
            with self.assertRaises(ProxyError) as e:
                call()
            self.assertIn("HTTP 400", str(e.exception))
            self.assertNotIn(BACKEND_SECRET, str(e.exception))


class ControlWiringTests(Env):
    def setUp(self):
        super().setUp()
        self.app = mcp.App(self.cfg, self.proxy, Audit(self.cfg.audit_path))
        t = mcp._control("do_change", lambda a, g: g, "test only", {"weight": catalog.PROPERTIES["weight"]}, destructive=True)
        mcp.TOOLS.append(t)
        mcp.TOOLS_BY_NAME[t.name] = t
        self.addCleanup(lambda: (mcp.TOOLS.remove(t), mcp.TOOLS_BY_NAME.pop(t.name)))

    def rpc(self, method, params=None, scope="control"):
        return mcp.handle(self.app, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, "tester", scope)

    def test_listing_annotations_and_dry_run(self):
        t = next(x for x in self.rpc("tools/list")["result"]["tools"] if x["name"] == "do_change")
        self.assertEqual(t["annotations"], {"readOnlyHint": False, "destructiveHint": True})
        self.assertIn("dry_run", t["inputSchema"]["properties"])

    def test_number_limits(self):
        for bad in (-1, 101, float("inf"), float("nan")):
            r = self.rpc("tools/call", {"name": "do_change", "arguments": {"weight": bad}})
            self.assertTrue(r["result"]["isError"], bad)

    def test_denied_control_call_is_audited(self):
        r = self.rpc("tools/call", {"name": "do_change", "arguments": {"weight": 1}}, scope="read")
        self.assertIn("error", r)
        names = [t["name"] for t in self.rpc("tools/list", scope="read")["result"]["tools"]]
        self.assertNotIn("restore_backup", names)
        e = self.app.audit.tail()[0]
        self.assertEqual((e["token"], e["tool"], e["result"]), ("tester", "do_change", "denied: read-only token"))


if __name__ == "__main__":
    unittest.main()
