import http.client
import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase

from tests.support import CatalogCase

VIEW_TOKEN = "prefork-viewer-is-local-only-0001"
EDIT_TOKEN = "prefork-editor-is-local-only-0002"
PUBLISH_TOKEN = "prefork-publisher-is-local-only-0003"


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class PreforkHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.seed()
        self.port = _free_port()
        env = {
            **os.environ,
            "CATALOG_VIEWER_TOKEN": VIEW_TOKEN,
            "CATALOG_EDITOR_TOKEN": EDIT_TOKEN,
            "CATALOG_PUBLISHER_TOKEN": PUBLISH_TOKEN,
        }
        self.process = subprocess.Popen(
            [sys.executable, "-m", "app", "--db", str(self.database),
             "serve", "--host", "127.0.0.1", "--port", str(self.port), "--workers", "3"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(self._terminate)
        self._wait_until_ready()

    def _terminate(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()

    def _wait_until_ready(self):
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(f"server exited early: {self.process.stderr.read()}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.1)
        raise AssertionError("prefork server did not become ready")

    def _request(self, body):
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            client.request("POST", "/v1/search", json.dumps(body),
                           {"Authorization": f"Bearer {VIEW_TOKEN}",
                            "Content-Type": "application/json"})
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_concurrent_queries_share_consistent_versions_across_workers(self):
        query = {"text": "bread", "x_km": 0.0, "y_km": 0.0, "radius_km": 30,
                 "start": 1020, "end": 1070, "quantity": 1, "minute": 960}

        def one_query(_):
            status, result = self._request({"query": query})
            self.assertEqual(status, 200)
            # 同一时刻所有 worker 必须返回同一代；结果只含已发布版本的完整一版。
            return result["generation"], result["snapshot"], len(result["items"])

        with ThreadPoolExecutor(max_workers=12) as pool:
            answers = list(pool.map(one_query, range(120)))
        generations = {generation for generation, _checksum, _count in answers}
        self.assertEqual(len(generations), 1)
        # 同一代内窗口数量在所有 worker 上一致，证明目录没有跨代混用。
        counts = {count for _generation, _checksum, count in answers}
        self.assertEqual(len(counts), 1)

    def test_p95_latency_under_load(self):
        query = {"text": "bread", "x_km": 0.0, "y_km": 0.0, "radius_km": 5,
                 "start": 1020, "end": 1200, "quantity": 1, "minute": 960}
        for _ in range(20):  # 预热各 worker 的目录缓存
            self._request({"query": query})
        latencies = []

        def timed_query(_):
            started = time.perf_counter()
            status, _result = self._request({"query": query})
            latencies.append((time.perf_counter() - started) * 1000)
            return status

        with ThreadPoolExecutor(max_workers=12) as pool:
            statuses = list(pool.map(timed_query, range(200)))
        self.assertEqual(set(statuses), {200})
        ordered = sorted(latencies)
        p95 = ordered[int(len(ordered) * 0.95)]
        self.assertLess(p95, 60.0, f"prefork p95 {p95:.1f}ms exceeded 60ms")
