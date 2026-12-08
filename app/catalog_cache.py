"""发布目录的进程内缓存。

每个 generation 对应一个不可变 LiveCatalog。缓存命中时查询无需再读
SQLite、解析 3 万个 JSON 文档或重算校验和；发布产生新 generation 后，
下一次查询会构建并切换到全新目录，旧目录在被淘汰前保持只读可用。
正在进行的查询持有自己的目录引用，因此永远读到完整的一版，不会跨代
混用窗口、顺序与数量。
"""

from collections import OrderedDict
from threading import RLock

from app.domain.catalog import LiveCatalog
from app.inventory import snapshot_digest
from app.policies import get as get_policy
from app.releases import materialized


class CatalogCache:
    def __init__(self, max_generations=4):
        if type(max_generations) is not int or max_generations < 1:
            raise ValueError("max_generations must be a positive integer")
        self._max = max_generations
        self._entries = OrderedDict()
        self._lock = RLock()

    @staticmethod
    def _load(db, release):
        # 先按校验和核对快照，再构建目录；存储被篡改时直接拒绝，绝不缓存脏数据。
        records = materialized(db, release["generation"])
        if snapshot_digest(records) != release["checksum"]:
            from app.errors import Conflict
            raise Conflict("Published snapshot does not match its checksum")
        policy = get_policy(db, release["revision"])
        return LiveCatalog.build(release, records, policy)

    def get(self, db, release):
        generation = release["generation"]
        with self._lock:
            catalog = self._entries.get(generation)
            if catalog is not None:
                self._entries.move_to_end(generation)
                return catalog
        # 构建在锁外完成，避免首次加载阻塞其他代的命中查询。
        catalog = self._load(db, release)
        with self._lock:
            existing = self._entries.get(generation)
            if existing is not None:
                self._entries.move_to_end(generation)
                return existing
            self._entries[generation] = catalog
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
            return catalog

    def invalidate(self, generation=None):
        with self._lock:
            if generation is None:
                self._entries.clear()
            else:
                self._entries.pop(generation, None)

    def cached(self, generation):
        """只读返回某代目录，未缓存时返回 None，不触发任何数据库访问。"""
        with self._lock:
            return self._entries.get(generation)

    def cached_generations(self):
        with self._lock:
            return tuple(self._entries)

    def __len__(self):
        with self._lock:
            return len(self._entries)
