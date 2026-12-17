"""任务状态机与并发安全存储（审计项 R4，改造阶段 3）。

`JobStore` 用一把 `threading.RLock` 保护 `jobs` 数据，替代 app.py 里无锁的
全局字典。它解决三类已知问题：

- 工作线程、删除、停止、`/api/jobs` 并发读写导致 `KeyError` / `RuntimeError`；
- 停止后工作线程仍能把状态写回 `completed`；
- 任务被删除后，迟到的写入抛异常。

状态迁移是显式的，终态（`completed` / `failed` / `stopped`）一旦进入即冻结：
任何后续状态回写与字段更新都会被安全丢弃（返回 `False`），不抛异常。
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Any, Deque, Dict, Optional, Set

# 任务状态集合
QUEUED = "queued"
PROCESSING = "processing"
COMPLETED = "completed"
FAILED = "failed"
STOPPED = "stopped"

STATES: Set[str] = {QUEUED, PROCESSING, COMPLETED, FAILED, STOPPED}
ACTIVE_STATES: Set[str] = {QUEUED, PROCESSING}
TERMINAL_STATES: Set[str] = {COMPLETED, FAILED, STOPPED}

# 墓碑条数上限：FIFO 淘汰最旧墓碑，避免匿名删除请求无限放大内存
MAX_DELETED_TOMBSTONES = 8192

# 显式迁移表：键为当前状态，值为允许迁移到的状态。
# 终态不出现在键中，因此从终态出发的任何迁移都是非法的。
TRANSITIONS: Dict[str, Set[str]] = {
    QUEUED: {PROCESSING, STOPPED, FAILED},
    PROCESSING: {COMPLETED, FAILED, STOPPED},
}


class JobStore:
    """带锁的任务存储，所有方法对并发调用安全。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._cancel_events: Dict[str, threading.Event] = {}
        self._threads: Dict[str, threading.Thread] = {}
        # 删除墓碑：任务被 delete 后仍保留 id，阻止迟到写入、同 id 复活与收尾段持久化
        self._deleted: Set[str] = set()
        self._deleted_order: Deque[str] = deque()

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------
    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        """返回任务快照副本；不存在时返回 None，调用方修改副本不影响存储。"""
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job is not None else None

    def contains(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._jobs

    def is_deleted(self, job_id: str) -> bool:
        """任务是否已被删除（墓碑存在）。"""
        with self._lock:
            return job_id in self._deleted

    def list_jobs(self) -> Dict[str, Dict[str, Any]]:
        """返回所有任务的快照，迭代期间不会被并发增删影响。"""
        with self._lock:
            return {job_id: dict(job) for job_id, job in self._jobs.items()}

    def list(self) -> Dict[str, Dict[str, Any]]:
        """`list_jobs` 的别名，按接口约定提供 `list()`。"""
        return self.list_jobs()

    def __len__(self) -> int:
        with self._lock:
            return len(self._jobs)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def create(self, job_id: str, data: Optional[Dict[str, Any]] = None) -> bool:
        """新建任务；已存在或已删除（墓碑）时返回 False，不覆盖、不复活。"""
        with self._lock:
            if job_id in self._jobs or job_id in self._deleted:
                return False
            job = dict(data or {})
            status = job.get("status", QUEUED)
            if status not in STATES:
                raise ValueError(f"unknown job status: {status}")
            job["status"] = status
            self._jobs[job_id] = job
            self._cancel_events[job_id] = threading.Event()
            self._threads.pop(job_id, None)
            return True

    def update(self, job_id: str, **fields: Any) -> bool:
        """更新非状态字段；任务不存在或已进入终态时丢弃写入并返回 False。

        `status` 必须通过 `set_status()` 修改；误传时抛 `ValueError`，避免静默丢字段。
        """
        if "status" in fields:
            raise ValueError("status must be changed via set_status()")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("status") in TERMINAL_STATES:
                return False
            job.update(fields)
            return True

    def set_status(self, job_id: str, status: str, **fields: Any) -> bool:
        """按迁移表修改状态；非法迁移、终态回写、任务不存在均返回 False。"""
        if status not in STATES:
            return False
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            current = job.get("status")
            if current in TERMINAL_STATES:
                return False
            if status != current and status not in TRANSITIONS.get(current, set()):
                return False
            job.update(fields)
            job["status"] = status
            return True

    def request_stop(self, job_id: str, current_step: str = "已手动停止") -> bool:
        """原子地取消并置为 stopped；仅 queued / processing 可停止。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("status") not in ACTIVE_STATES:
                return False
            event = self._cancel_events.get(job_id)
            if event is not None:
                event.set()
            return self.set_status(
                job_id, STOPPED, should_stop=True, current_step=current_step
            )

    def mark_deleted(self, job_id: str) -> None:
        """写入删除墓碑；先于文件清理调用，阻止恢复路径/收尾段继续写回。"""
        with self._lock:
            self._remember_deleted_locked(job_id)

    def _remember_deleted_locked(self, job_id: str) -> None:
        """在锁内记录墓碑并按 FIFO 上限淘汰最旧条目。"""
        if job_id in self._deleted:
            return
        self._deleted.add(job_id)
        self._deleted_order.append(job_id)
        while len(self._deleted_order) > MAX_DELETED_TOMBSTONES:
            oldest = self._deleted_order.popleft()
            self._deleted.discard(oldest)

    def delete(self, job_id: str) -> bool:
        """删除任务；仅对真实存在或已立墓碑的任务保留墓碑。"""
        with self._lock:
            existed = self._jobs.pop(job_id, None) is not None
            already_deleted = job_id in self._deleted
            self._cancel_events.pop(job_id, None)
            self._threads.pop(job_id, None)
            if existed or already_deleted:
                self._remember_deleted_locked(job_id)
            return existed

    # ------------------------------------------------------------------
    # 协作式取消
    # ------------------------------------------------------------------
    def request_cancel(self, job_id: str) -> bool:
        """置取消标记，通知工作线程尽快退出。"""
        with self._lock:
            event = self._cancel_events.get(job_id)
            if event is None:
                return False
            event.set()
            return True

    def is_cancelled(self, job_id: str) -> bool:
        """已删除（墓碑）或已收到取消标记，都视为应停止。"""
        with self._lock:
            if job_id in self._deleted:
                return True
            event = self._cancel_events.get(job_id)
            return bool(event is not None and event.is_set())

    def register_thread(self, job_id: str, thread: threading.Thread) -> bool:
        """登记工作线程；任务已被删除时返回 False（迟到的登记安全丢弃）。"""
        with self._lock:
            if job_id not in self._jobs:
                return False
            self._threads[job_id] = thread
            return True

    def get_thread(self, job_id: str) -> Optional[threading.Thread]:
        """返回登记的工作线程引用（供取消方等待退出）。"""
        with self._lock:
            return self._threads.get(job_id)

    def wait_for_exit(self, job_id: str, timeout: float) -> bool:
        """等待工作线程退出，最多 `timeout` 秒；无线程或已退出返回 True。"""
        with self._lock:
            thread = self._threads.get(job_id)
        if thread is None or thread is threading.current_thread():
            return True
        if not thread.is_alive():
            return True
        thread.join(timeout)
        return not thread.is_alive()
