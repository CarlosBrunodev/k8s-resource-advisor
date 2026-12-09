"""Reconsulta rápida do namespace após aplicar uma sugestão."""
import unittest

from app.analysis import MIB
from app.service import FAST_REFRESH_SECONDS, WATCH_SECONDS, AnalysisService
from tests.fakes import FakeProm, make_settings

NOW = 1_700_000_000.0


def cluster():
    fake = FakeProm()
    fake.add_rs("shop", "api-7d9f8b6c5d", "api")
    fake.add_pod("shop", "api-7d9f8b6c5d-x1", rs="api-7d9f8b6c5d", cpu=0.2, mem=300 * MIB,
                 req_cpu=0.1, req_mem=256 * MIB, lim_cpu=0.5, lim_mem=512 * MIB)
    fake.add_rs("other", "web-5c6b7d8e9f", "web")
    fake.add_pod("other", "web-5c6b7d8e9f-a1", rs="web-5c6b7d8e9f", cpu=0.1, mem=100 * MIB,
                 req_cpu=0.1, req_mem=128 * MIB, lim_cpu=0.5, lim_mem=256 * MIB)
    return fake


def current(workload, resource, kind):
    return next(i["current"] for i in workload["items"] if (i["resource"], i["kind"]) == (resource, kind))


class NamespaceRefreshTests(unittest.TestCase):
    def setUp(self):
        self.fake = cluster()
        self.clock = [NOW]
        self.service = AnalysisService(make_settings(), client=self.fake, clock=lambda: self.clock[0])
        self.service.snapshot()
        self.fake.range_calls.clear()

    def change_requests(self):
        """Simula o kube-state-metrics publicando o request novo depois do apply."""
        for p in self.fake.pods:
            p["req_cpu"] = 0.3
        self.fake.range_calls.clear()

    def test_without_watch_the_cache_is_reused(self):
        self.change_requests()
        self.clock[0] = NOW + 60
        _, workload, _ = self.service.workload("shop", "Deployment", "api")
        self.assertEqual(current(workload, "cpu", "request"), 100.0)
        self.assertEqual(self.fake.range_calls, [])

    def test_watched_namespace_is_requeried_alone_and_shows_new_values(self):
        self.service.watch_namespace("shop")
        self.change_requests()

        self.clock[0] = NOW + FAST_REFRESH_SECONDS - 1  # coleta completa ainda recente
        self.service.workload("shop", "Deployment", "api")
        self.assertEqual(self.fake.range_calls, [])

        self.clock[0] = NOW + FAST_REFRESH_SECONDS
        meta, workload, charts = self.service.workload("shop", "Deployment", "api")
        self.assertEqual(current(workload, "cpu", "request"), 300.0)
        self.assertTrue(meta["watching"])
        self.assertTrue(charts)
        self.assertTrue(self.fake.range_calls)
        self.assertTrue(all('namespace="shop"' in q for q in self.fake.range_calls))

        # o outro namespace continua no snapshot, com os valores da coleta completa
        _, other, _ = self.service.workload("other", "Deployment", "web")
        self.assertEqual(current(other, "cpu", "request"), 100.0)
        snap, _, _ = self.service.snapshot()
        self.assertEqual({w["namespace"] for w in snap["workloads"]}, {"shop", "other"})

    def test_requery_is_rate_limited(self):
        self.service.watch_namespace("shop")
        self.clock[0] = NOW + FAST_REFRESH_SECONDS
        self.service.workload("shop", "Deployment", "api")
        calls = len(self.fake.range_calls)
        self.clock[0] = NOW + FAST_REFRESH_SECONDS + 5
        self.service.workload("shop", "Deployment", "api")
        self.assertEqual(len(self.fake.range_calls), calls)

    def test_watch_expires(self):
        self.service.watch_namespace("shop")
        self.change_requests()
        self.clock[0] = NOW + WATCH_SECONDS
        meta, workload, _ = self.service.workload("shop", "Deployment", "api")
        self.assertFalse(meta["watching"])
        self.assertEqual(current(workload, "cpu", "request"), 100.0)
        self.assertEqual(self.fake.range_calls, [])

    def test_requery_failure_keeps_snapshot(self):
        self.service.watch_namespace("shop")
        self.fake.fail = True
        self.clock[0] = NOW + FAST_REFRESH_SECONDS
        meta, workload, _ = self.service.workload("shop", "Deployment", "api")
        self.assertEqual(current(workload, "cpu", "request"), 100.0)
        self.assertFalse(meta["stale"])

    def test_full_refresh_replaces_namespace_requery(self):
        self.service.watch_namespace("shop")
        self.change_requests()
        self.clock[0] = NOW + FAST_REFRESH_SECONDS
        self.service.workload("shop", "Deployment", "api")
        self.service.snapshot(force=True)
        self.assertEqual(self.service._ns_cols, {})
        snap, _, _ = self.service.snapshot()
        shop = next(w for w in snap["workloads"] if w["namespace"] == "shop")
        self.assertEqual(current(shop, "cpu", "request"), 300.0)


class RollingUpdateTests(unittest.TestCase):
    def test_newest_pod_defines_current_value_during_rollout(self):
        fake = FakeProm()
        fake.add_rs("shop", "api-old111111", "api")
        fake.add_rs("shop", "api-new222222", "api")
        # pod antigo ainda terminando: os dois têm amostra no último instante
        fake.add_pod("shop", "api-old111111-a1", rs="api-old111111", cpu=0.2, mem=300 * MIB,
                     req_cpu=0.1, req_mem=256 * MIB)
        fake.add_pod("shop", "api-new222222-b1", rs="api-new222222", cpu=0.2, mem=300 * MIB,
                     req_cpu=0.3, req_mem=256 * MIB, first=NOW - 3600)
        service = AnalysisService(make_settings(), client=fake, clock=lambda: NOW)
        _, workload, _ = service.workload("shop", "Deployment", "api")
        self.assertEqual(current(workload, "cpu", "request"), 300.0)


if __name__ == "__main__":
    unittest.main()
