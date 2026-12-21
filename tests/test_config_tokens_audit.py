import json
import os
import unittest

from litellm_pc_mcp import config
from litellm_pc_mcp.audit import Audit, redact
from litellm_pc_mcp.tokens import TokenStore
from tests.fakes import Env


class ConfigTests(Env):
    def test_valid(self):
        c = self.make_cfg()
        self.assertEqual(c.groups, ["grp"])
        self.assertEqual(c.host_for_base(self.eng_a.url + "/v1/").name, "host-a")  # trailing slash is normalised
        self.assertIsNone(c.host_for_base("http://elsewhere:1/v1"))

    def test_rejects(self):
        base = {"litellm_url": "http://x:1", "admin_key_file": "/k"}
        for bad, text in [
            ({"bogus": 1}, "unknown config key"),
            ({"litellm_url": "ftp://x"}, "litellm_url"),
            ({"hosts": {"Bad Name": {"api_base": "http://h:1/v1"}}}, "host name"),
            ({"hosts": {"a": {"api_base": "http://h:1/v1"}, "b": {"api_base": "http://h:1/v1/"}}}, "same api_base"),
            ({"hosts": {"a": {"api_base": "http://h:1/v1", "cmd": "x"}}}, "unknown key"),
            ({"hosts": {"a": {}}}, "api_base"),
            ({"listen_port": 70000}, "listen_port"),
            ({"groups": "grp"}, "groups"),
            ({"chat_timeout": 0}, "chat_timeout"),
        ]:
            with self.assertRaisesRegex(config.ConfigError, text):
                config.parse({**base, **bad})
        with self.assertRaisesRegex(config.ConfigError, "missing config key"):
            config.parse({"litellm_url": "http://x:1"})

    def test_secret_file_rules(self):
        self.assertEqual(config.read_secret(self.admin_file), "sk-admin-TESTVALUE")
        loose = self.key_file("loose.key", "v", 0o644)
        with self.assertRaisesRegex(config.ConfigError, "must not be readable"):
            config.read_secret(loose)
        with self.assertRaisesRegex(config.ConfigError, "empty"):
            config.read_secret(self.key_file("empty.key", ""))
        with self.assertRaisesRegex(config.ConfigError, "missing"):
            config.read_secret(os.path.join(self.tmp, "nope"))

    def test_load_errors_do_not_echo_file_content(self):
        p = os.path.join(self.tmp, "c.json")
        with open(p, "w") as f:
            f.write("{not json")
        with self.assertRaisesRegex(config.ConfigError, "not valid JSON"):
            config.load(p)


class TokenTests(Env):
    def test_make_check_revoke(self):
        ts = TokenStore(self.cfg.tokens_path)
        tok = ts.make("claude", "read")
        self.assertTrue(tok.startswith("lpm_"))
        with open(self.cfg.tokens_path) as f:
            raw = f.read()
        self.assertNotIn(tok, raw)  # only the hash is stored
        self.assertEqual(oct(os.stat(self.cfg.tokens_path).st_mode & 0o777), "0o600")
        self.assertEqual(ts.check("Bearer " + tok, "1.1.1.1"), ("claude", "read"))
        self.assertIsNone(ts.check("Bearer " + tok + "x", "1.1.1.1"))
        self.assertIsNone(ts.check(None, "1.1.1.1"))
        self.assertEqual(ts.list(), {"claude": {"scope": "read", "created": ts.list()["claude"]["created"]}})
        ts.revoke("claude")
        self.assertIsNone(ts.check("Bearer " + tok, "1.1.1.1"))

    def test_name_and_scope_rules(self):
        ts = TokenStore(self.cfg.tokens_path)
        ts.make("a", "control")
        for name, scope in [("a", "read"), ("Bad Name", "read"), ("b", "admin")]:
            with self.assertRaises(ValueError):
                ts.make(name, scope)
        with self.assertRaises(ValueError):
            ts.revoke("missing")

    def test_lockout_after_repeated_failures(self):
        ts = TokenStore(self.cfg.tokens_path)
        tok = ts.make("c", "read")
        for _ in range(10):
            self.assertIsNone(ts.check("Bearer wrong", "9.9.9.9"))
        self.assertTrue(ts.locked_out("9.9.9.9"))
        self.assertIsNone(ts.check("Bearer " + tok, "9.9.9.9"))  # even a valid token is refused while locked out
        self.assertEqual(ts.check("Bearer " + tok, "8.8.8.8"), ("c", "read"))  # other addresses are unaffected


class AuditTests(Env):
    def test_redaction(self):
        r = redact({"api_key": "x", "Authorization": "y", "nested": {"my_token": "z", "ok": 1}, "list": [{"password": "p"}], "s": "a" * 600})
        self.assertEqual(r["api_key"], "<redacted>")
        self.assertEqual(r["Authorization"], "<redacted>")
        self.assertEqual(r["nested"], {"my_token": "<redacted>", "ok": 1})
        self.assertEqual(r["list"], [{"password": "<redacted>"}])
        self.assertTrue(r["s"].endswith("...") and len(r["s"]) < 510)

    def test_write_tail_filters(self):
        a = Audit(self.cfg.audit_path)
        a.write(token="t1", tool="add_deployment", args={"id": "x", "api_key": "SECRET"}, result="ok")
        a.write(token="t2", tool="drain", args={"id": "y"}, result="ok")
        a.write(event="auth_failed", ip="1.2.3.4")
        self.assertEqual(oct(os.stat(self.cfg.audit_path).st_mode & 0o777), "0o600")
        with open(self.cfg.audit_path) as f:
            self.assertNotIn("SECRET", f.read())
        e = a.tail()
        self.assertEqual([x.get("event") or x["tool"] for x in e], ["auth_failed", "drain", "add_deployment"])  # newest first
        self.assertEqual([x["tool"] for x in a.tail(tool="drain")], ["drain"])
        self.assertEqual([x["token"] for x in a.tail(token="t1")], ["t1"])
        self.assertEqual(len(a.tail(limit=1)), 1)
        self.assertEqual(Audit(os.path.join(self.tmp, "none.jsonl")).tail(), [])

    def test_tail_skips_corrupt_lines(self):
        a = Audit(self.cfg.audit_path)
        a.write(tool="x")
        with open(self.cfg.audit_path, "a") as f:
            f.write("not json\n")
        self.assertEqual(len(a.tail()), 1)


if __name__ == "__main__":
    unittest.main()
