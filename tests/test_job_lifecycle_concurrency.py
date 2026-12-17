"""任务生命周期与并发端点用例（阶段 3 / R4）。"""

import io
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_store import COMPLETED, FAILED, PROCESSING, QUEUED, STOPPED  # noqa: E402


def _create_job(app_module, job_id, **overrides):
    data = {
        "status": QUEUED,
        "filename": "book.pdf",
        "progress": 0,
        "current_step": "Waiting",
        "user_id": "test-user",
    }
    data.update(overrides)
    assert app_module.job_store.create(job_id, data)


def _delete_job(app_module, job_id):
    app_module.job_store.delete(job_id)


def test_status_error_message_is_sanitized(client, app_module):
    job_id = f"stage3-error-{uuid.uuid4()}"
    _create_job(
        app_module,
        job_id,
        status=FAILED,
        error="Traceback (most recent call last):\n  File \"/srv/app.py\", line 1\nRuntimeError: secret",
        current_step="处理出错",
    )
    try:
        resp = client.get(f"/api/status/{job_id}")
        assert resp.status_code == 200
        payload = resp.get_json()
        assert payload["status"] == FAILED
        assert "error" in payload, "失败任务应保留 error 字段"
        assert "Traceback" not in payload["error"]
        assert "RuntimeError" not in payload["error"]
        assert "/srv/app.py" not in payload["error"]
        assert payload["error"] == app_module.PUBLIC_ERROR_MESSAGE
    finally:
        _delete_job(app_module, job_id)


def test_stop_keeps_stopped_status_after_late_worker_write(client, app_module):
    job_id = f"stage3-stop-{uuid.uuid4()}"
    _create_job(app_module, job_id, status=PROCESSING, progress=40)

    try:
        resp = client.post(f"/api/stop/{job_id}")
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert app_module.job_store.get(job_id)["status"] == STOPPED

        # 模拟停止后工作线程迟到的完成回写
        assert app_module.job_store.set_status(job_id, COMPLETED, progress=100) is False
        assert app_module.job_store.update(job_id, progress=100) is False

        status = client.get(f"/api/status/{job_id}").get_json()
        assert status["status"] == STOPPED
        assert status["progress"] == 40
    finally:
        _delete_job(app_module, job_id)


def test_delete_cancels_worker_waits_and_removes_job(client, app_module):
    job_id = f"stage3-delete-{uuid.uuid4()}"
    _create_job(app_module, job_id, status=PROCESSING, progress=10)

    late_writes = []

    def worker():
        # 协作式退出：看到取消标记后不再处理，只尝试一次迟到写入
        while not app_module.job_store.is_cancelled(job_id):
            time.sleep(0.01)
        late_writes.append(
            app_module.job_store.set_status(job_id, COMPLETED, progress=100)
        )

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert app_module.job_store.register_thread(job_id, thread)

    resp = client.delete(f"/api/delete/{job_id}")
    assert resp.status_code == 200, resp.get_data(as_text=True)

    assert thread.is_alive() is False, "delete 应在超时内等待工作线程退出"
    assert late_writes == [False], "删除后的迟到写入应被安全丢弃"
    assert app_module.job_store.contains(job_id) is False
    assert client.get(f"/api/status/{job_id}").status_code == 404

    # 删除后再次写入不抛异常
    assert app_module.job_store.update(job_id, progress=100) is False
    assert app_module.job_store.set_status(job_id, FAILED) is False


def test_concurrent_uploads_deletes_and_polling(
    client, flask_app, app_module, dev_login, small_pdf, monkeypatch
):
    """同时 5 个上传 + 2 个删除 + 轮询，断言无并发异常且终态不回退。"""
    token, _user = dev_login()
    headers = {"Authorization": f"Bearer {token}"}
    captured_logs = []
    original_safe_log = app_module.safe_log

    def recording_safe_log(message):
        captured_logs.append(str(message))
        original_safe_log(message)

    monkeypatch.setattr(app_module, "safe_log", recording_safe_log)

    errors = []

    def upload(index):
        thread_client = flask_app.test_client()
        resp = thread_client.post(
            "/api/upload",
            headers=headers,
            data={
                "file": (io.BytesIO(small_pdf), f"stage3-concurrent-{index}.pdf"),
                "language": "en",
            },
            content_type="multipart/form-data",
        )
        if resp.status_code != 200:
            errors.append(f"upload {index}: {resp.status_code} {resp.get_data(as_text=True)}")
            return None
        return resp.get_json()["job_id"]

    with ThreadPoolExecutor(max_workers=5) as executor:
        job_ids = [job_id for job_id in executor.map(upload, range(5)) if job_id]

    assert not errors, errors
    assert len(job_ids) == 5
    assert len(set(job_ids)) == 5

    def delete(job_id):
        thread_client = flask_app.test_client()
        resp = thread_client.delete(f"/api/delete/{job_id}", headers=headers)
        if resp.status_code != 200:
            errors.append(
                f"delete {job_id}: {resp.status_code} {resp.get_data(as_text=True)}"
            )

    deleted_ids = job_ids[:2]
    terminal_seen = {}
    deletion_done = False

    with ThreadPoolExecutor(max_workers=2) as executor:
        delete_futures = [executor.submit(delete, job_id) for job_id in deleted_ids]
        deadline = time.time() + 120
        while time.time() < deadline:
            for job_id in job_ids:
                resp = client.get(f"/api/status/{job_id}")
                if resp.status_code == 404:
                    continue
                assert resp.status_code == 200, resp.get_data(as_text=True)
                status = resp.get_json()["status"]
                if status in (COMPLETED, FAILED, STOPPED):
                    previous = terminal_seen.get(job_id)
                    assert previous in (None, status), (
                        f"终态回退: {job_id} {previous} -> {status}"
                    )
                    terminal_seen[job_id] = status
            if all(future.done() for future in delete_futures):
                deletion_done = True
                if all(
                    job_id in terminal_seen for job_id in job_ids if job_id not in deleted_ids
                ):
                    break
            time.sleep(0.05)

        for future in delete_futures:
            future.result()

    assert deletion_done
    assert not errors, errors

    # 删除的任务必须从 store 移除，且状态查询为 404
    for job_id in deleted_ids:
        assert app_module.job_store.contains(job_id) is False
        assert client.get(f"/api/status/{job_id}").status_code == 404

    # 其余任务应到达终态，且之后不再回退
    for job_id in job_ids:
        if job_id in deleted_ids:
            continue
        job = app_module.job_store.get(job_id)
        assert job is not None
        assert job["status"] in (COMPLETED, FAILED, STOPPED), job
        assert terminal_seen.get(job_id) == job["status"]

    concurrent_noise = [
        message
        for message in captured_logs
        if "KeyError" in message or "RuntimeError" in message
    ]
    assert not concurrent_noise, concurrent_noise

    # 清理剩余任务（delete 会等待工作线程退出）
    for job_id in job_ids:
        client.delete(f"/api/delete/{job_id}", headers=headers)

    concurrent_noise = [
        message
        for message in captured_logs
        if "KeyError" in message or "RuntimeError" in message
    ]
    assert not concurrent_noise, concurrent_noise
