import os
import random
import tempfile
import time
import unittest
from pathlib import Path

from app import releases
from app.access import Actor
from app.inventory import ingest
from app.policies import stage
from app.service import CatalogService

WINDOW_COUNT = 30_000
BATCH_SIZE = 200
P95_LIMIT_MS = 60.0
# 受限的 CI 容器可显式关闭硬性性能断言；本地默认按验收口径执行。
PERF_ENABLED = os.environ.get("CATALOG_RUN_PERF", "1") != "0"


def percentile(values, ratio):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * ratio))]


def build_service(window_count):
    random.seed(7)
    records = [{
        "id": f"MP-{index:06d}", "shop": f"shop-{index % 50}",
        "category": random.choice(["bread", "wholegrain", "pastry"]),
        "x_km": round(random.uniform(-10, 10), 4), "y_km": round(random.uniform(-10, 10), 4),
        "start": random.choice([960, 1020, 1080]), "end": random.choice([1140, 1200, 1260]),
        "capacity": random.randint(1, 10), "bookings": [],
    } for index in range(window_count)]
    policy = {"category_aliases": {"loaf": ["bread"], "bakery": ["bread", "pastry", "wholegrain"]},
              "recall_limit": 20, "blackouts": []}
    directory = tempfile.TemporaryDirectory()
    service = CatalogService(Path(directory.name) / "catalog.sqlite3")
    with service.store.transaction(write=True) as db:
        for offset in range(0, window_count, 1000):
            ingest(db, [{"id": row["id"], "sequence": 1, "record": row}
                        for row in records[offset:offset + 1000]])
        revision = stage(db, policy, "perf")["revision"]
        releases.publish(db, revision, 0, "perf")
    return service, directory, records


def make_queries(count):
    random.seed(13)
    return [{
        "text": random.choice(["bread", "pastry", "wholegrain", "loaf", "bakery"]),
        "x_km": round(random.uniform(-5, 5), 3), "y_km": round(random.uniform(-5, 5), 3),
        "radius_km": random.choice([1, 2, 3, 5, 10]), "start": 1020, "end": 1200,
        "quantity": random.randint(1, 4), "minute": 960,
    } for _ in range(count)]


@unittest.skipUnless(PERF_ENABLED, "performance assertion disabled by CATALOG_RUN_PERF=0")
class PerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service, cls.directory, cls.records = build_service(WINDOW_COUNT)
        cls.queries = make_queries(BATCH_SIZE)
        cls.actor = Actor("perf-viewer", "viewer")
        cls.service.search(cls.actor, cls.queries[0])  # 预热目录缓存

    @classmethod
    def tearDownClass(cls):
        cls.service.close()
        cls.directory.cleanup()

    def test_p95_under_limit_for_batches_of_200_queries(self):
        latencies = []
        for _ in range(5):  # 5 批，每批 200 次查询
            for query in self.queries:
                started = time.perf_counter()
                self.service.search(self.actor, query)
                latencies.append((time.perf_counter() - started) * 1000)
        p95 = percentile(latencies, 0.95)
        self.assertLess(p95, P95_LIMIT_MS,
                        f"p95 {p95:.1f}ms exceeded {P95_LIMIT_MS}ms over {len(latencies)} queries")

    def test_first_query_builds_immutable_catalog_then_reuses_it(self):
        self.assertEqual(len(self.service.catalogs), 1)
        with self.service.store.transaction() as db:
            generation = releases.active(db)["generation"]
        self.assertEqual(self.service.catalogs.cached_generations(), (generation,))
