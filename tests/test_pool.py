import json
import unittest

from litellm_pc_mcp import pool
from litellm_pc_mcp.litellm_api import ProxyError
from tests.fakes import ADMIN, BACKEND_SECRET, Env, TESTKEY, entry


class PoolViewTests(Env):
    def test_get_pool_shape_and_shares(self):
        self.two_hosts()
        p = pool.get_pool(self.cfg, self.proxy)
        self.assertEqual([g["group"] for g in p["groups"]], ["grp"])
        g = p["groups"][0]
        self.assertTrue(g["managed"])
        self.assertEqual(g["active_count"], 1)
        by = {d["id"]: d for d in g["deployments"]}
        self.assertEqual(by["host-b-m"]["configured_share"], 1.0)
        self.assertEqual(by["host-a-m"]["configured_share"], 0.0)
        self.assertFalse(by["host-a-m"]["active"])
        self.assertEqual(by["host-a-m"]["host"], "host-a")
        self.assertEqual(by["host-b-m"]["served_model"], "Qwen-test")
        self.assertEqual(by["host-b-m"]["source"], "database")
        self.assertEqual(by["host-b-m"]["capabilities"], ["supports_reasoning"])  # supports_vision is false, so not listed
        self.assertIn("simple-shuffle", p["router"]["summary"])
        self.assertIn("session affinity 3600s", p["router"]["summary"])

    def test_no_secret_ever_in_output(self):
        self.two_hosts()
        out = json.dumps([pool.get_pool(self.cfg, self.proxy), pool.get_deployment(self.cfg, self.proxy, "host-b-m"),
                          pool.list_hosts(self.cfg, self.proxy), pool.check_pool(self.cfg, self.proxy)])
        for secret in (BACKEND_SECRET, ADMIN, TESTKEY, "model-info-secret"):
            self.assertNotIn(secret, out)

    def test_yaml_unregistered_unmanaged_and_warnings(self):
        self.load(entry("y1", "grp", self.eng_a.url + "/v1", db=False), entry("z1", "other", "http://elsewhere:9/v1"))
        p = pool.get_pool(self.cfg, self.proxy)
        grp = next(g for g in p["groups"] if g["group"] == "grp")
        other = next(g for g in p["groups"] if g["group"] == "other")
        self.assertEqual(grp["deployments"][0]["source"], "yaml")
        self.assertFalse(other["managed"])
        self.assertFalse(other["deployments"][0]["registered"])
        self.assertTrue(any("config.yaml" in w for w in grp["warnings"]))
        self.assertTrue(any("single deployment" in w for w in grp["warnings"]))
        self.assertTrue(any("not in the host registry" in w for w in other["warnings"]))
        only = pool.get_pool(self.cfg, self.proxy, "other")
        self.assertEqual([g["group"] for g in only["groups"]], ["other"])
        with self.assertRaises(ValueError):
            pool.get_pool(self.cfg, self.proxy, "missing")

    def test_unset_weight_counts_as_one_and_all_zero_warns(self):
        self.load(entry("a", "grp", self.eng_a.url + "/v1", weight=None), entry("b", "grp", self.eng_b.url + "/v1", weight=1))
        g = pool.get_pool(self.cfg, self.proxy)["groups"][0]
        self.assertEqual([d["configured_share"] for d in g["deployments"]], [0.5, 0.5])
        self.load(entry("a", "grp", self.eng_a.url + "/v1", weight=0), entry("b", "grp", self.eng_b.url + "/v1", weight=0))
        g = pool.get_pool(self.cfg, self.proxy)["groups"][0]
        self.assertTrue(any("no deployment has a weight above 0" in w for w in g["warnings"]))

    def test_get_deployment(self):
        self.two_hosts()
        d = pool.get_deployment(self.cfg, self.proxy, "host-a-m")
        self.assertEqual(d["group_peers"], ["host-b-m"])
        self.assertTrue(d["managed"])
        with self.assertRaises(ValueError):
            pool.get_deployment(self.cfg, self.proxy, "nope")

    def test_list_hosts(self):
        self.two_hosts()
        self.proxy_srv.models.append(entry("c", "other", "http://elsewhere:9/v1"))
        h = pool.list_hosts(self.cfg, self.proxy)
        a = next(x for x in h["hosts"] if x["name"] == "host-a")
        self.assertEqual(a["used_by"], [{"id": "host-a-m", "group": "grp", "weight": 0}])
        self.assertEqual(h["not_in_registry"], [{"id": "c", "group": "other", "api_base": "http://elsewhere:9/v1"}])
        self.assertEqual(h["managed_groups"], ["grp"])

    def test_proxy_errors_are_clean(self):
        self.proxy_srv.down_paths.add("/model/info")
        with self.assertRaises(ProxyError) as cm:
            pool.get_pool(self.cfg, self.proxy)
        self.assertEqual(cm.exception.kind, "http")
        self.assertNotIn(ADMIN, str(cm.exception))
        self.proxy_srv.down_paths.clear()
        self.admin_file = self.key_file("admin.key", "wrong-key")
        with self.assertRaises(ProxyError) as cm:
            pool.get_pool(self.cfg, self.proxy)
        self.assertEqual(cm.exception.kind, "auth")
        self.assertNotIn("wrong-key", str(cm.exception))

    def test_proxy_unreachable(self):
        self.proxy_srv.stop()
        with self.assertRaises(ProxyError) as cm:
            pool.get_pool(self.cfg, self.proxy)
        self.assertEqual(cm.exception.kind, "unreachable")

    def test_router_settings_missing_is_not_fatal(self):
        self.two_hosts()
        self.proxy_srv.down_paths.add("/router/settings")
        p = pool.get_pool(self.cfg, self.proxy)
        self.assertEqual(p["router"]["summary"], "not reported by the proxy")


