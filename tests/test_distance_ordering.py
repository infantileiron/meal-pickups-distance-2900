import math
from unittest import TestCase

from app.domain.availability import valid_policy
from app.domain.catalog import CATEGORY_CODE, LiveCatalog
from app.domain.contracts import POLICY
from app.domain.engine import evaluate, search_catalog


def _catalog(records, policy=POLICY):
    release = {"generation": 1, "revision": 1, "checksum": "test"}
    snap = [(row["id"], 1, row) for row in records]
    return LiveCatalog.build(release, snap, policy)


def _window(identity, x, y, start=1020, end=1080, category="bread", shop=None, capacity=8):
    return {"id": identity, "shop": shop or f"shop-{identity}", "category": category,
            "x_km": x, "y_km": y, "start": start, "end": end,
            "capacity": capacity, "bookings": []}


class DistanceOrderingTests(TestCase):
    def _query(self, **overrides):
        base = {"text": "bread", "x_km": 0.0, "y_km": 0.0, "radius_km": 2,
                "start": 1000, "end": 1100, "quantity": 1, "minute": 900}
        base.update(overrides)
        return base

    def test_centimeter_scale_distances_remain_visible(self):
        # 两个窗口相距仅 0.0004 km（40 厘米），旧的 3 位小数会都显示成 0.000。
        near = _window("MP-NEAR", 0.0010, 0.0)
        far = _window("MP-FAR", 0.0014, 0.0)
        result = search_catalog(_catalog([near, far]), self._query(), {})
        order = [item["id"] for item in result["items"]]
        self.assertEqual(order, ["MP-NEAR", "MP-FAR"])
        first, second = result["items"]
        self.assertNotEqual(first["distance_km"], second["distance_km"])
        self.assertEqual(first["distance_m"], 1.0)
        self.assertEqual(second["distance_m"], 1.4)
        self.assertEqual(first["distance_km"], 0.001)
        self.assertEqual(second["distance_km"], 0.0014)

    def test_full_precision_distance_drives_order_not_rounding(self):
        # 距离差 5 厘米；按 3 位小数公里会并列，必须仍按真实距离排序。
        close = _window("MP-CLOSE", 0.1000, 0.0)
        further = _window("MP-FURTHER", 0.1005, 0.0)
        result = search_catalog(_catalog([further, close]), self._query(radius_km=1), {})
        self.assertEqual([item["id"] for item in result["items"]], ["MP-CLOSE", "MP-FURTHER"])

    def test_opening_time_cannot_displace_closer_window(self):
        # 更近的窗口开门更晚，距离顺序也不能被开门时间顶掉。
        closer_late = _window("MP-CLOSE", 0.2, 0.0, start=1050, end=1090)
        farther_early = _window("MP-EARLY", 0.5, 0.0, start=1020, end=1090)
        result = search_catalog(_catalog([closer_late, farther_early]),
                                self._query(radius_km=1, start=1000, end=1100), {})
        self.assertEqual([item["id"] for item in result["items"]], ["MP-CLOSE", "MP-EARLY"])
        # 纯函数路径与索引路径给出相同的距离优先顺序。
        pure = evaluate(self._query(radius_km=1, start=1000, end=1100),
                        [closer_late, farther_early], POLICY, {})
        self.assertEqual([item["id"] for item in pure["items"]], ["MP-CLOSE", "MP-EARLY"])

    def test_exact_tie_uses_stable_id_only(self):
        # 完全相同坐标时，距离严格相等，才退到 id 的稳定字典序。
        a = _window("MP-A", 0.3, 0.4)
        b = _window("MP-B", 0.3, 0.4)
        result = search_catalog(_catalog([b, a]), self._query(radius_km=1), {})
        self.assertEqual([item["id"] for item in result["items"]], ["MP-A", "MP-B"])
        self.assertEqual(result["items"][0]["distance_km"], result["items"][1]["distance_km"])

    def test_distance_matches_euclidean_value(self):
        row = _window("MP-X", 0.3, 0.4)  # 距离恰为 0.5 km
        result = search_catalog(_catalog([row]), self._query(radius_km=1), {})
        self.assertEqual(result["items"][0]["distance_km"], 0.5)
        self.assertEqual(result["items"][0]["distance_m"], 500.0)

    def test_category_codes_cover_known_categories(self):
        self.assertEqual(set(CATEGORY_CODE), {"bread", "pastry", "wholegrain"})
        valid_policy(POLICY)
