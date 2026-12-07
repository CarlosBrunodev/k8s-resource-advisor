import os
import unittest
from unittest import mock

from app.config import Settings


def load(**env):
    base = {"PROMETHEUS_URL": "http://prometheus.test"}
    with mock.patch.dict(os.environ, {**base, **env}, clear=True):
        return Settings.from_env()


class CpuFloorTests(unittest.TestCase):
    def test_defaults_are_the_team_minimums(self):
        s = load()
        self.assertEqual(s.cpu_floor_m, 100)
        self.assertEqual(s.cpu_limit_floor_m, 250)

    def test_old_configmap_values_cannot_lower_the_floors(self):
        # ConfigMap antigo (10m) ou valores menores que o mínimo não podem reduzir os pisos
        s = load(CPU_FLOOR_MILLICORES="10", CPU_LIMIT_FLOOR_MILLICORES="50")
        self.assertEqual(s.cpu_floor_m, 100)
        self.assertEqual(s.cpu_limit_floor_m, 250)

    def test_env_can_raise_the_floors(self):
        s = load(CPU_FLOOR_MILLICORES="200", CPU_LIMIT_FLOOR_MILLICORES="500")
        self.assertEqual(s.cpu_floor_m, 200)
        self.assertEqual(s.cpu_limit_floor_m, 500)


if __name__ == "__main__":
    unittest.main()