class CheckPoolTests(Env):
    def test_all_good_active_only_skips_drained_chat(self):
        self.two_hosts()
        r = pool.check_pool(self.cfg, self.proxy)
        self.assertTrue(r["ok"])
        d = {c["id"]: c for c in r["groups"][0]["deployments"]}
        self.assertEqual(d["host-b-m"]["chat"]["served_by"], "host-b-m")
        self.assertIn("drained", d["host-a-m"]["chat"]["skipped"])
        chats = [p for m, p, a in self.proxy_srv.requests if p == "/v1/chat/completions"]
        self.assertEqual(len(chats), 1)

    def test_chat_all_and_none(self):
        self.two_hosts()
        pool.check_pool(self.cfg, self.proxy, chat="all")
        self.assertEqual(len([1 for m, p, a in self.proxy_srv.requests if p == "/v1/chat/completions"]), 2)
        self.proxy_srv.requests.clear()
        r = pool.check_pool(self.cfg, self.proxy, chat="none")
        self.assertEqual([1 for m, p, a in self.proxy_srv.requests if p == "/v1/chat/completions"], [])
        self.assertTrue(r["ok"])

    def test_engine_missing_model_and_down(self):
        self.two_hosts()
        self.eng_b.ids = ["something-else"]
        r = pool.check_pool(self.cfg, self.proxy, chat="none")
        self.assertFalse(r["ok"])
        b = next(c for c in r["groups"][0]["deployments"] if c["id"] == "host-b-m")
        self.assertIn("does not serve 'Qwen-test'", b["problems"][0])
        self.eng_a.stop()
        r = pool.check_pool(self.cfg, self.proxy, chat="none")
        a = next(c for c in r["groups"][0]["deployments"] if c["id"] == "host-a-m")
        self.assertFalse(a["engine"]["reachable"])

    def test_engine_with_key_file(self):
        self.eng_a.key = "engine-key-TESTVALUE"
        kf = self.key_file("engine.key", "engine-key-TESTVALUE")
        cfg = self.make_cfg(hosts={"host-a": {"api_base": self.eng_a.url + "/v1", "api_key_file": kf},
                                   "host-b": {"api_base": self.eng_b.url + "/v1"}})
        self.two_hosts()
        r = pool.check_pool(cfg, self.proxy, chat="none")
        self.assertTrue(r["ok"])
        self.assertNotIn("engine-key-TESTVALUE", json.dumps(r))

    def test_chat_served_by_wrong_deployment_and_failure(self):
        self.two_hosts()
        self.proxy_srv.chat_served_by["host-b-m"] = "host-a-m"
        r = pool.check_pool(self.cfg, self.proxy)
        self.assertFalse(r["ok"])
        self.assertIn("not this deployment", r["groups"][0]["deployments"][1]["problems"][0])
        self.proxy_srv.chat_served_by.clear()
        self.proxy_srv.chat_status["host-b-m"] = 500
        r = pool.check_pool(self.cfg, self.proxy)
        self.assertIn("pinned chat through the proxy failed", r["groups"][0]["deployments"][1]["problems"][0])

    def test_no_test_key_skips_chat_but_still_checks_engines(self):
        self.two_hosts()
        cfg = self.make_cfg(test_key_file=None)
        r = pool.check_pool(cfg, self.proxy)
        self.assertTrue(r["ok"])
        self.assertEqual(r["groups"][0]["deployments"][1]["chat"], {"skipped": "no test key configured"})

    def test_group_level_problems(self):
        self.load()
        r = pool.check_pool(self.cfg, self.proxy)
        self.assertFalse(r["ok"])
        self.assertEqual(r["groups"][0]["problems"], ["group has no deployments"])
        self.load(entry("a", "grp", self.eng_a.url + "/v1", weight=0))
        r = pool.check_pool(self.cfg, self.proxy, chat="none")
        self.assertIn("no active deployment (all weights 0)", r["groups"][0]["problems"])

    def test_unregistered_api_base_is_a_problem(self):
        self.load(entry("a", "grp", self.eng_a.url + "/v2"))
        r = pool.check_pool(self.cfg, self.proxy, chat="none")
        self.assertIn("api_base is not in the host registry", r["groups"][0]["deployments"][0]["problems"])

    def test_allow_list_and_args(self):
        self.two_hosts()
        with self.assertRaisesRegex(ValueError, "allow-list"):
            pool.check_pool(self.cfg, self.proxy, group="other")
        with self.assertRaisesRegex(ValueError, "chat must be"):
            pool.check_pool(self.cfg, self.proxy, chat="sometimes")
        with self.assertRaisesRegex(ValueError, "no managed groups"):
            pool.check_pool(self.make_cfg(groups=[]), self.proxy)

    def test_read_only(self):
        self.two_hosts()
        pool.check_pool(self.cfg, self.proxy, chat="all")
        self.assertTrue(all(m == "GET" or p == "/v1/chat/completions" for m, p, a in self.proxy_srv.requests))


if __name__ == "__main__":
    unittest.main()
