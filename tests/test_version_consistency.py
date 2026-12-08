import threading
from unittest import TestCase

from app import releases
from app.domain.contracts import RECORDS
from app.domain.engine import search_catalog
from app.errors import Conflict
from app.inventory import ingest
from app.policies import stage
from tests.support import EDITOR, PUBLISHER, VIEWER, CatalogCase, nonempty_example


def _policy(blacked_shops):
    blackouts = [{"shop": shop, "start": 1000, "end": 1200, "reason": "停电"}
                 for shop in blacked_shops]
    return {"category_aliases": {"loaf": ["bread"], "bakery": ["bread", "pastry", "wholegrain"]},
            "recall_limit": 20, "blackouts": blackouts}


class VersionConsistencyTests(CatalogCase):
    def _publish_policy(self, policy, expected, key):
        revision = stage_revision(self.catalog, policy)
        return self.edit("publish", {"revision": revision, "expected_generation": expected}, key)

    def test_each_result_reflects_exactly_one_complete_version(self):
        generation = self.seed()
        query, _ = nonempty_example()
        # 准备两套策略并各自发布，形成两个内容确定、可来回切换的版本。
        shops = sorted({row["shop"] for row in RECORDS})
        published_a = self._publish_policy(_policy(shops[:1]), generation, "to-a")
        gen_a, rev_a = published_a["generation"], published_a["revision"]
        published_b = self._publish_policy(_policy(shops[2:3]), gen_a, "to-b")
        gen_b, rev_b = published_b["generation"], published_b["revision"]
        self.assertEqual(gen_b, generation + 2)

        stop = threading.Event()
        errors = []

        def reader():
            while not stop.is_set():
                result = self.catalog.search(VIEWER, query)
                observed = result["generation"]
                # 用结果声明的那一代不可变目录重算同一查询，必须逐字段相等，
                # 证明窗口、顺序与数量全部来自同一版，没有跨代混用。
                with self.catalog.store.transaction() as db:
                    catalog = self.catalog.catalogs.get(db, releases.get_release(db, observed))
                expected = search_catalog(catalog, query, {
                    "actor": VIEWER.name, "role": VIEWER.role,
                    "revision": catalog.revision, "generation": observed})
                if result["items"] != expected["items"] or result["metadata"] != expected["metadata"]:
                    errors.append(observed)

        def writer():
            # 交替发布两套已存在的策略修订；CAS 失败就重读当前代再重试。
            revisions = [rev_b, rev_a, rev_b, rev_a]
            for index, revision in enumerate(revisions):
                while not stop.is_set():
                    current = self.catalog.status()["generation"]
                    try:
                        self.edit("publish", {"revision": revision,
                                              "expected_generation": current}, f"switch-{index}")
                        break
                    except Conflict:
                        continue

        readers = [threading.Thread(target=reader) for _ in range(6)]
        publisher = threading.Thread(target=writer)
        for thread in readers:
            thread.start()
        publisher.start()
        publisher.join()
        stop.set()
        for thread in readers:
            thread.join(5)
        self.assertEqual(errors, [])

    def test_failed_publication_keeps_old_version_intact(self):
        generation = self.seed()
        query, _ = nonempty_example()
        before = self.catalog.search(VIEWER, query)
        revision = stage_revision(self.catalog, _policy(sorted({r["shop"] for r in RECORDS})[:1]))
        # 过期的 expected_generation 必须导致比较并交换失败。
        with self.assertRaises(Conflict):
            self.edit("publish", {"revision": revision, "expected_generation": generation + 99}, "stale")
        # 校验失败（样例不命中）同样不能上线。
        failing = {"revision": revision, "expected_generation": generation, "require_match": True,
                   "examples": [[query, "definitely-wrong-id"]]}
        with self.assertRaises(Conflict):
            self.edit("publish", failing, "failed-checks")
        active_generation = self.catalog.status()["generation"]
        self.assertEqual(active_generation, generation)
        after = self.catalog.search(VIEWER, query)
        self.assertEqual(after, before)

    def test_successful_publish_is_used_by_the_next_query(self):
        generation = self.seed()
        query, _ = nonempty_example()
        shop = RECORDS[0]["shop"]
        revision = stage_revision(self.catalog, _policy([shop]))
        new_generation = self.edit("publish", {"revision": revision,
                                               "expected_generation": generation}, "close-shop")["generation"]
        self.assertGreater(new_generation, generation)
        result = self.catalog.search(VIEWER, query)
        self.assertEqual(result["generation"], new_generation)
        # 闭店店铺的窗口在发布成功后的下一次查询立即消失。
        self.assertNotIn(shop, {item["shop"] for item in result["items"]})


def stage_revision(catalog, policy):
    with catalog.store.transaction(write=True) as db:
        return stage(db, policy, "test")["revision"]
