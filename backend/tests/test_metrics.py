import re
import threading
import unittest
import urllib.request

from app import metrics
from app.analysis import MIB
from app.server import make_server
from app.service import AnalysisService
from tests.fakes import FakeProm, make_settings

NOW = 1_700_000_000.0


def cluster():
    """api subdimensionado com throttling alto; web adequado; worker-1 ocupado e worker-2 ocioso."""
    fake = FakeProm()
    fake.add_node("cp-1", cpu=2, mem=4096 * MIB, role="control-plane")
    fake.add_node("worker-1", cpu=1, mem=1024 * MIB)
    fake.add_node("worker-2", cpu=8, mem=16384 * MIB)
    fake.add_rs("shop", "api-7d9f8b6c5d", "api")
    fake.add_pod("shop", "api-7d9f8b6c5d-x1", rs="api-7d9f8b6c5d", cpu=0.2, mem=300 * MIB,
                 req_cpu=0.1, req_mem=256 * MIB, lim_cpu=0.25, lim_mem=512 * MIB, throttle=0.2,
                 node="worker-1")
    fake.add_rs("shop", "web-ccccc3333", "web")
    fake.add_pod("shop", "web-ccccc3333-z", deployment="web", rs="web-ccccc3333",
                 cpu=0.1, mem=100 * MIB, req_cpu=0.12, req_mem=120 * MIB, lim_cpu=0.25, lim_mem=120 * MIB,
                 node="worker-1")
    fake.add_pod("ops", "big-0", deployment="big", cpu=0.5, mem=512 * MIB,
                 req_cpu=0.7, req_mem=700 * MIB, lim_cpu=1.0, lim_mem=1024 * MIB, node="worker-1")
    return fake


def parse(text):
    """{(nome, frozenset(labels)): valor} a partir do texto de exposição."""
    samples = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = re.match(r'^([a-z_:]+)(?:\{(.*)\})? (\S+)$', line)
        assert match, f"linha inválida: {line!r}"
        name, labels, value = match.groups()
        pairs = frozenset(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', labels or ""))
        samples[(name, pairs)] = float(value)
    return samples


def value(samples, name, **labels):
    return samples[("resource_advisor_" + name, frozenset(labels.items()))]


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.fake = cluster()
        self.service = AnalysisService(make_settings(), client=self.fake, clock=lambda: NOW)
        self.text = metrics.render(self.service)
        self.samples = parse(self.text)

    def test_every_family_has_help_and_type(self):
        names = {name for name, _ in self.samples}
        for name in names:
            self.assertIn(f"# HELP {name} ", self.text)
            self.assertIn(f"# TYPE {name} gauge", self.text)

    def test_up_and_window(self):
        self.assertEqual(value(self.samples, "analysis_up"), 1)
        self.assertEqual(value(self.samples, "nodes_up"), 1)
        self.assertEqual(value(self.samples, "analysis_window_seconds"), 7 * 86400)
        self.assertEqual(value(self.samples, "analysis_available_window_seconds"), 7 * 86400)
        self.assertEqual(value(self.samples, "analysis_partial_window"), 0)
        self.assertEqual(value(self.samples, "analysis_stale"), 0)

    def test_workload_and_item_status(self):
        api = dict(namespace="shop", kind="Deployment", workload="api")
        self.assertEqual(value(self.samples, "workload_status", **api, status="desvio"), 1)
        self.assertEqual(value(self.samples, "workload_status", **api, status="adequado"), 0)
        self.assertEqual(value(self.samples, "workload_status", namespace="shop", kind="Deployment",
                               workload="web", status="adequado"), 1)
        item = dict(**api, container="app", resource="cpu", type="request")
        self.assertEqual(value(self.samples, "recommendation_status", **item, status="subdimensionado"), 1)
        self.assertAlmostEqual(value(self.samples, "resource_current", **item), 0.1)
        self.assertAlmostEqual(value(self.samples, "resource_suggested", **item), 0.24)
        self.assertAlmostEqual(value(self.samples, "resource_adjustment", **item), 0.14)
        mem = dict(**api, container="app", resource="memory", type="request")
        self.assertEqual(value(self.samples, "resource_current", **mem), 256 * MIB)

    def test_counts_by_status(self):
        self.assertEqual(value(self.samples, "workloads", status="desvio"), 2)  # api e big
        self.assertEqual(value(self.samples, "workloads", status="adequado"), 1)
        self.assertEqual(value(self.samples, "recommendations", resource="cpu", type="request",
                               status="subdimensionado"), 1)
        self.assertEqual(value(self.samples, "namespace_workloads", namespace="shop", status="desvio"), 1)

    def test_throttling(self):
        api = dict(namespace="shop", kind="Deployment", workload="api", container="app")
        self.assertAlmostEqual(value(self.samples, "container_cpu_throttling_ratio", **api), 0.2)
        self.assertEqual(value(self.samples, "containers_high_throttling"), 1)
        self.assertAlmostEqual(value(self.samples, "throttling_threshold_ratio"), 0.05)

    def test_nodes(self):
        self.assertEqual(value(self.samples, "nodes_workers"), 2)
        self.assertEqual(value(self.samples, "nodes_overprovisioned"), 1)
        self.assertEqual(value(self.samples, "node_overprovisioned", node="worker-2", role="worker"), 1)
        self.assertEqual(value(self.samples, "node_overprovisioned", node="worker-1", role="worker"), 0)
        self.assertEqual(value(self.samples, "node_status", node="worker-1", role="worker", status="sobrecarregado"), 1)
        self.assertEqual(value(self.samples, "nodes", status="sobrecarregado"), 1)
        self.assertEqual(value(self.samples, "node_allocatable", node="worker-2", role="worker", resource="cpu"), 8)
        self.assertAlmostEqual(value(self.samples, "node_requests", node="worker-1", role="worker", resource="cpu"),
                               0.92)

    def test_prometheus_down_without_snapshot_reports_up_zero(self):
        self.fake.fail = True
        fresh = AnalysisService(make_settings(), client=self.fake, clock=lambda: NOW)
        samples = parse(metrics.render(fresh))
        self.assertEqual(value(samples, "analysis_up"), 0)
        self.assertEqual(value(samples, "nodes_up"), 0)
        self.assertNotIn(("resource_advisor_workloads", frozenset({("status", "desvio")})), samples)

    def test_label_escaping(self):
        reg = metrics.Registry()
        reg.gauge("x", "teste")(1, name='a"b\\c\nd')
        self.assertIn('resource_advisor_x{name="a\\"b\\\\c\\nd"} 1', reg.render())


class MetricsEndpointTests(unittest.TestCase):
    def test_metrics_route_serves_text_format(self):
        service = AnalysisService(make_settings(), client=cluster(), clock=lambda: NOW)
        server = make_server(service, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/metrics"
            with urllib.request.urlopen(url, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(resp.headers["Content-Type"].startswith("text/plain; version=0.0.4"))
                body = resp.read().decode()
            self.assertIn("resource_advisor_analysis_up 1", body)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
