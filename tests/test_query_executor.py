import unittest
from unittest import TestCase

from app import releases
from app.query_executor import QueryExecutor
from app.search import live_search
from tests.support import VIEWER, CatalogCase, nonempty_example


class QueryExecutorTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.generation = self.seed()
        self.query, _ = nonempty_example()

    def _in_process(self):
        with self.catalog.store.transaction() as db:
            return live_search(db, self.query, VIEWER, self.catalog.catalogs)

    def test_process_pool_matches_in_process_result(self):
        executor = QueryExecutor(self.catalog.store, self.catalog.catalogs, worker_count=2).start()
        try:
            with self.catalog.store.transaction() as db:
                pooled, current = executor.run(db, self.query, {
                    "actor": VIEWER.name, "role": VIEWER.role,
                    "revision": 1, "generation": self.generation})
            self.assertEqual(current["generation"], self.generation)
            reference = self._in_process()
            self.assertEqual(pooled["items"], reference["items"])
            self.assertEqual(pooled["metadata"], reference["metadata"])
        finally:
            executor.close()

    def test_pool_pins_the_generation_chosen_by_the_caller(self):
        executor = QueryExecutor(self.catalog.store, self.catalog.catalogs, worker_count=2).start()
        try:
            with self.catalog.store.transaction() as db:
                first = releases.active(db)
                result_a, chosen_a = executor.run(db, self.query, {
                    "actor": VIEWER.name, "role": VIEWER.role,
                    "revision": 1, "generation": first["generation"]})
            # 即使之后发布了新版本，显式指定旧 generation 的任务仍读旧目录。
            from app.policies import stage
            from app.domain.contracts import POLICY
            with self.catalog.store.transaction(write=True) as db:
                revision = stage(db, {**POLICY, "marker": "newer"}, "test")["revision"]
                newer = releases.publish(db, revision, first["generation"], "test")
            with self.catalog.store.transaction() as db:
                result_b, chosen_b = executor.run(db, self.query, {
                    "actor": VIEWER.name, "role": VIEWER.role,
                    "revision": 1, "generation": first["generation"]})
            self.assertEqual(chosen_b["generation"], newer["generation"])
            # 任务载荷锁定的仍是旧代，worker 不允许擅自切换。
            self.assertEqual(result_b["items"], result_a["items"])
            self.assertEqual(result_b["metadata"], result_a["metadata"])
        finally:
            executor.close()


if __name__ == "__main__":
    unittest.main()
