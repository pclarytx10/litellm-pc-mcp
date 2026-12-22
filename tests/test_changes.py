import json
import os
import stat
import unittest

from litellm_pc_mcp import catalog, mcp
from litellm_pc_mcp.audit import Audit
from litellm_pc_mcp.changes import Changer, Plan, snapshot
from litellm_pc_mcp.litellm_api import ProxyError
from tests.fakes import ADMIN, BACKEND_SECRET, Env, TESTKEY, entry


class ChangeEnv(Env):
    def setUp(self):
        super().setUp()
        self.two_hosts()  # host-a-m weight 0, host-b-m weight 10
        self.ch = Changer(self.cfg, self.proxy)

    def weight(self, dep_id):
        return next((m["litellm_params"].get("weight") for m in self.proxy_srv.models if m["model_info"]["id"] == dep_id), "gone")

    def set_weight(self, dep_id, w, **kw):
        plan = Plan(lambda: self.proxy.model_update(dep_id, {"weight": w}), {dep_id: {"litellm_params": {"weight": w}}},
                    [dep_id] if w else [], [f"{dep_id}: weight {w}"])
        return self.ch.run(lambda entries: plan, **kw)


class RunTests(ChangeEnv):
    def test_success_backs_up_records_and_verifies(self):
        out = self.set_weight("host-a-m", 5)
        self.assertEqual((out["ok"], out["verification"]["status"]), (True, "ok"))
        path = os.path.join(self.cfg.backup_dir, out["backup"])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg.backup_dir).st_mode), 0o700)
        saved = {d["model_info"]["id"]: d for d in self.ch.read_backup(out["backup"])}
        self.assertEqual(saved["host-a-m"]["litellm_params"]["weight"], 0)  # state before the change
        self.assertEqual(self.ch.last_written()["host-a-m"]["litellm_params"]["weight"], 5)
        with open(path) as f:
            text = f.read()
        for secret in (BACKEND_SECRET, ADMIN, TESTKEY, "model-info-secret"):
            self.assertNotIn(secret, text + json.dumps(out))

    def test_forbidden_pinned_chat_says_why(self):
        self.proxy_srv.chat_status["host-a-m"] = 403
        out = self.set_weight("host-a-m", 5)
        self.assertIn("must allow this deployment id", out["verification"]["checks"][0]["problems"][0])

    def test_no_test_key_is_not_confirmed(self):
        self.ch = Changer(self.make_cfg(test_key_file=None), self.proxy)
        self.assertEqual(self.set_weight("host-a-m", 5)["verification"]["status"], "not confirmed")

    def test_dry_run_writes_nothing(self):
        out = self.set_weight("host-a-m", 5, dry_run=True)
        self.assertEqual(out["actions"], ["host-a-m: weight 5"])
        self.assertEqual(self.proxy_srv.writes, [])
        self.assertFalse(os.path.exists(self.cfg.backup_dir))

    def test_failed_chat_rolls_back_only_what_was_touched(self):
        self.proxy_srv.chat_status["host-a-m"] = 500
        other = json.dumps(self.proxy_srv.models[1], sort_keys=True)
        out = self.set_weight("host-a-m", 5)
        self.assertEqual((out["ok"], out["rollback"]["status"]), (False, "done"))
        self.assertEqual(self.weight("host-a-m"), 0)
        self.assertEqual(json.dumps(self.proxy_srv.models[1], sort_keys=True), other)

    def test_change_by_someone_else_stops_the_rollback(self):
        def meddle(model):
            self.proxy_srv.models[0]["litellm_params"]["weight"] = 7
        self.proxy_srv.on_chat = meddle
        self.proxy_srv.chat_status["host-a-m"] = 500
        out = self.set_weight("host-a-m", 5)
        self.assertEqual(out["rollback"]["status"], "stopped")
        self.assertEqual(out["rollback"]["differences"], {"host-a-m": ["weight"]})
        self.assertEqual(self.weight("host-a-m"), 7)

    def test_change_that_never_arrives(self):
        self.proxy_srv.ignore_writes = True
        out = self.set_weight("host-a-m", 5)
        self.assertEqual((out["ok"], out["rollback"]["status"]), (False, "nothing to undo"))

    def test_failed_add_is_removed_again(self):
        self.proxy_srv.models.pop(0)
        payload = catalog.new_deployment(self.cfg, {"group": "grp", "host": "host-a", "served_model": "Qwen-test", "weight": 1})
        self.proxy_srv.chat_status["host-a-grp"] = 500
        out = self.ch.run(lambda e: Plan(lambda: self.proxy.model_new(**payload), {"host-a-grp": snapshot(payload)},
                                         ["host-a-grp"], ["add"]))
        self.assertEqual(out["rollback"]["status"], "done")
        self.assertEqual(self.weight("host-a-grp"), "gone")

    def test_refusals_happen_before_any_write(self):
        for models, text in [
            ([entry("host-a-m", "grp", self.eng_a.url + "/v1", db=False)], "config.yaml"),
            ([entry("host-a-m", "grp", "http://elsewhere:9/v1")], "not in the host registry"),
            ([entry("host-a-m", "other", self.eng_a.url + "/v1")], "allow-list"),
        ]:
            self.load(*models)
            with self.assertRaisesRegex(ValueError, text):
                self.set_weight("host-a-m", 5)
        self.assertEqual(self.proxy_srv.writes, [])

    def test_one_change_at_a_time(self):
        self.ch._lock.acquire()
        with self.assertRaisesRegex(ValueError, "in progress"):
            self.set_weight("host-a-m", 5)


