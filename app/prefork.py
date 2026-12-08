"""Prefork HTTP 服务。

父进程只负责绑定监听套接字并 fork 出若干 worker；每个 worker 继承同一个
监听套接字，独立运行完整的 CatalogService（含各自的不可变目录缓存）。
内核在多个 worker 之间做连接级负载均衡，因此：

- 查询是真正的多核并行，没有 GIL 串行，也没有逐任务跨进程 IPC；
- 每个 worker 的目录缓存按 generation 键控，单次查询自始至终只读一版；
- SQLite WAL 允许所有 worker 同时读，写事务在数据库层串行，发布的
  比较并交换语义不受影响。

worker 异常退出时父进程重新拉起一个，保证进程数稳定；收到终止信号时
父进程通知全部 worker 干净退出。
"""

import os
import signal
import socket

from app.http_api import create_server


class PreforkServer:
    def __init__(self, host, port, build_service, tokens, workers, child_idle=None):
        if type(workers) is not int or not 1 <= workers <= 64:
            raise ValueError("workers must be an integer from 1 through 64")
        self.host, self.port = host, port
        self.build_service = build_service
        self.tokens, self.workers = tokens, workers
        self.child_idle = child_idle
        self._listener = None
        self._children = []
        self._stopping = False

    def _bind(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.listen(128)
        return sock

    def _serve_child(self, listener):
        # 子进程恢复默认信号处理，由父进程统一转发终止。
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        service = self.build_service()
        try:
            server = create_server((self.host, self.port), service, self.tokens, listener=listener)
            if self.child_idle is not None:
                self.child_idle()
            server.serve_forever(poll_interval=0.2)
        finally:
            service.close()

    def _spawn(self):
        pid = os.fork()
        if pid == 0:
            try:
                self._serve_child(self._listener)
            except KeyboardInterrupt:
                pass
            os._exit(0)
        return pid

    def start(self):
        self._listener = self._bind()
        self._children = [self._spawn() for _ in range(self.workers)]
        return self

    def stop(self):
        if self._stopping:
            return
        self._stopping = True
        for pid in self._children:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for pid in self._children:
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        if self._listener is not None:
            self._listener.close()
            self._listener = None

    def supervise(self):
        """父进程循环：worker 退出就补一个，直到收到终止信号。"""
        previous_term = signal.getsignal(signal.SIGTERM)
        previous_int = signal.getsignal(signal.SIGINT)

        def request_stop(_signum, _frame):
            self.stop()

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
        try:
            while not self._stopping:
                pid, _status = os.waitpid(-1, 0)
                if self._stopping:
                    break
                self._children = [candidate for candidate in self._children if candidate != pid]
                if len(self._children) < self.workers:
                    self._children.append(self._spawn())
        finally:
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)
            self.stop()
