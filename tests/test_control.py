import json
import unittest

from litellm_pc_mcp import control, mcp
from litellm_pc_mcp.audit import Audit
from litellm_pc_mcp.changes import Changer
from tests.fakes import Env, entry

NEW = {"group": "grp", "host": "host-a", "served_model": "Qwen-test", "supports_reasoning": True, "max_input_tokens": 1000}


class ControlEnv(Env):
    def setUp(self):
        super().setUp()
        self.load(entry("host-b-grp", "grp", self.eng_b.url + "/v1", weight=10))
        self.ch = Changer(self.cfg, self.proxy)

    def ids(self):
        return sorted(m["model_info"]["id"] for m in self.proxy_srv.models)

    def weight(self, dep_id):
        return next(m["litellm_params"].get("weight") for m in self.proxy_srv.models if m["model_info"]["id"] == dep_id)


class AddTests(ControlEnv):
    def add(self, settings=NEW, **kw):
        return control.add_deployment(self.cfg, self.ch, settings, **kw)

    def test_add_verifies_and_is_idempotent(self):
        out = self.add()
        self.assertEqual((out["ok"], out["id"], out["verification"]["status"]), (True, "host-a-grp", "ok"))
        self.assertEqual(self.weight("host-a-grp"), 0)
        again = self.add(dict(NEW, weight=5))
        self.assertEqual((again["unchanged"], again["settings_not_applied"]), (True, ["weight"]))
        self.assertEqual(self.ids(), ["host-a-grp", "host-b-grp"])
        self.assertEqual(len(self.proxy_srv.writes), 1)

    def test_engine_must_serve_the_model(self):
        with self.assertRaisesRegex(ValueError, "does not serve"):
            self.add(dict(NEW, served_model="other"))
        self.eng_a.status = 500
        with self.assertRaisesRegex(ValueError, "cannot check"):
            self.add()
        self.assertEqual(self.proxy_srv.writes, [])

    def test_same_id_other_model_is_refused(self):
        self.add()
        self.eng_a.ids.append("second")
        with self.assertRaisesRegex(ValueError, "different model"):
            self.add(dict(NEW, served_model="second"))

    def test_dry_run_and_rollback(self):
        self.assertTrue(self.add(dry_run=True)["dry_run"])
        self.assertEqual(self.proxy_srv.writes, [])
        self.proxy_srv.chat_status["host-a-grp"] = 500
        self.assertEqual(self.add()["rollback"]["status"], "done")
        self.assertEqual(self.ids(), ["host-b-grp"])

    def test_through_mcp(self):
        app = mcp.App(self.cfg, self.proxy, Audit(self.cfg.audit_path))
        r = mcp.handle(app, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "add_deployment", "arguments": NEW}}, "tester", "control")
        self.assertTrue(json.loads(r["result"]["content"][0]["text"])["ok"])
        self.assertEqual(app.audit.tail()[0]["result"], "ok")


if __name__ == "__main__":
    unittest.main()
