"""The scratch-proxy scenarios against the fake proxy, so the script itself is known to work."""
import unittest

from tests.fakes import Env
from tests.scratch import Scenarios


class FakeScenarios(Scenarios, Env):
    GROUPS = ["zz_test"]
    model = "Qwen-test"


class FakeScenariosModelPerHost(Scenarios, Env):
    GROUPS = ["zz_test"]
    model = "host-a=Qwen-test,host-b=Other-test"

    def setUp(self):
        super().setUp()
        self.eng_b.ids = ["Other-test"]


if __name__ == "__main__":
    unittest.main()