class RestoreBackupTests(ChangeEnv):
    def test_restores_weight_and_a_removed_deployment(self):
        first = self.set_weight("host-a-m", 5)
        self.assertEqual(self.ch.restore_backup(first["backup"], ["host-a-m"], dry_run=True)["actions"], ["host-a-m: revert weight"])
        self.assertTrue(self.ch.restore_backup(first["backup"], ["host-a-m"])["ok"])
        self.assertEqual(self.weight("host-a-m"), 0)
        gone = self.ch.run(lambda e: Plan(lambda: self.proxy.model_delete("host-b-m"), {"host-b-m": None}, [], ["remove"]))
        out = self.ch.restore_backup(gone["backup"], ["host-b-m"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.weight("host-b-m"), 10)
        self.assertEqual(self.proxy_srv.backend_keys["host-b-m"], catalog.NO_KEY)  # from the registry

    def test_unset_param_needs_re_create(self):
        self.load(entry("host-a-m", "grp", self.eng_a.url + "/v1", weight=None))
        first = self.set_weight("host-a-m", 5)
        self.assertTrue(self.ch.restore_backup(first["backup"], ["host-a-m"])["ok"])
        self.assertIsNone(self.weight("host-a-m"))

    def test_half_done_re_create_is_rolled_back(self):
        self.load(entry("host-a-m", "grp", self.eng_a.url + "/v1", weight=None), entry("host-b-m", "grp", self.eng_b.url + "/v1"))
        first = self.set_weight("host-a-m", 5)
        real, calls = self.proxy.model_new, []

        def fail_once(*a):
            calls.append(a)
            if len(calls) == 1:
                raise ProxyError("http", "POST /model/new failed with HTTP 500")
            return real(*a)

        self.proxy.model_new = fail_once
        out = self.ch.restore_backup(first["backup"], ["host-a-m"])
        self.assertEqual((out["ok"], out["rollback"]["status"]), (False, "done"))
        self.assertEqual(self.weight("host-a-m"), 5)

    def test_refuses_when_changed_elsewhere_or_never_written(self):
        first = self.set_weight("host-a-m", 5)
        self.proxy_srv.models[0]["litellm_params"]["weight"] = 9
        with self.assertRaisesRegex(ValueError, "changed since"):
            self.ch.restore_backup(first["backup"], ["host-a-m"])
        with self.assertRaisesRegex(ValueError, "never wrote"):
            self.ch.restore_backup(first["backup"], ["host-b-m"])
        for bad in ("../tokens.json", "20260101T000000.000000Z.json"):
            with self.assertRaises(ValueError):
                self.ch.restore_backup(bad, ["host-a-m"])

    def test_through_mcp_with_audit(self):
        first = self.set_weight("host-a-m", 5)
        app = mcp.App(self.cfg, self.proxy, Audit(self.cfg.audit_path))
        self.proxy_srv.ignore_writes = True
        r = mcp.handle(app, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "restore_backup", "arguments": {"backup": first["backup"], "ids": ["host-a-m"]}}}, "tester", "control")
        self.assertFalse(json.loads(r["result"]["content"][0]["text"])["ok"])
        self.assertTrue(app.audit.tail()[0]["result"].startswith("failed:"))


if __name__ == "__main__":
    unittest.main()
