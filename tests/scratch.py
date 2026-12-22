"""Integration and concurrency tests against a SCRATCH LiteLLM proxy. Never point this at production.

    LPM_SCRATCH_CONFIG=~/scratch/config.json LPM_SCRATCH_MODEL=<model id> python3 -m unittest -v tests.scratch

The scratch config needs: a second proxy with its own empty database and store_model_in_db on; a test_key_file (a key listing the group and both ids, <host>-<group>); its own
state_dir; groups starting with "zz_" (the first is used); two hosts (one engine under two addresses will do). If the
hosts serve different models, set LPM_SCRATCH_MODEL to "host-a=model,host-b=other". Every test adds its own deployments and deletes everything in the group afterwards."""
import os
import unittest

from litellm_pc_mcp import config, control, pool
from litellm_pc_mcp.changes import Changer
from litellm_pc_mcp.litellm_api import Proxy, ProxyError


class Scenarios:
    """Needs self.cfg, self.proxy and self.model; mixed into a TestCase."""

    def model_for(self, host):
        if "=" not in self.model:
            return self.model
        return dict(x.split("=", 1) for x in self.model.split(","))[host]

    def start(self):
        self.group = self.cfg.groups[0]
        if not self.group.startswith("zz_"):
            self.fail("the first group must start with zz_: these tests delete everything in it")
        if len(self.cfg.hosts) < 2 or not self.cfg.test_key_file:
            self.fail("needs two hosts and a test_key_file")
        if self.in_group():
            self.fail(f"{self.group} is not empty; delete its deployments first")
        self.ch = Changer(self.cfg, self.proxy)
        self.addCleanup(self.wipe)
        hosts = list(self.cfg.hosts)[:2]
        self.a, self.b = (self.add(h, w)["id"] for h, w in zip(hosts, (1, 0)))
        self.host_a = hosts[0]

    def in_group(self):
        return {d["id"]: d for d in pool.deployments(self.cfg, self.proxy) if d["group"] == self.group}

    def wipe(self):
        for dep_id in self.in_group():
            self.proxy.model_delete(dep_id)

    def add(self, host, weight):
        out = control.add_deployment(self.cfg, self.ch, {"group": self.group, "host": host, "served_model": self.model_for(host),
                                                         "weight": weight, "supports_reasoning": True, "max_input_tokens": 1000})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["verification"]["status"], "ok", out)  # "ok" means a pinned chat was answered by it
        return out

    def test_add_persists_settings(self):
        self.start()
        d = self.in_group()[self.a]
        self.assertEqual((d["source"], d["max_input_tokens"], d["capabilities"]), ("database", 1000, ["supports_reasoning"]))

    def test_proxy_refuses_a_duplicate_id(self):
        self.start()
        with self.assertRaises(ProxyError):
            self.proxy.model_new(self.group, {"model": "openai/" + self.model_for(self.host_a), "api_base": self.cfg.hosts[self.host_a].api_base,
                                              "api_key": "none"}, {"id": self.a})

    def test_reweight_keeps_other_params_and_drain_restores(self):
        self.start()
        before = self.in_group()[self.a]
        out = control.set_weight(self.cfg, self.ch, self.a, 4)
        self.assertEqual((out["ok"], out["verification"]["status"]), (True, "ok"), out)
        self.assertEqual(self.in_group()[self.a], dict(before, weight=4))
        self.assertTrue(control.set_weight(self.cfg, self.ch, self.b, 1)["ok"])
        self.assertTrue(control.drain(self.cfg, self.ch, self.a)["ok"])
        self.assertTrue(control.restore(self.cfg, self.ch, self.a)["ok"])
        self.assertEqual(self.in_group()[self.a]["weight"], 4)

    def test_remove_and_restore_backup(self):
        self.start()
        out = control.remove_deployment(self.cfg, self.ch, self.b)
        self.assertTrue(out["ok"], out)
        back = self.ch.restore_backup(out["backup"], [self.b])
        self.assertTrue(back["ok"], back)
        self.assertEqual(self.in_group()[self.b]["weight"], 0)

    def test_forced_failure_rolls_back(self):
        self.start()
        real = self.proxy.chat
        self.proxy.chat = lambda *a, **k: {"ok": False, "status": 500, "error": "forced"}
        out = control.set_weight(self.cfg, self.ch, self.b, 2)
        self.proxy.chat = real
        self.assertEqual((out["ok"], out["rollback"]["status"]), (False, "done"), out)
        self.assertEqual(self.in_group()[self.b]["weight"], 0)

    def test_concurrent_hand_edit_stops_the_rollback(self):
        self.start()

        def meddle(*a, **k):
            self.proxy.model_update(self.b, {"weight": 7})
            return {"ok": False, "status": 500, "error": "forced"}

        real, self.proxy.chat = self.proxy.chat, meddle
        out = control.set_weight(self.cfg, self.ch, self.b, 2)
        self.proxy.chat = real
        self.assertEqual(out["rollback"]["status"], "stopped", out)
        self.assertEqual(self.in_group()[self.b]["weight"], 7)

    def test_retry_after_a_timed_out_add_makes_no_duplicate(self):
        self.start()
        self.assertTrue(control.remove_deployment(self.cfg, self.ch, self.b)["ok"])
        host, real = list(self.cfg.hosts)[1], self.proxy.model_new

        def times_out(*a, **k):
            real(*a, **k)
            raise ProxyError("unreachable", "simulated timeout")

        self.proxy.model_new = times_out
        out = control.add_deployment(self.cfg, self.ch, {"group": self.group, "host": host, "served_model": self.model_for(host)})
        self.proxy.model_new = real
        self.assertFalse(out["ok"], out)
        control.add_deployment(self.cfg, self.ch, {"group": self.group, "host": host, "served_model": self.model_for(host)})
        ids = [m["model_info"]["id"] for m in self.proxy.model_info() if m["model_name"] == self.group]
        self.assertEqual(sorted(ids), sorted([self.a, self.b]))


@unittest.skipUnless(os.environ.get("LPM_SCRATCH_CONFIG") and os.environ.get("LPM_SCRATCH_MODEL"),
                     "set LPM_SCRATCH_CONFIG and LPM_SCRATCH_MODEL to run against a scratch proxy")
class ScratchProxyTests(Scenarios, unittest.TestCase):
    def setUp(self):
        self.cfg = config.load(os.environ["LPM_SCRATCH_CONFIG"])
        self.proxy, self.model = Proxy(self.cfg), os.environ["LPM_SCRATCH_MODEL"]
