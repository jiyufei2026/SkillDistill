"""JobStore 状态机单元用例（阶段 3 / R4）。"""

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_store import (  # noqa: E402
    COMPLETED,
    FAILED,
    MAX_DELETED_TOMBSTONES,
    PROCESSING,
    QUEUED,
    STOPPED,
    JobStore,
)


def test_terminal_state_is_frozen():
    store = JobStore()
    assert store.create("j1", {"status": QUEUED, "progress": 0})
    assert store.set_status("j1", PROCESSING, progress=10)
    assert store.set_status("j1", COMPLETED, progress=100, total_skills=3)

    # 终态之后任何状态回写/字段更新都必须被丢弃
    assert store.set_status("j1", PROCESSING) is False
    assert store.set_status("j1", STOPPED) is False
    assert store.set_status("j1", FAILED) is False
    assert store.update("j1", progress=50) is False
    # status 必须走 set_status，误传直接报错而不是静默丢弃
    with pytest.raises(ValueError):
        store.update("j1", status=PROCESSING)

    snapshot = store.get("j1")
    assert snapshot["status"] == COMPLETED
    assert snapshot["progress"] == 100
    assert snapshot["total_skills"] == 3


def test_invalid_transitions_are_rejected():
    store = JobStore()
    store.create("j2", {"status": QUEUED})

    # queued 不能直接跳到 completed；未知状态同样拒绝
    assert store.set_status("j2", COMPLETED) is False
    assert store.set_status("j2", "unknown-status") is False
    assert store.get("j2")["status"] == QUEUED

    # 合法迁移仍然可用
    assert store.set_status("j2", PROCESSING)
    assert store.set_status("j2", FAILED, error="boom")
    assert store.get("j2")["status"] == FAILED


def test_writes_after_delete_are_dropped_without_exception():
    store = JobStore()
    store.create("j3", {"status": QUEUED, "progress": 0})
    assert store.delete("j3") is True
    assert store.contains("j3") is False
    assert store.is_deleted("j3") is True
    assert store.get("j3") is None
    # 墓碑阻止同 id 复活
    assert store.create("j3", {"status": QUEUED}) is False

    # 迟到的写入/取消/线程登记只能安全丢弃
    assert store.update("j3", progress=80) is False
    assert store.set_status("j3", PROCESSING) is False
    assert store.request_cancel("j3") is False
    assert store.register_thread("j3", threading.current_thread()) is False
    assert store.request_stop("j3") is False


def test_snapshot_is_isolated_from_store():
    store = JobStore()
    store.create("j4", {"status": QUEUED, "progress": 0})

    snapshot = store.get("j4")
    snapshot["progress"] = 99
    assert store.get("j4")["progress"] == 0

    listed = store.list()
    assert listed == store.list_jobs()
    listed["j4"]["status"] = COMPLETED
    assert store.get("j4")["status"] == QUEUED
    assert set(listed) == {"j4"}


def test_stop_freezes_status_and_worker_cannot_restore_completed():
    store = JobStore()
    store.create("j5", {"status": PROCESSING, "progress": 30})

    assert store.request_stop("j5") is True
    assert store.is_cancelled("j5") is True
    assert store.get("j5")["status"] == STOPPED

    # 模拟停止后工作线程仍尝试写回完成
    assert store.set_status("j5", COMPLETED, progress=100) is False
    assert store.update("j5", progress=100) is False
    assert store.get("j5")["status"] == STOPPED


def test_wait_for_exit_waits_for_registered_thread():
    store = JobStore()
    store.create("j6", {"status": PROCESSING})

    def worker():
        while not store.is_cancelled("j6"):
            time.sleep(0.01)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert store.register_thread("j6", thread) is True

    # 未取消时超时返回 False
    assert store.wait_for_exit("j6", 0.05) is False
    store.request_cancel("j6")
    assert store.wait_for_exit("j6", 2) is True
    assert thread.is_alive() is False


def test_tombstones_are_bounded_fifo():
    store = JobStore()
    for index in range(MAX_DELETED_TOMBSTONES + 10):
        store.mark_deleted(f"tomb-{index}")

    assert len(store._deleted) == MAX_DELETED_TOMBSTONES
    assert store.is_deleted("tomb-0") is False, "最旧墓碑应被 FIFO 淘汰"
    assert store.is_deleted(f"tomb-{MAX_DELETED_TOMBSTONES + 9}") is True


def test_delete_unknown_id_does_not_create_tombstone():
    store = JobStore()
    assert store.delete("never-existed") is False
    assert store.is_deleted("never-existed") is False
    assert len(store._deleted) == 0
