"""查询执行器：支持同进程执行与持久化进程池执行。

纯函数检索 (search_catalog) 是 CPU 密集型，CPython 的 GIL 会让多线程查询
互相串行。进程池把查询分散到多核：worker 由 fork 产生，持有一条持久 SQLite
连接并按 generation 缓存不可变目录，任务载荷只含 generation、查询和上下文，
不跨进程序列化 3 万条窗口。

版本一致性在主进程先确定：调用方在一个读事务里读出当前唯一的活跃发布，
再把它的 generation 交给执行器。worker 只使用该 generation 对应的不可变
目录，因此闭店或预约即使并发发布，单次查询也完整落在改动前或改动后的一版，
绝不会混用两代的窗口、顺序与数量。
"""

import os
from multiprocessing import Pool

from app.catalog_cache import CatalogCache
from app.domain.engine import search_catalog
from app.releases import active, get_release


def _run_task(task):
    store, cache, connection = _WORKER_STATE
    generation = task["generation"]
    catalog = cache.cached(generation)
    if catalog is None:
        # 该 worker 首次见到这一代：用持久连接一次性核对并构建目录，之后整代复用。
        if connection is None:
            from app.db import Store
            state = list(_WORKER_STATE)
            state[2] = Store(store).connect()
            _WORKER_STATE[:] = state
            connection = state[2]
        release = get_release(connection, generation)
        catalog = cache.get(connection, release)
    if catalog.generation != generation:
        raise RuntimeError("worker resolved an unexpected catalog generation")
    return search_catalog(catalog, task["query"], task["context"])


_WORKER_STATE = [None, None, None]


def _init_worker(db_path, max_generations):
    _WORKER_STATE[0] = db_path
    _WORKER_STATE[1] = CatalogCache(max_generations)
    _WORKER_STATE[2] = None


def pool_size_from_env():
    raw = os.environ.get("CATALOG_QUERY_WORKERS", "0")
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError("CATALOG_QUERY_WORKERS must be a non-negative integer")
    value = int(raw)
    if value < 0 or value > 64:
        raise ValueError("CATALOG_QUERY_WORKERS must be between 0 and 64")
    return value


class QueryExecutor:
    """同进程缓存执行；可选地把 CPU 检索卸载到持久化进程池。"""

    def __init__(self, store, cache, worker_count=0):
        self.store = store
        self.cache = cache
        self.worker_count = worker_count
        self._pool = None

    def start(self):
        if self.worker_count > 0 and self._pool is None:
            self._pool = Pool(
                processes=self.worker_count,
                initializer=_init_worker,
                initargs=(str(self.store.path), self.cache._max),
            )
        return self

    def close(self):
        if self._pool is not None:
            self._pool.close()
            self._pool.join()
            self._pool = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.close()

    def run(self, db, query, context):
        """db 是调用方持有读事务的连接，用于在主进程锁定当前 generation。"""
        current = active(db)
        if current is None:
            from app.errors import Missing
            raise Missing("Publish a catalog before searching")
        if self._pool is None:
            catalog = self.cache.get(db, current)
            return search_catalog(catalog, query, context), current
        self.start()
        result = self._pool.apply(
            _run_task, ({"generation": current["generation"], "query": query, "context": context},))
        return result, current
