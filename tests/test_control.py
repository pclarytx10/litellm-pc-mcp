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

    def test_control_calls_are_rate_limited_per_token(self):
        app = mcp.App(self.make_cfg(control_calls_per_minute=2), self.proxy, Audit(self.cfg.audit_path))

        def call(token):
            return mcp.handle(app, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": "add_deployment", "arguments": dict(NEW, dry_run=True)}}, token, "control")

        self.assertIn("result", call("one"))
        self.assertIn("result", call("one"))
        self.assertIn("too many", call("one")["error"]["message"])
        self.assertEqual(app.audit.tail()[0]["result"], "denied: rate limit")
        self.assertIn("result", call("two"))

    def test_audit_has_no_secret(self):
        app = mcp.App(self.cfg, self.proxy, Audit(self.cfg.audit_path))
        mcp.handle(app, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "add_deployment", "arguments": dict(NEW, api_key="sk-should-not-be-logged")}}, "tester", "control")
        with open(self.cfg.audit_path) as f:
            text = f.read()
        self.assertNotIn("sk-should-not-be-logged", text)
        self.assertIn("<redacted>", text)

    def test_through_mcp(self):
        app = mcp.App(self.cfg, self.proxy, Audit(self.cfg.audit_path))
        r = mcp.handle(app, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "add_deployment", "arguments": NEW}}, "tester", "control")
        self.assertTrue(json.loads(r["result"]["content"][0]["text"])["ok"])
        self.assertEqual(app.audit.tail()[0]["result"], "ok")


class WeightTests(ControlEnv):
    def setUp(self):
        super().setUp()
        self.load(entry("a", "grp", self.eng_a.url + "/v1", weight=3), entry("b", "grp", self.eng_b.url + "/v1", weight=10))

    def test_set_weight(self):
        self.assertTrue(control.set_weight(self.cfg, self.ch, "a", 7)["ok"])
        self.assertEqual(self.weight("a"), 7)
        self.assertTrue(control.set_weight(self.cfg, self.ch, "a", 7)["unchanged"])
        control.set_weight(self.cfg, self.ch, "a", 0)
        with self.assertRaisesRegex(ValueError, "every deployment"):
            control.set_weight(self.cfg, self.ch, "b", 0)
        with self.assertRaisesRegex(ValueError, "unknown deployment"):
            control.set_weight(self.cfg, self.ch, "zz", 1)

    def test_drain_and_restore(self):
        self.assertTrue(control.drain(self.cfg, self.ch, "a", dry_run=True)["dry_run"])
        self.assertEqual((self.weight("a"), self.ch.drained()), (3, {}))
        self.assertTrue(control.drain(self.cfg, self.ch, "a")["ok"])
        self.assertTrue(control.drain(self.cfg, self.ch, "a")["unchanged"])  # does not forget the old weight
        self.assertEqual((self.weight("a"), self.ch.drained()), (0, {"a": 3}))
        with self.assertRaisesRegex(ValueError, "every deployment"):
            control.drain(self.cfg, self.ch, "b")
        self.assertTrue(control.restore(self.cfg, self.ch, "a")["ok"])
        self.assertEqual((self.weight("a"), self.ch.drained()), (3, {}))
        with self.assertRaisesRegex(ValueError, "not drained by this tool"):
            control.restore(self.cfg, self.ch, "a")

    def test_drain_works_when_the_host_is_dead(self):
        self.eng_a.status = 500
        self.assertTrue(control.drain(self.cfg, self.ch, "a")["ok"])

    def test_restore_refused_after_a_hand_edit(self):
        control.drain(self.cfg, self.ch, "a")
        self.proxy_srv.models[0]["litellm_params"]["weight"] = 2
        with self.assertRaisesRegex(ValueError, "no longer drained"):
            control.restore(self.cfg, self.ch, "a")

    def test_drain_that_does_not_arrive_is_forgotten(self):
        self.proxy_srv.ignore_writes = True
        self.assertFalse(control.drain(self.cfg, self.ch, "a")["ok"])
        self.assertEqual(self.ch.drained(), {})

    def test_remove(self):
        self.assertTrue(control.remove_deployment(self.cfg, self.ch, "a")["ok"])
        with self.assertRaisesRegex(ValueError, "confirm_outage"):
            control.remove_deployment(self.cfg, self.ch, "b")
        self.assertIn("OUTAGE", control.remove_deployment(self.cfg, self.ch, "b", dry_run=True)["actions"][0])
        out = control.remove_deployment(self.cfg, self.ch, "b", confirm_outage=True)
        self.assertTrue(out["ok"])
        self.assertEqual(self.ids(), [])
        self.assertTrue(self.ch.restore_backup(out["backup"], ["b"])["ok"])
        self.assertEqual(self.ids(), ["b"])

    def test_remove_the_only_active_one_needs_confirm(self):
        control.set_weight(self.cfg, self.ch, "b", 0)
        with self.assertRaisesRegex(ValueError, "only deployment with weight above 0"):
            control.remove_deployment(self.cfg, self.ch, "a")
        self.assertEqual(sorted(self.ids()), ["a", "b"])
        self.assertIn("OUTAGE", control.remove_deployment(self.cfg, self.ch, "a", dry_run=True)["actions"][0])
        self.assertTrue(control.remove_deployment(self.cfg, self.ch, "b")["ok"])  # the drained one is safe to remove

    def test_remove_the_only_active_one_when_confirmed(self):
        control.set_weight(self.cfg, self.ch, "b", 0)
        self.assertTrue(control.remove_deployment(self.cfg, self.ch, "a", confirm_outage=True)["ok"])
        self.assertEqual(self.ids(), ["b"])


class ImpactTests(ControlEnv):
    def test_dry_run_says_what_happens(self):
        out = control.remove_deployment(self.cfg, self.ch, "host-b-grp", dry_run=True)
        self.assertEqual(out["group_after"], {"grp": {"deployments": 0, "active": 0, "empty": True}})
        self.assertIn("re-process", out["session_affinity"])
        self.assertIn("hermes-stats-dash", out["post_swap_checklist"][0]["item"])
        self.assertEqual(self.proxy_srv.writes, [])

    def test_weight_change_between_same_model_needs_nothing(self):
        self.load(entry("a", "grp", self.eng_a.url + "/v1", weight=3), entry("b", "grp", self.eng_b.url + "/v1", weight=10))
        out = control.set_weight(self.cfg, self.ch, "a", 5)
        self.assertEqual((out["post_swap_checklist"], out["session_affinity"]), ([], None))
        self.assertEqual(out["group_after"]["grp"]["active"], 2)

    def test_add_is_on_the_checklist(self):
        out = control.add_deployment(self.cfg, self.ch, NEW, dry_run=True)
        self.assertEqual(out["group_after"]["grp"], {"deployments": 2, "active": 1, "empty": False})
        self.assertEqual(len(out["post_swap_checklist"]), 1)


if __name__ == "__main__":
    unittest.main()
